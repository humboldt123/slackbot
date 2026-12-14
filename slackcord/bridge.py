"""The bridge: Slack events -> Discord webhooks, Vish's Discord messages -> Slack as him."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
from collections import defaultdict
from pathlib import Path

import aiohttp
import discord
import emoji
from discord import app_commands

from .fmt import (Untranslatable, blocks_plain, discord_to_slack, emoji_char, quote_block, rich_to_discord,
                  slack_to_discord, to_mrkdwn)
from .slack import SendUnknown, SlackError, Team
from .store import Store

log = logging.getLogger("bridge")

LIVE_SUBTYPES = {None, "file_share", "thread_broadcast", "bot_message", "me_message", "huddle_thread"}
TONES = {"light_skin_tone": 2, "medium-light_skin_tone": 3, "medium_skin_tone": 4,
         "medium-dark_skin_tone": 5, "dark_skin_tone": 6}
BACKFILL = 15


def chan_name(s: str) -> str:
    return re.sub(r"[^\w-]+", "-", s.lower()).strip("-")[:90] or "slack"


def split2000(s: str) -> list[str]:
    out = []
    while len(s) > 2000:
        cut = s.rfind("\n", 0, 2000)
        cut = cut if cut > 1000 else 2000
        out.append(s[:cut])
        s = s[cut:].lstrip("\n")
    return out + [s]


class Bridge:
    def __init__(self, creds: dict, guild_id: int | None, db: Path, reauth_hint: str = ""):
        intents = discord.Intents.default()
        intents.message_content = True
        self.client = discord.Client(intents=intents)
        self.tree = app_commands.CommandTree(self.client)
        self.store = Store(db)
        self.creds = creds
        self.guild_id = guild_id
        self.reauth_hint = reauth_hint  # from config.json, so no hostnames live in the code
        self.guild: discord.Guild | None = None
        self.owner_id = 0
        self.teams: dict[str, Team] = {}
        self.started = False
        self.sent: set[tuple] = set()  # (team, ch, ts) the bridge itself posted to Slack
        self.pending_files: dict[str, tuple[discord.Message, list]] = {}
        self.our_reacts: set[tuple] = set()  # (team, ch, ts, name) reactions the bridge made on Slack
        self.locks: dict = defaultdict(asyncio.Lock)
        self.hooks: dict[str, discord.Webhook] = {}
        self._wire()

    # ================= startup =================

    def _wire(self):
        c = self.client
        c.event(self.on_ready)
        c.event(self.on_message)
        c.event(self.on_raw_message_edit)
        c.event(self.on_raw_message_delete)
        c.event(self.on_raw_reaction_add)
        c.event(self.on_raw_reaction_remove)
        c.event(self.on_guild_channel_delete)
        self._commands()

    async def on_ready(self):
        if self.started:
            return
        self.started = True
        self.guild = self.client.get_guild(self.guild_id) if self.guild_id else self.client.guilds[0]
        self.owner_id = self.guild.owner_id
        log.info("discord ready in %s (owner %s)", self.guild.name, self.owner_id)
        await self.log_channel()
        http = aiohttp.ClientSession(cookies={"d": self.creds["d"]})
        for tid, t in self.creds["teams"].items():
            team = Team(tid, t["name"], t["url"], t["token"], http, on_auth_fail=self.auth_failed)
            try:
                await team.login()
            except Exception as e:
                log.error("%s: login failed: %s", t["name"], e)
                continue
            self.teams[tid] = team
            asyncio.create_task(self.run_team(team))
            asyncio.create_task(team.load_directory())
        self.tree.copy_global_to(guild=self.guild)
        await self.tree.sync(guild=self.guild)
        log.info("bridging %d workspaces", len(self.teams))

    async def log_channel(self) -> discord.TextChannel:
        cid = self.store.get("log_ch")
        ch = self.guild.get_channel(int(cid)) if cid else None
        if not ch:
            ch = await self.guild.create_text_channel("bridge-log", topic="slackcord warnings: anything that did NOT go to Slack")
            self.store.put("log_ch", str(ch.id))
        return ch

    async def warn(self, ch_id: int, msg_id: int | None, text: str):
        log.warning(text)
        where = f" · https://discord.com/channels/{self.guild.id}/{ch_id}/{msg_id}" if msg_id else ""
        await (await self.log_channel()).send(f"⚠️ {text}{where}", allowed_mentions=discord.AllowedMentions.none())
        if msg_id:
            try:
                await (await self.dch(ch_id)).get_partial_message(msg_id).add_reaction("⚠️")
            except discord.HTTPException:
                pass

    async def auth_failed(self, team: Team, err: str):
        await (await self.log_channel()).send(
            f"<@{self.owner_id}> 🔴 **{team.name}**: Slack session is dead ({err}). Nothing from this workspace "
            "is being bridged. Re-run `uv run python -m slackcord.tokens`, copy creds.json over and restart."
            + (f" `{self.reauth_hint}`" if self.reauth_hint else ""),
            allowed_mentions=discord.AllowedMentions(users=[discord.Object(self.owner_id)]),
        )

    async def dch(self, cid: int):
        return self.client.get_channel(cid) or await self.client.fetch_channel(cid)

    def hook(self, url: str) -> discord.Webhook:
        if url not in self.hooks:
            self.hooks[url] = discord.Webhook.from_url(url, client=self.client)
        return self.hooks[url]

    # ================= Discord structure =================

    async def ensure_category(self, team: Team):
        row = self.store.category(team.id)
        cat = self.guild.get_channel(row["discord_cat"]) if row else None
        if cat and row["mentions_ch"] and self.guild.get_channel(row["mentions_ch"]):
            return self.store.category(team.id)
        if not cat:
            cat = await self.guild.create_category(team.name[:100])
        m = await self.guild.create_text_channel("mentions", category=cat,
                                                 topic=f"@mentions of you in {team.name} channels that aren't bridged")
        wh = await m.create_webhook(name="slackcord")
        self.store.set_category(team.id, cat.id, m.id, wh.url)
        return self.store.category(team.id)

    async def ensure_channel(self, team: Team, cid: str, backfill: bool = True):
        async with self.locks[("ch", team.id, cid)]:
            row = self.store.channel(team.id, cid)
            if row and self.guild.get_channel(row["discord_ch"]):
                return row
            cat = self.guild.get_channel((await self.ensure_category(team))["discord_cat"])
            conv = await team.conv(cid)
            if conv.get("is_im"):
                u = await team.user(conv["user"])
                name, topic = Team.display(u), f"DM with {u.get('real_name') or Team.display(u)}"
            elif conv.get("is_mpim"):
                others = [Team.display(await team.user(x)) for x in await team.members(cid) if x != team.me]
                name, topic = "-".join(others), "group DM: " + ", ".join(others)
            else:
                name, topic = conv["name"], f"#{conv['name']}"
            ch = await self.guild.create_text_channel(chan_name(name), category=cat,
                                                      topic=f"{topic} · {team.name} · slack:{cid}")
            wh = await ch.create_webhook(name="slackcord")
            self.store.add_channel(team.id, cid, ch.id, wh.url, "0" if backfill else f"{time.time():.6f}")
            log.info("%s: bridged %s -> #%s", team.name, cid, ch.name)
            row = self.store.channel(team.id, cid)
        if backfill:
            await self.catch_up(team, row)
        return self.store.channel(team.id, cid)

    async def ensure_thread(self, team: Team, cid: str, row, thread_ts: str) -> int | None:
        async with self.locks[("th", team.id, cid, thread_ts)]:
            tid = self.store.thread(team.id, cid, thread_ts)
            if tid:
                return tid
            parent = self.store.msg(team.id, cid, thread_ts)
            if not parent:
                r = await team.call("conversations.replies", channel=cid, ts=thread_ts, limit=1, inclusive="true")
                pm = r["messages"][0]
                await self.post_inbound(team, cid, row, {**pm, "channel": cid}, None)
                parent = self.store.msg(team.id, cid, thread_ts)
            ch = await self.dch(row["discord_ch"])
            try:
                src_msg = await ch.fetch_message(parent["discord_msg"])
                snippet = re.sub(r"\s+", " ", src_msg.content)[:80] or "thread"
                th = await src_msg.create_thread(name=snippet, auto_archive_duration=10080)
                tid = th.id
            except discord.HTTPException as e:
                if getattr(e, "code", None) == 160004:  # thread already exists: same id as the message
                    tid = parent["discord_msg"]
                else:
                    raise
            self.store.add_thread(team.id, cid, thread_ts, tid)
            return tid

    # ================= Slack -> Discord =================

    async def run_team(self, team: Team):
        try:
            await self.autobridge(team)  # before realtime starts, so nothing races the backfill
        except Exception:
            log.exception("%s: autobridge failed", team.name)
        async for ev in team.events():
            try:
                await self.handle(team, ev)
            except Exception:
                log.exception("%s: failed on event %s", team.name, ev.get("type"))

    async def handle(self, team: Team, ev: dict):
        t = ev.get("type")
        if t == "hello":
            for row in self.store.channels():
                if row["team"] == team.id:
                    await self.catch_up(team, row)
        elif t == "message":
            await self.handle_message(team, ev, live=True)
        elif t in ("reaction_added", "reaction_removed"):
            await self.handle_reaction(team, ev)

    async def autobridge(self, team: Team):
        """Make sure everything listed for this workspace in bridged.json has a Discord channel."""
        path = Path(__file__).resolve().parent.parent / "bridged.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        wanted = cfg.get(team.name, [])
        chans, ims, cursor = {}, None, None
        while True:
            r = await team.call("users.conversations", types="public_channel,private_channel",
                                exclude_archived="true", limit=200, cursor=cursor)
            chans.update({c["name"]: c["id"] for c in r["channels"]})
            cursor = r.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        for entry in wanted:
            cid = None
            if entry.startswith("#"):
                cid = chans.get(entry[1:])
            elif entry.startswith("@"):
                if ims is None:
                    ims = (await team.call("conversations.list", types="im", limit=1000))["channels"]
                want = entry[1:].lower()
                for im in ims:
                    u = await team.user(im["user"])
                    if want in {(u.get("real_name") or "").lower(), Team.display(u).lower(), u.get("name", "").lower()}:
                        cid = im["id"]
                        break
            else:
                cid = entry
            if not cid:
                log.warning("%s: bridged.json entry %r not found", team.name, entry)
                continue
            await self.ensure_channel(team, cid)
        if cfg.get("_recent_dms_days"):
            await self.recent_dms(team, float(cfg["_recent_dms_days"]))

    async def recent_dms(self, team: Team, days: float):
        """Pre-create Discord channels for DMs / group DMs with activity in the last `days` days."""
        cutoff = time.time() - days * 86400
        convs, cursor = [], None
        while True:
            r = await team.call("users.conversations", types="im,mpim", exclude_archived="true", limit=200, cursor=cursor)
            convs += r["channels"]
            cursor = r.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        for c in convs:
            if self.store.channel(team.id, c["id"]):
                continue
            if c.get("is_im"):
                if c.get("user") in (team.me, "USLACKBOT"):
                    continue
                u = await team.user(c["user"])
                if u.get("is_bot") or u.get("is_app_user"):
                    continue
            try:
                h = await team.call("conversations.history", channel=c["id"], limit=1)
            except SlackError:
                continue
            if h["messages"] and float(h["messages"][0]["ts"]) >= cutoff:
                await self.ensure_channel(team, c["id"])

    async def catch_up(self, team: Team, row):
        async with self.locks[("cu", team.id, row["slack_ch"])]:
            row = self.store.channel(team.id, row["slack_ch"]) or row  # last_ts may have moved while waiting
            await self._catch_up(team, row)

    def cfg(self) -> dict:
        path = Path(__file__).resolve().parent.parent / "bridged.json"
        return json.loads(path.read_text()) if path.exists() else {}

    async def history(self, team: Team, method: str, **params) -> list[dict]:
        out, cursor = [], None
        while True:
            r = await team.call(method, limit=200, cursor=cursor, **params)
            out += r["messages"]
            cursor = r.get("response_metadata", {}).get("next_cursor")
            if not cursor or not r.get("has_more", True):
                return out

    async def _catch_up(self, team: Team, row):
        cid = row["slack_ch"]
        last = row["last_ts"] or "0"
        days = float(self.cfg().get("_backfill_days") or 0)
        try:
            if last == "0" and days:
                msgs = await self.history(team, "conversations.history", channel=cid, oldest=f"{time.time() - days * 86400:.6f}")
            elif last == "0":
                msgs = (await team.call("conversations.history", channel=cid, limit=BACKFILL))["messages"]
            else:
                msgs = await self.history(team, "conversations.history", channel=cid, oldest=last)
        except SlackError as e:
            log.warning("%s: catch-up %s failed: %s", team.name, cid, e)
            return
        msgs = sorted(msgs, key=lambda m: float(m["ts"]))
        if last == "0" and not msgs:
            self.store.bump(team.id, cid, f"{time.time():.6f}")
        for m in msgs:
            await self.handle_message(team, {**m, "channel": cid}, live=False)
            if m.get("reply_count") and m.get("thread_ts") == m["ts"]:
                try:
                    replies = await self.history(team, "conversations.replies", channel=cid, ts=m["ts"])
                except SlackError as e:
                    log.warning("%s: thread %s failed: %s", team.name, m["ts"], e)
                    continue
                for rep in sorted(replies, key=lambda x: float(x["ts"])):
                    if rep["ts"] != m["ts"]:
                        await self.handle_message(team, {**rep, "channel": cid}, live=False)

    async def handle_message(self, team: Team, ev: dict, live: bool):
        st = ev.get("subtype")
        cid = ev.get("channel")
        if st == "message_changed":
            return await self.inbound_edit(team, ev)
        if st == "message_deleted":
            return await self.inbound_delete(team, ev)
        if st not in LIVE_SUBTYPES or not cid:
            return
        ts = ev["ts"]
        row = self.store.channel(team.id, cid)
        if not row:
            conv = await team.conv(cid)
            if conv.get("is_im") or conv.get("is_mpim"):
                row = await self.ensure_channel(team, cid)  # backfill includes this message
            elif f"<@{team.me}>" in ev.get("text", ""):
                return await self.post_mention(team, cid, ev)
            else:
                return
        if ev.get("user") == team.me and live:
            await asyncio.sleep(1.5)  # let an in-flight Discord->Slack send record its ts first
            for f in ev.get("files", []):
                if f.get("id") in self.pending_files:
                    dmsg, blocks = self.pending_files.pop(f["id"])
                    self.store.add_msg(team.id, cid, ts, dmsg.channel.id, dmsg.id, "discord",
                                       blocks_plain([{"type": "rich_text", "elements": blocks}]), dmsg.content)
                    self.sent.add((team.id, cid, ts))
            if (team.id, cid, ts) in self.sent:
                self.store.bump(team.id, cid, ts)
                return
        if self.store.msg(team.id, cid, ts):
            return
        thread = None
        if ev.get("thread_ts") and ev["thread_ts"] != ts:
            thread = await self.ensure_thread(team, cid, row, ev["thread_ts"])
        await self.post_inbound(team, cid, row, ev, thread)
        if st == "thread_broadcast":
            content = "↳ *replied in thread:* " + await self.render(team, ev)
            await self.send_as(team, row["hook"], ev, content, [], None)

    async def post_inbound(self, team: Team, cid: str, row, ev: dict, thread: int | None):
        content = await self.render(team, ev)
        files, links = [], []
        limit = self.guild.filesize_limit
        for f in ev.get("files", []):
            if f.get("mode") in ("tombstone", "hidden_by_limit"):
                continue
            url = f.get("url_private_download") or f.get("url_private")
            if url and f.get("size", 0) <= limit and f.get("mode") != "external":
                try:
                    files.append(discord.File(io.BytesIO(await team.download(url)), filename=f.get("name") or "file"))
                    continue
                except Exception as e:
                    log.warning("file download failed: %s", e)
            links.append(f"📎 [{f.get('name') or f.get('title') or 'file'}]({f.get('permalink') or url})")
        if links:
            content = (content + "\n" + "\n".join(links)).strip()
        m = await self.send_as(team, row["hook"], ev, content, files, thread)
        elements = blocks_plain(ev.get("blocks")) or ([{"type": "text", "text": ev["text"]}] if ev.get("text") else [])
        self.store.add_msg(team.id, cid, ev["ts"], thread or row["discord_ch"], m.id, "slack", elements)
        self.store.bump(team.id, cid, ev["ts"])

    async def send_as(self, team: Team, hook_url: str, ev: dict, content: str, files: list, thread: int | None):
        if ev.get("user"):
            u = await team.user(ev["user"])
            name, avatar = Team.display(u), Team.avatar(u)
        else:
            bp = ev.get("bot_profile") or {}
            name = ev.get("username") or bp.get("name") or "Slack"
            avatar = (ev.get("icons") or bp.get("icons") or {}).get("image_72")
        name = re.sub(r"(?i)discord|clyde", "d_", name)[:80] or "Slack"
        wh = self.hook(hook_url)
        allowed = discord.AllowedMentions(everyone=True, roles=False, users=[discord.Object(self.owner_id)])
        chunks = split2000(content) if content else [""]
        batches = [files[i : i + 10] for i in range(0, len(files), 10)] or [[]]
        first = None
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            for j, batch in enumerate(batches if last else [[]]):
                body = chunk if j == 0 else ""
                if not body and not batch:
                    body = "*(empty message)*"
                kw = dict(content=body or None, username=name, avatar_url=avatar, wait=True, allowed_mentions=allowed)
                if batch:
                    kw["files"] = batch
                if thread:
                    kw["thread"] = discord.Object(thread)
                m = await wh.send(**kw)
                first = first or m
        return first

    async def render(self, team: Team, ev: dict) -> str:
        name = lambda uid: self._name(team, uid)  # noqa: E731
        me, owner = team.me, f"<@{self.owner_id}>"
        out = await rich_to_discord(ev.get("blocks"), name, lambda c: self._chan(team, c), me, owner)
        if out is None:
            text = ev.get("text") or ""
            if not text.strip():
                for b in ev.get("blocks", []):
                    if b.get("type") == "section" and b.get("text"):
                        text += b["text"].get("text", "") + "\n"
            out = await slack_to_discord(text, name, me, owner)
        if ev.get("subtype") == "huddle_thread" and not out:
            out = "📞 started a huddle"
        for a in ev.get("attachments", []):
            if a.get("from_url") or a.get("original_url"):
                continue  # link unfurl: Discord unfurls the URL itself
            bits = [b for b in (a.get("pretext"), a.get("title"), a.get("text") or a.get("fallback")) if b]
            if bits:
                q = await slack_to_discord("\n".join(bits), name, me, owner)
                out += "\n" + "\n".join("> " + ln for ln in q.split("\n"))
        if ev.get("subtype") == "me_message":
            out = f"*{out}*"
        return out.strip()

    async def _chan(self, team: Team, cid: str) -> str:
        try:
            return (await team.conv(cid)).get("name") or cid
        except SlackError:
            return cid

    async def _name(self, team: Team, uid: str) -> str:
        return Team.display(await team.user(uid))

    async def post_mention(self, team: Team, cid: str, ev: dict):
        cat = await self.ensure_category(team)
        conv = await team.conv(cid)
        content = await self.render(team, ev)
        link = team.permalink(cid, ev["ts"], ev.get("thread_ts"))
        await self.send_as(team, cat["mentions_hook"], ev, f"{content}\n-# in #{conv.get('name', cid)} · [open in Slack]({link})", [], None)

    async def inbound_edit(self, team: Team, ev: dict):
        m = ev.get("message", {})
        cid = ev["channel"]
        row = self.store.msg(team.id, cid, m.get("ts", ""))
        if not row or row["origin"] != "slack":
            return
        if m.get("text") == (ev.get("previous_message") or {}).get("text"):
            return  # unfurl/metadata change, not a real edit
        ch_row = self.store.channel(team.id, cid)
        content = (await self.render(team, {**m, "channel": cid}))[:2000] or "*(empty message)*"
        thread = row["discord_ch"] if row["discord_ch"] != ch_row["discord_ch"] else None
        kw = {"thread": discord.Object(thread)} if thread else {}
        try:
            await self.hook(ch_row["hook"]).edit_message(row["discord_msg"], content=content, **kw)
        except discord.HTTPException as e:
            log.warning("edit mirror failed: %s", e)
        self.store.set_src(row["discord_msg"], blocks_plain(m.get("blocks")), None)

    async def inbound_delete(self, team: Team, ev: dict):
        cid, ts = ev["channel"], ev.get("deleted_ts", "")
        row = self.store.msg(team.id, cid, ts)
        if not row:
            return
        self.store.drop_msg(team.id, cid, ts)
        try:
            if row["origin"] == "slack":
                ch_row = self.store.channel(team.id, cid)
                thread = row["discord_ch"] if row["discord_ch"] != ch_row["discord_ch"] else None
                kw = {"thread": discord.Object(thread)} if thread else {}
                await self.hook(ch_row["hook"]).delete_message(row["discord_msg"], **kw)
            else:
                await (await self.dch(row["discord_ch"])).get_partial_message(row["discord_msg"]).delete()
        except discord.HTTPException:
            pass

    async def handle_reaction(self, team: Team, ev: dict):
        item = ev.get("item", {})
        if item.get("type") != "message":
            return
        cid, ts, name = item["channel"], item["ts"], ev["reaction"]
        key = (team.id, cid, ts, name)
        if ev.get("user") == team.me and key in self.our_reacts:
            self.our_reacts.discard(key)
            return
        row = self.store.msg(team.id, cid, ts)
        ch = emoji_char(name)
        if not row or not ch:
            return
        pm = (await self.dch(row["discord_ch"])).get_partial_message(row["discord_msg"])
        try:
            if ev["type"] == "reaction_added":
                await pm.add_reaction(ch)
            else:
                r = await team.call("reactions.get", channel=cid, timestamp=ts)
                still = any(x["name"] == name for x in r.get("message", {}).get("reactions", []))
                if not still:
                    await pm.remove_reaction(ch, self.client.user)
        except discord.HTTPException:
            pass

    # ================= Discord -> Slack (strict) =================

    def target(self, channel) -> tuple[Team, str, str | None] | None:
        """(team, slack channel, thread_ts) for a Discord channel/thread, or None if not bridged."""
        if isinstance(channel, discord.Thread):
            t = self.store.thread_by_discord(channel.id)
            if t:
                return self.teams.get(t["team"]), t["slack_ch"], t["thread_ts"]
            parent = self.store.msg_by_discord(channel.id)  # thread started on a bridged message
            if parent and parent["discord_ch"] == channel.parent_id:
                self.store.add_thread(parent["team"], parent["slack_ch"], parent["ts"], channel.id)
                return self.teams.get(parent["team"]), parent["slack_ch"], parent["ts"]
            return None
        row = self.store.channel_by_discord(channel.id)
        return (self.teams.get(row["team"]), row["slack_ch"], None) if row else None

    def resolver(self, team: Team, cid: str):
        people: list[dict] | None = None

        async def resolve(name: str) -> str:
            nonlocal people
            if people is None:
                ids = await team.members(cid)
                if len(ids) > 300 and not team.users_loaded:
                    raise Untranslatable("member list for this channel is still loading, try again in a minute")
                people = [await team.user(u) for u in ids]

            def keys(u):
                p = u.get("profile", {})
                ks = {u.get("name", ""), p.get("display_name", ""), p.get("real_name", "") or u.get("real_name", "")}
                ks |= {(p.get("real_name") or "").split(" ")[0]}
                return {re.sub(r"\s+", "", k).lower() for k in ks if k}

            n = name.lower()
            hits = [u for u in people if n in keys(u)]
            if not hits and len(n) >= 3:
                hits = [u for u in people if any(k.startswith(n) for k in keys(u))]
            if len(hits) == 1:
                return hits[0]["id"]
            if not hits:
                raise Untranslatable(f"nobody called @{name} in this conversation")
            raise Untranslatable(f"@{name} matches " + ", ".join(Team.display(u) for u in hits[:5]))

        return resolve

    async def build(self, msg: discord.Message, team: Team, cid: str) -> list[dict]:
        if msg.stickers:
            raise Untranslatable("stickers don't exist on Slack")
        if msg.flags.voice:
            raise Untranslatable("voice messages can't go to Slack")
        if getattr(msg, "poll", None):
            raise Untranslatable("polls can't go to Slack")
        blocks = await discord_to_slack(msg.content, self.resolver(team, cid))
        ref = msg.reference
        if ref and ref.message_id and msg.type == discord.MessageType.reply:
            orig = self.store.msg_by_discord(ref.message_id)
            if not orig:
                raise Untranslatable("that reply points at a message that didn't come from Slack")
            els = json.loads(orig["elements"] or "[]")
            if not els:
                raise Untranslatable("can't quote a message that has no text")
            for e in els:
                if e.get("type") == "user":
                    e["_name"] = Team.display(await team.user(e["user_id"]))
            blocks.insert(0, quote_block(els))
        return blocks

    async def on_message(self, msg: discord.Message):
        if not self.started or not msg.guild or msg.guild.id != self.guild.id:
            return
        if msg.author.id != self.owner_id or msg.webhook_id:
            return
        if msg.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        tgt = self.target(msg.channel)
        if not tgt:
            if isinstance(msg.channel, discord.Thread) and self.store.channel_by_discord(msg.channel.parent_id):
                await self.warn(msg.channel.id, msg.id, "Not sent: this thread isn't attached to a Slack message")
            return
        team, cid, thread_ts = tgt
        if not team:
            return await self.warn(msg.channel.id, msg.id, "Not sent: that workspace isn't connected right now")
        try:
            blocks = await self.build(msg, team, cid)
            files = [(a.filename, await a.read()) for a in msg.attachments]
            if not blocks and not files:
                return
            async with self.locks[("send", team.id, cid)]:
                if files:
                    ids = await team.upload(cid, files, thread_ts=thread_ts, comment=to_mrkdwn(blocks) or None)
                    for fid in ids:
                        self.pending_files[fid] = (msg, blocks)
                else:
                    r = await team.call("chat.postMessage", send=True, channel=cid, thread_ts=thread_ts,
                                        blocks=[{"type": "rich_text", "elements": blocks}], text=to_mrkdwn(blocks))
                    self.sent.add((team.id, cid, r["ts"]))
                    self.store.add_msg(team.id, cid, r["ts"], msg.channel.id, msg.id, "discord",
                                       blocks_plain([{"type": "rich_text", "elements": blocks}]), msg.content)
                    self.store.bump(team.id, cid, r["ts"])
                    try:
                        await team.call("conversations.mark", channel=cid, ts=r["ts"])
                    except Exception:
                        pass
        except Untranslatable as e:
            await self.warn(msg.channel.id, msg.id, f"Not sent: {e}")
        except SlackError as e:
            await self.warn(msg.channel.id, msg.id, f"Not sent, Slack refused it ({e})")
        except SendUnknown as e:
            await self.warn(msg.channel.id, msg.id, f"Unknown whether this reached Slack ({e}). Check Slack before resending.")
        except Exception as e:
            log.exception("send failed")
            await self.warn(msg.channel.id, msg.id, f"Not sent: bridge error {e!r}")

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        row = self.store.msg_by_discord(payload.message_id)
        if not row or row["origin"] != "discord":
            return
        content = payload.data.get("content")
        if content is None or content == row["src"]:
            return  # embed/unfurl update, not a text edit
        team = self.teams.get(row["team"])
        ch_id = payload.channel_id
        try:
            msg = await (await self.dch(ch_id)).fetch_message(payload.message_id)
            if msg.attachments:
                raise Untranslatable("edits to messages with files aren't synced; Slack still has the old text")
            blocks = await self.build(msg, team, row["slack_ch"])
            if not blocks:
                raise Untranslatable("an empty edit; delete the message instead")
            await team.call("chat.update", send=True, channel=row["slack_ch"], ts=row["ts"],
                            blocks=[{"type": "rich_text", "elements": blocks}], text=to_mrkdwn(blocks))
            self.store.set_src(msg.id, blocks_plain([{"type": "rich_text", "elements": blocks}]), msg.content)
        except Untranslatable as e:
            await self.warn(ch_id, payload.message_id, f"Edit not sent: {e}")
        except (SlackError, SendUnknown) as e:
            await self.warn(ch_id, payload.message_id, f"Edit may not have reached Slack ({e})")

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        row = self.store.msg_by_discord(payload.message_id)
        if not row or row["origin"] != "discord":
            return
        self.store.drop_msg(row["team"], row["slack_ch"], row["ts"])
        team = self.teams.get(row["team"])
        try:
            await team.call("chat.delete", send=True, channel=row["slack_ch"], ts=row["ts"])
        except (SlackError, SendUnknown) as e:
            await self.warn(payload.channel_id, None, f"Deleted on Discord but maybe not on Slack ({e})")

    def _slack_emoji(self, e: discord.PartialEmoji) -> str | None:
        if e.is_custom_emoji():
            return None
        names = re.findall(r":([^:]+):", emoji.demojize(str(e), language="alias"))
        if not names:
            return None
        if len(names) == 2 and names[1] in TONES:
            return f"{names[0]}::skin-tone-{TONES[names[1]]}"
        return names[0] if len(names) == 1 else None

    async def _react(self, payload, add: bool):
        if payload.user_id != self.owner_id:
            return
        row = self.store.msg_by_discord(payload.message_id)
        if not row:
            return
        name = self._slack_emoji(payload.emoji)
        if not name:
            return await self.warn(payload.channel_id, payload.message_id, f"Reaction {payload.emoji} has no Slack equivalent")
        team = self.teams.get(row["team"])
        key = (row["team"], row["slack_ch"], row["ts"], name)
        self.our_reacts.add(key)
        try:
            await team.call("reactions.add" if add else "reactions.remove", send=True,
                            channel=row["slack_ch"], timestamp=row["ts"], name=name)
        except SlackError as e:
            self.our_reacts.discard(key)
            if "already_reacted" not in str(e) and "no_reaction" not in str(e):
                await self.warn(payload.channel_id, payload.message_id, f"Reaction :{name}: not sent ({e})")
        except SendUnknown as e:
            await self.warn(payload.channel_id, payload.message_id, f"Reaction may not have reached Slack ({e})")

    async def on_raw_reaction_add(self, payload):
        await self._react(payload, True)

    async def on_raw_reaction_remove(self, payload):
        await self._react(payload, False)

    async def on_guild_channel_delete(self, channel):
        self.store.drop_channel(channel.id)

    # ================= slash commands =================

    def _team_of_channel(self, channel) -> str | None:
        cat_id = getattr(channel, "category_id", None) or getattr(getattr(channel, "parent", None), "category_id", None)
        for tid in self.teams:
            row = self.store.category(tid)
            if row and row["discord_cat"] == cat_id:
                return tid
        return None

    def _ordered_teams(self, inter) -> list[Team]:
        here = self._team_of_channel(inter.channel)
        return sorted(self.teams.values(), key=lambda t: t.id != here)

    def _commands(self):
        tree = self.tree

        @tree.command(name="dm", description="Open a Slack DM with someone as a Discord channel")
        @app_commands.describe(person="Start typing a name")
        async def dm(inter: discord.Interaction, person: str):
            await inter.response.defer(ephemeral=True)
            tid, _, uid = person.partition(":")
            team = self.teams.get(tid)
            if not team or not uid:
                return await inter.followup.send("Pick someone from the list.", ephemeral=True)
            cid = (await team.call("conversations.open", users=uid))["channel"]["id"]
            row = await self.ensure_channel(team, cid)
            await inter.followup.send(f"→ <#{row['discord_ch']}>", ephemeral=True)

        @dm.autocomplete("person")
        async def dm_ac(inter: discord.Interaction, current: str):
            cur = current.lower()
            out = []
            for team in self._ordered_teams(inter):
                for u in list(team.users.values()):
                    if u.get("deleted") or u.get("is_bot") or u["id"] == team.me:
                        continue
                    label = f"{Team.display(u)} (@{u.get('name')})"
                    if cur in label.lower() or cur in (u.get("real_name") or "").lower():
                        out.append(app_commands.Choice(name=f"{label} · {team.name}"[:100], value=f"{team.id}:{u['id']}"))
                        if len(out) == 25:
                            return out
            return out

        @tree.command(name="bridge", description="Mirror a Slack channel you're in")
        @app_commands.describe(channel="Start typing a channel name")
        async def bridge(inter: discord.Interaction, channel: str):
            await inter.response.defer(ephemeral=True)
            tid, _, cid = channel.partition(":")
            team = self.teams.get(tid)
            if not team or not cid:
                return await inter.followup.send("Pick a channel from the list.", ephemeral=True)
            row = await self.ensure_channel(team, cid)
            await inter.followup.send(f"→ <#{row['discord_ch']}>", ephemeral=True)

        @bridge.autocomplete("channel")
        async def bridge_ac(inter: discord.Interaction, current: str):
            cur = current.lower().lstrip("#")
            out = []
            for team in self._ordered_teams(inter):
                for c in team.channels_list:
                    if cur in c["name"].lower():
                        out.append(app_commands.Choice(name=f"#{c['name']} · {team.name}"[:100], value=f"{team.id}:{c['id']}"))
                        if len(out) == 25:
                            return out
            return out

        @tree.command(name="unbridge", description="Stop mirroring this channel (you can delete it after)")
        async def unbridge(inter: discord.Interaction):
            if not self.store.channel_by_discord(inter.channel_id):
                return await inter.response.send_message("This channel isn't bridged.", ephemeral=True)
            self.store.drop_channel(inter.channel_id)
            await inter.response.send_message("Unbridged. New Slack messages won't come here.", ephemeral=True)
