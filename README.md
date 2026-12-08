# hermes-plugin-kokoroio-adapter

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) platform plugin that connects
Hermes to [kokoro.io](https://kokoro.io) as a bot.

- **Receives** messages over the kokoro.io Bot WebSocket API (Action Cable `BotEventsChannel`).
  The bot needs no public callback URL, so Hermes can run behind NAT or on a laptop.
- **Replies** through the Bot REST API. With Hermes streaming on, a reply grows inside a single
  kokoro.io message as it is generated (kokoro.io's streaming messages), and is finished when the
  answer is complete.
- Reacts with 👀 while the agent works on a message and ❌ if the turn fails.
- Sends and receives images.

## Requirements

- Hermes Agent with the gateway (`hermes gateway`).
- A kokoro.io bot: create one at <https://kokoro.io/bots> and copy its access token from the bot's
  page. Leave the callback URL empty; this plugin uses the WebSocket API instead.
- The bot invited to the channels it should work in.

## Install

### Desktop app

Open the "Install plugin" dialog and enter this in the Repository field:

```
supermomonga/hermes-plugin-kokoroio-adapter/kokoroio
```

Then open Settings ▸ Plugins ▸ kokoroio (or the gear on the plugin's card) to configure it. See
[Configure](#configure).

### CLI

```bash
hermes plugins install supermomonga/hermes-plugin-kokoroio-adapter/kokoroio --enable
```

Plugins are per profile: use `hermes -p <profile> plugins install ...` for another profile. The
plugin lives in the `kokoroio/` directory of this repository; always include `/kokoroio`.

## Configure

There are three places to configure the plugin. Use whichever suits you; when a setting is set in
more than one, the environment variable wins, then the `kokoroio:` block in `config.yaml`, then the
Desktop settings page.

### Hermes Desktop

Settings ▸ Plugins ▸ kokoroio shows every setting below as a form. The access token is saved to
the profile's `.env` as `KOKOROIO_ACCESS_TOKEN`; the other values are saved under
`plugins.entries.kokoroio.settings` in `config.yaml`. Restart the gateway after setting the token,
the home channel or the server URL. The other settings apply to the next message.

The form has no "allow all users" switch: put `*` in "Allowed users" instead. The Desktop allowed
users are ignored while `KOKOROIO_ALLOWED_USERS` or `GATEWAY_ALLOWED_USERS` is set.

### Environment variables

Put the settings in the profile's `.env` (`hermes config edit` or the channel card on the Channels
page), then restart the gateway.

| Variable | Required | Meaning |
| --- | --- | --- |
| `KOKOROIO_ACCESS_TOKEN` | yes | The bot's access token. |
| `KOKOROIO_BOT_SCREEN_NAME` | recommended | The bot's screen name (without `@`). The plugin needs it to tell when the bot is mentioned. Without it the bot learns its name from the first message it posts. |
| `KOKOROIO_ALLOWED_USERS` | one of these two | Comma-separated **profile IDs** of the people who may talk to the bot. |
| `KOKOROIO_ALLOW_ALL_USERS` | one of these two | `true` lets everyone in the bot's channels talk to it. |
| `KOKOROIO_REQUIRE_MENTION` | no | Outside DMs, answer only messages that mention the bot. Default `true`. |
| `KOKOROIO_FREE_RESPONSE_CHANNELS` | no | Channels (IDs or names) where the bot answers every message without a mention. `*` means every channel. |
| `KOKOROIO_ALLOWED_CHANNELS` | no | When set, the bot ignores every channel not listed (IDs or names). |
| `KOKOROIO_REACTIONS` | no | The 👀 / ❌ reactions. Default `true`. |
| `KOKOROIO_HOME_CHANNEL` | no | Channel ID where cron results and notifications go. |
| `KOKOROIO_URL` | no | Server URL. Default `https://kokoro.io`. |

Finding IDs: a profile page is `https://kokoro.io/profiles/<profile ID>` (`https://kokoro.io/@name`
redirects there), and a channel is `https://kokoro.io/channels/<channel ID>`.

### config.yaml

The same settings (except the token and the allowlist) can go in `config.yaml`:

```yaml
kokoroio:
  bot_screen_name: hermes
  require_mention: true
  free_response_channels: [hermes-playground]
  allowed_channels: []
  reactions: true
```

Values in `.env` win over this block.

### Streaming replies

Hermes streaming is off by default. Turn it on to have replies appear while they are written:

```yaml
streaming:
  enabled: true
  edit_interval: 0.5  # seconds between updates; kokoro.io allows up to 50 updates per 10 seconds
```

### Tool progress

kokoro.io can only edit a message while it is streaming, so Hermes' tool-progress bubbles would
pile up as separate messages. This plugin turns tool progress off for kokoro.io by default. To
see it anyway:

```yaml
display:
  platforms:
    kokoroio:
      tool_progress: new  # or "all"
```

## How it works

| Hermes | kokoro.io |
| --- | --- |
| Inbound messages | `wss://kokoro.io/cable`, `BotEventsChannel`, `message_created` events |
| A reply | `POST /api/v1/bot/channels/{id}/messages` (split at 4000 characters) |
| A streamed reply | created with `streaming: true`, updated with `PATCH /api/v1/bot/messages/{id}` (full text and a `sequence`), finished with `POST .../complete` |
| Images | `POST /api/v1/image_uploads`, then `image_signed_ids` on the message |
| Working / failed | `PUT` / `DELETE /api/v1/bot/messages/{id}/reactions/{emoji}` |
| Cron delivery without a running gateway | the REST API directly |

- The server pings every 3 seconds. After 15 seconds of silence, or when the socket closes, the
  plugin reconnects with exponential backoff. kokoro.io does not resend events that happened while
  the socket was down, so messages sent during an outage are not answered.
- If kokoro.io refuses the bot (the bot was disabled or deleted, or the token changed), the plugin
  stops reconnecting and reports the error to the gateway. Fix the token and restart the gateway.
- kokoro.io never sends a bot its own messages or other bots' messages, so bots cannot loop.
- Only images uploaded with a message are passed to the agent, and only for senders the gateway
  authorizes. Link previews are not.
- kokoro.io renders a subset of Markdown (no tables, strikethrough, italics or `[text](url)` links),
  so `[text](url)` becomes `text (url)` and `![alt](url)` becomes the bare URL before posting.

### Limitations

- kokoro.io has no threads or replies: every reply is a new message in the channel.
- Finished messages cannot be edited or deleted by the bot.
- Reactions people add are not passed to the agent.
- Only images can be attached; other files are not sent.

## Development

```bash
mise run test   # uv run pytest
mise run lint   # uv run ruff check
```

The adapter tests import Hermes' gateway package from a hermes-agent checkout, found through
`HERMES_AGENT_PATH` (default `~/ghq/github.com/NousResearch/hermes-agent`); without one they are
skipped. They run the adapter against a local fake kokoro.io (`tests/fake_kokoro.py`) that serves
the Action Cable socket and the bot REST endpoints.
