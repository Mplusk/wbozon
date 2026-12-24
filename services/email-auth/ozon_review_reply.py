"""Verify a review's seller comments before and after one approved reply."""

import http.client
import urllib.error

import finance_gate


TOOL = "ozon_reply_to_review"
CONFIRM_TOOL = "ozon_review_reply"
INFO = "/v2/review/info"
ROLES = "/v1/roles"
OPERATION = "ozon_leave_comment"
COMMENT_LIST = "/v1/review/comment/list"
COMMENT_CREATE = "/v1/review/comment/create"
BASE = "https://api-seller.ozon.ru"
MAX_ID = 128
MAX_TEXT = 8192  # The full text fits the existing owner approval view.
PAGE_SIZE = 100
MAX_PAGES = 10
READ_ERRORS = (OSError, http.client.HTTPException, ValueError, finance_gate.GateError)
REJECTED_HTTP = frozenset((400, 401, 402, 403, 404, 405, 413, 415, 422, 429))
HTTP_REASON = {400:"invalid_request", 401:"provider_access_denied", 402:"subscription_required",
               403:"provider_access_denied", 404:"review_or_method_unavailable",
               409:"provider_conflict", 429:"rate_limited"}


def valid_id(value):
    return (isinstance(value, str) and 0 < len(value) <= MAX_ID and value.isprintable()
            and not any(character.isspace() for character in value))


def validate(review_id, text):
    if not valid_id(review_id):
        raise ValueError("Invalid Ozon review ID")
    if (not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT
            or any(ord(ch) < 32 and ch not in "\t\n\r" or ord(ch) == 127 for ch in text)):
        raise ValueError("Invalid review reply text")
    text.encode("utf-8")


def is_reply_route(route):
    return route.get("market") == "ozon" and route.get("path") == COMMENT_CREATE


def moderation(comment):
    if comment.get("is_rejected") is True:
        return "rejected"
    if comment.get("is_published") is True:
        return "published"
    if comment.get("is_published") is False and comment.get("is_rejected") is False:
        return "pending_moderation"
    return "unknown"


def comment_page(request, review_id, offset, limit):
    if not valid_id(review_id):
        raise ValueError("Invalid Ozon review ID")
    size = max(20, min(limit, PAGE_SIZE))
    page = request("POST", BASE + COMMENT_LIST,
                   body={"review_id":review_id,"limit":size,"offset":offset,"sort_dir":"ASC"})
    comments = page.get("comments") if isinstance(page, dict) else None
    if not isinstance(comments, list) or len(comments) > size:
        raise finance_gate.ProviderResponseInvalid("Invalid Ozon comment page")
    if "offset" in page and (type(page["offset"]) is not int or
                             page["offset"] not in (len(comments), offset + len(comments))):
        raise finance_gate.ProviderResponseInvalid("Unexpected Ozon comment offset")
    items = []
    ids = set()
    for comment in comments[:limit]:
        ident = comment.get("id") if isinstance(comment, dict) else None
        if (not valid_id(ident) or ident in ids or type(comment.get("is_owner")) is not bool
                or comment.get("review_id", review_id) != review_id):
            raise finance_gate.ProviderResponseInvalid("Unverifiable Ozon comment")
        ids.add(ident)
        item = {k:comment.get(k) for k in ("id","text","parent_comment_id","is_owner","is_official",
                "published_at","is_published","is_rejected","deviation_reason")}
        items.append(dict(item, review_id=review_id, comment_id=ident, moderation_status=moderation(comment)))
    return items, offset + len(items) if items else None


def seller_comments(request, review_id, expected_count=None):
    """An empty final page is required to conclude that no seller replied."""
    offset = 0
    seen = set()
    for _ in range(MAX_PAGES):
        comments, offset = comment_page(request, review_id, offset, PAGE_SIZE)
        if not comments:
            if type(expected_count) is int and len(seen) < expected_count:
                raise finance_gate.ProviderResponseInvalid("Incomplete Ozon comment scan")
            return
        for comment in comments:
            ident = comment["id"]
            if ident in seen:
                raise finance_gate.ProviderResponseInvalid("Unverifiable Ozon comment")
            seen.add(ident)
            if comment["is_owner"]:
                yield comment
    raise finance_gate.ProviderResponseInvalid("Ozon comment scan exceeded its limit")


def seller_reply_present(request, review_id, expected_count=None):
    try:
        return next(seller_comments(request, review_id, expected_count), None) is not None
    except READ_ERRORS as error:
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        return None


def error_metadata(error):
    if isinstance(error, urllib.error.HTTPError):
        code = error.code
        delay = getattr(error, "retry_after_seconds", None)
        error.close()
        return {"http_status": code, **({"retry_after_seconds": delay} if code == 429 else {})}
    if isinstance(error, finance_gate.GateError):
        return {"retry_after_seconds": error.retry_after_seconds}
    return {}


def media_count(raw, key):
    count = raw.get(key + "_amount")
    files = raw.get(key)
    if type(count) is int and count >= 0:
        return count if not isinstance(files, list) or len(files) <= count else None
    return len(files) if isinstance(files, list) and count is None else None


def review_row(raw, article=None):
    row = {k:raw.get(k) for k in ("id","sku","rating","text","status","published_at","comments_amount")}
    sku = raw.get("sku")
    offer = raw.get("offer_id") or article
    row.update(review_id=raw["id"] if valid_id(raw.get("id")) else None,
               sku_exact=str(sku) if type(sku) in (str,int) else None,
               offer_id=offer, article=offer, nm_id=None, seller_reply_present=None,
               photos_amount=media_count(raw,"photos"), videos_amount=media_count(raw,"videos"))
    eligibility(row)
    return row


def eligibility(row):
    text, photos, videos = row["text"], row["photos_amount"], row["videos_amount"]
    allowed = None
    if isinstance(text,str) and not text.strip() and photos == videos == 0:
        allowed, reason = False, "REVIEW_RATING_ONLY"
        row["chat_status"] = "CHAT_UNAVAILABLE"
    elif row["seller_reply_present"] is True:
        allowed, reason = False, "seller_reply_exists"
    elif not (isinstance(text,str) and text.strip() or photos or videos):
        reason = "review_content_unknown"
    elif not row["review_id"]:
        reason = "invalid_review_id"
    elif row["seller_reply_present"] is None:
        reason = "comment_check_unavailable"
    elif row.get("create_method_allowed") is False:
        allowed, reason = False, "review_write_access_missing"
    elif row.get("create_method_allowed") is not True:
        reason = "review_permissions_unverified"
    else:
        allowed, reason = True, None
    row.update(can_reply=allowed, cannot_reply_reason=reason)


def check_permission(request):
    data = request("POST", BASE + ROLES)
    roles = data.get("roles") if isinstance(data,dict) else None
    if not isinstance(roles,list) or not all(isinstance(r,dict) and isinstance(r.get("methods"),list) for r in roles):
        raise finance_gate.ProviderResponseInvalid("Invalid Ozon roles")
    return any(COMMENT_CREATE in r["methods"] for r in roles)


def review_info(request, review_id):
    if not valid_id(review_id):
        raise ValueError("Invalid Ozon review ID")
    raw = request("POST", BASE + INFO, body={"review_id":review_id})
    if not isinstance(raw,dict) or raw.get("id") != review_id:
        raise finance_gate.ProviderResponseInvalid("Unexpected Ozon review")
    row = review_row(raw)
    row.update(photos=raw.get("photos"), videos=raw.get("videos"), seller_reply=None,
               create_method_allowed=None)
    try:
        existing = next(seller_comments(request,review_id,row.get("comments_amount")),None)
        row.update(seller_reply=existing,seller_reply_present=existing is not None)
        if not existing and row["cannot_reply_reason"] not in ("REVIEW_RATING_ONLY","review_content_unknown"):
            row["create_method_allowed"] = check_permission(request)
    except READ_ERRORS as exc:
        row.update(error_metadata(exc))
    eligibility(row)
    return row


def publish(request, submit, review_id, text):
    """Run with the owner journal's dispatch fence held. Submit at most once."""
    base = {"review_id": review_id, "comment_id": None, "publication_confirmed": False,
            "publication_status":"not_sent"}
    try:
        review = review_info(request, review_id)
    except READ_ERRORS as error:
        metadata = error_metadata(error)
        return dict(base, operation_status="held", stage="precheck",
                    reason=HTTP_REASON.get(metadata.get("http_status"),"review_check_unavailable"), **metadata)
    if review["can_reply"] is not True:
        existing = review["seller_reply"]
        return dict(base, operation_status="denied" if review["can_reply"] is False else "held",
                    reason=review["cannot_reply_reason"], stage="precheck",
                    existing_comment_id=existing["id"] if existing else None,
                    **{k:review[k] for k in ("http_status","retry_after_seconds","chat_status") if k in review})

    metadata = {}
    try:
        sent = submit()
    except (finance_gate.LocalPreparationError, finance_gate.LocalPreparationTimeout):
        return dict(base, operation_status="held", reason="local_preparation", stage="create")
    except READ_ERRORS as error:
        metadata = error_metadata(error)
        if isinstance(error, finance_gate.GateError) and error.reason in ("busy", "cooldown", "retry_time_unknown"):
            return dict(base, operation_status="held", reason=error.reason, stage="create", **metadata)
        code = metadata.get("http_status")
        if code in REJECTED_HTTP:
            reason = HTTP_REASON.get(code, "provider_rejected")
            return dict(base, operation_status="denied", reason=reason, stage="create", **metadata)
        sent = {}
    if sent.get("operation_status") == "denied":
        return dict(base, operation_status="denied", reason="provider_rejected", stage="create",
                    http_status=sent.get("http_status"))

    payload = sent.get("data")
    candidate = payload.get("comment_id") if isinstance(payload, dict) else None
    comment_id = candidate if valid_id(candidate) else None
    return verify(request,review_id,text,comment_id,metadata)


def verify(request,review_id,text,comment_id=None,metadata=None):
    metadata = dict(metadata or {})
    try:
        comments = seller_comments(request, review_id)
        if comment_id is not None:
            match = next((comment for comment in comments if comment["id"] == comment_id), None)
        else:
            matches = [comment for comment in comments if comment.get("text") == text]
            match = matches[0] if len(matches) == 1 else None
        reason = "comment_not_found" if match is None else None
    except READ_ERRORS as error:
        metadata.update(error_metadata(error))
        match, reason = None, "verification_unavailable"

    if match is None and metadata.get("http_status")==409:
        reason = "provider_conflict"
    if match is not None:
        comment_id = match["id"]
    state = moderation(match) if match else "sent" if comment_id else "unknown"
    published = state == "published"
    if match is not None and not published:
        reason = "comment_rejected" if match.get("is_rejected") is True else "publication_not_confirmed"
    return dict(review_id=review_id, comment_id=comment_id, publication_status=state,
                publication_confirmed=published, comment_verified=match is not None,
                operation_status="accepted" if comment_id else "unknown", stage="verification", reason=reason,
                **metadata)
