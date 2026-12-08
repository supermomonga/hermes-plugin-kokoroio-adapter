from __future__ import annotations

BOT_PROFILE = 'BOTPROF01'
USER_PROFILE = 'USERPROF1'
CHANNEL = 'CHANNEL01'
DM_CHANNEL = 'DMCHANNEL'


def message(
    mid: int = 1,
    *,
    content: str = 'hello',
    channel: str = CHANNEL,
    channel_name: str = 'general',
    kind: str = 'public_channel',
    profile: str = USER_PROFILE,
    screen_name: str = 'alice',
    profile_type: str = 'user',
    status: str = 'active',
    embed_contents: list | None = None,
) -> dict:
    """A Message as the kokoro.io API serializes it (only the fields the adapter reads plus a few more)."""
    return {
        'id': mid,
        'idempotent_key': None,
        'display_name': screen_name.title(),
        'status': status,
        'streaming': False,
        'raw_content': content,
        'plaintext_content': content,
        'html_content': f'<p>{content}</p>',
        'embed_contents': embed_contents or [],
        'reactions': [],
        'published_at': '2026-12-08T12:00:00+09:00',
        'nsfw': False,
        'channel': {'id': channel, 'channel_name': channel_name, 'kind': kind, 'archived': False},
        'profile': {
            'id': profile,
            'type': profile_type,
            'screen_name': screen_name,
            'display_name': screen_name.title(),
        },
    }


def mention(screen_name: str = 'hermes', profile: str = BOT_PROFILE) -> str:
    return f'<@{profile}|{screen_name}>'
