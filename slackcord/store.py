"""SQLite mapping between Slack and Discord ids."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
create table if not exists kv (k text primary key, v text);
create table if not exists categories (team text primary key, discord_cat integer, mentions_ch integer, mentions_hook text);
create table if not exists channels (
  team text, slack_ch text, discord_ch integer unique, hook text, last_ts text,
  primary key (team, slack_ch));
create table if not exists threads (
  team text, slack_ch text, thread_ts text, discord_thread integer unique,
  primary key (team, slack_ch, thread_ts));
create table if not exists messages (
  team text, slack_ch text, ts text, discord_ch integer, discord_msg integer,
  origin text, elements text, src text,
  primary key (team, slack_ch, ts));
create index if not exists messages_d on messages (discord_msg);
"""


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _one(self, q: str, *a):
        return self.db.execute(q, a).fetchone()

    def _do(self, q: str, *a):
        self.db.execute(q, a)
        self.db.commit()

    # kv
    def get(self, k: str) -> str | None:
        r = self._one("select v from kv where k=?", k)
        return r["v"] if r else None

    def put(self, k: str, v: str):
        self._do("insert or replace into kv values (?,?)", k, v)

    # categories
    def category(self, team: str):
        return self._one("select * from categories where team=?", team)

    def set_category(self, team: str, cat: int, mentions_ch: int | None, hook: str | None):
        self._do("insert or replace into categories values (?,?,?,?)", team, cat, mentions_ch, hook)

    # channels
    def channel(self, team: str, slack_ch: str):
        return self._one("select * from channels where team=? and slack_ch=?", team, slack_ch)

    def channel_by_discord(self, discord_ch: int):
        return self._one("select * from channels where discord_ch=?", discord_ch)

    def channels(self):
        return self.db.execute("select * from channels").fetchall()

    def add_channel(self, team: str, slack_ch: str, discord_ch: int, hook: str, last_ts: str):
        self._do("insert or replace into channels values (?,?,?,?,?)", team, slack_ch, discord_ch, hook, last_ts)

    def drop_channel(self, discord_ch: int):
        self._do("delete from channels where discord_ch=?", discord_ch)

    def bump(self, team: str, slack_ch: str, ts: str):
        self._do("update channels set last_ts=max(coalesce(last_ts,'0'), ?) where team=? and slack_ch=?", ts, team, slack_ch)

    # threads
    def thread(self, team: str, slack_ch: str, thread_ts: str):
        r = self._one("select discord_thread from threads where team=? and slack_ch=? and thread_ts=?", team, slack_ch, thread_ts)
        return r["discord_thread"] if r else None

    def thread_by_discord(self, discord_thread: int):
        return self._one("select * from threads where discord_thread=?", discord_thread)

    def add_thread(self, team: str, slack_ch: str, thread_ts: str, discord_thread: int):
        self._do("insert or replace into threads values (?,?,?,?)", team, slack_ch, thread_ts, discord_thread)

    # messages
    def msg(self, team: str, slack_ch: str, ts: str):
        return self._one("select * from messages where team=? and slack_ch=? and ts=?", team, slack_ch, ts)

    def msg_by_discord(self, discord_msg: int):
        return self._one("select * from messages where discord_msg=?", discord_msg)

    def add_msg(self, team, slack_ch, ts, discord_ch, discord_msg, origin, elements, src=None):
        self._do("insert or replace into messages values (?,?,?,?,?,?,?,?)",
                 team, slack_ch, ts, discord_ch, discord_msg, origin, json.dumps(elements), src)

    def set_src(self, discord_msg: int, elements, src: str):
        self._do("update messages set elements=?, src=? where discord_msg=?", json.dumps(elements), src, discord_msg)

    def drop_msg(self, team: str, slack_ch: str, ts: str):
        self._do("delete from messages where team=? and slack_ch=? and ts=?", team, slack_ch, ts)
