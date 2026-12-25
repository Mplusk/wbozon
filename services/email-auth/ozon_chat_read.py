"""Read-only Ozon customer chat views with bounded identity verification."""
from datetime import datetime
import re

import market_history
import ozon_development as dev
import ozon_details


LIST_SOURCE = "/v3/chat/list"
HISTORY_SOURCE = "/v3/chat/history"
BUYER_TYPES = frozenset(("BUYER_SELLER", "BUYER_SELLER_SELECT"))
UNKNOWN_TYPES = frozenset(("", "UNSPECIFIED", "UNKNOWN"))
MAX_UINT64 = 18446744073709551615
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}(?![\w.-])")
PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)")


def _opaque(value, secret, limit=256):
    value = ozon_details._text(value, limit, secret=secret)
    if re.search(r"[\s?#&]", value) or "://" in value:
        raise ValueError("Invalid chat identifier")
    return value


def _message_id(value):
    if value in (None, "", 0, "0") and type(value) is not bool:
        return None
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        number = int(value)
    else:
        raise ValueError("Invalid message identifier")
    if not 0 < number <= MAX_UINT64:
        raise ValueError("Message identifier out of range")
    return str(number)


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value if parsed.utcoffset() is not None else None
    except ValueError:
        return None


def _list_page(args, creds, directory, deadline):
    secret = creds.get("api_key")
    body = {"limit": args.get("limit", 100),
            "filter": {"chat_status": "ALL", "unread_only": args.get("unread_only", False)}}
    if args.get("chat_cursor"):
        body["cursor"] = _opaque(args["chat_cursor"], secret)
    data, stamp = dev.fetch("ozon_list_4", body, creds, directory, deadline)
    if not isinstance(data, dict) or type(data.get("has_next")) is not bool:
        raise ValueError("Invalid chat list pagination")
    rows = ozon_details._items(data.get("chats"), body["limit"])
    next_cursor = None
    if data["has_next"]:
        next_cursor = _opaque(data.get("cursor"), secret)
        if next_cursor == body.get("cursor"):
            raise ValueError("Repeated chat cursor")
    return rows, next_cursor, stamp


def _parse_chat(row, secret):
    if not isinstance(row, dict) or not isinstance(row.get("chat"), dict):
        raise ValueError("Invalid chat entry")
    chat = row["chat"]
    chat_id = _opaque(chat.get("chat_id"), secret, 128)
    kind = chat.get("chat_type")
    kind = kind.upper() if isinstance(kind, str) else ""
    if not re.fullmatch(r"[A-Z_]{0,80}", kind):
        kind = ""
    issues = []
    unread = row.get("unread_count")
    if type(unread) is not int or unread < 0:
        unread = None
        issues.append("unread_count_unknown")
    status = chat.get("chat_status")
    status = status if status in ("OPENED", "CLOSED") else None
    if status is None:
        issues.append("chat_status_unknown")
    created = _timestamp(chat.get("created_at"))
    if created is None:
        issues.append("chat_created_at_unknown")
    message_ids = []
    for field in ("last_message_id", "first_unread_message_id"):
        try:
            message_ids.append(_message_id(row.get(field)))
        except ValueError:
            message_ids.append(None)
            issues.append(field + "_invalid")
    return {"chat_id": chat_id, "chat_type": kind or "UNSPECIFIED",
            "chat_status": status, "created_at": created, "unread_count": unread,
            "last_message_id": message_ids[0], "first_unread_message_id": message_ids[1],
            "metadata_issues": issues}


def _base(tool, creds):
    return {"tool": tool, "source": "Ozon Seller API", "observed_at": market_history.utc(),
            "data_as_of": None, "account_id": market_history.scope("ozon", creds),
            "timezone": "UTC", "read_only": True, "untrusted_data": True,
            "mark_as_read": False, "message_sent": False, "source_issues": []}


def inbox(args, creds, directory, deadline):
    result = _base("ozon_chat_inbox", creds)
    result.update(items=[], unclassified_chats=[], excluded_non_customer_count=0,
                  next_cursor=None, complete=False, coverage="returned_page")
    try:
        rows, cursor, stamp = _list_page(args, creds, directory, deadline)
        result["data_as_of"], result["next_cursor"] = stamp, cursor
        seen = set()
        for row in rows:
            try:
                chat = _parse_chat(row, creds.get("api_key"))
            except (TypeError, ValueError):
                result["source_issues"].append({"source": LIST_SOURCE, "status": "chat_entry_invalid"})
                continue
            if chat["chat_id"] in seen:
                result["source_issues"].append({"source": LIST_SOURCE, "status": "duplicate_chat_id"})
                continue
            seen.add(chat["chat_id"])
            if chat["metadata_issues"]:
                result["source_issues"].append({"source": LIST_SOURCE, "status": "chat_metadata_incomplete"})
            if chat["chat_type"] in BUYER_TYPES:
                result["items"].append(chat)
            elif chat["chat_type"] in UNKNOWN_TYPES:
                result["unclassified_chats"].append(chat)
            else:
                result["excluded_non_customer_count"] += 1
        if result["unclassified_chats"]:
            result["source_issues"].append({"source": LIST_SOURCE, "status": "chat_types_unclassified",
                                            "count": len(result["unclassified_chats"])})
        result["complete"] = not cursor and not args.get("chat_cursor") and not result["source_issues"]
        result["status"] = "available" if result["complete"] else "partial"
        result["page_counts"] = {"customer_chats": len(result["items"]),
                                 "unclassified_chats": len(result["unclassified_chats"]),
                                 "other_chats": result["excluded_non_customer_count"]}
        if args.get("mode") == "summary":
            result["items"], result["unclassified_chats"] = [], []
    except dev.ERRORS as exc:
        result["status"] = "partial"
        result["source_issues"].append(dev.issue(LIST_SOURCE, exc))
    return result


def _redact(text, secret):
    text = ozon_details._text(text, 10000, multiline=True)
    if secret:
        text = text.replace(secret, "[скрыто]")
    text = dev.URL.sub("[ссылка скрыта]", text)
    text = EMAIL.sub("[адрес скрыт]", text)
    return PHONE.sub(lambda m: "[телефон скрыт]" if 10 <= sum(c.isdigit() for c in m.group()) <= 15
                     else m.group(), text)


def _history_items(data, secret, limit):
    if not isinstance(data, dict) or type(data.get("has_next")) is not bool:
        raise ValueError("Invalid chat history pagination")
    rows = ozon_details._items(data.get("messages"), limit)
    messages, issues, seen, total_chars = [], [], set(), 0
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError("Invalid message")
            mid = _message_id(row.get("message_id"))
            if mid is None:
                raise ValueError("Missing message identifier")
            if mid in seen:
                issues.append({"source": HISTORY_SOURCE, "status": "duplicate_message_id"})
                continue
            seen.add(mid)
            sender = row.get("user") if isinstance(row.get("user"), dict) else {}
            role = sender.get("type")
            role = role.lower() if isinstance(role, str) else "unknown"
            if role not in ("customer", "seller", "support", "notificationuser"):
                role = "unknown"
            image = row.get("is_image") is True
            pieces = ozon_details._items(row.get("data"), 20)
            text = [] if image else [_redact(piece, secret) for piece in pieces]
            total_chars += sum(len(piece) for piece in text)
            if total_chars > 200000:
                issues.append({"source": HISTORY_SOURCE, "status": "history_page_size_exceeded",
                               "advice": "retry_with_smaller_limit"})
                break
            created = _timestamp(row.get("created_at"))
            if created is None:
                issues.append({"source": HISTORY_SOURCE, "status": "message_time_invalid"})
            messages.append({"message_id": mid, "sender_type": role, "created_at": created,
                             "text": text, "media_omitted": image})
        except (TypeError, ValueError):
            issues.append({"source": HISTORY_SOURCE, "status": "message_invalid"})
    return messages, issues, data["has_next"]


def history(args, creds, directory, deadline):
    result = _base("ozon_chat_history", creds)
    result.update(items=[], chat_id=None, next_cursor=None, next_scan_cursor=None,
                  next_from_message_id=None, complete=False, reply_allowed=None,
                  reply_reason="reply_eligibility_not_checked")
    try:
        target = _opaque(args["chat_id"], creds.get("api_key"), 128)
        if args.get("from_message_id") and _message_id(args["from_message_id"]) is None:
            raise ValueError("Invalid message cursor")
        result["chat_id"] = target
        cursor, visited, selected = args.get("chat_cursor"), set(), None
        for _ in range(3):
            if cursor in visited:
                raise ValueError("Repeated scan cursor")
            visited.add(cursor)
            rows, next_cursor, stamp = _list_page({"limit":100, "chat_cursor":cursor}, creds, directory, deadline)
            result["data_as_of"] = stamp
            found = []
            for row in rows:
                try:
                    chat = _parse_chat(row, creds.get("api_key"))
                except (TypeError, ValueError):
                    result["source_issues"].append({"source": LIST_SOURCE, "status": "chat_entry_invalid"})
                    continue
                if chat["chat_id"] == target:
                    found.append(chat)
            if len(found) > 1:
                result["status"] = "chat_identity_ambiguous"
                return result
            if found:
                selected = found[0]
                break
            if not next_cursor:
                result["status"] = "chat_not_found_in_checked_pages"
                return result
            if next_cursor in visited:
                raise ValueError("Repeated scan cursor")
            cursor = next_cursor
        if selected is None:
            result.update(status="identity_scan_incomplete", next_scan_cursor=cursor)
            return result
        if selected["chat_type"] not in BUYER_TYPES:
            result.update(status="chat_type_unverified" if selected["chat_type"] in UNKNOWN_TYPES else "not_customer_chat",
                          chat_type=selected["chat_type"])
            return result
        result["chat_type"] = selected["chat_type"]
        if selected["metadata_issues"]:
            result["source_issues"].append({"source": LIST_SOURCE, "status": "chat_metadata_incomplete"})
        body = {"chat_id": target, "direction": "Backward", "limit": args.get("limit", 50)}
        if args.get("from_message_id"):
            body["from_message_id"] = int(_message_id(args["from_message_id"]))
        data, stamp = dev.fetch("ozon_history", body, creds, directory, deadline)
        items, issues, has_next = _history_items(data, creds.get("api_key"), body["limit"])
        result["data_as_of"] = min(result["data_as_of"], stamp)
        result["items"] = items
        result["source_issues"].extend(issues)
        if not args.get("from_message_id") and not items and selected["last_message_id"] is not None:
            result["source_issues"].append({"source": HISTORY_SOURCE, "status": "history_empty_with_last_message"})
        if has_next:
            last = items[-1]["message_id"] if items else None
            if not last or last == args.get("from_message_id"):
                result["source_issues"].append({"source": HISTORY_SOURCE, "status": "message_cursor_unavailable"})
            else:
                result["next_from_message_id"] = last
        result["complete"] = not has_next and not result["source_issues"] and not args.get("from_message_id")
        result["status"] = "available" if result["complete"] else "partial"
        result["message_count"] = len(items)
        if args.get("mode") == "summary":
            result["items"] = []
    except dev.ERRORS as exc:
        source = HISTORY_SOURCE if result.get("chat_type") in BUYER_TYPES else LIST_SOURCE
        result["status"] = "partial"
        result["source_issues"].append(dev.issue(source, exc))
    return result
