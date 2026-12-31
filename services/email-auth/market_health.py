"""Authenticated tool observations and credential metadata, without exposing credentials."""

from datetime import datetime, timezone
import market_history
from market_specs import result


COMPOSITE = {"supply_plan", "article_map", "unit_economics", "sales_drop_check", "mcp_health"}


def read(vault, directory, args, names, credentials):
    from functools import lru_cache
    from types import SimpleNamespace

    vault = SimpleNamespace(read=lru_cache(maxsize=32)(vault.read))
    db = market_history.History(directory)
    all_names = sorted(names)
    chosen = [args["tool_name"]] if "tool_name" in args else all_names
    if not set(chosen) <= set(all_names):
        raise ValueError("Unknown report")
    items = []
    now = datetime.now(timezone.utc)
    for name in chosen:
        creds = credentials(vault, name)
        status = (dict(status="ready", last_checked_at=now.isoformat()) if name == "mcp_health"
                  else db.check(creds or None, name))
        if stamp := status.get("last_checked_at"):
            age = max(0, int((now - datetime.fromisoformat(stamp)).total_seconds()))
            status.update(observation_age_seconds=age, observation_stale=age >= 86400)
        items.append(dict(tool=name, category=None, **status))
    tokens = []
    for key, label in {
        "ozon": "Ozon Seller",
        "performance": "Ozon Performance",
    }.items():
        tokens.append(dict(category=label, configured=bool(vault.read(key)),
                           credential_source=key if vault.read(key) else None))
    archive = []
    from market_archive import DATASETS
    import json
    from pathlib import Path

    try:
        updates = json.loads(Path("/run/wbozon-market-updates/status.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        updates = {}

    for dataset in DATASETS:
        name = {"ozon_availability": "ozon_stocks_analytics"}.get(
            dataset, dataset
        )
        account = credentials(vault, name)
        if not account:
            archive.append({"dataset": dataset, "status": "not_configured"})
            continue
        provider = dataset.split("_")[0]
        main = {k: v for k, v in account.items() if k != "category_keys"}
        owner = market_history.scope(provider, main)
        authorized = db.authorized(main, owner)
        coverage = db.coverage(owner, dataset) if authorized else {}
        archive.append(
            dict(
                dataset=dataset,
                days=len(coverage),
                first_day=min(coverage, default=None),
                last_day=max(coverage, default=None),
                **db.check(account, "archive_" + dataset),
            )
        )
    return result(
        items,
        tool_count=len(all_names),
        tokens=tokens,
        archive=archive,
        api_updates={k:v for k,v in updates.items() if k == "ozon_seller"},
        status_basis="last_observed_authorized_call_with_current_credentials",
        changelogs=["https://docs.ozon.ru/api/seller/"],
        data_as_of=market_history.utc(),
        read_only=True,
        untrusted_data=True,
    )
