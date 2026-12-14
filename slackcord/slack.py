"""Slack side: web API + realtime socket, authenticated as Vish's own client session."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator

import aiohttp

log = logging.getLogger("slack")
API = "https://slack.com/api/"


class SlackError(Exception):
    """Slack answered and said no. The request definitely did not take effect."""


class SendUnknown(Exception):
    """The request may or may not have gone through (network died mid-send)."""


class Team:
    def __init__(self, team_id: str, name: str, url: str, token: str, session: aiohttp.ClientSession, on_auth_fail=None):
        self.id = team_id
        self.name = name
        self.url = url.rstrip("/")
        self.token = token
        self.http = session
        self.me = ""
        self.users: dict[str, dict] = {}
        self.convs: dict[str, dict] = {}
        self.users_loaded = False
        self.channels_list: list[dict] = []
        self.on_auth_fail = on_auth_fail
        self.dead = False

    # ---------- web API ----------

    async def call(self, method: str, *, send: bool = False, **params: Any) -> dict:
        """POST a Slack method. send=True: never retry after the request has left."""
        data = {"token": self.token}
        for k, v in params.items():
            if v is None:
                continue
            data[k] = json.dumps(v) if isinstance(v, (list, dict)) else str(v)
        for attempt in range(5):
            try:
                async with self.http.post(API + method, data=data, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status == 429:
                        # rate limited: Slack rejected it outright, so retrying is safe even for sends
                        wait = int(r.headers.get("Retry-After", "5"))
                        log.warning("%s rate limited, waiting %ss", method, wait)
                        await asyncio.sleep(wait)
                        continue
                    body = await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if send:
                    raise SendUnknown(f"{method}: {e!r}") from e
                if attempt == 4:
                    raise
                await asyncio.sleep(2**attempt)
                continue
            if not body.get("ok"):
                err = body.get("error")
                if err in ("invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive") and not self.dead:
                    self.dead = True
                    log.error("%s: session expired (%s)", self.name, err)
                    if self.on_auth_fail:
                        asyncio.create_task(self.on_auth_fail(self, err))
                raise SlackError(f"{method}: {err}")
            return body
        raise SlackError(f"{method}: still rate limited")

    async def login(self) -> None:
        self.me = (await self.call("auth.test"))["user_id"]

    async def user(self, uid: str) -> dict:
        if uid not in self.users:
            try:
                self.users[uid] = (await self.call("users.info", user=uid))["user"]
            except SlackError:
                self.users[uid] = {"id": uid, "name": uid, "profile": {}}
        return self.users[uid]

    @staticmethod
    def display(u: dict) -> str:
        p = u.get("profile", {})
        return p.get("display_name") or p.get("real_name") or u.get("real_name") or u.get("name") or u.get("id", "?")

    @staticmethod
    def avatar(u: dict) -> str | None:
        p = u.get("profile", {})
        return p.get("image_192") or p.get("image_72")

    async def conv(self, cid: str) -> dict:
        if cid not in self.convs:
            self.convs[cid] = (await self.call("conversations.info", channel=cid))["channel"]
        return self.convs[cid]

    async def members(self, cid: str) -> list[str]:
        c = await self.conv(cid)
        if c.get("is_im"):
            return [self.me, c["user"]]
        out, cursor = [], None
        while True:
            r = await self.call("conversations.members", channel=cid, limit=1000, cursor=cursor)
            out += r["members"]
            cursor = r.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return out

    async def load_directory(self) -> None:
        """Users + joined channels, for slash-command autocomplete. Slow on big workspaces."""
        try:
            cursor = None
            while True:
                r = await self.call("users.conversations", types="public_channel,private_channel",
                                    exclude_archived="true", limit=200, cursor=cursor)
                self.channels_list += r["channels"]
                cursor = r.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break
            cursor = None
            while True:
                r = await self.call("users.list", limit=200, cursor=cursor)
                for u in r["members"]:
                    if not u.get("deleted"):
                        self.users.setdefault(u["id"], u)
                cursor = r.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break
            self.users_loaded = True
            log.info("%s: directory loaded (%d users, %d channels)", self.name, len(self.users), len(self.channels_list))
        except Exception:
            log.exception("%s: directory load failed", self.name)

    def permalink(self, cid: str, ts: str, thread_ts: str | None = None) -> str:
        link = f"{self.url}/archives/{cid}/p{ts.replace('.', '')}"
        if thread_ts and thread_ts != ts:
            link += f"?thread_ts={thread_ts}&cid={cid}"
        return link

    # ---------- files ----------

    async def download(self, url: str) -> bytes:
        async with self.http.get(url, headers={"Authorization": f"Bearer {self.token}"}) as r:
            r.raise_for_status()
            return await r.read()

    async def upload(self, cid: str, files: list[tuple[str, bytes]], *, thread_ts: str | None, comment: str | None) -> list[str]:
        """New-style upload: get URL, push bytes, complete. Returns Slack file ids.

        Only the final complete call shares into the channel; failures before it leave nothing visible.
        """
        ids = []
        for name, data in files:
            r = await self.call("files.getUploadURLExternal", filename=name, length=len(data))
            async with self.http.post(r["upload_url"], data=data) as up:
                up.raise_for_status()
            ids.append({"id": r["file_id"], "title": name})
        await self.call("files.completeUploadExternal", send=True, files=ids, channel_id=cid,
                        thread_ts=thread_ts, initial_comment=comment)
        return [f["id"] for f in ids]

    # ---------- realtime ----------

    async def events(self) -> AsyncIterator[dict]:
        """Yield RTM events forever, reconnecting. Yields {'type': '_reconnected'} after each reconnect."""
        first = True
        backoff = 1
        while True:
            try:
                r = await self.call("rtm.connect")
                async with self.http.ws_connect(r["url"], heartbeat=30) as ws:
                    backoff = 1
                    log.info("%s: realtime connected", self.name)
                    if not first:
                        yield {"type": "_reconnected"}
                    first = False
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        ev = json.loads(msg.data)
                        if ev.get("type") == "goodbye":
                            break
                        yield ev
            except SlackError as e:
                if self.dead:
                    return
                log.warning("%s: %s", self.name, e)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("%s: realtime dropped (%r)", self.name, e)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


def now_ts() -> str:
    return f"{time.time():.6f}"
