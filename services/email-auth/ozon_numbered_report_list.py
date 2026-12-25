"""Read Ozon realization document numbers and generated-report states.

Document numbers are not report-generation codes.  In particular, an absent
or expired export is not evidence of zero sales, and a successful generation
does not make the underlying rows available to this projection.
"""
from datetime import date, datetime, timedelta
import re

import market_history
import ozon_development as dev
import ozon_details


NUMBER_SOURCE = "/v1/report/finance/realization/list"
STATUS_SOURCE = "/v1/report/list"
REPORT_TYPES = {
    "standard": "FINANCE_REALIZATION_NUMBER",
    "posting": "FINANCE_REALIZATION_NUMBER_POSTING",
}


def _provider_date(value):
    """Ozon may omit leading zeroes (e.g. 2026-11-1)."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})", value)
    if match is None:
        return None
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return None


def _opaque_id(value, secret):
    value = ozon_details._text(value, 256, secret=secret)
    if re.search(r"[\s?#&]", value) or "://" in value:
        raise ValueError("Invalid identifier")
    return value


def _numbers(data, secret):
    if not isinstance(data, dict) or "reports" not in data:
        raise ValueError("Missing report list")
    rows = ozon_details._items(data["reports"], 1000)
    result, issues, seen, periods = [], [], set(), {}
    if len(rows) == 1000:
        issues.append({"source": NUMBER_SOURCE, "status": "provider_list_limit_may_be_reached"})
    for row in rows:
        if not isinstance(row, dict):
            issues.append({"source": NUMBER_SOURCE, "status": "report_entry_invalid"})
            continue
        try:
            number = _opaque_id(row.get("number"), secret)
        except ValueError:
            issues.append({"source": NUMBER_SOURCE, "status": "report_number_invalid"})
            continue
        start, end = _provider_date(row.get("from")), _provider_date(row.get("to"))
        if start is None or end is None or start > end:
            issues.append({"source": NUMBER_SOURCE, "status": "report_period_invalid"})
            start = end = None
        key = number, start, end
        if key in seen:
            issues.append({"source": NUMBER_SOURCE, "status": "duplicate_report_number"})
            continue
        seen.add(key)
        periods.setdefault(number, set()).add((start, end))
        result.append({"number": number, "date_from": start, "date_to": end})
    conflicted = {number for number, values in periods.items() if len(values) > 1}
    if conflicted:
        issues.append({"source": NUMBER_SOURCE, "status": "conflicting_report_period"})
        for row in result:
            if row["number"] in conflicted:
                row["period_conflict"] = True
    return result, issues


def _generated(data, expected_type, page, size, secret):
    root = data.get("result") if isinstance(data, dict) else None
    if not isinstance(root, dict) or "reports" not in root:
        raise ValueError("Missing generated report list")
    rows = ozon_details._items(root["reports"], size)
    total = root.get("total")
    if type(total) is not int or total < 0:
        raise ValueError("Missing generated report count")
    items, issues, seen = [], [], set()
    if rows and total < (page - 1) * size + len(rows):
        issues.append({"source": STATUS_SOURCE, "status": "pagination_inconsistent"})
    for row in rows:
        if not isinstance(row, dict):
            issues.append({"source": STATUS_SOURCE, "status": "generated_report_entry_invalid"})
            continue
        try:
            code = _opaque_id(row.get("code"), secret)
        except ValueError:
            issues.append({"source": STATUS_SOURCE, "status": "generated_report_code_invalid"})
            continue
        if code in seen:
            issues.append({"source": STATUS_SOURCE, "status": "duplicate_generated_report"})
            continue
        seen.add(code)
        report_type = row.get("report_type")
        if report_type != expected_type:
            issues.append({"source": STATUS_SOURCE, "status": "report_type_unverified"})
            report_type = None
        status = row.get("status")
        if status not in ("waiting", "processing", "success", "failed"):
            issues.append({"source": STATUS_SOURCE, "status": "generation_status_unknown"})
            status = None
        created = row.get("created_at")
        if created is not None:
            try:
                created = ozon_details._text(created, 64, secret=secret)
                parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
                if parsed.utcoffset() is None:
                    raise ValueError("Missing timezone")
            except (TypeError, ValueError):
                created = None
                issues.append({"source": STATUS_SOURCE, "status": "creation_time_invalid"})
        items.append({"code": code, "report_type": report_type, "status": status,
                      "created_at": created, "document_number": None,
                      "document_match": "not_verified"})
    next_page = page + 1 if page * size < total else None
    if any(issue["status"] == "pagination_inconsistent" for issue in issues):
        next_page = None
    return {"items": items, "page": page, "total_reported": total,
            "next_page": next_page, "complete": page == 1 and next_page is None and not issues,
            "scope": "generated_reports_not_filtered_by_document_period"}, issues


def read(args, creds, directory, deadline):
    first, last = date.fromisoformat(args["date_from"]), date.fromisoformat(args["date_to"])
    page, size = args.get("page", 1), args.get("limit", 100)
    kinds = list(REPORT_TYPES) if args.get("report_kind", "both") == "both" else [args["report_kind"]]
    secret = creds.get("api_key") if isinstance(creds, dict) else None
    observed, stamps, issues = market_history.utc(), [], []
    today = date.fromisoformat(observed[:10])
    provisional = [(max(first, today) + timedelta(days=n)).isoformat()
                   for n in range(max(0, (last - max(first, today)).days + 1))]
    numbers, number_complete, number_stamp = [], False, None
    try:
        data, stamp = dev.fetch("ozon_post_v1_report_finance_realization_list",
            {"from": first.isoformat(), "to": last.isoformat()}, creds, directory, deadline)
        numbers, number_issues = _numbers(data, secret)
        stamps.append(stamp)
        number_stamp = stamp
        issues.extend(number_issues)
        number_complete = not number_issues and not provisional
    except dev.ERRORS as exc:
        issues.append(dev.issue(NUMBER_SOURCE, exc))

    generated, rate_limited = {}, False
    for kind in kinds:
        if rate_limited:
            issues.append({"source": STATUS_SOURCE, "report_kind": kind, "status": "deferred_after_rate_limit"})
            generated[kind] = {"items": [], "complete": False, "next_page": None}
            continue
        try:
            data, stamp = dev.fetch("ozon_get_list",
                {"page": page, "page_size": size, "report_type": REPORT_TYPES[kind]},
                creds, directory, deadline)
            generated[kind], status_issues = _generated(data, REPORT_TYPES[kind], page, size, secret)
            generated[kind]["data_as_of"] = stamp
            stamps.append(stamp)
            issues.extend(dict(issue, report_kind=kind) for issue in status_issues)
        except dev.ERRORS as exc:
            problem = dict(dev.issue(STATUS_SOURCE, exc), report_kind=kind)
            issues.append(problem)
            generated[kind] = {"items": [], "complete": False, "next_page": None}
            rate_limited = problem.get("status") == "rate_limited"

    partial = issues or provisional or any(not value["complete"] for value in generated.values())
    return {"tool": "ozon_realization_reports", "status": "partial" if partial else "available",
            "items": numbers, "number_list_complete": number_complete, "number_list_data_as_of": number_stamp,
            "date_from": first.isoformat(), "date_to": last.isoformat(),
            "period_basis": "realization_report_period", "generated_reports": generated,
            "document_number_to_export_code": "not_verified", "report_contents_available": False,
            "sales_and_profit": None, "complete": False,
            "coverage": "number_list_and_generated_report_pages_only",
            "next_cursor": None, "source_issues": issues, "provisional_dates": provisional,
            "source": "Ozon Seller API", "observed_at": observed,
            "data_as_of": min(stamps) if stamps else None,
            "account_id": market_history.scope("ozon", creds), "currency": None, "timezone": "UTC",
            "read_only": True, "untrusted_data": True,
            "note": "Номер документа не подтверждает наличие XLSX; отсутствие выгрузки не означает нулевые продажи."}
