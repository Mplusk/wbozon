"""Aggregate only fixed, non-identifying WAF event fields."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import geo_update
from watch import EDGE_EVENT

ROOT = Path("/var/lib/3dprinta-waf")
POLICY = ROOT / "crs-profiles.json"
PROFILES = ("web", "login", "catalog", "search", "save", "file", "api", "mcp")
MAX_EVENTS = 50_000
MAX_BYTES = 24_000_000


def state(path=POLICY):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        profiles = data["profiles"]
        if (not isinstance(profiles, list) or len(profiles) > len(PROFILES) or
                len(set(profiles)) != len(profiles) or any(p not in PROFILES for p in profiles)):
            raise ValueError()
        changed = data.get("changed_at")
        if changed is not None:
            datetime.fromisoformat(changed)
        return {"profiles": profiles, "changed_at": changed}
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return {"profiles": [], "changed_at": None}


def summarise(records, now, *, truncated=False):
    cutoff = now - timedelta(hours=24)
    history = now - timedelta(days=7)
    recent, countries, actions, rules = Counter(), Counter(), Counter(), Counter()
    profiles = defaultdict(lambda: {"count":0, "matched":0, "errors":0, "days":set(),
                                  "first":None, "last":None})
    latest_geo = None
    accepted = 0
    for raw in records:
        try:
            event = json.loads(raw)
            stamp = datetime.fromtimestamp(int(event["__REALTIME_TIMESTAMP"])/1_000_000, timezone.utc)
            text = event["MESSAGE"].encode("utf-8")
            match = EDGE_EVENT.search(text)
            if not match or not history <= stamp <= now + timedelta(minutes=5):
                continue
            profile = match.group("profile").decode() or "unknown"
            status = int(match.group("status"))
            matched = match.group("matched") == b"true"
            failure = match.group("failure") == b"true"
            country = (match.group("country") or b"ZZ").decode()
            decision = (match.group("decision") or b"legacy").decode()
            geo = match.group("geo_db")
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError, OSError):
            continue
        accepted += 1
        if geo is not None and stamp >= cutoff and (latest_geo is None or stamp > latest_geo[0]):
            latest_geo = (stamp, geo.decode())
        if stamp >= cutoff:
            recent["total"] += 1
            recent["matches"] += matched
            recent["errors"] += failure or status >= 500
            countries[country] += 1
            actions[decision] += 1
            if matched:
                rules[match.group("rule").decode()] += 1
        # Count every observed match and inspection/server failure, including
        # unsuccessful responses. Only successful traffic supplies the sample.
        # Geo blocks and quota refusals cannot establish ordinary use works.
        if (profile in PROFILES and decision in ("allow", "observe", "failure") and
                match.group("mode") == b"observe"):
            row = profiles[profile]
            row["matched"] += matched
            row["errors"] += failure or status >= 500
            if 200 <= status < 400:
                row["count"] += 1
                row["days"].add(stamp.date().isoformat())
                row["first"] = min(row["first"], stamp) if row["first"] else stamp
                row["last"] = max(row["last"], stamp) if row["last"] else stamp
    ready = {}
    for name, row in profiles.items():
        ready[name] = {"count":row["count"], "matched":row["matched"], "errors":row["errors"],
                       "days":len(row["days"]), "first":row["first"].isoformat() if row["first"] else None,
                       "last":row["last"].isoformat() if row["last"] else None}
    return {
        "version":1, "generated_at":now.isoformat(), "window_hours":24,
        "traffic":dict(recent), "decisions":dict(actions), "countries":dict(countries),
        "rules":dict(rules.most_common(20)), "observation":ready,
        "geo_runtime":latest_geo[1] if latest_geo else "unknown",
        "log_truncated":bool(truncated), "events_7d":accepted,
    }


def journal(now):
    cmd = ["/usr/bin/journalctl", "-u", "portal-edge.service", "--since",
           (now-timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S UTC"),
           "--lines", str(MAX_EVENTS+1), "--no-pager", "-o", "json"]
    result = subprocess.run(cmd, capture_output=True, timeout=35, check=True)
    if len(result.stdout)>MAX_BYTES:
        raise ValueError("journal size exceeds monitoring limit")
    lines = result.stdout.splitlines()
    return lines[-MAX_EVENTS:], len(lines)>MAX_EVENTS


def generate(root=ROOT, now=None):
    root=Path(root)
    now=now or datetime.now(timezone.utc)
    records,truncated=journal(now)
    summary=summarise(records,now,truncated=truncated)
    summary["policy"]=state(root/"crs-profiles.json")
    try:
        info=json.loads((root/"country.json").read_text(encoding="utf-8"))
        release=info["release"]
        parsed=datetime.strptime(release,"%Y-%m").replace(tzinfo=timezone.utc)
        age=(now.year-parsed.year)*12+now.month-parsed.month
        if age not in (0,1) or not (root/"country.mmdb").is_file():
            raise ValueError()
        summary["geo"]={"status":"available","release":release}
    except (OSError,ValueError,TypeError,KeyError):
        summary["geo"]={"status":"unavailable","release":None}
    geo_update.atomic_bytes(root/"summary.json",json.dumps(summary,ensure_ascii=False,separators=(",",":")).encode())
    return summary


def advance(summary, root=ROOT, now=None):
    """Enable at most one quiet, well-sampled profile every 24 hours."""
    root=Path(root)
    now=now or datetime.now(timezone.utc)
    if (summary.get("log_truncated") or summary.get("geo_runtime") != "ready" or
            summary.get("geo", {}).get("status") != "available"):
        return None
    current=state(root/"crs-profiles.json")
    if current["changed_at"]:
        try:
            if now-datetime.fromisoformat(current["changed_at"]) < timedelta(hours=24):
                return None
        except (TypeError,ValueError):
            return None
    for name in PROFILES:
        if name in current["profiles"]:
            continue
        candidate=summary["observation"].get(name,{})
        try:
            first=datetime.fromisoformat(candidate["first"])
            last=datetime.fromisoformat(candidate["last"])
            ready=(now-first >= timedelta(hours=72) and now-last < timedelta(hours=24)
                   and candidate["count"] >= 30 and candidate["days"] >= 3
                   and candidate["matched"] == 0 and candidate["errors"] == 0)
        except (KeyError,TypeError,ValueError):
            ready=False
        if ready:
            next_state={"profiles":current["profiles"]+[name],"changed_at":now.isoformat()}
            geo_update.atomic_bytes(root/"crs-profiles.json",json.dumps(next_state,separators=(",",":")).encode())
            return name
    return None


if __name__ == "__main__":
    try:
        result=generate()
        changed=advance(result)
        if changed:
            result=generate()
        print(json.dumps({"event":"waf_dashboard","status":"ok","advanced":changed},
                         separators=(",",":")))
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        print(json.dumps({"event":"waf_dashboard","status":"failed","error":type(exc).__name__},
                         separators=(",",":")))
        sys.exit(1)
