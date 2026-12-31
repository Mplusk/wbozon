"""Dispatch authenticated marketplace reads inside the portal's deadline worker."""

from contextvars import ContextVar
from decimal import Decimal, localcontext
import json
import hashlib
from pathlib import Path
import urllib.error
import time
from datetime import date,datetime,timezone

import finance_gate
import market_specs
import market_health
import market_history
import market_composites
from market_transport import Wire
import ozon_details
import ozon_expansion
import ozon_mcp
import ozon_performance
import supply_plan


def provider(name):
    if name == "ozon_ads":
        return "performance"
    return "ozon"


def credentials(vault, name, *, include_avito=False):
    if name in market_health.COMPOSITE:
        keys={p:c for p in ("ozon","performance") if (c:=vault.read(p))}
        if include_avito and name in ("article_map", "unit_economics", "sales_drop_check"):
            avito = vault.read("avito")
            if keys or avito:
                keys["avito"] = avito
        return keys
    creds = vault.read(provider(name))
    if name == "ozon_ads" and creds:
        seller = vault.read("ozon")
        if seller:
            return dict(creds, seller_lookup=seller)
    return creds


request_seller_mappings = ContextVar("request_seller_mappings", default=None)


def _seller_mappings(directory):
    # Alias to seller codes is private deployment data. MCP input cannot select a filename.
    snapshot = request_seller_mappings.get()
    if snapshot is not None:
        return _supported_mappings(snapshot)
    file = Path(directory).parent / "supply-articles.json"
    try:
        with file.open("rb") as stream:
            raw = stream.read(65537)
    except FileNotFoundError:
        return {}
    if len(raw) > 65536:
        raise ValueError("Invalid mapping file")
    return _supported_mappings(json.loads(raw))


def _supported_mappings(mappings):
    fields = market_specs.FIELDS["mapping"]["properties"]
    return {key: {field: value for field, value in row.items() if field in fields}
            for key, row in mappings.items() if isinstance(row, dict) and row.get("ozon_offer_id")}


def _mapping(args, directory):
    if "mapping" in args:
        return args["mapping"]
    mappings = _seller_mappings(directory)
    needle=args["article"].casefold().strip()
    candidates=[v for k,v in mappings.items() if k.casefold().strip()==needle or
                needle == str(v.get("ozon_offer_id","")).casefold()]
    mapping=candidates[0] if candidates and all(v==candidates[0] for v in candidates) else None
    if mapping is not None:
        market_specs.validate("article_map", {"article":args["article"],"mapping":mapping})
    return mapping


def make_wire(p,c,directory,deadline):
    return Wire(p,c,directory,deadline)


def regulated_ozon(name,args,wire):
    import portal,market_cooldown
    if name == "ozon_posting_accruals" and args.get("include_types", True):
        # Both reads share the seller's quota. Checkpoint the posting amounts before
        # requesting the dictionary so a short 429 cannot discard or replay that read.
        amounts = regulated_ozon(name, dict(args, include_types=False), wire)
        dictionary = regulated_ozon("ozon_accrual_types", {}, wire)
        return ozon_details.label_posting_accruals(amounts, dictionary)
    def read():
        with market_cooldown.worker(wire.gate_dir,wire.creds):
            return portal._provider_read(name,args,wire.creds,absolute_deadline=wire.deadline)
    portal.finance_request_preflight(name,args,wire.creds)
    # Numbered realization reports replace the legacy endpoint. Do not reuse
    # prior cached results that may omit reports formed after 1 November 2026.
    namespace = "composite-realization-numbered-v1" if name == "ozon_realization_article_month" else "composite-finance-v2"
    with wire.progress(namespace,[name,args]) as (cached,save):
        checked = cached.get("verified_snapshot_at") if cached else None
        if cached and (checked is None or time.time() < checked + 3600):
            return cached
        one_read = name in ("ozon_realization_article_month", "ozon_accrual_types", "ozon_posting_accruals")
        try:
            if wire.deadline-time.monotonic()<2:
                raise TimeoutError("Insufficient finance read time")
            value=portal._finance_read_with_retry(wire.gate_dir,wire.creds,read,wire.deadline,allow_retry=one_read)
        except (finance_gate.GateError, TimeoutError, urllib.error.URLError) as exc:
            if not checked or (isinstance(exc, urllib.error.HTTPError) and exc.code not in (429, 500, 502, 503, 504)):
                raise
            status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            delay = finance_gate.parse_retry_after(exc.headers)[0] if status else getattr(exc,"retry_after_seconds",None)
            if status:
                exc.close()
            return dict(cached, refresh_status="pending", refresh_http_status=status, retry_after_seconds=delay)
        historical = (
            (name == "ozon_realization_article_month" and value.get("matched_rows")
             and (args["year"], args["month"]) < (date.today().year, date.today().month))
            or (name == "ozon_posting_accruals" and args.get("date_to","") < date.today().isoformat()
                and set(value.get("returned_posting_numbers", [])) == set(args["posting_numbers"]))
            or (name == "ozon_accrual_types" and value.get("types"))
        )
        if historical:
            value=dict(value,verified_snapshot_at=time.time(),data_as_of=market_history.utc(),refresh_status="ready")
        save(value,30*86400 if historical else 1800)
        return value


def _enrich(name, args, data, request):
    if not data.get("items"):
        return
    if name not in ("ozon_ads", "ozon_sku_daily", "ozon_reviews", "ozon_review_info"):
        return
    try:
        unresolved = list(
            dict.fromkeys(
                str(r["sku"])
                for r in data["items"]
                if r.get("sku") is not None and not r.get("article")
            )
        )
        if not unresolved:
            return
        subset = unresolved[:100]
        try:
            raw = request("POST", ozon_expansion.BASE + "/v3/product/info/list", body={"sku": subset}, ttl=1800)
            info = ozon_details._products({"skus": subset}, raw, None)
            if info["conflicts"] or info["unmatched_row_indices"]:
                return
            mapping = {sku: card["offer_id"] for card in info["items"] for sku in card["sku_candidates"]}
        except finance_gate.GateError as exc:
            if exc.reason != "retry_time_unknown":
                raise
            raw = request("POST", ozon_expansion.BASE + "/v4/product/info/attributes",
                          body={"filter": {"sku": subset, "visibility": "ALL"}, "limit": 100}, ttl=1800)
            mapping = {}
            for card in market_specs.rows(raw.get("result")):
                sku, offer = str(card.get("sku")), card.get("offer_id")
                if sku not in subset or not offer or (sku in mapping and offer != mapping[sku]):
                    return
                mapping[sku] = offer
        for row in data["items"]:
            sku = str(row.get("sku"))
            if not row.get("article") and sku in mapping:
                row["article"] = row["offer_id"] = mapping[sku]
    except (
        urllib.error.URLError,
        TimeoutError,
        ValueError,
        finance_gate.GateError,
        finance_gate.ProviderResponseTooLarge,
    ):
        data["identity_enrichment"] = "unavailable"
    if any(r.get("article") is None and r.get("sku") for r in data["items"]):
        data["identity_enrichment"] = "incomplete"


def _ozon_order_counts(wire, args, skus):
    """Count unique orders containing each SKU across FBO and FBS, including split postings."""
    query = [args["date_from"], args["date_to"], sorted(skus)]
    start, end = ozon_expansion._range(args)
    with wire.progress("ozon-order-denominator-v3", query) as (saved, save):
        state = saved or {
            "next": {"fbo": "", "fbs": ""},
            "ids": {sku: {} for sku in skus},
            "units": {sku: {} for sku in skus},
            "posting_orders": {},
            "seen_cursors": {"fbo":[],"fbs":[]},
            "issue": None,
        }
        for scheme in ("fbo", "fbs"):
            for _ in range(8):
                cursor = state["next"][scheme]
                if cursor is None or state["issue"]:
                    break
                import ozon_posting_status
                body = {"filter": {"since": start, "to": end}, "limit": 100,"cursor":cursor,"sort_dir":"ASC"}
                payload = wire("POST",ozon_posting_status.ENDPOINTS[scheme.upper()],body=body,ttl=1800)
                postings = market_specs.rows(payload.get("postings"))
                for post in postings:
                    products = market_specs.rows(post.get("products"))
                    if any(row.get("sku") is None for row in products):
                        state["issue"] = "unidentified_order_product"
                    matching = {str(r["sku"]) for r in products if str(r.get("sku")) in skus}
                    if not matching:
                        continue
                    ident = str(post.get("order_id", ""))
                    if not ident.isdigit() or int(ident) <= 0:
                        state["issue"] = "unidentified_order"
                        break
                    key = hashlib.sha256(ident.encode()).hexdigest()
                    posting = post.get("posting_number")
                    for sku in matching:
                        state["ids"][sku][key] = True
                        quantities = [r.get("quantity") for r in products if str(r.get("sku")) == sku]
                        known = (
                            isinstance(posting, str)
                            and posting
                            and all(type(n) is int and n > 0 for n in quantities)
                        )
                        posting_key = hashlib.sha256(str((scheme, posting)).encode()).hexdigest()
                        if posting:
                            owners = state.setdefault("posting_orders", {})
                            if posting_key in owners and owners[posting_key] != key:
                                state["issue"] = "posting_order_mismatch"
                            owners[posting_key] = key
                        quantity = sum(quantities) if known else None
                        units = state["units"][sku]
                        if posting_key in units and units[posting_key] != quantity:
                            state["issue"] = "inconsistent_order_quantity"
                        units[posting_key] = quantity
                more = payload.get("has_next")
                next_cursor = payload.get("cursor")
                if type(more) is not bool or (more and (not postings or not isinstance(next_cursor,str) or next_cursor in ("", cursor))):
                    state["issue"] = "unconfirmed_order_pagination"
                if more and not state["issue"]:
                    history = state["seen_cursors"][scheme]
                    if next_cursor in history or len(history) >= 1000:
                        state["issue"] = "nonadvancing_order_cursor"
                    history.append(next_cursor)
                if sum(len(v) for v in state["ids"].values()) > 50000:
                    state["issue"] = "narrow_period"
                state["next"][scheme] = next_cursor if more else None
                save(state, 1800 if all(c is None for c in state["next"].values()) else 86400)
        if state["issue"] or any(c is not None for c in state["next"].values()):
            return {}, state["issue"] or "pending_order_pages"
        return {
            sku: {
                "orders": len(ids),
                "units": sum(state["units"][sku].values())
                if all(n is not None for n in state["units"][sku].values())
                else None,
            }
            for sku, ids in state["ids"].items()
        }, None


def _order_share(name, args, data, wire):
    facts = data.pop("direct_attribution", None)
    if facts is None:
        return
    data["order_share"] = {
        "scope": "selected_campaigns_separately",
        "rows": [],
        "period_from": args["date_from"],
        "period_to": args["date_to"],
    }
    output = data["order_share"]
    output["basis"] = "CPC_export_orders_compared_to_unique_FBO_FBS_orders_and_ordered_units"
    output["interpretation"] = (
        "Атрибуция площадки по выбранным отчётным датам. Окно после рекламного контакта может выходить за границы периода заказов."
    )
    if not facts:
        output["status"] = "no_product_attribution_rows"
        return
    if wire is None:
        output["status"] = "seller_api_required_for_denominator"
        return
    try:
        key = "sku"
        counts, issue = _ozon_order_counts(wire, args, {r[key] for r in facts})
    except (
        urllib.error.URLError,
        TimeoutError,
        finance_gate.GateError,
        ValueError,
        finance_gate.ProviderResponseTooLarge,
    ) as exc:
        output.update(status="denominator_unavailable")
        if isinstance(exc, urllib.error.HTTPError):
            output.update(http_status=exc.code, retry_after_seconds=exc.headers.get("Retry-After"))
            exc.close()
        return
    output["status"] = issue or "ready"
    for fact in facts:
        count = counts.get(fact[key])
        unit_count = (count or {}).get("units")
        count = (count or {}).get("orders")
        numerator = fact["direct_attributed"]
        valid = (
            not issue
            and type(count) is int
            and count > 0
            and numerator is not None
            and numerator <= count
            and count == unit_count
        )
        output["rows"].append(
            dict(
                fact,
                total_orders_or_units=count,
                ordered_units=unit_count,
                unique_orders=count,
                percent=str(Decimal(numerator) * 100 / count) if valid else None,
            )
        )
        if not valid and not issue:
            output["status"] = "incomparable_or_empty_counts"


def _summary(name, data):
    """Keep provider pagination visible in both representations; totals cover this page."""
    if data.get("summary_scope") == "report_period":
        return
    items = data.get("items", [])
    if not items:
        return
    if data.get("status") == "choose_campaign_ids":
        data["summary_scope"] = "campaign_directory"
        return
    if name == "ozon_sku_daily":
        data["summary_scope"] = "returned_sku_days"
        return
    if name in (
        "ozon_ads",
        "ozon_fbo_postings_geo",
    ):
        values = {
            "ozon_ads": (
                "spend",
                "orders",
                "model_orders",
                "ordered_amount",
                "model_ordered_amount",
                "views",
                "clicks",
            ),
            "ozon_fbo_postings_geo": ("quantity",),
        }[name]
        groups = {}
        keys = ("article", "sku", "currency") + {
            "ozon_ads": ("campaign_id", "tax_basis", "date"),
            "ozon_fbo_postings_geo": ("date", "warehouse_id", "cluster_from", "cluster_to", "city"),
        }[name]
        for row in items:
            if name == "ozon_fbo_postings_geo" and row.get("created_at"):
                row = dict(row, date=row["created_at"][:10])
            group = tuple(row.get(k) for k in keys)
            if group not in groups:
                groups[group] = {k: Decimal(0) for k in values}
            for k in values:
                n = market_specs.money(row.get(k))
                if n is None or groups[group][k] is None:
                    groups[group][k] = None
                else:
                    groups[group][k] += n
        data["items"] = [dict(zip(keys, group), **totals) for group, totals in groups.items()]
    elif name == "ozon_reviews":
        data["items"] = [
            {
                "reviews_in_page": len(items),
                "rated": sum(r.get("rating") in (1, 2, 3, 4, 5) for r in items),
                "mean_rating": data.get("mean_rating"),
            }
        ]
    elif name == "ozon_supply_items":
        fields = ("declared_quantity",)
        data["page_quantities"] = {
            field: sum(row[field] for row in items)
            if all(type(row.get(field)) is int for row in items)
            else None
            for field in fields
        }
        data["positions_in_page"] = len(items)
    data.setdefault("summary_scope", "returned_page")


def execute(name, args, creds, directory, deadline):
    if name in ("ozon_questions_unanswered", "ozon_question_info"):
        market_specs.validate(name, args)
        import ozon_questions_read
        return (ozon_questions_read.inbox if name == "ozon_questions_unanswered" else ozon_questions_read.info)(
            args, creds, directory, deadline)
    if name in ("ozon_chat_inbox", "ozon_chat_history"):
        market_specs.validate(name, args)
        import ozon_chat_read
        return (ozon_chat_read.inbox if name == "ozon_chat_inbox" else ozon_chat_read.history)(
            args, creds, directory, deadline)
    if name == "ozon_realization_reports":
        market_specs.validate(name, args)
        import ozon_numbered_report_list
        return ozon_numbered_report_list.read(args, creds, directory, deadline)
    if name == "ozon_review_inbox":
        market_specs.validate(name, args)
        import ozon_review_inbox
        return ozon_review_inbox.read(args, creds, directory, deadline)
    if name in ("ozon_supply_draft_preview","ozon_supply_draft_info","ozon_supply_slots_search","ozon_supply_cargoes"):
        market_specs.validate(name,args)
        import ozon_supply_prepare
        method={"ozon_supply_draft_preview":ozon_supply_prepare.read,
                "ozon_supply_draft_info":ozon_supply_prepare.draft_info,
                "ozon_supply_slots_search":ozon_supply_prepare.slots,
                "ozon_supply_cargoes":ozon_supply_prepare.cargoes}[name]
        return method(args,creds,directory,deadline)
    if name == "ozon_funnel_daily":
        market_specs.validate(name, args)
        values = execute("ozon_sku_daily", dict(args,include_funnel=True), creds, directory, deadline)
        values["tool"] = name
        return values
    import ozon_development
    if name in ozon_development.TOOLS:
        market_specs.validate(name, args)
        return ozon_development.read(name,args,creds,directory,deadline)
    if name in market_specs.seller_views.VIEWS:
        return market_specs.seller_views.execute(name,args,creds,directory,deadline)
    if name in market_specs.seller_reports.GROUPS:
        return market_specs.seller_reports.execute(name,args,creds,directory,deadline)
    market_specs.validate(name, args)
    with localcontext() as ctx:
        ctx.prec = 128
        if name in market_health.COMPOSITE:
            wires = {p: make_wire(p,c,directory,deadline) for p,c in creds.items() if p == "ozon"}
            if name in ("unit_economics","sales_drop_check") and "performance" in creds:
                wires["performance"]=Wire("performance",creds["performance"],directory,deadline)
            mapping=_mapping(args,directory)
            if name=="supply_plan":
                data=supply_plan.read(args,wires,mapping)
            else:
                identity=market_composites.identity(args,wires,mapping)
                if name=="sales_drop_check":
                    data=market_composites.verified_comparison(args,wires,mapping,identity)
                elif name=="article_map":
                    data=identity
                else:
                    verified, selectors, missing = market_composites.verified_accounts(args, wires, mapping, identity)
                    catalog_issues = dict(missing)
                    # Historical settlement lines identify the seller's own codes, including retired cards.
                    # Only the private seller mapping can supply a selector when the current catalog is unavailable.
                    if mapping and "mapping" not in args:
                        for p, field in (("ozon", "ozon_offer_id"),):
                            if p in missing and p in wires and mapping.get(field):
                                verified[p], selectors[field] = wires[p], mapping[field]
                                if "performance" in wires:
                                    verified["performance"] = wires["performance"]
                                missing.pop(p)
                    data = market_composites.accounting(args, verified, selectors, regulated_ozon)
                    data.update(report="unit_economics", mapping=selectors or None, unavailable_marketplaces=missing)
                    data["catalog_verification_issues"] = catalog_issues
                    data["mapping_basis"] = "seller_configured_codes_and_financial_row_identifiers" if catalog_issues and selectors and mapping and "mapping" not in args else "verified_catalogs"
                    if missing:
                        data["status"] = "partial_catalog_identity" if verified else "catalog_identity_unavailable"
            import seller_insights
            seller_insights.enrich(name,args,data,wires,mapping,creds,directory,deadline)
            if name == "unit_economics":
                # Keep full precision in all calculations, including compensation reconciliation.
                for row in data.get("items", []):
                    seller_insights.display_unit_amounts(row)
            if name=="sales_drop_check":
                def display(value):
                    if isinstance(value,dict):return {k:display(v) for k,v in value.items()}
                    if isinstance(value,list):return [display(v) for v in value]
                    if isinstance(value,(Decimal,float)):
                        n=Decimal(str(value))
                        return int(n) if n==n.to_integral_value() else market_specs.seller_views.num(n)
                    return value
                data=display(data)
            used_wires=list(wires.values())
        else:
            p = provider(name)
            account = {k: v for k, v in creds.items() if k != "seller_lookup"}
            wire = make_wire(p, account, directory, deadline)
            used_wires=[wire]
            seller_wire = None
            if name == "ozon_sku_daily":
                first=date.fromisoformat(args["date_from"])
                last=date.fromisoformat(args["date_to"])
                if args.get("archive") or (last-first).days>=90:
                    archive=market_history.History(directory)
                    owner=market_history.scope(p,wire.creds)
                    authorized = archive.authorized(wire.creds,owner)
                    if not authorized:
                        return market_specs.result([],complete=False,data_as_of=None,status="archive_access_not_yet_verified")
                    data=market_history.historical_read(archive,owner,name,args)
                    data.update(tool=name,read_only=True,untrusted_data=True)
                    return data
            try:
                if name == "ozon_supply_orders" and "article" in args:
                    import supply_history
                    data=supply_history.report(name,args,wire)
                elif p == "performance":
                    seller_wire = (
                        Wire("ozon", creds["seller_lookup"], directory, deadline)
                        if "seller_lookup" in creds
                        else None
                    )
                    selected = None
                    if "article" in args:
                        if not seller_wire:
                            return market_specs.result(
                                [], complete=False, status="seller_catalog_access_required_for_article"
                            )
                        try:
                            selected = set(map(str, ozon_expansion._report_skus(args, seller_wire)))
                        except urllib.error.HTTPError as exc:
                            exc.required_category = "Каталог Ozon Seller"
                            raise
                        if not selected:
                            return market_specs.result(
                                [], complete=False, status="unverified_article_mapping"
                            )
                    data = ozon_performance.read(args, wire, account, allowed_skus=selected)
                    if selected:
                        for row in data["items"]:
                            if str(row.get("sku")) in selected:
                                row["article"] = row["offer_id"] = args["article"]
                elif name == "ozon_sku_daily":
                    try:
                        data = ozon_expansion.read(name, args, wire)
                    except (finance_gate.GateError, urllib.error.HTTPError) as exc:
                        if isinstance(exc, urllib.error.HTTPError) and exc.code != 429:
                            raise
                        history = market_history.History(directory)
                        owner = market_history.scope("ozon", wire.creds)
                        if not history.authorized(wire.creds, owner):
                            raise
                        archived = market_history.historical_read(history, owner, name, args)
                        if not archived["archived_days"] and not archived.get("posting_archive_days"):
                            raise
                        if isinstance(exc, urllib.error.HTTPError):
                            exc.close()
                        archived.update(live_analytics_status=exc.reason if isinstance(exc, finance_gate.GateError) else "rate_limited",
                                        read_only=True, tool=name, untrusted_data=True)
                        return archived
                else:
                    data = ozon_expansion.read(name, args, wire)
            except urllib.error.HTTPError as exc:
                if exc.code not in (401,402,403):
                    raise
                exc.close()
                category = (
                        "Ozon Performance"
                        if p == "performance"
                        else "Управление отзывами или Premium Pro"
                        if name.startswith("ozon_review")
                        else "Ozon Seller API"
                    )
                return market_specs.result(
                    [],
                    complete=False,
                    status="provider_access_denied",
                    http_status=exc.code,
                    required_category=getattr(exc, "required_category", category),
                    **({"required_subscription":"Управление отзывами или Premium Pro"} if name.startswith("ozon_review") else {}),
                    message="Проверьте доступ текущего ключа к категории "
                    + str(getattr(exc, "required_category", category)),
                )
            if name == "ozon_cash_flow" and data.get("rate_limited"):
                delay = data.get("retry_after_seconds")
                raise urllib.error.HTTPError(
                    "",
                    429,
                    "Statement is rate limited",
                    {"Retry-After": str(delay)} if delay is not None else {},
                    None,
                )
            if p != "performance":
                _enrich(name, args, data, wire)
                if name=="ozon_supply_orders" and args.get("article"):
                    for supply in data["items"]:
                        actual,declared=supply.get("accepted_units"),supply.get("declared_units")
                        supply["acceptance_difference_units"]=actual-declared if type(actual) is int and type(declared) is int else None
            elif seller_wire:
                _enrich(name, args, data, seller_wire)
            if args.get("include_order_share"):
                _order_share(name, args, data, seller_wire if p == "performance" else wire)
            if name in ("ozon_stocks_by_cluster","ozon_stocks_analytics") and "date_from" not in args:
                start, limit = args.get("offset", 0), args.get("limit", 100)
                items = data["items"]
                data["items"] = items[start : start + limit]
                if start + limit < len(items):
                    data.update(complete=False, next_cursor=start + limit)
            if name == "ozon_sku_daily" and data.get("items"):
                original_deadline = wire.deadline
                try:
                    now = time.monotonic()
                    if original_deadline - now <= 3:
                        raise TimeoutError()
                    wire.deadline = min(original_deadline - 1.5, now + 3)
                    profile = wire("POST", ozon_expansion.BASE + "/v1/seller/info", body={}, ttl=1800)
                    data["company_currency"] = ozon_mcp.project_company_currency(profile, account)
                    data["company_currency_source"] = "/v1/seller/info company.currency"
                except (
                    TimeoutError,
                    urllib.error.URLError,
                    ValueError,
                    finance_gate.GateError,
                    finance_gate.ProviderResponseTooLarge,
                ):
                    data["company_currency"] = None
                finally:
                    wire.deadline = original_deadline
            if args.get("mode") == "summary" and data.get("summary_scope")!="observed_period":
                _summary(name, data)
        stamps=[t for w in used_wires for t in getattr(w,"fetch_times",())]
        fetched=datetime.fromtimestamp(min(stamps),timezone.utc).isoformat() if stamps and None not in stamps else None
        report_stamp = data.get("report_timestamp")
        try:
            reported = datetime.fromisoformat(report_stamp) if isinstance(report_stamp, str) else None
        except ValueError:
            reported = None
        data.setdefault("data_as_of", reported.isoformat() if reported and reported.utcoffset() is not None else fetched)
        data.update(read_only=True, untrusted_data=True, tool=name)
        text = json.dumps(data, ensure_ascii=False, default=str, allow_nan=False)

        def secrets(payload):
            for k, v in payload.items():
                if isinstance(v, dict):
                    yield from secrets(v)
                elif k in ("api_key", "api_token", "client_secret") and isinstance(v, str) and v:
                    yield v

        sensitive = list(secrets(creds))
        if name == "ozon_ads" and getattr(wire, "token", None):
            sensitive.append(wire.token)
        for secret in sensitive:
            if json.dumps(secret, ensure_ascii=False)[1:-1] in text:
                raise finance_gate.ProviderResponseInvalid("Unsafe report response")
        return json.loads(text)
