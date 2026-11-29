"""Provision the 3dprinta selection reader in its existing n8n project."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys


WORKFLOW = "zWAbNcKhgzOX2PZq"
PROJECT = "Z7rmhEV6TsHAcupb"
CREDENTIAL = "cfModelReaderV01"
NAME = "3dprinta - selected model IDs"
FOLDER = Path("/etc/3dprinta-model-reader")
PENDING = FOLDER / ".pending"


def query(sql):
    command = ["docker", "exec", "n8n-postgres-1", "psql", "-X", "-U", "n8n",
               "-d", "n8n", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql]
    return subprocess.check_output(command, timeout=20, text=True).strip()


def verify_directory():
    FOLDER.mkdir(mode=0o755, exist_ok=True)
    info = FOLDER.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise ValueError("Unexpected reader directory")


def credential_state():
    return query(f"""SELECT c.type, c.name, s."projectId", s.role, c."isGlobal"
                     FROM credentials_entity c LEFT JOIN shared_credentials s
                       ON c.id = s."credentialsId" WHERE c.id='{CREDENTIAL}'""")


def provision():
    if os.geteuid() != 0 or query(
        f"""SELECT "projectId" FROM shared_workflow WHERE "workflowId"='{WORKFLOW}'
               AND role='workflow:owner'"""
    ) != PROJECT:
        raise ValueError("Workflow owner differs")
    verify_directory()
    directory = os.open(FOLDER, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        digest_path = FOLDER / "token.sha256"
        expected = f"httpHeaderAuth|{NAME}|{PROJECT}|credential:owner|f"
        current = credential_state()
        if current and current != expected:
            raise ValueError("Credential ID already in use")
        if digest_path.exists():
            info = digest_path.lstat()
            if current != expected or not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size != 64:
                raise ValueError("Check existing reader installation")
            if not PENDING.exists():
                return
        if not PENDING.exists():
            if current:
                raise ValueError("Existing credential has no matching install record")
            with os.fdopen(os.open(PENDING, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as target:
                target.write(secrets.token_urlsafe(32))
                target.flush()
                os.fsync(target.fileno())
            os.fsync(directory)
        info = PENDING.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("Unexpected pending record")
        token = PENDING.read_text("ascii")
        if len(token) != 43 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in token):
            raise ValueError("Invalid pending record")
        digest = hashlib.sha256(token.encode("ascii")).hexdigest().encode("ascii")
        if digest_path.exists():
            if digest_path.read_bytes() != digest:
                raise ValueError("Published reader differs from pending operation")
            PENDING.unlink()
            os.fsync(directory)
            return
        if not current:
            data = [{"id": CREDENTIAL, "name": NAME, "type": "httpHeaderAuth",
                     "data": {"name": "Authorization", "value": "Bearer " + token,
                              "allowedHttpRequestDomains": "domains", "allowedDomains": "3dprinta.shop"}}]
            args = ["docker", "exec", "-i", "-u", "node", "n8n-n8n-1", "n8n",
                    "import:credentials", "--input=/dev/stdin", "--projectId=" + PROJECT]
            subprocess.run(args, input=json.dumps(data).encode(), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=60)
        if credential_state() != expected:
            raise ValueError("Imported credential owner or type differs")
        pending_hash = FOLDER / ".digest-pending"
        if pending_hash.exists():
            pending_hash.unlink()
        with pending_hash.open("xb") as target:
            target.write(digest)
            os.fchmod(target.fileno(), 0o644)
            target.flush()
            os.fsync(target.fileno())
        pending_hash.rename(digest_path)
        os.fsync(directory)
        PENDING.unlink()
        os.fsync(directory)
    finally:
        os.close(directory)


if __name__ == "__main__":
    try:
        provision()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
    print("Dedicated model reader credential verified")
