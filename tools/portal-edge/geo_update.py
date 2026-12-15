"""Install a verified DB-IP country database without disclosing visitor addresses."""
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.error
import urllib.request

PAGE = "https://db-ip.com/db/download/ip-to-country-lite"
DATA_PREFIX = "https://download.db-ip.com/free/dbip-country-lite-"
DATA_SUFFIX = ".mmdb.gz"
AGENT = "Mozilla/5.0 (compatible; 3DPRINTA-GeoDB/1.0)"
ROOT = Path("/var/lib/3dprinta-waf")
VALIDATOR = "/usr/local/libexec/3dprinta-edge"
MAX_PAGE = 1_000_000
MAX_COMPRESSED = 20_000_000
MAX_DATABASE = 32_000_000


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url, maximum):
    if url != PAGE and not re.fullmatch(re.escape(DATA_PREFIX) + r"\d{4}-\d{2}" + re.escape(DATA_SUFFIX), url):
        raise ValueError("untrusted database address")
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Referer": PAGE})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=45) as response:
        result = response.read(maximum + 1)
    if len(result) > maximum:
        raise ValueError("database download exceeds limit")
    return result


def published(page, now):
    text = page.decode("utf-8", errors="strict")
    pattern = (r"(?s)<dt>\s*Format\s*</dt>\s*<dd>\s*MMDB\s*</dd>"
               r".{0,1200}?<dt>\s*SHA1SUM\s*</dt>\s*<dd[^>]*>\s*([0-9a-f]{40})\s*</dd>"
               r".{0,800}?href=['\"](" + re.escape(DATA_PREFIX) +
               r"(\d{4})-(\d{2})" + re.escape(DATA_SUFFIX) + r")['\"]")
    matches = re.findall(pattern, text)
    if len(matches) != 1:
        raise ValueError("cannot identify official country database")
    sha1, url, year, month = matches[0]
    release = datetime(int(year), int(month), 1, tzinfo=timezone.utc)
    months = (now.year-release.year)*12 + now.month-release.month
    if months not in (0, 1):
        raise ValueError("country database release is stale or in the future")
    return sha1, url, release.strftime("%Y-%m")


def atomic_bytes(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".geo-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name != "nt":
            d = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(d)
            finally:
                os.close(d)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def update(root=ROOT, validator=VALIDATOR, get=fetch, now=None):
    now = now or datetime.now(timezone.utc)
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("database directory unavailable")
    expected, url, release = published(get(PAGE, MAX_PAGE), now)
    database = root / "country.mmdb"
    meta = root / "country.json"
    for target in (database, meta):
        if target.is_symlink():
            raise ValueError("invalid database target")
    if database.is_file() and 1024 <= database.stat().st_size <= MAX_DATABASE:
        current = database.read_bytes()
        if hashlib.sha1(current, usedforsecurity=False).hexdigest() == expected:
            atomic_bytes(meta, json.dumps({"release":release, "checked_at":now.isoformat(),
                "sha256":hashlib.sha256(current).hexdigest()}, separators=(",", ":")).encode())
            return "current"
    compressed = get(url, MAX_COMPRESSED)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        data = stream.read(MAX_DATABASE + 1)
    if not 1024 <= len(data) <= MAX_DATABASE:
        raise ValueError("invalid database size")
    if hashlib.sha1(data, usedforsecurity=False).hexdigest() != expected:
        raise ValueError("database checksum differs from official listing")
    fd, temporary = tempfile.mkstemp(dir=root, prefix=".geo-validate-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        subprocess.run([validator, "--validate-geo", temporary], check=True, timeout=45,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.replace(temporary, database)
        if os.name != "nt":
            directory = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    atomic_bytes(meta, json.dumps({"release":release, "checked_at":now.isoformat(),
                 "sha256":hashlib.sha256(data).hexdigest()}, separators=(",", ":")).encode())
    return "updated"


if __name__ == "__main__":
    try:
        print(json.dumps({"event":"geo_update","status":update()},separators=(",",":")))
    except (ValueError, OSError, EOFError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        print(json.dumps({"event":"geo_update","status":"failed","error":type(exc).__name__},separators=(",",":")))
        raise SystemExit(1)
