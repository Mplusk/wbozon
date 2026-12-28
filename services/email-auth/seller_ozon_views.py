"""Ozon seller-facing projections with supplier, date and financial scope preserved."""
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
import time

import ozon_details
import ozon_expansion
import ozon_act_policy
import ozon_act_runtime
from seller_views import SourceIssue, num, spans

FBO="ozon_fbo_reports"
PAY="ozon_settlement_reports"
PROMO="ozon_price_and_promotion_reports"
CARD="ozon_product_reports"
FBS="ozon_fbs_reports"
INFO="ozon_seller_information"


def _identity(r):
    if not r.article and not r.ids:return None
    if r.article:
        card=ozon_expansion._article_card(r.article,r.wire)
    else:
        sku=next(iter(r.ids))
        raw=r.wire("POST",ozon_expansion.BASE+"/v3/product/info/list",body={"sku":[sku]},ttl=1800)
        exact=ozon_details._products({"skus":[sku]},raw,None)
        card=exact["items"][0] if len(exact["items"])==1 and not exact["conflicts"] else None
    if not card:raise SourceIssue(status="product_identity_unavailable",source="/v3/product/info/list")
    ids=set(map(str,card["sku_candidates"]))
    if r.ids and not r.ids<=ids:raise SourceIssue(status="sku_article_mismatch",source="/v3/product/info/list")
    r.ids=r.ids or ids
    r.article=card["offer_id"]
    r.products.update({sku:r.article for sku in r.ids})
    return card


def _times(r):
    return r.first.isoformat()+"T00:00:00Z",r.last.isoformat()+"T23:59:59.999999Z"


def _money(value):
    from seller_views import amount
    if isinstance(value,dict):
        raw=value.get("value",value.get("amount",value.get("price")))
        return {"amount":amount(raw) if raw is not None else None,"currency":value.get("currency_code",value.get("currency"))}
    return {"amount":amount(value) if value is not None else None,"currency":None}


def _compensations(r):
    import seller_workbooks
    for month in sorted({(r.first+timedelta(days=n)).strftime("%Y-%m") for n in range((r.last-r.first).days+1)}):
        for kind in ("compensations","decompensations"):
            def collect():
                typ="COMPENSATION_REPORT" if kind=="compensations" else "DECOMPENSATION_REPORT"
                reports=r.pages(PAY,kind,{"body":{"page":1,"page_size":100,"report_type":typ}},
                                "result.reports",("body","page",None,100))
                yield from seller_workbooks.settlements(r,reports,month,typ)
            issue_start=len(r.issues)
            yield from r.section(kind,collect)
            for issue in r.issues[issue_start:]:
                if issue.get("status") in ("no_confirmed_export_for_month","export_not_ready"):
                    issue["guidance"]={
                        "where":"Ozon Seller → Финансы → Документы → Компенсации и прочие начисления",
                        "what":"Выберите указанный месяц и найдите отчёт о компенсациях или декомпенсациях; проверьте, готов ли он. Если документа нет, уточните его доступность у Ozon.",
                        "retry":"После появления готового отчёта повторите этот запрос; отсутствие выгрузки не означает отсутствие начислений.",
                        "source":"https://seller.ozon.ru/media/news/fbs-o-novyh-statusah-kompensacij/",
                    }


def _buyouts(r):
    import re
    import time
    import urllib.error
    import finance_gate
    import ozon_mcp

    def currency(*values):
        present=[v for v in values if v is not None and v!=""]
        if any(not isinstance(v,str) or not re.fullmatch(r"[A-Z]{3}",v) for v in present):
            raise ValueError("Invalid buyout currency")
        if len(set(present))>1:raise ValueError("Conflicting buyout currency")
        creds=getattr(r.wire,"creds",{})
        if isinstance(creds,dict) and any(secret and secret in value for value in present
                                         for secret in creds.values() if isinstance(secret,str)):
            raise ValueError("Unsafe buyout currency")
        return present[0] if present else None

    r.meta.update(unit_basis="products_purchased_by_ozon_under_upd",currency_basis="explicit_report_currency_only")
    missing_currency=False
    for a,b in spans(r.first,r.last,31):
        for item in r.fetch(PAY,"buyouts",{"body":{"date_from":a.isoformat(),"date_to":b.isoformat()}})["products"]:
            total=_money(item.get("amount"))
            price=_money(item.get("buyout_price"))
            common=currency(item.get("currency_code"),item.get("currency"))
            total_currency=currency(common,total["currency"])
            price_currency=currency(common,price["currency"])
            selected=r.product({"posting_number":item.get("posting_number"),"quantity":int(item["quantity"]),
                                "amount":total["amount"],"currency":total_currency,
                                "buyout_price":price["amount"],"buyout_price_currency":price_currency},
                               item.get("offer_id"),item.get("sku"))
            if selected and total["amount"] is not None and not total_currency:missing_currency=True
            yield from selected
    if missing_currency:
        r.meta["currency_note"]="API выкупов не указал валюту для части сумм; суммы с неизвестной валютой не складываются. Валюта компании, если доступна, приведена отдельно и не подтверждает валюту отчёта."
        r.meta["company_currency_status"]="unavailable"
        original_deadline=getattr(r.wire,"deadline",None)
        now=time.monotonic()
        if isinstance(original_deadline,(int,float)) and now+3<min(original_deadline,r.deadline):
            try:
                r.wire.deadline=min(original_deadline-1.5,r.deadline-1.5,now+3)
                profile=r.wire("POST",ozon_expansion.BASE+"/v1/seller/info",body={},ttl=1800)
                creds=getattr(r.wire,"creds",{})
                value=ozon_mcp.project_company_currency(profile,creds if isinstance(creds,dict) else {})
                if value:
                    r.meta.update(company_currency=value,company_currency_status="provided_unverified_for_buyout",
                                  company_currency_source="/v1/seller/info company.currency")
            except urllib.error.HTTPError as exc:
                exc.close()
            except (SourceIssue,finance_gate.GateError,finance_gate.ProviderResponseTooLarge,
                    TimeoutError,urllib.error.URLError,OSError,KeyError,ValueError,TypeError):
                pass
            finally:
                r.wire.deadline=original_deadline


def _balance_window(r, a, b):
    dates = {"date_from": a.isoformat(), "date_to": b.isoformat()}
    data = r.fetch(PAY, "balance", {"body": dates})
    if not isinstance(data, dict) or data.get("has_next") or data.get("next_cursor"):
        raise ValueError("Incomplete Ozon balance window")
    total, flow = data["total"], data["cashflows"]
    if not isinstance(total, dict) or not isinstance(flow, dict):
        raise ValueError("Invalid Ozon balance window")
    payments, services = total.get("payments"), flow.get("services")
    if (payments is not None and not isinstance(payments, list)
            or services is not None and not isinstance(services, list)):
        raise ValueError("Invalid Ozon balance rows")
    base = dict(dates, scope="account")
    for kind in ("opening_balance", "closing_balance", "accrued"):
        yield dict(base, kind=kind, **_money(total[kind]))
    for payment in payments or []:
        yield dict(base, kind="payment", **_money(payment))
    for kind in ("sales", "returns"):
        if flow.get(kind):
            if not isinstance(flow[kind], dict):
                raise ValueError("Invalid Ozon balance amount")
            yield dict(base, kind=kind, **_money(flow[kind].get("amount")), fee=_money(flow[kind].get("fee")))
    for service in services or []:
        if not isinstance(service, dict):
            raise ValueError("Invalid Ozon service row")
        yield dict(base, kind="service", name=service.get("name"), type_id=service.get("type_id"),
                   operation_id=service.get("operation_id"), **_money(service.get("amount")))


def _balance(r):
    r.meta["beta"] = True
    for a, b in spans(r.first, r.last, 30):
        yield from list(_balance_window(r, a, b))


def _removals(r):
    r.meta.update(beta=True,quantity_basis="provider_operations",stock_adjustment="completed_disposals_already_reflected_in_current_stock")
    for name in ("from_stock","from_supply","decommissioned"):
        if r.args.get("kind","all") not in ("all",name):continue
        def collect():
            for a,b in spans(r.first,r.last,30):
                if name!="decommissioned":
                    batch=r.pages(FBO,"removal_"+name,{"body":{"date_from":a.isoformat(),"date_to":b.isoformat(),"limit":100}},
                                  "returns_summary_report_rows",("body","last_id","last_id",100))
                    for line in batch:
                        yield from r.product({"kind":name,"date":line.get("return_created_at"),"quantity":line.get("quantity_for_return"),
                            "return_id":line.get("return_id"),"status":line.get("return_state"),"utilization_date":line.get("utilization_date"),
                            "estimated_delivery":_money(line.get("preliminary_delivery_price"))},line.get("offer_id"),line.get("sku"))
                else:
                    for scheme in ("FBO","FBS"):
                        body={"filter":{"date_from":a.isoformat()+"T00:00:00Z","date_to":b.isoformat()+"T23:59:59Z","delivery_schema":scheme},
                              "page":1,"page_size":99}
                        if r.ids:body["filter"]["skus"]=list(r.ids)
                        for line in r.pages(FBO,"decommissioned_goods",{"body":body},"items",("body","page",None,99)):
                            yield from r.product(dict(kind=name,date=line.get("date"),quantity=line.get("quantity"),scheme=scheme,
                                reason=line.get("dispose_reason"),posting_number=line.get("posting_number"),supply_id=line.get("supply_id"),
                                disposal_fee=_money(line.get("disposal_fee")),compensation=_money(line.get("compensation_price")),
                                compensation_type=line.get("compensation_type")),line.get("offer_id"),line.get("sku"))
        yield from r.section(name,collect)


def _act_orders(r, cursor):
    start, end = _times(r)
    query = {"filter": {"states": ["COMPLETED", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED"],
                        "timeslot_from_range": {"from": start, "to": end, "timeslot_filter_type": "BY_UTC_TIME"}},
             "limit": 100, "sort_by": "ORDER_CREATION", "sort_dir": "DESC"}
    if cursor:
        query["last_id"] = cursor
    page = r.cached("ozon_post_v3_supply_order_list", {"body": query})
    if not isinstance(page, dict):
        raise ValueError("Invalid acceptance order page")
    ids = page["order_ids"]
    if not isinstance(ids, list) or len(ids) > query["limit"] or len({str(value) for value in ids}) != len(ids):
        raise ValueError("Invalid acceptance order page")
    has_next, last_id = page.get("has_next"), page.get("last_id")
    if has_next is not None and type(has_next) is not bool:
        raise ValueError("Invalid acceptance pagination status")
    if last_id is not None and not isinstance(last_id, str):
        raise ValueError("Invalid acceptance pagination cursor")
    if (has_next is True and (not ids or not last_id) or
            len(ids) >= query["limit"] and not last_id and has_next is not False):
        raise ValueError("Incomplete acceptance order page")
    return ids, last_id if ids and has_next is not False else None


def _act_rows(r, supply, order):
    doc = r.fetch(FBO, "accepted_products", {"body": {"supply_id": supply}})
    if not isinstance(doc.get("supply_acts"), list):
        raise ValueError("Invalid acceptance detail")
    if not doc["supply_acts"]:
        raise SourceIssue(source="/v1/supply-order/act/product/get", status="acceptance_detail_not_confirmed")
    defects = {str(i["sku"]): i.get("defect_reasons") for i in doc.get("skus_defects") or []}
    seen = set()
    for act in doc["supply_acts"]:
        if not isinstance(act, dict) or not isinstance(act.get("items"), list):
            raise ValueError("Invalid acceptance act items")
        for line in act["items"]:
            details = line["sku_info"]
            sku = details.get("sku")
            expected, count = line.get("declared_quantity"), line.get("fact_quantity")
            identity = (str(act.get("act_id")), str(sku))
            if identity in seen:
                raise ValueError("Duplicate act SKU")
            seen.add(identity)
            difference = int(count) - int(expected) if count is not None and expected is not None else None
            row = {"order_id": order, "supply_id": supply, "act_id": act.get("act_id"),
                   "act_type": act.get("type"), "declared": expected, "received": count,
                   "act_date": act.get("date"), "product_name": details.get("name"),
                   "approved": line.get("approved_quantity"), "difference": difference,
                   "surplus": max(0, difference) if difference is not None else None,
                   "shortage": max(0, -difference) if difference is not None else None,
                   "reasons": defects.get(str(sku), [])}
            article = details.get("offer_id") or r.products.get(str(sku))
            if not article:
                r.meta["unresolved_product_rows"] = r.meta.get("unresolved_product_rows", 0) + 1
                if r.ids and (sku is None or str(sku) not in r.ids):
                    continue
                if r.article and not (sku is not None and str(sku) in r.ids):
                    continue
                yield dict(row, article=None, sku=sku, identity_status="unresolved")
                continue
            yield from r.product(row, article, sku)


def _prefetch_other_acts(r, state, save):
    """Use an independent method slot while one order has a transient error.

    The legacy cursor remains on the failed order, so a rollback can continue
    safely. Confirmed later supplies are checkpointed before the next request.
    """
    prefetched = state.setdefault("prefetched_orders", {})
    attempts = state.setdefault("prefetch_attempts", {})
    budget = ozon_act_policy.settings()["attempts"]
    count = 0

    def defer(issue, entry):
        local = issue.get("reason") in ("local_limiter", "request_deadline")
        access = issue.get("http_status") in (401, 403) or issue.get("status") == "provider_access_denied"
        limited = issue.get("status") == "rate_limited" or issue.get("http_status") == 429
        retry = issue.get("retry_after_seconds")
        if access:
            state["paused"] = True
            state["last_issue"] = dict(issue, status="paused", reason="provider_access_denied", retryable=False)
            return True
        if local or limited or type(retry) in (int, float) and retry > 0:
            wait = max(1, ceil(retry)) if type(retry) in (int, float) and retry > 0 else 1
            state["retry_at"] = max(state["retry_at"], time.time() + wait)
            state["last_issue"] = issue
            return True
        if (issue.get("status") not in ("provider_timeout", "source_unavailable", "pending") and
                issue.get("http_status") not in (408, 500, 502, 503, 504)):
            entry["terminal_issue"] = issue
            return False
        entry["attempts"] += 1
        entry["issue"] = issue
        entry["retry_at"] = time.time() + ozon_act_policy.next_delay(entry["attempts"])
        return False

    def section(source, collect):
        before = len(r.issues)
        rows = r.section(source, collect)
        issues = r.issues[before:]
        del r.issues[before:]
        return rows, issues

    for candidate in state["orders"][state["index"] + 1:]:
        if count >= 4 or time.monotonic() + 2 >= r.deadline or state["paused"]:
            break
        identity = str(candidate)
        if identity in prefetched:
            continue
        entry = attempts.setdefault(identity, {"attempts": 0, "retry_at": 0})
        if entry["attempts"] >= budget or entry["retry_at"] > time.time():
            continue
        count += 1
        summary_source = "/v1/supply-order/act/summary/get"
        def summary():
            raw = r.fetch(FBO, "acceptance_summary", {"body": {"order_id": candidate}})
            yield list(dict.fromkeys(str(row["supply_id"]) for row in raw["supplies_acts"]))
        rows, issues = section(summary_source, summary)
        if issues:
            stop = defer(dict(issues[0], order_id=candidate, supply_id=None), entry)
            save(state, 86400)
            if stop:
                break
            continue
        supplies = rows[0]
        if not supplies:
            entry["attempts"] += 1
            entry["retry_at"] = time.time() + ozon_act_policy.settings()["empty_ttl"]
            save(state, 86400)
            continue
        complete = True
        for sid in supplies:
            if sid in state["received"]:
                continue
            if time.monotonic() + 2 >= r.deadline:
                complete = False
                break
            unresolved = r.meta.get("unresolved_product_rows", 0)
            rows, issues = section("/v1/supply-order/act/product/get",
                                   lambda: _act_rows(r, sid, candidate))
            if issues:
                r.meta["unresolved_product_rows"] = unresolved
                complete = False
                stop = defer(dict(issues[0], order_id=candidate, supply_id=sid), entry)
                save(state, 86400)
                if stop:
                    return
                break
            state["received"][sid] = rows
            state["unmapped"] += r.meta.get("unresolved_product_rows", 0) - unresolved
            state["stamps"] = r.stamps[-200:]
            save(state, 86400)
        if complete:
            prefetched[identity] = supplies
            attempts.pop(identity, None)
            save(state, 86400)


def _acts(r):
    order, supply = r.args.get("order_id"), r.args.get("supply_id")
    key = [_times(r) if order is None and supply is None else None, order, supply, r.article, sorted(r.ids)]
    scan = (ozon_act_runtime.checkpoint(r.wire, "ozon-acceptance-acts-v1", key) if hasattr(r.wire, "progress")
            else nullcontext(({}, lambda *_: None)))
    with scan as (saved, save):
        state = saved or dict(orders=[order] if order is not None or supply is not None else [],
                              supplies=[str(supply)] if supply is not None else None, cursor=None,
                              seen_cursors=[], list_complete=order is not None or supply is not None,
                              list_finished=order is not None or supply is not None, index=0, received={},
                              failed=[], attempts=0, retry_at=0, last_issue=None,
                              started=time.time(), stamps=[], terminal=False, paused=False, unmapped=0)
        state.setdefault("paused", False)
        state.setdefault("prefetched_orders", {})
        state.setdefault("prefetch_attempts", {})
        # Older scans incorrectly made temporary failures terminal. Reopen only
        # those sources, while retaining every previously confirmed supply.
        transient = [item for item in state["failed"] if item.get("status") == "acceptance_read_failed"
                     and (item.get("failure_status") in ("pending", "rate_limited", "source_unavailable", "provider_timeout")
                          or item.get("http_status") in (408, 429, 500, 502, 503, 504))]
        if transient:
            affected = {str(item["order_id"]) for item in transient if item.get("order_id") is not None}
            indexes = [index for index, value in enumerate(state["orders"])
                       if value is not None and str(value) in affected]
            if indexes:
                state.update(index=min(indexes), supplies=None, terminal=False, attempts=0, retry_at=0)
                state["failed"] = [item for item in state["failed"] if item not in transient]
        if state["paused"] and r.args.get("resume") is True:
            state.update(paused=False, attempts=0, retry_at=0, last_issue=None)
            for entry in state["prefetch_attempts"].values():
                if "terminal_issue" not in entry:
                    entry.update(attempts=0, retry_at=0)
        finance_wait = False
        if r.args.get("include_finance") and ozon_act_runtime.active():
            import ozon_act_finance
            # A long cooldown on the act method must not hide confirmed charges.
            # Read through the same guarded transport, once per date window.
            report = ozon_act_finance.collect(r, state, save, _balance_window)
            r.financial_report = report
            finance_wait = report["status"] in ("pending", "provider_access_denied")
        r.stamps.extend(state["stamps"])
        for _ in range(50):
            if state["terminal"] or state["paused"] or finance_wait:
                break
            now = time.time()
            listing = not state["list_finished"]
            if not listing and state["index"] >= len(state["orders"]):
                state["terminal"] = True
                break
            if state["retry_at"] > now or time.monotonic() + 1 >= r.deadline:
                break
            current = None if listing else state["orders"][state["index"]]
            prefailure = None if listing else state["prefetch_attempts"].get(str(current))
            if prefailure:
                terminal = prefailure.get("terminal_issue")
                if terminal:
                    state["failed"].append(dict(terminal, failure_status=terminal["status"], status="acceptance_read_failed"))
                    state["prefetch_attempts"].pop(str(current), None)
                    state.update(index=state["index"] + 1, supplies=None, attempts=0, retry_at=0, last_issue=None)
                    save(state, 86400)
                    continue
                if prefailure["attempts"] >= ozon_act_policy.settings()["attempts"]:
                    state["paused"] = True
                    state["last_issue"] = dict(prefailure.get("issue") or {}, status="paused",
                                               reason="retry_budget_exhausted", retryable=True)
                    break
                if prefailure["retry_at"] > now:
                    state["retry_at"] = prefailure["retry_at"]
                    state["attempts"] = max(state["attempts"], prefailure["attempts"])
                    state["last_issue"] = dict(prefailure.get("issue") or {}, status="pending", reason="retry_scheduled")
                    break
                state["attempts"] = max(state["attempts"], prefailure["attempts"])
            sid = (state["supplies"] or [None])[0] if not listing else None
            source = ("/v3/supply-order/list" if listing else "/v1/supply-order/act/product/get" if sid else
                      "/v1/supply-order/act/summary/get")

            def collect():
                if listing:
                    yield _act_orders(r, state["cursor"])
                elif state["supplies"] is None:
                    if str(current) in state["prefetched_orders"]:
                        yield state["prefetched_orders"][str(current)]
                    else:
                        raw = r.fetch(FBO, "acceptance_summary", {"body": {"order_id": current}})
                        yield list(dict.fromkeys(str(row["supply_id"]) for row in raw["supplies_acts"]))
                elif sid and sid not in state["received"]:
                    yield from _act_rows(r, sid, current)

            before = len(r.issues)
            unresolved = r.meta.get("unresolved_product_rows", 0)
            rows = r.section(source, collect)
            issues = r.issues[before:]
            del r.issues[before:]
            if issues:
                r.meta["unresolved_product_rows"] = unresolved
                issue = dict(issues[0], order_id=current, supply_id=sid)
                state["last_issue"] = issue
                local = issue.get("reason") in ("local_limiter", "request_deadline")
                retryable = (issue["status"] in ("pending", "rate_limited", "source_unavailable", "provider_timeout")
                             or issue.get("http_status") in (408, 500, 502, 503, 504))
                # Waiting for a previously recorded reset does not consume a new upstream attempt.
                if not local:
                    state["attempts"] += 1
                if issue.get("http_status") in (401, 403) or issue["status"] == "provider_access_denied":
                    state["paused"] = True
                    state["last_issue"] = dict(issue, status="paused", reason="provider_access_denied", retryable=False)
                    break
                if retryable:
                    delay = issue.get("retry_after_seconds")
                    if type(delay) not in (int, float) or delay < 0:
                        delay = None
                    wait = (max(1, ceil(delay or 1)) if local else
                            ozon_act_policy.next_delay(max(1, state["attempts"]), delay))
                    state["retry_at"] = time.time() + wait
                    # A method-specific temporary failure need not stop other
                    # orders when the account and their method remain available.
                    if (not listing and not local and issue.get("http_status") != 429 and
                            issue.get("status") != "rate_limited" and delay is None):
                        _prefetch_other_acts(r, state, save)
                    if state["attempts"] >= ozon_act_policy.settings()["attempts"]:
                        state["paused"] = True
                        if state["last_issue"] is issue:
                            state["last_issue"] = dict(issue, status="paused", reason="retry_budget_exhausted", retryable=True)
                    break
                state["failed"].append(dict(issue, failure_status=issue["status"], status="acceptance_read_failed"))
                if not listing:
                    state["prefetch_attempts"].pop(str(current), None)
                if listing:
                    state["list_finished"] = True
                elif sid:
                    state["supplies"].pop(0)
                else:
                    state.update(index=state["index"] + 1, supplies=None)
            elif listing:
                found, cursor = rows[0]
                if set(map(str, found)) & set(map(str, state["orders"])):
                    state["list_finished"] = True
                    state["failed"].append(dict(source=source, status="acceptance_duplicate_orders"))
                    save(state, 86400)
                    continue
                state["orders"] = list(dict.fromkeys(state["orders"] + found))
                if not cursor:
                    state.update(list_complete=True, list_finished=True)
                elif cursor in state["seen_cursors"] or len(state["orders"]) >= 1000:
                    state["list_finished"] = True
                    state["failed"].append(dict(source=source, status="acceptance_list_limit"))
                else:
                    state["seen_cursors"].append(cursor)
                    state["cursor"] = cursor
            elif state["supplies"] is None:
                if rows[0]:
                    state["supplies"] = rows[0]
                else:
                    state["failed"].append(dict(source=source, order_id=current, status="acceptance_act_not_confirmed"))
                    state["prefetch_attempts"].pop(str(current), None)
                    state.update(index=state["index"] + 1, supplies=None)
            elif sid:
                if sid not in state["received"]:
                    state["received"][sid] = rows
                    state["unmapped"] += r.meta.get("unresolved_product_rows", 0) - unresolved
                state["supplies"].pop(0)
            else:
                state["prefetch_attempts"].pop(str(current), None)
                state.update(index=state["index"] + 1, supplies=None)
            state.update(attempts=0, retry_at=0, last_issue=None, stamps=r.stamps[-200:])
            save(state, 86400)
        save(state, 86400)
        total = len(state["orders"])
        failed_orders = {str(issue["order_id"]) for issue in state["failed"] if issue.get("order_id") is not None}
        direct_failed = any(issue.get("order_id") is None and issue.get("supply_id") is not None for issue in state["failed"])
        failed_count = sum(1 for order_id in state["orders"] if
                           (order_id is None and direct_failed) or (order_id is not None and str(order_id) in failed_orders))
        completed_ids = {str(order_id) for order_id in state["orders"][:state["index"]]
                         if not (order_id is None and direct_failed) and
                         (order_id is None or str(order_id) not in failed_orders)}
        completed_ids.update(identity for identity in state["prefetched_orders"] if identity not in failed_orders)
        completed = len(completed_ids)
        current = state["orders"][state["index"]] if state["index"] < total else None
        partially_read = int(state["index"] < total and state["supplies"] is not None and
                             (current is None or str(current) not in failed_orders) and str(current) not in completed_ids)
        pending_orders = max(0, total - completed - failed_count - partially_read)
        job_state = ("paused" if state["paused"] else
                     "partial" if state["terminal"] and state["failed"] else
                     "completed" if state["terminal"] else
                     "waiting_rate_limit" if state["last_issue"] and
                     (state["last_issue"].get("status") == "rate_limited" or
                      state["last_issue"].get("reason") == "local_limiter") else "queued")
        r.meta.update(acceptance_terminal=state["terminal"], order_list_complete=state["list_complete"],
                      completed_supply_count=len(state["received"]),
                      period_basis=("explicit_order_or_supply" if order is not None or supply is not None
                                    else "supply_timeslot_utc"),
                      finance_attribution="not_established_from_acceptance_acts",
                      job_state=job_state,
                      progress=dict(eligible_orders=total, completed_orders=completed,
                                    partially_read_orders=partially_read, pending_orders=pending_orders,
                                    failed_orders=failed_count),
                      unread_order_ids=list(dict.fromkeys(
                          [i["order_id"] for i in state["failed"] if i.get("order_id") is not None] +
                          [i for i in state["orders"][state["index"]:] if i is not None and str(i) not in completed_ids])),
                      unread_supply_ids=list(dict.fromkeys(
                          [i["supply_id"] for i in state["failed"] if i.get("supply_id")] + (state["supplies"] or []))),
                      unresolved_product_rows=state["unmapped"])
        r.issues.extend(state["failed"])
        if state["retry_at"] > time.time():
            r.meta["next_attempt_at"] = ozon_act_policy.utc(state["retry_at"])
        if state["paused"]:
            issue = dict(state["last_issue"] or {}, status="paused")
            wait = issue.get("retry_after_seconds")
            remaining = ceil(state["retry_at"] - time.time())
            if remaining > 0:
                issue["retry_after_seconds"] = max(remaining, wait if type(wait) is int else 0)
            r.issues.append(issue)
        elif not state["terminal"]:
            issue = dict(state["last_issue"] or {"source": "ozon_supply_acts"})
            issue.update(status="pending", retry_after_seconds=max(1, ceil(state["retry_at"] - time.time())))
            r.issues.append(issue)
        for rows in state["received"].values():
            yield from rows


def _promotion_price(value):
    price=_money(value)
    return price if price["amount"] is not None and Decimal(price["amount"])>0 else None


def _promotions(r,card):
    promos=r.fetch(PROMO,"promotions",ttl=300)["result"]
    if not card:
        for p in promos:yield {"scope":"promotion","promotion_id":p["id"],"title":p.get("title"),"date_from":p.get("date_start"),"date_to":p.get("date_end"),"type":p.get("action_type")}
        for p in r.pages(PROMO,"seller_promotions",{"body":{"limit":100,"offset":0}},"actions",("body","offset",None,100)):
            d=p.get("action_parameters") or {};yield {"scope":"seller_promotion","promotion_id":p["action_id"],"title":d.get("title"),"date_from":d.get("date_start"),"date_to":d.get("date_end")}
        return
    for p in promos:
        for kind in ("participating_products","candidate_products"):
            def collect():
                for item in r.pages(PROMO,kind,{"body":{"action_id":p["id"],"limit":100}},"products",("body","last_id","last_id",100)):
                    if str(item["id"])==str(card["product_id"]):
                        action_price=_promotion_price(item.get("action_price"))
                        yield {"article":r.article,"sku_candidates":sorted(r.ids),"product_id":item["id"],"promotion_id":p["id"],
                               "title":p.get("title"),"kind":kind,
                               **(action_price or {"amount":None,"currency":None}),
                               "action_price":action_price,"regular_price":_promotion_price(item.get("price")),
                               "max_action_price":_promotion_price(item.get("max_action_price")),
                               "recommended_action_price":_promotion_price(item.get("alert_max_action_price")),
                               "date_from":p.get("date_start"),"date_to":p.get("date_end")}
            yield from r.section(kind,collect)


def _fbs_stocks(r):
    def stocks(choice, body, path, warehouse=None):
        for item in r.pages(FBS,choice,{"body":body},path,("body","cursor","cursor",100)):
            row={k:item.get(k) for k in ("product_id","warehouse_id","warehouse_name","free_stock","present","reserved")}
            if warehouse:
                row["warehouse_id"]=item.get("warehouse_id") or warehouse["warehouse_id"]
                row["warehouse_name"]=item.get("warehouse_name") or warehouse.get("name")
            yield from r.product(row,item.get("offer_id"),item.get("sku"))

    warehouse_id=r.args.get("warehouse_id")
    if warehouse_id is not None:
        yield from stocks("warehouse_stock",{"limit":100,"warehouse_id":warehouse_id},"stocks",{"warehouse_id":warehouse_id})
    elif r.ids or r.article:
        selector={"sku":sorted(r.ids)} if r.args.get("sku") is not None or not r.article else {"offer_id":[r.article]}
        yield from stocks("stock_by_warehouse",dict(selector,limit=100),"products")
    else:
        for warehouse in r.pages(FBS,"warehouses",{"body":{"limit":100}},"warehouses",("body","cursor","cursor",100),900):
            body={"limit":100,"warehouse_id":warehouse["warehouse_id"]}
            yield from stocks("warehouse_stock",body,"stocks",warehouse)


def _slots(r):
    cluster=r.args.get("cluster_id")
    if r.ids:
        r.meta["warehouse_workload_status"] = "product_eligibility_not_reported"
    elif "order_id" not in r.args or cluster:
        def capacity():
            warehouses = None
            if cluster:
                raw = r.fetch(FBO,"macroclusters",ttl=86400)["result"]
                warehouses = {str(w["warehouse_id"]) for c in raw if str(c["macrolocal_cluster_id"]) == str(cluster)
                              for w in c["data"].get("fulfillments") or []}
            for entry in r.fetch(FBO,"warehouse_workload",ttl=900)["result"]:
                w = entry["warehouse"]
                if warehouses is None or str(w["id"]) in warehouses:
                    yield {"scope":"warehouse","warehouse_id":w["id"],"warehouse":w.get("name"),
                           "capacity_schedule":entry.get("schedule")}
        capacity_rows = r.section("warehouse_workload",capacity)
        r.meta["warehouse_workload_scope"] = "cluster" if cluster else "account"
        r.meta["warehouse_workload_count"] = len(capacity_rows)
        if r.args.get("mode") == "details":
            yield from capacity_rows
    if r.ids:
        for d in r.section("placement_zones",lambda:r.fetch(FBO,"placement_zones",{"body":{"skus":list(r.ids)}})["products_placement"]):
            yield from r.product({"placement_zone":d.get("placement_zone")},None,d.get("sku"))
    if "order_id" in r.args:
        replies=r.section("timeslots",lambda:[r.fetch(FBO,"timeslots",{"body":{"order_id":r.args["order_id"]}})])
        for result in replies:
            r.meta["slot_restrictions"]=result.get("timeslot_change_forbidden")
            for slot in (result.get("timeslots_info") or {}).get("timeslots") or []:
                yield dict(scope="supply_order",order_id=r.args["order_id"],**slot)
    else:r.meta["slot_status"]="requires_supply_order_id"
    if not r.ids and "order_id" not in r.args:
        rows=r.section("shipment_compliance",lambda:[r.fetch(FBO,"shipment_compliance")])
        if rows:r.meta["shipment_compliance"]=rows[0]


def read(r):
    name=r.name
    if name=="ozon_balance":yield from _balance(r);return
    if name=="ozon_fbs_errors":
        data=r.fetch(FBS,"fbs_rating")
        r.meta.update(index=data["index"],period_from=data.get("period_from"),period_to=data.get("period_to"),currency=data.get("currency_code"))
        yield from (dict(scope="seller_fbs",**line) for line in data["defects"]);return
    card=_identity(r)
    if name=="ozon_compensations":yield from _compensations(r)
    elif name=="ozon_buyout":yield from _buyouts(r)
    elif name=="ozon_removals":yield from _removals(r)
    elif name=="ozon_supply_acts":yield from _acts(r)
    elif name=="ozon_promotions":yield from _promotions(r,card)
    elif name=="ozon_supply_slots":yield from _slots(r)
    elif name=="ozon_wrong_volume":
        for d in r.pages(FBO,"wrong_dimensions",{"body":{"limit":100}},"products",("body","cursor","cursor",100)):
            yield from r.product({"product_id":d.get("product_id"),"name":d.get("name"),"provider_dimensions":{
                k:d.get(k) for k in ("height","width","length","weight","dimension_unit","weight_unit")
                if k in d},"wrong_volume":True},d.get("offer_id"),d.get("sku"))
    elif name=="ozon_competitor_prices":
        if card:
            raw=r.fetch(PROMO,"competitor_prices",{"body":{"product_id":card["product_id"]}})["result"]
            r.meta["match_status"]="found" if raw.get("strategy_product_price") else "not_found"
            if raw.get("strategy_product_price"):
                yield dict(article=r.article,product_id=card["product_id"],sku_candidates=sorted(r.ids),
                           **_money(raw.get("strategy_product_price")),competitor_url=raw.get("strategy_competitor_product_url"),strategy_id=raw.get("strategy_id"))
        else:yield from (dict(scope="strategy",**d) for d in r.pages(PROMO,"pricing_strategies",{"body":{"page":1,"limit":100}},"strategies",("body","page",None,100)))
    elif name=="ozon_card_quality":
        if not r.ids:raise SourceIssue(status="product_selector_required",source=name)
        for choice,path in (("content_rating","products"),("visibility","items")):
            def collect():
                found=set()
                for line in r.fetch(CARD,choice,{"body":{"skus":sorted(r.ids)}})[path]:
                    found.add(str(line["sku"]))
                    yield from r.product(dict(kind=choice,**{k:v for k,v in line.items() if k!="sku"}),None,line.get("sku"))
                if r.ids-found:
                    r.issues.append(dict(source=choice,status="sku_missing_in_response",missing_skus=sorted(r.ids-found)))
            yield from r.section(choice,collect)
    elif name=="ozon_market":
        start,end=_times(r)
        yield from r.section("category_comparison",lambda:(dict(scope="category",**i) for i in
            r.fetch(CARD,"category_comparison",{"body":{"period":"MONTH","group":"CATEGORY_3","metric":"GMV","sort":"DESC"}})["items"]))
        if r.ids:
            def products():
                for d in r.pages(CARD,"product_queries",{"body":{"date_from":start,"date_to":end,"skus":list(r.ids),"limit_by_sku":10,"page":1,"page_size":100}},
                                 "queries",("body","page",None,100)):
                    yield from r.product(d,None,d.get("sku"))
            yield from r.section("product_queries",products)
        else:
            yield from r.section("top_queries",lambda:(dict(scope="market",**d) for d in r.pages(CARD,"top_queries",
                {"body":{"offset":0,"limit":100}},"search_queries",("body","offset",None,100))))
    elif name=="ozon_questions":
        start,end=_times(r)
        def questions():
            for d in r.pages(INFO,"questions",{"body":{"filter":{"status":"NEW","date_from":start,"date_to":end},"limit":100}},
                             "questions",("body","last_id","last_id",100)):
                yield from r.product({k:d.get(k) for k in ("id","text","status","published_at","answers_count")},None,d.get("sku"))
        yield from r.section("questions",questions)
        yield from r.section("chats",lambda:(dict(scope="chat",chat=d.get("chat"),unread_count=d.get("unread_count"))
            for d in r.pages(INFO,"chats",{"body":{"filter":{"unread_only":True},"limit":100}},"chats",("body","cursor","cursor",100))))
    elif name=="ozon_fbs_orders":
        start,end=_times(r);filters={"cutoff_from":start,"cutoff_to":end}
        if "warehouse_id" in r.args:filters["warehouse_ids"]=[r.args["warehouse_id"]]
        for p in r.pages(FBS,"unfulfilled",{"body":{"filter":filters,"limit":100,"with":{"analytics_data":True,"financial_data":True}}},"postings",("body","cursor","cursor",100)):
            for d in p["products"]:
                yield from r.product({"posting_number":p.get("posting_number"),"order_number":p.get("order_number"),"status":p.get("status"),
                    "shipment_date":p.get("shipment_date"),"quantity":int(d["quantity"]),"warehouse_id":(p.get("delivery_method") or {}).get("warehouse_id")},d.get("offer_id"),d.get("sku"))
    elif name=="ozon_fbs_stocks":
        yield from _fbs_stocks(r)
