"""Pull Slack session credentials out of the Slack desktop app.

One `d` cookie (shared by every signed-in workspace) + one xoxc token per
workspace from localConfig_v2. Writes creds.json (mode 600). Run:

    uv run python -m slackcord.tokens
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from . import leveldb

SLACK_DIR = Path.home() / "Library/Application Support/Slack"
CREDS = Path(__file__).resolve().parent.parent / "creds.json"


def _copy(src: Path) -> Path:
    # Slack holds locks on these, so read a copy
    tmp = Path(tempfile.mkdtemp(prefix="slackcord-"))
    dst = tmp / src.name
    if src.is_dir():
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("LOCK"))
    else:
        shutil.copy2(src, dst)
    return dst


def teams() -> dict[str, dict]:
    db = _copy(SLACK_DIR / "Local Storage/leveldb")
    try:
        found = None
        for key, value in leveldb.latest(db).items():
            if key.endswith(b"localConfig_v2"):
                # Chromium prefixes values: 0x01 latin-1, 0x00 utf-16le
                text = value[1:].decode("latin-1") if value[:1] == b"\x01" else value[1:].decode("utf-16-le")
                found = json.loads(text)
        if not found:
            raise SystemExit("couldn't find localConfig_v2 in Slack's local storage. Is the Slack app signed in?")
        return found["teams"]
    finally:
        shutil.rmtree(db.parent, ignore_errors=True)


def d_cookie() -> str:
    # macOS will pop a keychain prompt the first time; click Allow / Always Allow
    password = subprocess.run(
        ["security", "find-generic-password", "-w", "-s", "Slack Safe Storage"],
        capture_output=True, text=True, check=True,
    ).stdout.strip().encode()
    key = PBKDF2HMAC(hashes.SHA1(), 16, b"saltysalt", 1003).derive(password)

    db = _copy(SLACK_DIR / "Cookies")
    try:
        con = sqlite3.connect(db)
        version = int(con.execute("select value from meta where key='version'").fetchone()[0])
        row = con.execute(
            "select host_key, encrypted_value from cookies where name='d' and host_key like '%slack.com' "
            "order by length(host_key) asc limit 1"
        ).fetchone()
        con.close()
    finally:
        shutil.rmtree(db.parent, ignore_errors=True)
    if not row:
        raise SystemExit("no `d` cookie found. Is the Slack app signed in?")
    host, enc = row
    assert enc[:3] == b"v10", enc[:3]
    dec = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    plain = dec.update(enc[3:]) + dec.finalize()
    plain = plain[: -plain[-1]]  # PKCS7
    if version >= 24:
        # newer Chromium prepends sha256(host_key)
        assert plain[:32] == hashlib.sha256(host.encode()).digest()
        plain = plain[32:]
    return plain.decode()


def main() -> None:
    out = {"d": d_cookie(), "teams": {}}
    for tid, t in teams().items():
        out["teams"][tid] = {"name": t.get("name"), "url": t.get("url"), "token": t["token"]}
    old = os.umask(0o077)
    try:
        CREDS.write_text(json.dumps(out, indent=2))
    finally:
        os.umask(old)
    print(f"wrote {CREDS} with {len(out['teams'])} workspaces:")
    for tid, t in out["teams"].items():
        print(f"  {tid}  {t['name']}  {t['url']}")


if __name__ == "__main__":
    main()
