"""Action Cable frames of the kokoro.io Bot WebSocket API (``wss://{host}/cable``).

The bot connects with its access token in the ``X-Access-Token`` header, subscribes to
``BotEventsChannel`` and then receives the same events a callback URL would get:

    {"identifier": "{\\"channel\\":\\"BotEventsChannel\\"}",
     "message": {"event": "message_created", "data": {...Message...}}}

The server sends ``{"type": "ping"}`` every 3 seconds. ``{"type": "disconnect", "reason":
"unauthorized"}`` means the bot is disabled or its token changed. Events that happen while the
socket is down are not sent again.

This module has no Hermes imports so it can be tested on its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

CHANNEL_NAME = 'BotEventsChannel'
CHANNEL_IDENTIFIER = json.dumps({'channel': CHANNEL_NAME}, separators=(',', ':'))
# Offered on the handshake; Action Cable answers with the one it speaks.
SUBPROTOCOLS = ('actioncable-v1-json',)

WELCOME = 'welcome'
PING = 'ping'
CONFIRM = 'confirm_subscription'
REJECT = 'reject_subscription'
DISCONNECT = 'disconnect'
EVENT = 'event'
UNKNOWN = 'unknown'

UNAUTHORIZED = 'unauthorized'


@dataclass(frozen=True)
class Frame:
    """One decoded Action Cable frame."""

    kind: str
    # disconnect frames
    reason: str = ''
    reconnect: bool = True
    # event frames
    event: str = ''
    data: Any = field(default=None, compare=False)


def subscribe_command() -> str:
    """The command that subscribes this connection to the bot's event stream."""
    return json.dumps({'command': 'subscribe', 'identifier': CHANNEL_IDENTIFIER})


def cable_url(base_url: str) -> str:
    """``https://kokoro.io`` -> ``wss://kokoro.io/cable`` (``http`` -> ``ws`` for local servers)."""
    base = base_url.rstrip('/')
    if base.startswith('https://'):
        return 'wss://' + base[len('https://') :] + '/cable'
    if base.startswith('http://'):
        return 'ws://' + base[len('http://') :] + '/cable'
    raise ValueError(f'kokoro.io URL must start with http:// or https://: {base_url!r}')


def _is_our_channel(identifier: Any) -> bool:
    if not isinstance(identifier, str):
        return False
    try:
        decoded = json.loads(identifier)
    except ValueError:
        return False
    return isinstance(decoded, dict) and decoded.get('channel') == CHANNEL_NAME


def parse_frame(raw: str | bytes) -> Frame | None:
    """Decode a text frame. ``None`` for anything that is not a JSON object."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    kind = payload.get('type')
    if kind in (WELCOME, PING):
        return Frame(kind)
    if kind in (CONFIRM, REJECT):
        return Frame(kind) if _is_our_channel(payload.get('identifier')) else Frame(UNKNOWN)
    if kind == DISCONNECT:
        reconnect = payload.get('reconnect')
        return Frame(
            DISCONNECT,
            reason=str(payload.get('reason') or ''),
            reconnect=True if reconnect is None else bool(reconnect),
        )
    if kind is not None:
        return Frame(UNKNOWN)

    message = payload.get('message')
    if not _is_our_channel(payload.get('identifier')) or not isinstance(message, dict):
        return Frame(UNKNOWN)
    event = message.get('event')
    if not isinstance(event, str) or not event:
        return Frame(UNKNOWN)
    return Frame(EVENT, event=event, data=message.get('data'))
