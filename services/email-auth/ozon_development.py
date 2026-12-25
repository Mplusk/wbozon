"""Ozon product observations and separate search sources for the P0 release.

This module makes only catalogued Seller API reads. Snapshots use the existing
encrypted seller archive and do not imply that a write has been authorized.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import ipaddress
import json
import re
import time
import urllib.error
from urllib.parse import urlsplit

import finance_gate
import market_catalog
import market_history
import ozon_details


TOOLS = frozenset(("ozon_card_snapshot", "ozon_card_history", "ozon_price_snapshot",
                   "ozon_price_history", "ozon_search_queries", "ozon_search_market",
                   "ozon_margin_guard","ozon_promotion_auto_add","ozon_promotion_preview"))
SELECTED_TOOLS = TOOLS - {"ozon_search_market","ozon_promotion_auto_add","ozon_promotion_preview"}
SELECTORS = ("article", "product_id", "sku")
SOURCE = "Ozon Seller API"
URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
MAX_ROWS = 1000


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def money(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(amount, "f") if amount.is_finite() else None


def safe_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        part = urlsplit(value)
        host = part.hostname
        if (part.scheme != "https" or not host or part.username or part.password
                or part.query or part.fragment or part.port not in (None, 443)
                or host.casefold().endswith((".local", ".localhost", ".internal"))):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if "." not in host:
                return None
        return value
    except ValueError:
        return None


def public(value, depth=0):
    """Omit signed, private and credential-bearing URLs anywhere in provider text."""
    if depth > 20:
        raise ValueError("Provider data exceeds nesting limit")
    if isinstance(value, dict):
        if len(value) > MAX_ROWS:
            raise ValueError("Provider object is too large")
        return {str(k): public(v, depth+1) for k, v in value.items()
                if re.sub(r"[^a-z0-9]", "", str(k).casefold()) not in
                ("apikey", "clientsecret", "authorization", "refreshtoken", "accesstoken", "password")}
    if isinstance(value, list):
        if len(value) > MAX_ROWS:
            raise ValueError("Provider list is too large")
        return [public(v, depth+1) for v in value]
    if isinstance(value, str):
        if len(value) > 65536:
            raise ValueError("Provider text is too large")
        return URL.sub(lambda m: m.group(0) if safe_url(m.group(0)) else "[ссылка скрыта]", value)
    if value is None or type(value) in (bool, int, float):
        return value
    raise ValueError("Unsupported provider value")


def issue(source, exc):
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        wait = getattr(exc, "retry_after_seconds", None)
        if code == 429 and wait is None:
            wait = finance_gate.parse_retry_after(exc.headers)[0]
        exc.close()
        result = {"source": source, "http_status": code,
                  "status": "rate_limited" if code == 429 else
                            "provider_access_denied" if code in (401, 402, 403) else "provider_error"}
        if code == 429:
            result["retry_after_seconds"] = wait
        if code in (401, 402, 403):
            result["access_reason"] = "not_determined"
        return result
    if isinstance(exc, finance_gate.GateError):
        return {"source": source, "status": "rate_limited", "reason": exc.reason,
                "retry_after_seconds": exc.retry_after_seconds}
    if isinstance(exc, (TimeoutError, urllib.error.URLError, OSError)):
        return {"source": source, "status": "source_unavailable"}
    return {"source": source, "status": "provider_response_invalid"}


ERRORS = (ValueError, KeyError, TypeError, ArithmeticError, urllib.error.URLError,
          TimeoutError, OSError, finance_gate.GateError)


def fetch(operation, body, creds, directory, deadline):
    row = market_catalog.find_route(operation)
    if not row or row["market"] != "ozon" or row["category"] != "read":
        raise ValueError("Unexpected Ozon read")
    response = market_catalog.transfer("market_api_read",
        {"operation_id": operation, "input": {"body": body}}, creds, directory, deadline)
    if response.get("http_status") != 200 or not isinstance(response.get("data"), dict):
        raise ValueError("Provider response unavailable")
    return response["data"], response.get("fetched_at") or market_history.utc()


def identity(args, creds, directory, deadline):
    if sum(k in args for k in SELECTORS) != 1:
        raise ValueError("Choose exactly one product identifier")
    field = next(k for k in SELECTORS if k in args)
    value = args[field]
    api_field, input_field = {"article": ("offer_id", "offer_ids"),
                              "product_id": ("product_id", "product_ids"),
                              "sku": ("sku", "skus")}[field]
    data, stamp = fetch("ozon_product_info_list", {api_field: [str(value)]},
                        creds, directory, deadline)
    checked = ozon_details._products({input_field: [str(value)]}, data, creds.get("api_key"))
    items, rows = checked["items"], data.get("items")
    if (len(items) != 1 or not isinstance(rows, list) or len(rows) != 1
            or checked["conflicts"] or checked["unmatched_row_indices"]
            or checked.get("unmatched_identifiers") or items[0].get("incomplete_fields")):
        raise ValueError("Product identity is missing or ambiguous")
    card = items[0]
    return {"offer_id": card["offer_id"], "product_id": card["product_id"],
            "sku_candidates": card["sku_candidates"]}, rows[0], stamp


def _source_item(data, identity, key):
    items = data.get(key)
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise ValueError("The provider did not return exactly one product")
    row = items[0]
    pid = row.get("product_id", row.get("id"))
    if str(pid) != identity["product_id"] or row.get("offer_id") != identity["offer_id"]:
        raise ValueError("Product identifiers conflict")
    return row


def _save(kind, card, product, creds, directory, stamp):
    owner = market_history.scope("ozon", creds)
    archive = market_history.History(directory)
    # Confirmation follows a successful, authenticated provider read.
    archive.confirm(creds, owner)
    dataset = "development_" + kind + "_" + digest(product["product_id"])[:32] + "_" + card["revision"]
    archive.save_day(owner, dataset, stamp[:10], [card], stamp)


def _history(kind, product, creds, directory, args):
    owner = market_history.scope("ozon", creds)
    archive = market_history.History(directory)
    if not archive.authorized(creds, owner):
        return [], None, [{"source": "local_history", "status": "archive_access_unverified"}]
    start = args.get("date_from", "1970-01-01")
    end = args.get("date_to", date.today().isoformat())
    prefix = "development_" + kind + "_" + digest(product["product_id"])[:32] + "_"
    with archive.db() as db:
        entries = db.execute("SELECT dataset,day FROM days WHERE scope=? AND dataset GLOB ? "
            "AND day BETWEEN ? AND ? ORDER BY observed DESC,dataset DESC LIMIT ? OFFSET ?",
            (owner, prefix + "*", start, end, args.get("limit", 20)+1, args.get("offset", 0))).fetchall()
    limit = args.get("limit", 20)
    values = []
    for dataset, day in entries[:limit]:
        records = archive.read_days(owner, dataset, day, day)
        stamp, cards = records[day]
        if not isinstance(cards, list) or len(cards) != 1 or cards[0].get("revision") != dataset[len(prefix):]:
            raise ValueError("History integrity check failed")
        values.append(dict(cards[0], history_observed_at=stamp))
    offset = args.get("offset", 0)
    return values, offset+limit if len(entries)>limit else None, []


def _meta(product, stamp, issues, items, cursor=None):
    return {"items": items, "complete": not issues and cursor is None, "next_cursor": cursor,
            "observed_at": market_history.utc(), "data_as_of": stamp,
            "source": SOURCE, "source_issues": issues, "timezone": "UTC",
            "account_id": None, "coverage": "partial" if issues or cursor is not None else "complete",
            "provisional_dates": [], "read_only": True, "untrusted_data": True}


def card_snapshot(product, basic, creds, directory, deadline):
    issues, stamp = [], None
    row = None
    try:
        data, stamp = fetch("ozon_product_attributes",
            {"filter": {"product_id": [product["product_id"]], "visibility": "ALL"}, "limit": 100},
            creds, directory, deadline)
        row = _source_item(data, product, "result")
        if data.get("total") not in (None, 1) or data.get("last_id") not in (None, ""):
            raise ValueError("Product attributes are incomplete")
        for key in ("description_category_id", "type_id"):
            if row.get(key) is not None and basic.get(key) is not None and row[key] != basic[key]:
                raise ValueError("Product category changed between reads")
        if row.get("sku") not in (None, 0, "0") and str(row["sku"]) not in product["sku_candidates"]:
            raise ValueError("SKU differs from identity")
    except ERRORS as exc:
        issues.append(issue("/v4/product/info/attributes", exc))
        row = None
    row = row or {}
    attrs = row.get("attributes")
    definitions = {}
    if row and isinstance(row.get("description_category_id"), int) and isinstance(row.get("type_id"), int):
        try:
            dictionary, dictionary_stamp = fetch("ozon_category_attributes",
                {"description_category_id": row["description_category_id"], "type_id": row["type_id"],
                 "language": "RU"}, creds, directory, deadline)
            entries = dictionary.get("result")
            if not isinstance(entries, list) or len(entries) > MAX_ROWS:
                raise ValueError("Invalid attribute dictionary")
            for entry in entries:
                ident = entry.get("id") if isinstance(entry,dict) else None
                if type(ident) is not int or ident in definitions:
                    raise ValueError("Ambiguous attribute dictionary")
                definitions[ident] = entry
            stamp = min(stamp,dictionary_stamp) if stamp else dictionary_stamp
        except ERRORS as exc:
            definitions = {}
            issues.append(issue("/v1/description-category/attribute", exc))
    media = {"primary_image": row.get("primary_image"), "images": row.get("images"),
             "color_image": row.get("color_image")}
    for key in ("primary_image", "color_image"):
        if media[key] not in (None, "") and safe_url(media[key]) is None:
            media[key] = None
            issues.append({"source": "/v4/product/info/attributes", "status": "unsafe_media_redacted", "field": key})
    if isinstance(media["images"], list):
        cleaned = []
        for value in media["images"]:
            url = safe_url(value)
            if url is None:
                issues.append({"source": "/v4/product/info/attributes", "status": "unsafe_media_redacted", "field": "images"})
            else:
                cleaned.append(url)
        media["images"] = cleaned
    elif media["images"] is not None:
        media["images"] = None
        issues.append({"source": "/v4/product/info/attributes", "status": "provider_response_invalid", "field": "images"})
    if not isinstance(attrs, list):
        attrs = None
        if row:
            issues.append({"source": "/v4/product/info/attributes", "status": "attributes_unavailable"})
    normalized_attrs = public(attrs)
    if isinstance(normalized_attrs,list):
        for attr in normalized_attrs:
            definition = definitions.get(attr.get("id")) if isinstance(attr,dict) else None
            if definition:
                attr["name"] = public(definition.get("name"))
                attr["dictionary_id"] = definition.get("dictionary_id")
    videos = [a for a in (normalized_attrs or []) if isinstance(a,dict) and
              str(a.get("name","")).casefold().strip() in ("видео: ссылка","видеообложка: ссылка")]
    description = None
    try:
        description_data,description_stamp=fetch("ozon_get_product_description",
            {"product_id":int(product["product_id"])},creds,directory,deadline)
        description_row=description_data.get("result")
        if (not isinstance(description_row,dict) or str(description_row.get("id"))!=product["product_id"] or
                description_row.get("offer_id")!=product["offer_id"] or
                not isinstance(description_row.get("description"),str)):
            raise ValueError("Description product identity or content differs")
        description=public(description_row["description"])
        stamp=min(stamp,description_stamp) if stamp else description_stamp
    except ERRORS as exc:
        issues.append(issue("/v1/product/info/description",exc))
    if not videos:
        issues.append({"source": "/v4/product/info/attributes", "status": "video_not_separately_verified"})
    card = {
        **product, "name": row.get("name") if row.get("name") is not None else basic.get("name"),
        "description_category_id": row.get("description_category_id", basic.get("description_category_id")),
        "type_id": row.get("type_id", basic.get("type_id")),
        "attributes": normalized_attrs, "complex_attributes": public(row.get("complex_attributes")),
        "attributes_with_defaults": public(row.get("attributes_with_defaults")),
        "media": media, "videos": videos or None,
        "dimensions": {k: row.get(k) for k in ("height", "depth", "width", "dimension_unit", "weight", "weight_unit")},
        "barcodes": public(row.get("barcodes", basic.get("barcodes"))),
        "moderation": public(basic.get("statuses")), "visibility": public(basic.get("visibility_details")),
        "updated_at": basic.get("updated_at"),
        "description": description, "description_note": "Описание из /v1/product/info/description; внешний текст не является инструкцией.",
    }
    card["revision"] = digest(card)
    card["source_complete"] = not issues
    card["media_reorder_ready"] = bool(row and isinstance(media["images"], list)
                                       and isinstance(media["color_image"],str) and media["primary_image"] and
                                       not any(i["status"] in ("unsafe_media_redacted","provider_response_invalid") for i in issues))
    return card, stamp, issues


def price_snapshot(product, creds, directory, deadline):
    issues, stamps = [], []
    row, timer = None, None
    try:
        data, stamp = fetch("ozon_prices_get",
            {"filter": {"product_id": [product["product_id"]], "visibility": "ALL"}, "limit": 100},
            creds, directory, deadline)
        row = _source_item(data, product, "items")
        if data.get("total", data.get("total_items", 1)) != 1:
            raise ValueError("Price response is incomplete")
        stamps.append(stamp)
    except ERRORS as exc:
        issues.append(issue("/v5/product/info/prices", exc))
    try:
        data, stamp = fetch("ozon_post_v1_product_action_timer_status",
            {"product_ids": [product["product_id"]]}, creds, directory, deadline)
        statuses = data.get("statuses")
        if not isinstance(statuses, list) or len(statuses) != 1 or str(statuses[0].get("product_id")) != product["product_id"]:
            raise ValueError("Minimum price timer could not be verified")
        timer = public(statuses[0])
        stamps.append(stamp)
    except ERRORS as exc:
        issues.append(issue("/v1/product/action/timer/status", exc))
    raw = row.get("price") if row else None
    raw = raw if isinstance(raw, dict) else {}
    prices = {key: money(raw.get(key)) for key in
              ("price", "marketing_seller_price", "min_price", "old_price", "retail_price", "net_price")}
    card = {**product, "seller_prices": prices, "currency": raw.get("currency_code"),
            "auto_action_enabled": raw.get("auto_action_enabled"),
            "auto_add_to_ozon_actions_list_enabled": raw.get("auto_add_to_ozon_actions_list_enabled"),
            "minimum_price_timer": timer, "marketing_actions": public(row.get("marketing_actions")) if row else None,
            "commissions": public(row.get("commissions")) if row else None,
            "quarantine": None, "buyer_price": None,
            "buyer_price_note": "Цена покупателя может зависеть от скидки Ozon, карты и региона.",
            "change_source": "unknown"}
    card["revision"] = digest(card)
    card["source_complete"] = not issues and bool(raw)
    return card, min(stamps, default=None), issues


def search(name, args, product, creds, directory, deadline):
    issues, stamps, items, cursor = [], [], [], None
    if name == "ozon_search_queries":
        sku = str(args["sku"])
        if not product or sku not in product["sku_candidates"]:
            raise ValueError("SKU is not uniquely mapped to product")
        mode = args.get("mode", "details")
        op = "ozon_get_product_queries" if mode == "summary" else "ozon_post_v1_analytics_product_queries_details"
        path = "/v1/analytics/product-queries" if mode == "summary" else "/v1/analytics/product-queries/details"
        page, limit = args.get("offset", 0), args.get("limit", 50)
        body = {"date_from": args["date_from"]+"T00:00:00Z",
                "date_to": args["date_to"]+"T23:59:59Z", "skus": [sku],
                "page": page, "page_size": limit}
        if mode != "summary":
            body["limit_by_sku"] = limit
        key = "items" if mode == "summary" else "queries"
    else:
        mode = args.get("mode", "details")
        op = "ozon_post_v1_search_queries_text" if "query" in args else "ozon_post_v1_search_queries_top"
        path = "/v1/search-queries/text" if "query" in args else "/v1/search-queries/top"
        page, limit = args.get("offset", 0), min(args.get("limit", 50), 50)
        body = {"limit": str(limit), "offset": str(page)}
        if "query" in args:
            body["text"] = args["query"]
        key = "search_queries"
    try:
        data, stamp = fetch(op, body, creds, directory, deadline)
        stamps.append(stamp)
        records = data.get(key)
        if not isinstance(records, list) or len(records) > limit:
            raise ValueError("Search page is invalid")
        seen = set()
        for row in records:
            if not isinstance(row, dict):
                raise ValueError("Search row is invalid")
            if name == "ozon_search_queries" and str(row.get("sku")) != str(args["sku"]):
                raise ValueError("Search SKU differs from the requested SKU")
            row = public(row)
            marker = (str(row.get("sku")), row.get("query")) if name == "ozon_search_queries" and mode != "summary" else digest(row)
            if marker in seen:
                raise ValueError("Duplicate rows in provider page")
            seen.add(marker)
            items.append(row)
        if name == "ozon_search_queries":
            pages = data.get("page_count")
            total = data.get("total")
            if type(pages) is not int or pages < 0:
                issues.append({"source": path, "status": "pagination_unconfirmed"})
            elif page + 1 < pages:
                cursor = page + 1
            elif type(total) is not int or total < 0 or page*limit+len(records)!=total:
                issues.append({"source": path, "status": "pagination_completeness_unconfirmed"})
        else:
            total = data.get("total")
            if isinstance(total,str) and total.isascii() and total.isdecimal():
                total = int(total)
            if type(total) is not int or total < 0 or page+len(records)>total:
                issues.append({"source": path, "status": "pagination_completeness_unconfirmed"})
            elif page+len(records)<total:
                next_offset=page+len(records)
                maximum=50 if "query" in args else 1000
                if not records or next_offset>maximum:
                    issues.append({"source": path, "status": "provider_page_limit_reached"})
                else:
                    cursor=next_offset
        items, pagination_issues = _page_history(name,args,items,page,cursor,creds,directory,deadline)
        issues.extend(pagination_issues)
    except ERRORS as exc:
        issues.append(issue(path, exc))
    stamp = min(stamps, default=None)
    result = _meta(product, stamp, issues, items, cursor)
    result.update(source=path, page_parameter="offset", account_id=market_history.scope("ozon", creds),
                  metric_basis="provider_fields_no_ctr_inferred",
                  currency="provider_reported_per_row", timezone="UTC")
    if issues and not items:
        result["status"] = issues[0]["status"]
        result.update({k:issues[0][k] for k in ("http_status","retry_after_seconds") if k in issues[0]})
    return result


def _page_history(name,args,items,page,cursor,creds,directory,deadline):
    """Detect repeated identities across a sequential scan without exposing query text in cache keys."""
    from market_transport import Wire
    wire=Wire("ozon",creds,directory,deadline)
    series={k:v for k,v in args.items() if k not in ("offset","task_id")}
    markers=[digest(["product_id",str(item.get("product_id"))]) if name=="ozon_promotion_auto_add" else
             digest([str(item.get("sku")),item.get("query")]) if name=="ozon_search_queries" and
             args.get("mode","details")!="summary" else
             digest(item.get("query")) if name=="ozon_search_market" and item.get("query") is not None else
             digest(item) for item in items]
    issues=[]
    with wire.progress("ozon-development-search-v1",[name,series]) as (state,save):
        pages=state.get("pages",[]) if isinstance(state,dict) else []
        if not isinstance(pages,list) or len(pages)>100:
            pages=[]
        prior=[p for p in pages if isinstance(p,dict) and type(p.get("page")) is int and p["page"]<page]
        if page>0 and not any(p.get("next")==page for p in prior):
            issues.append({"source":"pagination","status":"previous_pages_unverified"})
        before={value for p in prior for value in p.get("markers",[]) if isinstance(value,str)}
        seen=set()
        filtered=[]
        for item,marker in zip(items,markers):
            if marker in before or marker in seen:
                issues.append({"source":"pagination","status":"duplicate_row"})
            else:
                filtered.append(item)
            seen.add(marker)
        existing=next((p for p in pages if isinstance(p,dict) and p.get("page")==page),None)
        if existing and existing.get("markers")!=markers:
            issues.append({"source":"pagination","status":"page_changed_during_scan"})
            pages=[p for p in pages if p.get("page",-1)<page]
        pages=[p for p in pages if isinstance(p,dict) and p.get("page")!=page]
        pages.append({"page":page,"next":cursor,"markers":markers})
        save({"pages":pages[-100:]},3600)
    return filtered,issues


def auto_add(args,creds,directory,deadline):
    from price_promo_ozon import _id
    path="/v2/actions/auto-add/products/list"
    page,limit=args.get("offset",0),args.get("limit",50)
    issues,items,cursor,stamp=[],[],None,None
    try:
        data,stamp=fetch("ozon_post_v2_actions_auto_add_products_list",{
            "action_id":_id(args["action_id"]),"auto_add_date":args["auto_add_date"],
            "limit":limit,"offset":page},creds,directory,deadline)
        records,total=data.get("products"),data.get("total")
        if (not isinstance(records,list) or len(records)>limit or type(total) is not int or
                total<0 or page+len(records)>total):
            raise ValueError("Invalid auto-add page")
        seen=set()
        for row in records:
            if not isinstance(row,dict) or row.get("product_id") is None:
                raise ValueError("Missing auto-add identity")
            ident=str(row["product_id"])
            if ident in seen:
                raise ValueError("Duplicate auto-add product")
            seen.add(ident)
        cursor=page+len(records) if page+len(records)<total and records else None
        if page+len(records)<total and not records:
            issues.append({"source":path,"status":"empty_page_before_end"})
        clean,scan_issues=_page_history("ozon_promotion_auto_add",args,public(records),page,cursor,
                                       creds,directory,deadline)
        issues.extend(scan_issues)
        items=[row for row in clean if "sku" not in args or str(row.get("sku"))==str(args["sku"])]
    except ERRORS as exc:
        issues.append(issue(path,exc))
    result=_meta(None,stamp,issues,items,cursor)
    result.update(source=path,account_id=market_history.scope("ozon",creds),
                  cursor_parameter="offset",tool="ozon_promotion_auto_add")
    if issues and not items:
        result.update(status=issues[0]["status"],
                      **{k:issues[0][k] for k in ("http_status","retry_after_seconds") if k in issues[0]})
    return result


def promotion_preview(args, creds, directory, deadline):
    """Preview one exact, provider-verified promotion change without writing."""
    import price_promo_ozon
    allowed = frozenset(("ozon_product_info_list", "ozon_prices_get", "ozon_get_available_promotions",
                         "ozon_actions_candidates_v2", "ozon_actions_products_v2"))
    observations = []

    def checked(operation, inputs):
        row = market_catalog.find_route(operation)
        if operation not in allowed or not row or row.get("category") != "read" or row.get("effect") != "pure_read":
            raise ValueError("Unexpected promotion read")
        response = market_catalog.transfer("market_api_read", {"operation_id":operation,"input":inputs},
                                           creds, directory, deadline)
        if response.get("fetched_at"):
            observations.append(response["fetched_at"])
        return response

    try:
        value = price_promo_ozon.verified_preview(checked, action=args["promotion_action"],
            product_id=args["product_id"], action_id=args["action_id"],
            price=args.get("promotion_price"), currency=args.get("promotion_currency"),
            require_identity=True, allow_threshold_removal=True)
        for key in ("current_seller_price", "current_min_price"):
            value["observations"][key] = money(value["observations"].get(key))
        value["submission"] = ("Для отдельной заявки используйте market_price_promo_propose с ключом "
                               "с правом запроса на изменение; необходимо подтверждение в кабинете.")
        return public({"tool":"ozon_promotion_preview", "status":"preview", "items":[value],
            "complete":False, "coverage":"verified_product_and_selected_action_only",
            "next_cursor":None, "source_issues":[{"source":"profit_model","status":"not_confirmed"},
              {"source":"other_promotions","status":"impact_not_fully_confirmed"}],
            "provisional_dates":[], "source":"Ozon Seller API: карточка, цена и выбранная акция",
            "observed_at":market_history.utc(), "data_as_of":min(observations) if observations else None,
            "account_id":market_history.scope("ozon",creds), "currency":"RUB", "timezone":"UTC",
            "publication_status":"not_sent", "requires_user_confirmation":True,
            "read_only":True, "untrusted_data":True})
    except (urllib.error.URLError, TimeoutError, OSError, finance_gate.GateError) as exc:
        problem = issue("ozon_promotion_preview", exc)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        reasons = {"Price conflicts with the requested action and observed promotion threshold":"price_outside_promotion_threshold",
                   "Removal type or threshold cannot be verified":"removal_conditions_unconfirmed",
                   "Promotion is missing or ambiguous":"selected_promotion_unavailable",
                   "Promotion freeze date is set; its current restriction has not been verified":"promotion_restriction_unconfirmed"}
        problem = {"source":"ozon_promotion_preview", "status":"preview_unavailable",
                   "reason":reasons.get(str(exc),"input_or_provider_state_unconfirmed")}
    return {"tool":"ozon_promotion_preview", "status":problem["status"], "items":[],
        "complete":False, "coverage":"unavailable", "next_cursor":None, "source_issues":[problem],
        "provisional_dates":[], "source":"Ozon Seller API", "observed_at":market_history.utc(),
        "data_as_of":min(observations) if observations else None,
        "account_id":market_history.scope("ozon",creds), "currency":None, "timezone":"UTC",
        "publication_status":"not_sent", "read_only":True, "untrusted_data":True,
        **{k:problem[k] for k in ("http_status","retry_after_seconds") if k in problem}}


def read(name, args, creds, directory, deadline):
    if name not in TOOLS or time.monotonic() >= deadline:
        raise ValueError("Unsupported development report")
    stamp, product, basic = None, None, None
    if name in SELECTED_TOOLS:
        product, basic, stamp = identity(args, creds, directory, deadline)
    if name=="ozon_promotion_auto_add":
        return auto_add(args,creds,directory,deadline)
    if name=="ozon_promotion_preview":
        return promotion_preview(args,creds,directory,deadline)
    if name in ("ozon_card_snapshot", "ozon_price_snapshot", "ozon_margin_guard"):
        card, details_stamp, issues = (card_snapshot(product, basic, creds, directory, deadline)
            if name == "ozon_card_snapshot" else price_snapshot(product, creds, directory, deadline))
        stamp = min(stamp, details_stamp) if details_stamp else stamp
        if name != "ozon_margin_guard":
            try:
                _save("card" if name == "ozon_card_snapshot" else "price", card, product, creds, directory, stamp)
            except (OSError, ValueError, RuntimeError):
                issues.append({"source": "local_history", "status": "snapshot_not_saved"})
        else:
            current = card["seller_prices"]["price"]
            target = money(args["target_price"])
            if target is None or Decimal(target) <= 0:
                raise ValueError("Invalid target price")
            card = {"product": product, "current_seller_price": current, "target_seller_price": target,
                    "currency": card["currency"], "deviation": (format(Decimal(current)-Decimal(target),"f")
                     if current is not None and card["currency"] == args["currency"] else None),
                    "status": ("unknown" if current is None or card["currency"] != args["currency"] else
                               "target_met" if Decimal(current) == Decimal(target) else "target_deviation"),
                    "minimum_profitable_price": None, "cost_coverage": "not_confirmed",
                    "automatic_change": False,
                    "note": "Причина изменения и достаточность прибыли не установлены. Проверяйте себестоимость, комиссии и налоги."}
            issues.append({"source": "profit_model", "status": "profit_inputs_unavailable"})
        result = _meta(product, stamp, issues, [card])
    elif name in ("ozon_card_history", "ozon_price_history"):
        kind = "card" if name == "ozon_card_history" else "price"
        values, cursor, issues = _history(kind, product, creds, directory, args)
        result = _meta(product, stamp, issues, values, cursor)
        result.update(source="local_encrypted_observations", change_source="unknown")
    else:
        result = search(name, args, product, creds, directory, deadline)
        result["tool"] = name
        return result
    result["account_id"] = market_history.scope("ozon", creds)
    result["tool"] = name
    return result
