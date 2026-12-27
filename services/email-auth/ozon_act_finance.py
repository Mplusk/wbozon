"""Keep account-level finance figures separate from acceptance evidence."""
from decimal import Decimal, InvalidOperation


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
        "source": "/v1/finance/cash-flow-statement/list",
        "period": {"date_from": date_from, "date_to": date_to, "basis": "provider_report_period"},
        "status": finance.get("status"), "complete": complete, "items": services,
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
        issue = {"source": "/v1/finance/cash-flow-statement/list",
                 "status": "pending" if finance.get("status") == "pending" else "finance_source_incomplete",
                 "retry_after_seconds": finance.get("retry_after_seconds")}
        if not valid_items or malformed:
            issue["reason"] = "provider_response_invalid"
        issue.update({key: detail[key] for key in ("reason", "http_status", "previous_http_status") if key in detail})
        issues.append(issue)
        output.update(source_issues=issues, source_complete=False, complete=False,
                      status="pending" if finance.get("status") == "pending" else "partial")
    return output
