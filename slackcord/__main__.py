"""uv run python -m slackcord"""

import asyncio
import json
import logging
from pathlib import Path

from .bridge import Bridge

ROOT = Path(__file__).resolve().parent.parent


def config() -> dict:
    path = ROOT / "config.json"
    if not path.exists():
        raise SystemExit("no config.json: copy config.example.json to config.json and fill it in")
    return json.loads(path.read_text())


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("discord").setLevel(logging.WARNING)
    cfg = config()
    creds_path = ROOT / "creds.json"
    if not creds_path.exists():
        raise SystemExit("no creds.json yet: run  uv run python -m slackcord.tokens")
    creds = json.loads(creds_path.read_text())
    guild = int(cfg["discord_guild_id"]) if cfg.get("discord_guild_id") else None
    b = Bridge(creds, guild, ROOT / "slackcord.db", reauth_hint=cfg.get("reauth_hint", ""))
    async with b.client:
        await b.client.start(cfg["discord_token"])


if __name__ == "__main__":
    asyncio.run(main())
