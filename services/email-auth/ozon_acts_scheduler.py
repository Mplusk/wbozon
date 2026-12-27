"""Wake the durable acceptance queue through the authenticated local bridge."""
import http.client
import json
import os
from pathlib import Path
import re


def main():
    directory = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if not directory or not Path(directory).is_absolute():
        raise ValueError("Bridge credential is unavailable")
    token = (Path(directory) / "bridge-token").read_text(encoding="utf-8").strip()
    host = os.environ.get("OZON_ACTS_PORTAL_HOST", "")
    port = os.environ.get("OZON_ACTS_PORTAL_PORT", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Bridge credential is unavailable")
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("Invalid local portal configuration")
    request = json.dumps({"operation": "ozon_acts_tick", "arguments": {}})
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=8)
    try:
        connection.request("POST", "/api/read", request, {
            "Host": host, "Content-Type": "application/json", "Authorization": "Bearer " + token})
        response = connection.getresponse()
        raw = response.read(4097)
        if response.status != 200 or len(raw) > 4096:
            raise RuntimeError("Local acceptance scheduler unavailable")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("status") not in ("idle", "scheduled", "not_configured"):
            raise ValueError("Invalid local scheduler response")
    finally:
        connection.close()


if __name__ == "__main__":
    main()
