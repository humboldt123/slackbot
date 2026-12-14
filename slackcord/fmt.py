"""Message format translation.

Slack -> Discord: best effort (only Vish sees it).
Discord -> Slack: strict. Anything without a clean Slack equivalent raises
Untranslatable and the message is NOT sent.
"""

from __future__ import annotations

import re
from typing import Awaitable, Callable

import emoji

SKIN = {f"skin-tone-{i}": chr(0x1F3FB + i - 2) for i in range(2, 7)}


class Untranslatable(Exception):
    pass


# ======================= Slack -> Discord =======================

def emoji_char(name: str) -> str | None:
    if name in SKIN:
        return SKIN[name]
    base, _, tone = name.partition("::")
    ch = emoji.emojize(f":{base}:", language="alias")
    if ch == f":{base}:":
        return None
    if tone.startswith("skin-tone-") and tone in SKIN:
        ch += SKIN[tone]
    return ch


def _unescape(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _md_escape(s: str) -> str:
    return re.sub(r"([*_~`|\\])", r"\\\1", s)


async def slack_to_discord(
    text: str,
    user_name: Callable[[str], Awaitable[str]],
    me: str,
    owner_mention: str,
) -> str:
    parts = re.split(r"(```.*?```|`[^`\n]+`)", text, flags=re.S)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(_unescape(part))
            continue
        # angle-bracket tokens first, while < > are still unambiguous
        tokens = re.findall(r"<([^<>]+)>", part)
        repl = {}
        for tok in tokens:
            target, _, label = tok.partition("|")
            if target.startswith("@"):
                uid = target[1:]
                repl[tok] = owner_mention if uid == me else "@" + _md_escape(await user_name(uid))
            elif target.startswith("#"):
                repl[tok] = "#" + (label or target[1:])
            elif target.startswith("!subteam"):
                repl[tok] = label or "@group"
            elif target in ("!here", "!channel", "!everyone"):
                repl[tok] = "@here"  # Slack broadcast -> real Discord ping (Vish is the only human there)
            elif target.startswith("!date"):
                repl[tok] = label or "(date)"
            elif target.startswith("mailto:"):
                repl[tok] = label or target[7:]
            elif label:
                repl[tok] = f"[{label}]({target})"
            else:
                repl[tok] = target
        part = re.sub(r"<([^<>]+)>", lambda m: repl.get(m.group(1), m.group(0)), part)
        part = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"**\1**", part)
        part = re.sub(r"(?<![\w~])~(?!\s)([^~\n]+?)(?<!\s)~(?![\w~])", r"~~\1~~", part)
        part = re.sub(r":([a-z0-9_+\-']+(?:::skin-tone-\d)?):",
                      lambda m: emoji_char(m.group(1)) or m.group(0), part)
        part = re.sub(r"(?m)^(#{1,3} |-# )", r"\\\1", part)  # Slack has no headings
        out.append(_unescape(part))
    return "".join(out)


async def rich_to_discord(
    blocks: list[dict],
    user_name: Callable[[str], Awaitable[str]],
    chan_name: Callable[[str], Awaitable[str]],
    me: str,
    owner_mention: str,
) -> str | None:
    """Render Slack rich_text blocks (what the Slack client actually displays) as Discord markdown.

    Returns None if the message has no rich_text block (bots etc.; fall back to `text`).
    """
    rich = [b for b in blocks or [] if b.get("type") == "rich_text"]
    if not rich:
        return None

    async def inline(els: list[dict]) -> str:
        s = ""
        for e in els:
            t = e.get("type")
            st = e.get("style") or {}
            if t == "text":
                v = e["text"] if st.get("code") else _md_escape(e["text"])
            elif t == "link":
                v = f"[{_md_escape(e['text'])}]({e['url']})" if e.get("text") else e["url"]
            elif t == "user":
                v = owner_mention if e["user_id"] == me else "@" + _md_escape(await user_name(e["user_id"]))
            elif t == "channel":
                v = "#" + await chan_name(e["channel_id"])
            elif t == "emoji":
                v = emoji_char(e["name"] + (f"::skin-tone-{e['skin_tone']}" if e.get("skin_tone") else "")) or f":{e['name']}:"
            elif t == "broadcast":
                v = "@here"
            elif t == "usergroup":
                v = "@group"
            elif t == "date":
                v = e.get("fallback", "(date)")
            elif t == "color":
                v = e.get("value", "")
            else:
                v = e.get("text", "")
            if t == "text" and st.get("code"):
                v = f"`{v}`"
            elif st.get("code"):
                v = f"`{v}`"
            if st.get("strike"):
                v = f"~~{v}~~"
            if st.get("italic"):
                v = f"*{v}*"
            if st.get("bold"):
                v = f"**{v}**"
            s += v
        return s

    out: list[str] = []
    for b in rich:
        for blk in b.get("elements", []):
            t = blk.get("type")
            if t == "rich_text_section":
                out.append(await inline(blk.get("elements", [])))
            elif t == "rich_text_preformatted":
                code = "".join(e.get("text") or e.get("url", "") for e in blk.get("elements", []))
                out.append(f"```\n{code}\n```")
            elif t == "rich_text_quote":
                q = await inline(blk.get("elements", []))
                out.append("\n".join("> " + ln for ln in q.split("\n")))
            elif t == "rich_text_list":
                pad = "  " * blk.get("indent", 0)
                for i, item in enumerate(blk.get("elements", []), blk.get("offset", 0) + 1):
                    mark = f"{i}." if blk.get("style") == "ordered" else "-"
                    out.append(f"{pad}{mark} {await inline(item.get('elements', []))}")
    # sections carry their own trailing newlines; other blocks need one between them
    text = ""
    for piece in out:
        if text and not text.endswith("\n"):
            text += "\n"
        text += piece
    return text.strip("\n")


def blocks_plain(blocks: list[dict] | None) -> list[dict]:
    """Flatten a Slack rich_text block into inline elements safe to put inside a quote.

    User/group/broadcast mentions become plain text so quoting never re-pings anyone.
    """
    out: list[dict] = []
    for b in blocks or []:
        if b.get("type") != "rich_text":
            continue
        for blk in b.get("elements", []):
            t = blk.get("type")
            if t == "rich_text_list":
                for item in blk.get("elements", []):
                    out.append({"type": "text", "text": "• "})
                    out += item.get("elements", [])
                    out.append({"type": "text", "text": "\n"})
            elif t == "rich_text_preformatted":
                for e in blk.get("elements", []):
                    if e.get("type") == "text":
                        out.append({"type": "text", "text": e["text"], "style": {"code": True}})
                out.append({"type": "text", "text": "\n"})
            else:
                out += blk.get("elements", [])
                if t != "rich_text_section":
                    out.append({"type": "text", "text": "\n"})
    return out


# ======================= Discord -> Slack =======================

REJECT = [
    (r"\|\|", "spoilers don't exist on Slack"),
    (r"<@!?\d+>", "Discord @mentions can't go to Slack (type @name instead)"),
    (r"<@&\d+>", "Discord role mentions can't go to Slack"),
    (r"<#\d+>", "Discord channel links can't go to Slack"),
    (r"<a?:\w+:\d+>", "Discord custom emoji can't go to Slack"),
    (r"<t:-?\d+(:\w)?>", "Discord timestamps can't go to Slack"),
    (r"</[\w -]+:\d+>", "Discord command mentions can't go to Slack"),
    (r"(?<![\w@])@(everyone|here|channel)\b", "refusing to send an @everyone/@here/@channel"),
    (r"(?m)^(#{1,3}|-#) \S", "headings/subtext don't exist on Slack"),
    (r"__\S(.*?\S)?__", "underline doesn't exist on Slack"),
]

INLINE = re.compile(
    r"""
    (?P<esc>\\(?P<esc_c>[\\*_~`|>\[\]()\#@-]))
  | (?P<code>``?(?P<code_t>[^`\n]+?)``?)
  | (?P<mlink>\[(?P<ml_t>[^\]\n]+)\]\(<?(?P<ml_u>https?://[^\s)>]+)>?\))
  | (?P<alink><(?P<al_u>https?://[^\s>]+)>)
  | (?P<url>https?://[^\s<>]+[^\s<>.,:;"')\]!?])
  | (?P<bi>\*\*\*(?P<bi_t>.+?)\*\*\*)
  | (?P<bold>\*\*(?P<b_t>.+?)\*\*)
  | (?P<strike>~~(?P<s_t>.+?)~~)
  | (?P<it1>\*(?!\s)(?P<i1_t>.+?)(?<!\s)\*)
  | (?P<it2>(?<!\w)_(?!\s)(?P<i2_t>.+?)(?<!\s)_(?!\w))
  | (?P<mention>(?<![\w@])@(?P<m_t>[A-Za-z0-9][\w.\-]*[\w]|[A-Za-z0-9]))
    """,
    re.X | re.S,
)

Resolver = Callable[[str], Awaitable[str]]  # "@name" -> Slack user id, or raise Untranslatable


async def _inline(s: str, style: frozenset, resolve: Resolver) -> list[dict]:
    els: list[dict] = []

    def text(t: str, st: frozenset = style):
        if not t:
            return
        if els and els[-1]["type"] == "text" and frozenset(els[-1].get("style", {})) == st:
            els[-1]["text"] += t
            return
        e = {"type": "text", "text": t}
        if st:
            e["style"] = {k: True for k in sorted(st)}
        els.append(e)

    pos = 0
    for m in INLINE.finditer(s):
        text(s[pos : m.start()])
        pos = m.end()
        k = m.lastgroup
        if k == "esc":
            text(m["esc_c"])
        elif k == "code":
            text(m["code_t"], style | {"code"})
        elif k in ("mlink", "alink", "url"):
            url = m["ml_u"] or m["al_u"] or m["url"]
            e = {"type": "link", "url": url}
            if m["ml_t"]:
                e["text"] = m["ml_t"]
            if style:
                e["style"] = {x: True for x in sorted(style)}
            els.append(e)
        elif k == "bi":
            els += await _inline(m["bi_t"], style | {"bold", "italic"}, resolve)
        elif k == "bold":
            els += await _inline(m["b_t"], style | {"bold"}, resolve)
        elif k == "strike":
            els += await _inline(m["s_t"], style | {"strike"}, resolve)
        elif k == "it1":
            els += await _inline(m["i1_t"], style | {"italic"}, resolve)
        elif k == "it2":
            els += await _inline(m["i2_t"], style | {"italic"}, resolve)
        elif k == "mention":
            els.append({"type": "user", "user_id": await resolve(m["m_t"])})
    text(s[pos:])
    return els


async def discord_to_slack(content: str, resolve: Resolver) -> list[dict]:
    """Discord message text -> list of rich_text sub-blocks. Raises Untranslatable."""
    outside_code = re.sub(r"```.*?```|`[^`\n]+`", "", content, flags=re.S)
    for pat, why in REJECT:
        if re.search(pat, outside_code):
            raise Untranslatable(why)
    if content.count("```") % 2:
        raise Untranslatable("unclosed code block")

    blocks: list[dict] = []
    for i, seg in enumerate(re.split(r"(```.*?```)", content, flags=re.S)):
        if i % 2:
            body = seg[3:-3]
            first, nl, rest = body.partition("\n")
            if nl and re.fullmatch(r"[\w+#.-]+", first):  # ```py language tag
                body = rest
            body = body.strip("\n")
            if body:
                blocks.append({"type": "rich_text_preformatted",
                               "elements": [{"type": "text", "text": body}], "border": 0})
            continue
        seg = seg.strip("\n") if blocks or i else seg.rstrip("\n").lstrip("\n")
        if not seg:
            continue
        # group lines into normal / quoted runs
        runs: list[tuple[bool, list[str]]] = []
        lines = seg.split("\n")
        j = 0
        while j < len(lines):
            line = lines[j]
            if line.startswith(">>> "):
                runs.append((True, [line[4:]] + lines[j + 1 :]))
                break
            q = line.startswith("> ") or line == ">"
            body = line[2:] if line.startswith("> ") else ("" if q else line)
            if runs and runs[-1][0] == q:
                runs[-1][1].append(body)
            else:
                runs.append((q, [body]))
            j += 1
        for quoted, rl in runs:
            txt = "\n".join(rl).strip("\n")
            if not txt:
                continue
            els = await _inline(txt, frozenset(), resolve)
            blocks.append({"type": "rich_text_quote" if quoted else "rich_text_section", "elements": els})
    return blocks


def to_mrkdwn(blocks: list[dict]) -> str:
    """Plain mrkdwn rendering of rich_text sub-blocks: notification text / upload comments."""

    def inline(els: list[dict]) -> str:
        s = ""
        for e in els:
            t = e.get("type")
            if t == "text":
                v = e["text"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                st = e.get("style", {})
                if st.get("code"):
                    v = f"`{v}`"
                if st.get("strike"):
                    v = f"~{v}~"
                if st.get("italic"):
                    v = f"_{v}_"
                if st.get("bold"):
                    v = f"*{v}*"
                s += v
            elif t == "link":
                s += f"<{e['url']}|{e['text']}>" if e.get("text") else f"<{e['url']}>"
            elif t == "user":
                s += f"<@{e['user_id']}>"
            elif t == "emoji":
                s += f":{e['name']}:"
            elif t == "channel":
                s += f"<#{e['channel_id']}>"
        return s

    parts = []
    for b in blocks:
        if b["type"] == "rich_text_preformatted":
            parts.append("```" + "".join(e.get("text", "") for e in b["elements"]) + "```")
        elif b["type"] == "rich_text_quote":
            parts.append("\n".join("> " + ln for ln in inline(b["elements"]).split("\n")))
        else:
            parts.append(inline(b["elements"]))
    return "\n".join(parts)


def quote_block(elements: list[dict], limit: int = 280) -> dict:
    """A rich_text_quote of someone's earlier message, truncated, with no live mentions."""
    out, n = [], 0
    for e in elements:
        t = e.get("type")
        if t == "user":
            e = {"type": "text", "text": "@" + e.get("_name", "someone")}
        elif t in ("usergroup", "broadcast"):
            e = {"type": "text", "text": "@" + e.get("range", e.get("usergroup_id", "group"))}
        if e.get("type") == "text":
            room = limit - n
            if room <= 0:
                break
            if len(e["text"]) > room:
                e = {**e, "text": e["text"][:room].rstrip() + "…"}
            n += len(e["text"])
        elif e.get("type") == "link":
            n += len(e.get("text") or e["url"])
        out.append(e)
        if n >= limit:
            break
    # trailing newline elements look odd inside a quote
    while out and out[-1].get("type") == "text" and not out[-1]["text"].strip():
        out.pop()
    if out and out[-1].get("type") == "text":
        out[-1] = {**out[-1], "text": out[-1]["text"].rstrip("\n")}
    return {"type": "rich_text_quote", "elements": out}
