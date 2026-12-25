"""A bounded, read-only scan of Ozon reviews and seller comments."""

import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone

import market_history
import market_transport
import ozon_development as dev
import ozon_review_reply as reviews


PREFIX = "orq_"
CURSOR = re.compile(r"^orq_[0-9a-f]{32}$")
PAGE_SIZE = 20
MAX_CHECKS = 3
MAX_REVIEW_IDS = 10000
STATE_TTL = 3600


def _key(wire, cursor):
    return market_transport._id(["ozon-review-inbox-v1", wire.scope, cursor])


def _state_wire(creds, directory, deadline):
    return market_transport.Wire("ozon", creds, directory, deadline)


def _comment_fetch(body, creds, directory, deadline):
    return dev.fetch("ozon_list_comments", body, creds, directory, deadline)


def _media(raw, field):
    """Expose only public media URLs and simple dimensions, never author data."""
    values = raw.get(field)
    if not isinstance(values, list) or len(values) > 100:
        return None
    result = []
    for value in values:
        if not isinstance(value, dict):
            return None
        url = dev.safe_url(value.get("url"))
        if url is None:
            return None
        row = {"url": url}
        for dimension in ("width", "height"):
            number = value.get(dimension)
            if type(number) is int and 0 < number <= 100000:
                row[dimension] = number
        result.append(row)
    return result


def _one(item, creds, directory, deadline):
    ident = item.get("id") if isinstance(item, dict) else None
    sku = item.get("sku") if isinstance(item, dict) else None
    if (not reviews.valid_id(ident) or type(sku) not in (str, int) or not str(sku).isascii()
            or not str(sku).isdecimal() or not 0 < int(sku) <= 9223372036854775807):
        raise ValueError("Review identity unavailable")
    stamp = item.get("published_at")
    if not isinstance(stamp, str):
        raise ValueError("Review date unavailable")
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if when.utcoffset() is None:
        raise ValueError("Review timezone unavailable")
    row = {"review_id": ident, "sku": str(sku), "published_at": stamp,
           "text": None, "status": item.get("status"), "rating": item.get("rating"),
           "seller_reply_present": None, "disposition": "verification_unavailable",
           "can_reply": None, "photos_amount": None, "videos_amount": None,
           "photos": None, "videos": None, "media_complete": False}
    stamps = []
    try:
        detail, fetched = dev.fetch("ozon_post_v2_review_info", {"review_id": ident}, creds, directory, deadline)
        stamps.append(fetched)
        if detail.get("id") != ident or str(detail.get("sku")) != str(sku):
            raise ValueError("Review identity changed")
        current = reviews.review_row(detail)
        photos, videos = _media(detail, "photos"), _media(detail, "videos")
        row.update(text=current["text"], status=current["status"], rating=current["rating"],
                   photos_amount=current["photos_amount"], videos_amount=current["videos_amount"],
                   photos=photos, videos=videos,
                   media_complete=(photos is not None and videos is not None and
                       len(photos) == current["photos_amount"] and len(videos) == current["videos_amount"]))
        if current["cannot_reply_reason"] == "REVIEW_RATING_ONLY":
            row.update(disposition="rating_only", can_reply=False)
        elif not (isinstance(current["text"], str) and current["text"].strip()
                  or current["photos_amount"] or current["videos_amount"]):
            row["disposition"] = "content_unconfirmed"
        else:
            def request(method, url, *, body):
                if method != "POST" or url != reviews.BASE + reviews.COMMENT_LIST:
                    raise ValueError("Unexpected review operation")
                data, observed = _comment_fetch(body, creds, directory, deadline)
                stamps.append(observed)
                return data
            existing = next(reviews.seller_comments(request, ident, current.get("comments_amount")), None)
            if existing is None:
                row.update(seller_reply_present=False, disposition="candidate_for_reply")
            else:
                row.update(seller_reply_present=True, disposition="seller_reply_exists",
                           seller_reply_moderation=existing.get("moderation_status"))
    except dev.ERRORS as error:
        row["source_issue"] = dev.issue("review_info_or_comments", error)
    return dev.public(row), stamps, when.astimezone(timezone.utc).date()


def read(args, creds, directory, deadline):
    """Continue a seller-scoped scan; aggregate only observations checked so far."""
    start, end = date.fromisoformat(args["date_from"]), date.fromisoformat(args["date_to"])
    if not 0 <= (end - start).days < 365:
        raise ValueError("Invalid review period")
    size = args.get("limit", MAX_CHECKS)
    if type(size) is not int or not 1 <= size <= MAX_CHECKS:
        raise ValueError("A scan page may check one to three reviews")
    wire = _state_wire(creds, directory, deadline)
    cursor = args.get("inbox_cursor")
    if cursor is None:
        state = {"date_from": start.isoformat(), "date_to": end.isoformat(), "source_cursor": "",
                 "seen": [], "counts": {}, "media_unverified": 0,
                 "started_at": market_history.utc(), "oldest_source": None}
    else:
        if not isinstance(cursor, str) or not CURSOR.fullmatch(cursor):
            raise ValueError("Invalid inbox cursor")
        value = wire.cached(_key(wire, cursor))
        if value is None:
            raise ValueError("Inbox cursor expired or belongs to another account")
        state = json.loads(value)
        if state.get("date_from") != start.isoformat() or state.get("date_to") != end.isoformat():
            raise ValueError("Inbox cursor belongs to another period")
    request = {"limit": PAGE_SIZE, "sort_dir": "DESC", "last_id": state["source_cursor"],
               "filters": {"published_from": start.isoformat() + "T00:00:00Z",
                           "published_to": (end + timedelta(days=1)).isoformat() + "T00:00:00Z"}}
    raw, stamp = dev.fetch("ozon_reviews_list_v2", request, creds, directory, deadline)
    rows, has_next = raw.get("reviews"), raw.get("has_next")
    if not isinstance(rows, list) or len(rows) > PAGE_SIZE or type(has_next) is not bool or not rows and has_next:
        raise ValueError("Incomplete review page")
    selected = rows[:size]
    seen = set(state["seen"])
    counts = dict(state["counts"])
    media_unverified = state["media_unverified"]
    items, timestamps = [], [stamp]
    for item in selected:
        ident = item.get("id") if isinstance(item, dict) else None
        if not reviews.valid_id(ident) or ident in seen:
            raise ValueError("Repeated or invalid review identity")
        seen.add(ident)
        if len(seen) > MAX_REVIEW_IDS:
            raise ValueError("Review scan limit exceeded")
        row, observed, day = _one(item, creds, directory, deadline)
        timestamps.extend(observed)
        if start <= day <= end:
            counts[row["disposition"]] = counts.get(row["disposition"], 0) + 1
            if not row["media_complete"]:
                media_unverified += 1
            items.append(row)
    more = len(rows) > len(selected) or has_next
    if more and (not selected or selected[-1]["id"] == state["source_cursor"]):
        raise ValueError("Review pagination did not advance")
    oldest = min([x for x in [state.get("oldest_source"), *timestamps] if x])
    next_cursor = None
    if more:
        next_cursor = PREFIX + secrets.token_hex(16)
        next_state = dict(state, source_cursor=selected[-1]["id"], seen=sorted(seen), counts=counts,
                          oldest_source=oldest, media_unverified=media_unverified)
        wire.store(_key(wire, next_cursor), json.dumps(next_state, ensure_ascii=False).encode(), STATE_TTL)
    unknown = counts.get("verification_unavailable", 0) + counts.get("content_unconfirmed", 0)
    today = datetime.now(timezone.utc).date()
    provisional = [(start + timedelta(days=offset)).isoformat() for offset in range((end-start).days+1)
                   if start + timedelta(days=offset) >= today]
    future = end > today
    complete = not more and not unknown and not media_unverified and not future
    source_issues = [item["source_issue"] for item in items if "source_issue" in item]
    if unknown:
        source_issues.append({"source": "review_or_comments", "status": "verification_incomplete",
                              "count_scope": "scan_so_far", "count": unknown})
    if media_unverified:
        source_issues.append({"source": "review_media", "status": "unverified",
                              "count_scope": "scan_so_far", "count": media_unverified})
    if future:
        source_issues.append({"source": "period", "status": "future_dates_not_observable"})
    return {"tool": "ozon_review_inbox", "items": items, "next_cursor": next_cursor,
            "status": "partial" if unknown or media_unverified or future else "in_progress" if more else "complete",
            "complete": complete, "summary": {"observed_reviews": sum(counts.values()),
                "candidate_for_reply": counts.get("candidate_for_reply", 0),
                "seller_reply_exists": counts.get("seller_reply_exists", 0),
                "rating_only": counts.get("rating_only", 0), "unverified": unknown,
                "media_unverified": media_unverified},
            "summary_scope": "scan_so_far", "snapshot_consistency": "not_verified",
            "period": {"date_from": start.isoformat(), "date_to": end.isoformat(), "timezone": "UTC"},
            "scan_started_at": state["started_at"], "observed_at": market_history.utc(),
            "data_as_of": oldest, "source": "/v2/review/list, /v2/review/info, /v1/review/comment/list",
            "source_issues": source_issues, "provisional_dates": provisional, "currency": None,
            "account_id": market_history.scope("ozon", creds), "timezone": "UTC",
            "coverage": "observed_period" if complete else "partial_period",
            "read_only": True, "untrusted_data": True,
            "note": "Ответ продавца проверяется отдельно; разрешение на публикацию не установлено. "
                    "При непроверенных отзывах повторите сканирование позже."}
