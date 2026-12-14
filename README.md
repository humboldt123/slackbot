# slackbot

Bridges Slack into Discord so I can read and reply to all my Slack workspaces from one Discord server.

Each Slack workspace becomes a Discord category, and each channel or DM becomes a Discord channel. Messages I send in Discord go out to Slack as me.

![A Slack message showing up in Discord](docs/screenshot.png)

```
uv run python -m slackcord.tokens   # grab Slack session from the desktop app (macOS)
uv run python -m slackcord          # run the bridge
```

Copy `config.example.json` to `config.json` (Discord bot token + server id) and `bridged.example.json` to `bridged.json` (which channels to bridge). Both are gitignored.
