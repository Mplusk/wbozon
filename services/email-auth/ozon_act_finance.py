"""Keep account-level finance figures separate from acceptance evidence."""
from decimal import Decimal, InvalidOperation

from seller_views import spans


SOURCE = "/v1/finance/balance"


def collect(reader, state, save, read_window):
    """Checkpoint whole balance windows before presenting any local MCP pages.

    This method takes dates, not a provider cursor. The 100-row cutoff belongs
    to seller_views.render. Re-reading that view with a new offset would both
    rescan every date window and risk mixing different source revisions.
    """
    periods = list(spans(reader.first, reader.last, 30))
    saved = state.setdefault("finance", {"windows": [], "items": [], "stamps": []})
    windows = [[a.isoformat(), b.isoformat()] for a, b in periods]
    if saved["windows"] != windows[:len(saved["windows"])]:
        raise ValueError("Conflicting balance checkpoint periods")
    issue = saved.get("terminal_issue")
    if issue is None:
        for a, b in periods[len(saved["windows"]):]:
            start, stamp = len(reader.issues), len(reader.stamps)
            rows = reader.section(SOURCE, lambda: read_window(reader, a, b))
            errors, stamps = reader.issues[start:], reader.stamps[stamp:]
            del reader.issues[start:], reader.stamps[stamp:]
            if errors:
                issue = dict(errors[0], source=SOURCE, date_from=a.isoformat(), date_to=b.isoformat())
                break
            # Do not persist a partly parsed window. Equal values can represent
            # different operations; exactly-once consumption is by date window.
            saved["windows"].append([a.isoformat(), b.isoformat()])
            saved["items"].extend(rows)
            saved["stamps"].extend(stamps)
            save(state, 86400)
    status = "ready"
    wait = None
    if issue:
        wait = issue.get("retry_after_seconds")
        if issue.get("http_status") in (401, 402, 403) or issue["status"] == "provider_access_denied":
            status = "provider_access_denied"
        elif (issue["status"] in ("pending", "rate_limited", "source_unavailable", "provider_timeout")
              or issue.get("http_status") in (408, 429, 500, 502, 503, 504)):
            status = "pending"
        else:
            status = "partial"
            saved["terminal_issue"] = issue
            save(state, 86400)
    complete = not issue and saved["windows"] == windows
    return {"status": status, "items": saved["items"], "source_complete": complete, "complete": complete,
            "completed_windows": len(saved["windows"]), "total_windows": len(windows),
            "data_as_of": min(saved["stamps"], default=None), "retry_after_seconds": wait,
            "source_issues": [issue] if issue else []}


def combine(acts, finance, date_from, date_to):
    if not isinstance(acts, dict) or not isinstance(finance, dict):
        raise ValueError("Invalid acceptance reconciliation sources")
    services = []
    totals = {}
    missing = 0
    rows = finance.get("items")
    valid_items = isinstance(rows, list)
    malformed = 0
    for row in rows if valid_items else []:
        if not isinstance(row, dict):
            malformed += 1
            continue
        if row.get("kind") != "service":
            continue
        entry = {key: row.get(key) for key in ("name", "type_id", "operation_id", "amount", "currency", "date_from", "date_to")}
        entry.update(link_status="unresolved", supply_id=None, sku=None)
        services.append(entry)
        currency, amount = row.get("currency"), row.get("amount")
        try:
            number = Decimal(str(amount))
            if not isinstance(currency, str) or len(currency) != 3 or not number.is_finite():
                raise ValueError()
        except (InvalidOperation, TypeError, ValueError):
            missing += 1
            continue
        totals[currency] = totals.get(currency, Decimal(0)) + number
    complete = (finance.get("source_complete") is True and finance.get("next_cursor") is None
                and finance.get("complete") is True and valid_items and malformed == 0 and missing == 0)
    output = dict(acts)
    output["financial_reconciliation"] = {
        "source": SOURCE,
        "period": {"date_from": date_from, "date_to": date_to, "basis": "provider_report_period"},
        "status": "partial" if not complete and finance.get("status") == "ready" else finance.get("status"),
        "complete": complete, "source_complete": complete, "items": services,
        "completed_windows": finance.get("completed_windows"), "total_windows": finance.get("total_windows"),
        "observed_report_rows": len(rows) if valid_items else None, "observed_service_rows": len(services),
        "sum_scope": "all_observed_account_service_rows_not_just_acceptance",
        "observed_service_sums": [{"currency": currency, "amount": format(value, "f")}
                                  for currency, value in sorted(totals.items())],
        "missing_amount_or_currency": missing,
        "malformed_rows": malformed,
        "link_basis": "no_verified_link_to_acceptance_act_or_sku",
        "equal_shortage_and_surplus": "hypothesis_only_without_a_documented_link",
        "data_as_of": finance.get("data_as_of"), "source_issues": finance.get("source_issues") or [],
    }
    if not complete:
        issues = list(output.get("source_issues") or [])
        detail = next((row for row in finance.get("source_issues") or [] if isinstance(row, dict)), {})
        issue = {"source": SOURCE,
                 "status": "pending" if finance.get("status") == "pending" else "finance_source_incomplete",
                 "retry_after_seconds": finance.get("retry_after_seconds")}
        if not valid_items or malformed:
            issue["reason"] = "provider_response_invalid"
        issue.update({key: detail[key] for key in ("reason", "http_status", "previous_http_status") if key in detail})
        issues.append(issue)
        pending = "pending" in (acts.get("status"), finance.get("status"))
        if finance.get("status") == "provider_access_denied":
            output["job_state"] = "paused"
            issue["status"] = "provider_access_denied"
        output.update(source_issues=issues, source_complete=False, complete=False,
                      status="pending" if pending and output.get("job_state") != "paused" else "partial")
    return output
