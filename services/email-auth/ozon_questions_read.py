"""Read Ozon questions without treating processing status as a seller reply."""
from datetime import date, datetime, timedelta, timezone

import market_history
import ozon_chat_read as safe
import ozon_development as dev
import ozon_details


LIST_SOURCE = "/v1/question/list"
INFO_SOURCE = "/v1/question/info"
ANSWER_SOURCE = "/v1/question/answer/list"
STATUSES = frozenset(("NEW", "VIEWED", "PROCESSED", "UNPROCESSED"))
PUBLICATION = frozenset(("PUBLISHED", "AWAITING_MODERATION", "MODERATION_FAILED", "DUPLICATE"))


def _count(value):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 8:
        number = int(value)
    else:
        return None
    return number if 0 <= number <= 10000000 else None


def _base(tool, creds):
    return {"tool": tool, "source": "Ozon Seller API", "observed_at": market_history.utc(),
            "data_as_of": None, "account_id": market_history.scope("ozon", creds),
            "timezone": "UTC", "read_only": True, "untrusted_data": True,
            "message_sent": False, "question_status_changed": False, "source_issues": []}


def _question(row, secret):
    if not isinstance(row, dict):
        raise ValueError("Invalid question")
    question_id = safe._opaque(row.get("id"), secret, 128)
    sku = ozon_details._id(row.get("sku"), secret)
    status = row.get("status")
    if status not in STATUSES:
        status = None
    published = safe._timestamp(row.get("published_at"))
    raw = row.get("text")
    text = safe._redact(raw, secret) if isinstance(raw, str) and raw else None
    count = _count(row.get("answers_count"))
    return {"question_id": question_id, "sku": sku, "published_at": published, "text": text,
            "status": status, "answers_count": count, "seller_answer_present": None,
            "answer_evidence": "no_answers_observed" if count == 0 else "seller_identity_not_verified"}


def inbox(args, creds, directory, deadline):
    first, last = date.fromisoformat(args["date_from"]), date.fromisoformat(args["date_to"])
    result = _base("ozon_questions_unanswered", creds)
    now = date.fromisoformat(result["observed_at"][:10])
    provisional = [(max(first, now) + timedelta(days=n)).isoformat()
                   for n in range(max(0, (last - max(first, now)).days + 1))]
    result.update(items=[], unknown_seller_answer_items=[], next_cursor=None, complete=False,
                  date_from=first.isoformat(), date_to=last.isoformat(),
                  period_basis="question_published_at_utc", provisional_dates=provisional,
                  coverage="returned_page", seller_answer_identity="not_verified")
    try:
        body = {"filter":{"date_from":first.isoformat()+"T00:00:00Z",
                          "date_to":last.isoformat()+"T23:59:59.999999Z", "status":"ALL"},
                "limit":args.get("limit", 100), "sort_dir":"ASC"}
        if args.get("question_cursor"):
            body["last_id"] = safe._opaque(args["question_cursor"], creds.get("api_key"))
        data, stamp = dev.fetch("ozon_post_v1_question_list", body, creds, directory, deadline)
        if not isinstance(data, dict):
            raise ValueError("Invalid question list")
        rows = ozon_details._items(data.get("questions"), body["limit"])
        result["data_as_of"] = stamp
        if type(data.get("has_next")) is not bool:
            result["source_issues"].append({"source":LIST_SOURCE,"status":"question_pagination_unknown"})
        elif data["has_next"]:
            try:
                cursor = safe._opaque(data.get("last_id"), creds.get("api_key"))
                if cursor == body.get("last_id"):
                    raise ValueError("Repeated question cursor")
                result["next_cursor"] = cursor
            except ValueError:
                result["source_issues"].append({"source":LIST_SOURCE,"status":"question_cursor_invalid_or_repeated"})
        seen = set()
        for row in rows:
            try:
                q = _question(row, creds.get("api_key"))
            except (TypeError, ValueError):
                result["source_issues"].append({"source":LIST_SOURCE,"status":"question_entry_invalid"})
                continue
            if q["question_id"] in seen:
                result["source_issues"].append({"source":LIST_SOURCE,"status":"duplicate_question_id"})
                continue
            seen.add(q["question_id"])
            if q["published_at"] is None or q["status"] is None or q["text"] is None:
                result["source_issues"].append({"source":LIST_SOURCE,"status":"question_metadata_incomplete"})
            if q["published_at"]:
                actual = datetime.fromisoformat(q["published_at"].replace("Z", "+00:00")).astimezone(timezone.utc).date()
                if not first <= actual <= last:
                    result["source_issues"].append({"source":LIST_SOURCE,"status":"question_outside_requested_period"})
                    continue
            else:
                q["answer_evidence"] = "question_period_unverified"
            (result["items"] if q["answers_count"] == 0 and q["published_at"] else
             result["unknown_seller_answer_items"]).append(q)
        if result["unknown_seller_answer_items"]:
            result["source_issues"].append({"source":LIST_SOURCE,"status":"seller_answer_identity_unknown",
                                            "count":len(result["unknown_seller_answer_items"])})
        if result["items"]:
            result["source_issues"].append({"source":ANSWER_SOURCE,"status":"seller_answers_not_individually_checked",
                                            "count":len(result["items"])})
        result["page_counts"] = {"no_answers_observed":len(result["items"]),
                                 "seller_answer_unknown":len(result["unknown_seller_answer_items"])}
        result["complete"] = not (result["source_issues"] or result["next_cursor"] or provisional
                                  or args.get("question_cursor"))
        result["status"] = "available" if result["complete"] else "partial"
        if args.get("mode") == "summary":
            result["items"], result["unknown_seller_answer_items"] = [], []
    except dev.ERRORS as exc:
        issue = dev.issue(LIST_SOURCE, exc)
        result["status"] = issue["status"]
        result["source_issues"].append(issue)
        if "http_status" in issue:
            result["http_status"] = issue["http_status"]
        if "retry_after_seconds" in issue:
            result["retry_after_seconds"] = issue["retry_after_seconds"]
    return result


def info(args, creds, directory, deadline):
    result = _base("ozon_question_info", creds)
    result.update(question=None, items=[], next_cursor=None, complete=False,
                  seller_answer_present=None, seller_answer_identity="not_verified")
    secret = creds.get("api_key")
    try:
        target = safe._opaque(args["question_id"], secret, 128)
        raw, stamp = dev.fetch("ozon_post_v1_question_info", {"question_id":target}, creds, directory, deadline)
        q = _question(raw, secret)
        if q["question_id"] != target:
            raise ValueError("Question identity conflict")
        result["question"], result["data_as_of"] = q, stamp
        if args.get("mode") == "summary":
            result["question"] = dict(q, text=None)
        if q["status"] is None or q["published_at"] is None or q["text"] is None or q["answers_count"] is None:
            result["source_issues"].append({"source":INFO_SOURCE,"status":"question_metadata_incomplete"})
    except dev.ERRORS as exc:
        issue = dev.issue(INFO_SOURCE, exc)
        result["status"] = issue["status"]
        result["source_issues"].append(issue)
        if "http_status" in issue: result["http_status"] = issue["http_status"]
        return result

    try:
        body = {"question_id":target, "sku":int(q["sku"])}
        if args.get("answer_cursor"):
            body["last_id"] = safe._opaque(args["answer_cursor"], secret)
        data, stamp = dev.fetch("ozon_post_v1_question_answer_list", body, creds, directory, deadline)
        if not isinstance(data, dict) or "answers" not in data:
            raise ValueError("Invalid answers")
        rows = ozon_details._items(data["answers"], 1000)
        result["data_as_of"] = min(result["data_as_of"], stamp)
        seen, total_chars = set(), 0
        for row in rows:
            try:
                if not isinstance(row, dict): raise ValueError("Invalid answer")
                answer_id = safe._opaque(row.get("id"), secret, 128)
                if (row.get("question_id") != target or ozon_details._id(row.get("sku"), secret) != q["sku"]):
                    raise ValueError("Answer identity conflict")
                if answer_id in seen:
                    result["source_issues"].append({"source":ANSWER_SOURCE,"status":"duplicate_answer_id"})
                    continue
                seen.add(answer_id)
                text = safe._redact(row.get("text"), secret)
                total_chars += len(text)
                if total_chars > 200000:
                    result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_page_size_exceeded"})
                    break
                publication = row.get("status_publication")
                publication = publication if publication in PUBLICATION else None
                published = safe._timestamp(row.get("published_at"))
                if publication is None:
                    result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_publication_unknown"})
                if published is None:
                    result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_time_unknown"})
                result["items"].append({"answer_id":answer_id, "question_id":target, "sku":q["sku"],
                    "published_at":published, "text":text,
                    "publication_status":publication, "author_kind":"unknown"})
            except (TypeError, ValueError):
                result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_entry_invalid"})
        cursor = data.get("last_id")
        if cursor:
            cursor = safe._opaque(cursor, secret)
            if cursor == body.get("last_id") or not rows:
                result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_cursor_repeated_or_empty"})
            elif not any(x["status"] == "answer_page_size_exceeded" for x in result["source_issues"]):
                result["next_cursor"] = cursor
        if ((q["answers_count"] == 0 and rows) or
                (q["answers_count"] and not rows and not args.get("answer_cursor"))):
            result["source_issues"].append({"source":ANSWER_SOURCE,"status":"answer_count_conflict"})
        result["status"] = "partial"
        if args.get("mode") == "summary":
            result["answer_count_in_page"], result["items"] = len(result["items"]), []
    except dev.ERRORS as exc:
        issue = dev.issue(ANSWER_SOURCE, exc)
        result["status"] = "partial"
        result["source_issues"].append(issue)
    return result
