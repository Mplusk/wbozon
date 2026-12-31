"""Resume supply composition scans with a separate cursor for the list and each supply."""

import time
import urllib.error
import finance_gate
import ozon_expansion
from market_specs import result


def _filters(args):
    return {
        k: v
        for k, v in args.items()
        if k in ("date_from", "date_to", "states", "warehouse_id")
    }


def report(name, args, wire):
    article = args["article"]
    filters = _filters(args)
    key = [name, article, filters]
    with wire.progress("article-supplies-v2", key) as (saved, save):
        empty = {
            "list_cursor": None,
            "last_page": False,
            "supplies": [],
            "queue": [],
            "seen": [],
            "item_cursor": None,
            "parts": [],
            "seen_items": [],
        }
        state = saved or empty
        delays = []
        def fetch(call, *params, **options):
            try:
                return call(*params, **options)
            except finance_gate.GateError as exc:
                delays.append({"status": exc.reason, "retry_after_seconds": exc.retry_after_seconds})
            except urllib.error.HTTPError as exc:
                if exc.code != 429:
                    raise
                delay = getattr(exc, "retry_after_seconds", None)
                if delay is None:
                    delay, _ = finance_gate.parse_retry_after(exc.headers)
                delays.append({"status": "method_cooldown", "http_status": 429,
                               "retry_after_seconds": delay if delay is not None else 60})
                exc.close()
            except (TimeoutError, urllib.error.URLError):
                delays.append({"status": "provider_read_incomplete"})
            return None
        for _ in range(12):
            if time.monotonic() + 2 >= wire.deadline:
                break
            if state["queue"]:
                parent = state["queue"][0]
                q = {"article": article, "limit": 100}
                marker = state["item_cursor"]
                q.update({k: parent[k] for k in ("supply_id", "order_id", "bundle_id")})
                if marker:
                    q["cursor"] = marker
                page = fetch(ozon_expansion._items, q, wire)
                if page is None:
                    break
                state["parts"].extend(page["items"])
                marker = page["next_cursor"]
                if marker is not None:
                    if marker in state["seen_items"]:
                        return result(state["supplies"], complete=False, status="nonadvancing_items")
                    state["seen_items"].append(marker)
                    state["item_cursor"] = marker
                else:
                    parts = state["parts"]
                    if parts:
                        qty = [r.get("declared_quantity") for r in parts]
                        accepted = [
                            r.get("approved_quantity")
                            for r in page.get("acts", [])
                            if r.get("article") == article
                        ]
                        if not page.get("agreement_completed") or page.get("issues"):
                            accepted = []
                        total = (
                            lambda xs: sum(xs)
                            if xs and all(type(x) is int and x >= 0 for x in xs)
                            else None
                        )
                        state["supplies"].append(
                            dict(
                                parent,
                                article=article,
                                declared_units=total(qty),
                                accepted_units=total(accepted),
                                acceptance_status=page.get(
                                    "acceptance_status",
                                    "reported" if total(accepted) is not None else "unknown",
                                ),
                            )
                        )
                    state["queue"].pop(0)
                    state["scanned"] = state.get("scanned", 0) + 1
                    state.update(parts=[], item_cursor=None, seen_items=[])
            elif not state["last_page"]:
                q = dict(key[2], limit=5)
                marker = state["list_cursor"]
                if marker is not None:
                    q["cursor"] = marker
                page = fetch(ozon_expansion._orders, q, wire)
                if page is None:
                    break
                if page.get("status") == "pending" and not page.get("next_cursor"):
                    break
                if page.get("issues") and not page.get("next_cursor"):
                    return result(state["supplies"], complete=False, issues=page["issues"])
                for parent in page["items"]:
                    state["queue"].extend(
                        dict(
                            order_id=parent["order_id"], **{k: s[k] for k in ("bundle_id", "supply_id")}
                        )
                        for s in parent.get("supplies") or []
                        if s.get("bundle_id")
                    )
                marker = page["next_cursor"]
                if marker is not None and marker in state["seen"]:
                    return result(state["supplies"], complete=False, status="nonadvancing_list")
                state["last_page"] = marker is None
                if marker is not None:
                    state["seen"].append(marker)
                state["list_cursor"] = marker
            else:
                break
            if len(state["supplies"]) > 5000:
                return result([], complete=False, status="narrow_period")
            save(state, 1800 if state["last_page"] and not state["queue"] else 7 * 86400)
        done = state["last_page"] and not state["queue"]
        selected = state["supplies"]
        offset, limit = args.get("offset", 0), args.get("limit", 100)
        more = offset + limit < len(selected)
        return result(
            selected[offset : offset + limit], offset + limit if more else None,
            complete=done and not more, status="ready" if done else "pending",
            scanned_supplies=state.get("scanned"), matched_supplies=len(selected),
            composition_complete=done, warehouses_checked=True, pending_sources=delays,
            refresh_status="ready" if done else "initial_scan",
            refresh_matched_supplies=len(selected), resume="repeat_same_arguments",
            period=filters, article=article, quantity_unit="pcs",
        )
