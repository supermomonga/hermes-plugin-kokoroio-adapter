"""kokoro.io message parsing, mention handling, channel gating and outbound text shaping.

kokoro.io stores a mention of ``@name`` as ``<@PROFILE_ID|name>`` and a public channel reference
``#name`` as ``<#CHANNEL_ID|name>`` in ``raw_content``. The server never sends bot-authored
messages to bots, so there is no self-echo to filter. No Hermes imports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

# Server-side validation: Message content length { maximum: 4000 } (characters).
MAX_MESSAGE_LENGTH = 4000

_MENTION_MARKUP = re.compile(r'<@([A-Za-z0-9]+)\|([a-z0-9_-]+)>')
_CHANNEL_MARKUP = re.compile(r'<#([A-Za-z0-9]+)\|([^\s<>\[\]]+)>')
_SCREEN_NAME = re.compile(r'^[a-z0-9_-]{1,64}$')

DM_KIND = 'direct_message'


@dataclass(frozen=True)
class ImageRef:
    url: str
    content_type: str


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    channel_id: str
    channel_name: str
    channel_kind: str
    user_id: str
    screen_name: str
    display_name: str
    is_bot: bool
    raw_content: str
    images: tuple[ImageRef, ...] = field(default=())

    @property
    def is_dm(self) -> bool:
        return self.channel_kind == DM_KIND

    @property
    def chat_type(self) -> str:
        return 'dm' if self.is_dm else 'group'

    @property
    def user_name(self) -> str:
        return self.display_name or self.screen_name or self.user_id


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ''


def _id(value: Any) -> str:
    if isinstance(value, bool):
        return ''
    if isinstance(value, int):
        return str(value)
    return value.strip() if isinstance(value, str) else ''


def _images(embed_contents: Any, base_url: str) -> tuple[ImageRef, ...]:
    """Images uploaded with the message (``embed_contents[].image``); link previews are skipped."""
    if not isinstance(embed_contents, list):
        return ()
    found = []
    for embed in sorted(
        (e for e in embed_contents if isinstance(e, dict)),
        key=lambda e: e.get('position') if isinstance(e.get('position'), int) else 0,
    ):
        image = embed.get('image')
        if not isinstance(image, dict):
            continue
        url = _text(image.get('url')).strip()
        if not url:
            continue
        found.append(
            ImageRef(
                url=urljoin(base_url.rstrip('/') + '/', url),
                content_type=_text(image.get('content_type')) or 'image/png',
            )
        )
    return tuple(found)


def parse_message(data: Any, base_url: str = 'https://kokoro.io') -> InboundMessage | None:
    """A ``message_created`` payload (a Message as seen by the bot) -> ``InboundMessage``.

    ``None`` for malformed payloads and for messages that are not active (deleted).
    """
    if not isinstance(data, dict):
        return None
    channel, profile = data.get('channel'), data.get('profile')
    if not isinstance(channel, dict) or not isinstance(profile, dict):
        return None
    message_id, channel_id, user_id = _id(data.get('id')), _id(channel.get('id')), _id(profile.get('id'))
    if not (message_id and channel_id and user_id):
        return None
    if data.get('status', 'active') != 'active':
        return None
    return InboundMessage(
        message_id=message_id,
        channel_id=channel_id,
        channel_name=_text(channel.get('channel_name')),
        channel_kind=_text(channel.get('kind')),
        user_id=user_id,
        screen_name=_text(profile.get('screen_name')),
        display_name=_text(data.get('display_name')) or _text(profile.get('display_name')),
        is_bot=profile.get('type') == 'bot',
        raw_content=_text(data.get('raw_content')),
        images=_images(data.get('embed_contents'), base_url),
    )


def normalize_screen_name(value: Any) -> str:
    """``"@Hermes "`` -> ``"hermes"``; ``""`` when it cannot be a kokoro.io screen name."""
    name = _text(value).strip().lstrip('@').lower()
    return name if _SCREEN_NAME.match(name) else ''


def _plain_mention(screen_name: str) -> re.Pattern[str]:
    # A typed "@name" the server did not turn into markup (e.g. followed by punctuation).
    return re.compile(rf'(?<![\w@<|-])@{re.escape(screen_name)}(?![\w-])', re.IGNORECASE)


def mentions_bot(text: str, screen_name: str) -> bool:
    if not screen_name:
        return False
    if any(name.lower() == screen_name for _, name in _MENTION_MARKUP.findall(text)):
        return True
    return bool(_plain_mention(screen_name).search(text))


def strip_bot_mention(text: str, screen_name: str) -> str:
    if not screen_name:
        return text
    text = _MENTION_MARKUP.sub(lambda m: '' if m.group(2).lower() == screen_name else m.group(0), text)
    return _plain_mention(screen_name).sub('', text)


def readable_text(text: str) -> str:
    """Turn the remaining mention / channel markup back into what the sender typed."""
    text = _MENTION_MARKUP.sub(lambda m: '@' + m.group(2), text)
    return _CHANNEL_MARKUP.sub(lambda m: '#' + m.group(2), text)


def parse_list(raw: Any) -> set[str]:
    """A YAML list or a comma-separated string -> a set of stripped, non-empty entries."""
    items: Iterable[Any] = raw if isinstance(raw, (list, tuple, set)) else str(raw or '').split(',')
    return {str(item).strip() for item in items if str(item).strip()}


def channel_matches(entries: set[str], channel_id: str, channel_name: str) -> bool:
    """Entries are channel IDs, channel names (with or without ``#``) or ``*``."""
    if '*' in entries or channel_id in entries:
        return True
    name = channel_name.lower()
    return bool(name) and any(entry.lstrip('#').lower() == name for entry in entries)


def gate_message(
    msg: InboundMessage,
    *,
    screen_name: str,
    require_mention: bool,
    free_response_channels: set[str],
    allowed_channels: set[str],
) -> str | None:
    """The text to hand to the agent, or ``None`` to ignore the message.

    ``allowed_channels`` (when set) is a whitelist for non-DM channels. Outside DMs and
    ``free_response_channels`` the bot only answers messages that mention it. The bot's own
    mention is removed from the text either way.
    """
    text = msg.raw_content
    if not msg.is_dm:
        if allowed_channels and not channel_matches(allowed_channels, msg.channel_id, msg.channel_name):
            return None
        if (
            require_mention
            and not channel_matches(free_response_channels, msg.channel_id, msg.channel_name)
            and not mentions_bot(text, screen_name)
        ):
            return None
    return readable_text(strip_bot_mention(text, screen_name)).strip()


# --- outbound ---------------------------------------------------------------------------------

_FENCED_BLOCK = re.compile(r'(```.*?(?:```|$)|~~~.*?(?:~~~|$))', re.DOTALL)
_INLINE_CODE = re.compile(r'(`+)(.+?)\1', re.DOTALL)
_IMAGE_LINK = re.compile(r'!\[([^\]\n]*)\]\((\S+?)(?:\s+"[^"\n]*")?\)')
_TEXT_LINK = re.compile(r'(?<!!)\[([^\]\n]+)\]\((\S+?)(?:\s+"[^"\n]*")?\)')


def _shape_links(text: str) -> str:
    # kokoro.io shows [text](url) literally and auto-links bare URLs (with a preview).
    text = _IMAGE_LINK.sub(lambda m: m.group(2), text)

    def link(m: re.Match[str]) -> str:
        label, url = m.group(1).strip(), m.group(2)
        return url if not label or label == url else f'{label} ({url})'

    return _TEXT_LINK.sub(link, text)


def _outside_inline_code(text: str) -> str:
    out, last = [], 0
    for m in _INLINE_CODE.finditer(text):
        out.append(_shape_links(text[last : m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(_shape_links(text[last:]))
    return ''.join(out)


def format_outbound(content: str) -> str:
    """Markdown from the agent -> what kokoro.io renders well. Code is left untouched."""
    parts = _FENCED_BLOCK.split(content)
    return ''.join(part if i % 2 else _outside_inline_code(part) for i, part in enumerate(parts))
