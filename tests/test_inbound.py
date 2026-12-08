import pytest

from kokoroio import inbound
from kokoroio.inbound import (
    channel_matches,
    format_outbound,
    gate_message,
    mentions_bot,
    normalize_screen_name,
    parse_list,
    parse_message,
    readable_text,
    strip_bot_mention,
)
from tests.helpers import CHANNEL, DM_CHANNEL, USER_PROFILE, mention, message


def gate(msg, *, screen_name='hermes', require_mention=True, free=(), allowed=()):
    return gate_message(
        parse_message(msg),
        screen_name=screen_name,
        require_mention=require_mention,
        free_response_channels=set(free),
        allowed_channels=set(allowed),
    )


def test_parse_message_reads_ids_names_and_kind():
    msg = parse_message(message(42, content='hi'))
    assert msg.message_id == '42'
    assert (msg.channel_id, msg.channel_name, msg.chat_type) == (CHANNEL, 'general', 'group')
    assert (msg.user_id, msg.screen_name, msg.user_name, msg.is_bot) == (USER_PROFILE, 'alice', 'Alice', False)
    assert msg.raw_content == 'hi'


def test_parse_message_marks_dms_and_bots():
    msg = parse_message(message(kind='direct_message', channel=DM_CHANNEL, profile_type='bot'))
    assert msg.is_dm and msg.chat_type == 'dm' and msg.is_bot


@pytest.mark.parametrize(
    'broken',
    [
        None,
        [],
        {},
        {**message(), 'channel': None},
        {**message(), 'profile': 'x'},
        {**message(), 'id': None},
        {**message(), 'id': True},
        message(status='deleted_by_publisher'),
    ],
)
def test_parse_message_rejects_malformed_or_deleted(broken):
    assert parse_message(broken) is None


def test_parse_message_collects_uploaded_images_in_order_and_resolves_relative_urls():
    embeds = [
        {
            'url': None,
            'position': 2,
            'data': {'type': 'UploadedImage'},
            'image': {'url': '/rails/active_storage/b.png', 'content_type': 'image/png'},
        },
        {'url': 'https://example.com', 'position': 0, 'data': {}, 'image': None},
        {
            'url': None,
            'position': 1,
            'data': {'type': 'UploadedImage'},
            'image': {'url': 'https://cdn.example/a.jpg', 'content_type': 'image/jpeg'},
        },
    ]
    msg = parse_message(message(embed_contents=embeds), 'https://kokoro.io')
    assert [(i.url, i.content_type) for i in msg.images] == [
        ('https://cdn.example/a.jpg', 'image/jpeg'),
        ('https://kokoro.io/rails/active_storage/b.png', 'image/png'),
    ]


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('hermes', 'hermes'),
        ('@Hermes ', 'hermes'),
        ('', ''),
        (None, ''),
        ('has space', ''),
        ('日本語', ''),
    ],
)
def test_normalize_screen_name(raw, expected):
    assert normalize_screen_name(raw) == expected


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (f'{mention()} hi', True),
        (f'hi {mention()}', True),
        ('@hermes, hi', True),  # the server leaves "@name," as typed
        ('hi @hermes', True),
        ('hi @hermes2', False),
        ('mail me at me@hermes.example', False),
        (f'{mention("other", "OTHERPROF")} hi', False),
        ('no mention', False),
    ],
)
def test_mentions_bot(text, expected):
    assert mentions_bot(text, 'hermes') is expected


def test_mentions_need_a_known_screen_name():
    assert mentions_bot(f'{mention()} hi', '') is False


def test_strip_and_readable_text():
    text = f'{mention()} ask {mention("bob", "BOBPROF01")} in <#CHAN00001|random>'
    assert readable_text(strip_bot_mention(text, 'hermes')).strip() == 'ask @bob in #random'


def test_dm_needs_no_mention():
    assert gate(message(kind='direct_message', content='hello')) == 'hello'


def test_channel_message_needs_a_mention():
    assert gate(message(content='hello')) is None
    assert gate(message(content=f'{mention()} hello')) == 'hello'


def test_require_mention_off():
    assert gate(message(content='hello'), require_mention=False) == 'hello'


@pytest.mark.parametrize('entry', [CHANNEL, 'general', '#general', 'GENERAL', '*'])
def test_free_response_channels_match_ids_names_and_wildcard(entry):
    assert gate(message(content='hello'), free=[entry]) == 'hello'


def test_allowed_channels_whitelist_applies_to_channels_but_not_dms():
    assert gate(message(content=f'{mention()} hi'), allowed=['other']) is None
    assert gate(message(content=f'{mention()} hi'), allowed=['general']) == 'hi'
    assert gate(message(kind='direct_message', content='hi'), allowed=['other']) == 'hi'


def test_bare_mention_gives_empty_text():
    assert gate(message(content=mention())) == ''


def test_parse_list_and_channel_matches():
    assert parse_list(' a, b ,,c ') == {'a', 'b', 'c'}
    assert parse_list(['x', ' y ', '']) == {'x', 'y'}
    assert parse_list(None) == set()
    assert channel_matches({'#Dev'}, 'ID', 'dev')
    assert not channel_matches(set(), 'ID', 'dev')
    assert not channel_matches({'dev'}, 'ID', '')


@pytest.mark.parametrize(
    ('content', 'expected'),
    [
        ('see [the docs](https://example.com/docs)', 'see the docs (https://example.com/docs)'),
        ('[https://a.example](https://a.example)', 'https://a.example'),
        ('![chart](https://example.com/c.png)', 'https://example.com/c.png'),
        ('[docs](https://example.com "title")', 'docs (https://example.com)'),
        (
            '`[x](https://keep.example)` and [y](https://y.example)',
            '`[x](https://keep.example)` and y (https://y.example)',
        ),
        (
            '```md\n[x](https://keep.example)\n```\n[y](https://y.example)',
            '```md\n[x](https://keep.example)\n```\ny (https://y.example)',
        ),
        ('```\nunclosed [x](https://keep.example)', '```\nunclosed [x](https://keep.example)'),
        ('**bold** stays', '**bold** stays'),
    ],
)
def test_format_outbound(content, expected):
    assert format_outbound(content) == expected


def test_max_message_length_matches_the_server():
    assert inbound.MAX_MESSAGE_LENGTH == 4000
