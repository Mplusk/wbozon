"""Read marketplace cards into the calculator's owner-reviewed inbox."""

from datetime import datetime, timezone
from collections import defaultdict
from decimal import Decimal
import hashlib
import json
import threading
import time
import urllib.error

import cost_catalog as catalog
import finance_gate
from market_specs import MOSCOW

MARKETS = {"ozon": "ozon_products"}
MAX_PAGES = 180
DIMENSION_FIELDS = ("length_cm", "width_cm", "height_cm", "weight_g")


def _measurement(raw, scale=1):
    try:
        value = Decimal(str(raw)) * scale
        if not value.is_finite() or not Decimal("0.000001") <= value <= Decimal("1000000000000"):
            return None
    except (ArithmeticError, ValueError, TypeError):
        return None
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _record(market, row):
    if market not in MARKETS:
        raise ValueError("Unsupported catalog")
    code = row.get("offer_id")
    ids = list(dict.fromkeys(str(i) for i in (row.get("sku_candidates") or []) if i))
    name = row.get("name") or row.get("catalog_name")
    photos = row.get("images") or []
    dimensions = {}
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Missing catalog article")
    code = code.strip()
    images = []
    for url in photos[:10]:
        try:
            images.append(catalog._photo(url))
        except (ValueError, TypeError):
            pass
    links = [catalog._link({"marketplace": market, "code": code, "marketplace_id": i}) for i in (ids or [None])]
    return dict(code=code, name=(name or code)[:200], photos=images, dimensions=dimensions, links=links,
                archived=row.get("is_archived") is True)


def _merge_variant(cards, card):
    code = card["code"]
    existing = cards.get(code)
    if not existing:
        cards[code] = card
        return
    links = {catalog._json(link): link for link in existing["links"] + card["links"]}
    existing["links"] = [links[key] for key in sorted(links) if links[key]["marketplace_id"]] or [links[min(links)]]
    existing["photos"] = sorted(set(existing["photos"] + card["photos"]))[:10]
    if existing["name"] != card["name"]:
        existing["name"] = code
    if existing["dimensions"] != card["dimensions"]:
        existing["dimensions"] = {}
    existing["archived"] = existing["archived"] and card["archived"]


def _suggest(card, products):
    query = card["code"]
    exact = [p for p in products if p["article"] == query or
             any(link["code"] == query for link in p["links"] if link["marketplace"] == "ozon")]
    if len(exact) == 1:
        return exact[0]["article"], "exact_article"
    if len(exact) > 1:
        return None, "conflicting_articles"
    return None, "no_unique_match"


def normalize_ozon_dimensions(raw):
    length = {"mm": Decimal("0.1"), "cm": 1, "m": 100}.get(str(raw.get("dimension_unit")).lower())
    mass = {"mg": Decimal("0.001"), "g": 1, "kg": 1000}.get(str(raw.get("weight_unit")).lower())
    result = {}
    if length:
        result.update(length_cm=_measurement(raw.get("length") or raw.get("depth"), length),
                      width_cm=_measurement(raw.get("width"), length),
                      height_cm=_measurement(raw.get("height"), length))
    if mass:
        result["weight_g"] = _measurement(raw.get("weight"), mass)
    return {key: value for key, value in result.items() if value is not None}


def _catalog_state(conn):
    products = [catalog.visible_product(json.loads(row["data"])) for row in conn.execute("SELECT data FROM cost_products")]
    bound = {link["code"] for product in products for link in product["links"] if link["marketplace"] == "ozon"}
    for row in conn.execute("SELECT data FROM cost_inbox WHERE status IN ('ignore','reject')"):
        offer = json.loads(row["data"])
        if offer["kind"] == "new":
            bound.update(p["code"] for p in offer["product"]["links"] if p["marketplace"] == "ozon")
    return products, bound


def _proposal(card, products):
    target, reason = _suggest(card, products)
    if reason == "no_unique_match":
        target, reason = card["code"], "create_article"
    return dict(marketplace="ozon", marketplaces=["ozon"], kind="new", suggested_article=target,
                product=card, fields={}, basis=reason)


def pending(conn):
    """Use the same projection for the page, search, MCP pagination and form submissions."""
    products, seen = _catalog_state(conn)
    cards, offers = {}, {}
    for row in conn.execute("SELECT id,at,data FROM cost_inbox WHERE status='pending' AND market='ozon' ORDER BY id DESC"):
        item = json.loads(row["data"])
        if item["kind"] != "new":
            continue
        # Old proposals sometimes combined unrelated variants from several catalogs.
        card = item.get("marketplace_products", {}).get("ozon", item["product"])
        card = catalog.visible_product(card)
        code = card["code"]
        card["links"] = [link for link in card["links"] if link["marketplace"] == "ozon" and link["code"] == code]
        if code in seen or card.get("archived") or not card["links"]:
            continue
        _merge_variant(cards, card)
        offers.setdefault(code, (row, item))
    for code, card in cards.items():
        row, item = offers[code]
        proposal = _proposal(card, products)
        if proposal["basis"] == "exact_article" and (item.get("basis") != "exact_article" or
                item.get("suggested_article") != proposal["suggested_article"]):
            proposal.update(basis="conflicting_articles", suggested_article=None)
        yield dict(proposal, id=row["id"], observed_at=row["at"], status="pending")


def _reconcile_new(conn):
    products, bound = _catalog_state(conn)
    old = {row["fingerprint"]: row["id"] for row in conn.execute(
        "SELECT id,fingerprint FROM cost_inbox WHERE status='pending'")}
    count = 0
    for code, raw in conn.execute("SELECT code,data FROM cost_market_snapshots WHERE market='ozon' ORDER BY code"):
        card = json.loads(raw)
        if code in bound or card["archived"]:
            continue
        key = hashlib.sha256(catalog._json(["calculator-new", [("ozon", code)]]).encode()).hexdigest()
        data = catalog._json(_proposal(card, products))
        if key in old:
            conn.execute("UPDATE cost_inbox SET data=? WHERE id=?", (data, old.pop(key)))
        else:
            count += conn.execute("""INSERT INTO cost_inbox(fingerprint,market,status,at,data)
                VALUES(?,'ozon','pending',?,?) ON CONFLICT(fingerprint) DO UPDATE SET
                data=excluded.data,at=excluded.at,status='pending' WHERE cost_inbox.status='superseded'""",
                (key, datetime.now(timezone.utc).isoformat(), data)).rowcount
    conn.executemany("UPDATE cost_inbox SET status='superseded' WHERE id=?", ((ident,) for ident in old.values()))
    return {"ozon": count}


def publish(store, conn, market, records, *, reconcile=True):
    if market not in MARKETS:
        raise ValueError("Unsupported catalog")
    conn.execute("DELETE FROM cost_market_snapshots WHERE market=?", (market,))
    conn.executemany("INSERT INTO cost_market_snapshots VALUES(?,?,?)",
                     ((market, code, catalog._json(card)) for code, card in records.items()))
    return {"new": _reconcile_new(conn)[market] if reconcile else 0}


def apply(store, ids, action, article=None, actor="owner"):
    if action not in ("accept", "reject", "ignore") or not ids or len(ids) > 100 or (article and len(ids) != 1):
        raise catalog.CatalogError("Выберите предложения и действие.")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        offers = {item["id"]: item for item in pending(conn)}
        for ident in set(ids):
            offer = offers.get(ident)
            if not offer:
                continue
            remote = offer["product"]
            if action == "accept" and offer["basis"] == "conflicting_articles" and not article:
                raise catalog.CatalogError("Для этого предложения укажите внутренний артикул вручную.")
            target = article or offer["suggested_article"] or remote["code"]
            if action == "accept":
                existing = conn.execute("SELECT data,revision FROM cost_products WHERE article=?", (target,)).fetchone()
                current = catalog.visible_product(json.loads(existing["data"])) if existing else {
                    "article": target, "status": "draft", "name": remote["name"], "photos": remote["photos"], "links": []}
                current["links"].extend(remote["links"])
                store._save_product(conn, current, catalog.today(), actor, existing["revision"] if existing else 0)
            conn.execute("UPDATE cost_inbox SET status=? WHERE id=?", (action, ident))
            store.audit(conn, actor, "inbox", str(ident), action, {"target": target})


def runs(store, limit=40):
    with store.connect() as conn:
        rows = conn.execute("SELECT id,day,at,trigger,status,data FROM cost_sync ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    result = []
    public = {"pages", "scanned", "error", "counts", "state", "catalog_dimensions_status",
              "catalog_dimensions_error", "catalog_products_with_dimensions"}
    for row in rows:
        payload = json.loads(row["data"])
        result.append(dict(id=row["id"], day=row["day"], started_at=row["at"], finished_at=payload.get("finished_at"),
                           trigger=row["trigger"], status=row["status"],
                           marketplaces={market: {key: value for key, value in state.items() if key in public}
                                         for market, state in payload.get("marketplaces", {}).items() if market in MARKETS}))
    return result


def sync_summary(store):
    recent = runs(store, 5)
    return dict(recent[0] if recent else {"status": "waiting_for_first_sync"},
                time_zone="Europe/Moscow", recent_runs=recent)


def _page(portal, market, state):
    from expansion_gateway import credentials
    operation = MARKETS[market]
    creds = credentials(portal.vault, operation)
    if not creds:
        return None, None, "not_configured"
    params = {"limit": 50}
    params["include_identity"] = True
    if state["cursor"]:
        params["last_id"] = state["cursor"]
    result = portal.read_gateway(operation, params, creds)
    if not isinstance(result.get("items"), list):
        return None, None, result.get("status") or "provider_response_invalid"
    following = result.get("next_cursor")
    if not following and not result.get("complete"):
        return None, None, "catalog_not_exhausted"
    if following and (following in state["cursors"] or state["pages"] >= MAX_PAGES):
        return None, None, "catalog_pagination_incomplete"
    return result["items"], following, None


def _catalog_dimensions(portal, creds, state):
    """Fetch the declared package attributes separately from Ozon's discrepancy report."""
    if state.get("catalog_dimensions_status") in ("ready", "partial"):
        return None
    codes = sorted(state["cards"])
    offset = state.get("catalog_dimensions_offset", 0)
    batch = codes[offset:offset + 50]
    if batch:
        try:
            response = portal.read_gateway("market_api_read", {
                "operation_id": "ozon_product_attributes",
                "input": {"body": {"filter": {"offer_id": batch, "visibility": "ALL"}, "limit": len(batch)}},
            }, creds)
            rows = (response.get("data") or {}).get("result")
            if response.get("http_status") != 200 or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Unexpected Ozon product attributes")
        except urllib.error.HTTPError as exc:
            error = f"http_{exc.code}"
            delay = finance_gate.parse_retry_after(exc.headers)[0] or 60
            exc.close()
        except finance_gate.GateError as exc:
            error, delay = exc.reason, exc.retry_after_seconds or 60
        except (OSError, TypeError, ValueError):
            error, delay = "catalog_dimensions_unavailable", 60
        else:
            error, delay = None, None
            attributes = defaultdict(list)
            for row in rows:
                code = row.get("offer_id")
                if isinstance(code, str) and code in batch:
                    attributes[code].append(normalize_ozon_dimensions(row))
            for code, choices in attributes.items():
                if len(choices) == 1:
                    state["cards"][code]["dimensions"] = choices[0]
        if error:
            state["catalog_dimensions_error"] = error
            state["catalog_dimensions_attempts"] = state.get("catalog_dimensions_attempts", 0) + 1
            if error not in ("http_401", "http_403", "http_404") and state["catalog_dimensions_attempts"] < 3:
                state["catalog_dimensions_status"] = "pending"
                return delay
        state["catalog_dimensions_offset"] = offset + len(batch)
        state["catalog_dimensions_attempts"] = 0
        if state["catalog_dimensions_offset"] < len(codes):
            state["catalog_dimensions_status"] = "pending"
            return 1
    count = sum(all(key in card["dimensions"] for key in DIMENSION_FIELDS) for card in state["cards"].values())
    state["catalog_products_with_dimensions"] = count
    state["catalog_dimensions_status"] = "ready" if count == len(codes) else "partial"
    if count == len(codes):
        state.pop("catalog_dimensions_error", None)
    return None


def _worker(portal, store, run_id, payload):
    for market, state in payload["marketplaces"].items():
        if state.get("state") in ("ready", "failed"):
            continue
        if state.get("retry_at", 0) > time.time():
            continue
        error, resume = None, None
        wait = 0
        try:
            if not state.get("catalog_complete"):
                rows, following, error = _page(portal, market, state)
                if rows is not None:
                    for card in [_record(market, row) for row in rows]:
                        _merge_variant(state["cards"], card)
                    state.update(pages=state["pages"] + 1, cursor=following, catalog_complete=following is None)
                    if following:
                        state["cursors"].append(following)
            if not error and state.get("catalog_complete") and market == "ozon":
                from expansion_gateway import credentials
                resume = _catalog_dimensions(portal, credentials(portal.vault, "ozon_products"), state)
        except urllib.error.HTTPError as exc:
            error = f"http_{exc.code}"
            wait = finance_gate.parse_retry_after(exc.headers)[0] or 60
            exc.close()
        except finance_gate.GateError as exc:
            error, wait = exc.reason, exc.retry_after_seconds or 60
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            error, wait = "catalog_read_incomplete", 60
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if error:
                attempts = state.get("attempts", 0) + 1
                state.update(error=error, attempts=attempts, retry_at=time.time() + wait,
                             state="failed" if not wait or attempts >= 4 else "pending")
            else:
                state.update(scanned=len(state["cards"]), attempts=0, error=None, retry_at=time.time() + resume if resume else 0)
                if state.get("catalog_complete") and resume is None:
                    state.update(state="ready", counts=publish(store, conn, market, state["cards"], reconcile=False), cards={})
            conn.execute("UPDATE cost_sync SET data=? WHERE id=?", (catalog._json(payload), run_id))
    states = {entry["state"] for entry in payload["marketplaces"].values()}
    payload["lease"] = 0
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        status = "pending"
        if "pending" not in states:
            counts = _reconcile_new(conn)
            incomplete = "failed" in states
            for market, state in payload["marketplaces"].items():
                if state["state"] == "ready":
                    state["counts"]["new"] = counts[market]
                incomplete |= state.get("catalog_dimensions_status") == "partial"
            status = "partial" if incomplete else "ready"
            payload["finished_at"] = datetime.now(MOSCOW).isoformat()
        conn.execute("UPDATE cost_sync SET status=?,data=? WHERE id=?", (status, catalog._json(payload), run_id))


def kick(portal, *, manual=False, scheduled=False):
    path = catalog.database_path(portal.vault.path)
    if not (manual or scheduled or catalog.Store.exists(path)):
        return
    now = datetime.now(MOSCOW)
    store = catalog.Store(path)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM cost_sync WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if row:
            payload = json.loads(row["data"])
            if payload.get("lease", 0) > time.time():
                return row["id"]
            run_id = row["id"]
        else:
            if not manual and (not scheduled or conn.execute(
                    "SELECT 1 FROM cost_sync WHERE day=? AND trigger='nightly'", (now.date().isoformat(),)).fetchone()):
                return
            payload = {"marketplaces": {market: dict(state="pending", pages=0, scanned=0,
                                                     cursor=None, cursors=[], cards={}) for market in MARKETS}}
            run_id = conn.execute("INSERT INTO cost_sync(day,at,trigger,status,data) VALUES(?,?,?,?,?)",
                                  (now.date().isoformat(), now.isoformat(), "manual" if manual else "nightly",
                                   "pending", catalog._json(payload))).lastrowid
        payload["marketplaces"] = {m: state for m, state in payload["marketplaces"].items() if m in MARKETS}
        pending = [p for p in payload["marketplaces"].values() if p["state"] == "pending"]
        if pending and not any(p.get("retry_at", 0) <= time.time() for p in pending):
            return run_id
        payload["lease"] = time.time() + 300
        conn.execute("UPDATE cost_sync SET data=? WHERE id=?", (catalog._json(payload), run_id))
    threading.Thread(target=_worker, args=(portal, store, run_id, payload), name="cost-catalog-sync", daemon=True).start()
    return run_id
