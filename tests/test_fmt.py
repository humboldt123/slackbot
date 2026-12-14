"""uv run python tests/test_fmt.py: offline checks of the strict Discord->Slack converter."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from slackcord.fmt import Untranslatable, discord_to_slack, quote_block, slack_to_discord, to_mrkdwn  # noqa: E402

PEOPLE = {"harry": "UHARRY", "harryzhang": "UHARRY", "vish": "UVISH"}


async def resolve(name):
    if name.lower() in PEOPLE:
        return PEOPLE[name.lower()]
    raise Untranslatable(f"nobody called @{name}")


async def conv(s):
    return await discord_to_slack(s, resolve)


def show(blocks):
    return json.dumps(blocks, ensure_ascii=False)


OK = [
    "hey professor harry, quick question",
    "this is **bold**, *italic*, _also italic_, ~~gone~~ and `code`",
    "***both***",
    "snake_case_name stays literal, 2*3*4 too",
    "link https://example.com/a_b?x=1. and [label](https://x.org) and <https://y.org>",
    "@harry can you look at this",
    "email me at a@b.com",
    "> quoted line\nmy reply",
    "```py\nprint('hi')\n```\nafter code",
    "escaped \\*not italic\\*",
    "lists stay as typed:\n- one\n- two",
    "emoji 👍🔥 are fine",
]
BAD = [
    "||spoiler||",
    "hi <@123456789012345678>",
    "<:pepe:123456789012345678>",
    "# heading",
    "-# subtext",
    "__underline__",
    "@everyone look",
    "@nobody hi",
    "<t:1700000000:R>",
    "```unclosed",
]


async def main():
    fails = 0
    for s in OK:
        try:
            b = await conv(s)
            print(f"OK   {s!r}\n     mrkdwn: {to_mrkdwn(b)!r}\n     blocks: {show(b)}")
        except Untranslatable as e:
            fails += 1
            print(f"FAIL {s!r} rejected: {e}")
    for s in BAD:
        try:
            b = await conv(s)
            fails += 1
            print(f"FAIL {s!r} should be rejected, got {show(b)}")
        except Untranslatable as e:
            print(f"OK   {s!r} rejected: {e}")
    q = quote_block([{"type": "text", "text": "can you rerun "}, {"type": "user", "user_id": "UX", "_name": "Vishnu"},
                     {"type": "text", "text": " the baseline? " + "x" * 400}])
    print("quote:", show(q))
    assert all(e["type"] != "user" for e in q["elements"]), "quotes must not re-ping"

    async def name(uid):
        return {"UHARRY": "Harry Zhang"}.get(uid, uid)

    s2d = await slack_to_discord("*bold* _it_ ~st~ <@UHARRY> <@UME> <https://a.com|site> &lt;3 :tada: :thumbsup::skin-tone-4: <!here> `*raw*`",
                                 name, "UME", "<@999>")
    print("slack->discord:", s2d)
    print("\nfailures:", fails)
    sys.exit(1 if fails else 0)


asyncio.run(main())
