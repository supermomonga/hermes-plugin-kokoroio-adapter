"""Adapter tests against Hermes' real gateway modules and a local fake kokoro.io."""

import asyncio
import contextlib
from pathlib import Path

import pytest

pytest.importorskip('gateway.platforms.base', reason='needs a hermes-agent checkout (HERMES_AGENT_PATH)')

from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platform_registry import PlatformEntry, platform_registry  # noqa: E402
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome  # noqa: E402

import kokoroio  # noqa: E402
from kokoroio import adapter as adapter_mod  # noqa: E402
from tests.fake_kokoro import PNG, FakeKokoro  # noqa: E402
from tests.helpers import CHANNEL, USER_PROFILE, mention, message  # noqa: E402

ENV_KEYS = (
    'KOKOROIO_ACCESS_TOKEN',
    'KOKOROIO_URL',
    'KOKOROIO_BOT_SCREEN_NAME',
    'KOKOROIO_REQUIRE_MENTION',
    'KOKOROIO_FREE_RESPONSE_CHANNELS',
    'KOKOROIO_ALLOWED_CHANNELS',
    'KOKOROIO_REACTIONS',
    'KOKOROIO_ALLOWED_USERS',
    'KOKOROIO_ALLOW_ALL_USERS',
    'KOKOROIO_HOME_CHANNEL',
    'KOKOROIO_HOME_CHANNEL_NAME',
)


class Ctx:
    def __init__(self):
        self.kwargs = None

    def register_platform(self, **kwargs):
        self.kwargs = kwargs
        platform_registry.register(PlatformEntry(source='plugin', plugin_name='kokoroio', **kwargs))


@pytest.fixture(autouse=True)
def registered(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    ctx = Ctx()
    kokoroio.register(ctx)
    yield ctx
    platform_registry.unregister('kokoroio')


def run(coro, timeout=15):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


async def eventually(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError('condition not met in time')
        await asyncio.sleep(0.02)


def make_adapter(fake, **extra):
    config = PlatformConfig(
        enabled=True, extra={'access_token': fake.token, 'url': fake.url, 'bot_screen_name': 'hermes', **extra}
    )
    adapter = adapter_mod.KokoroIOAdapter(config)
    adapter.received = []

    async def capture(event):
        adapter.received.append(event)

    adapter.handle_message = capture
    return adapter


@contextlib.asynccontextmanager
async def connected(fake=None, **extra):
    async with contextlib.AsyncExitStack() as stack:
        if fake is None:
            fake = await stack.enter_async_context(FakeKokoro())
        adapter = make_adapter(fake, **extra)
        assert await adapter.connect() is True
        try:
            yield fake, adapter
        finally:
            await adapter.disconnect()


# --- registration ---------------------------------------------------------------------------


def test_register_makes_the_platform_known(registered):
    assert Platform('kokoroio').value == 'kokoroio'
    entry = platform_registry.get('kokoroio')
    assert entry.label == 'kokoro.io'
    assert entry.max_message_length == 4000
    assert entry.allowed_users_env == 'KOKOROIO_ALLOWED_USERS'
    assert entry.cron_deliver_env_var == 'KOKOROIO_HOME_CHANNEL'
    assert entry.display_overrides == {'tool_progress': 'off'}


def test_env_enablement_seeds_settings_and_home_channel_but_not_the_token(monkeypatch):
    assert adapter_mod.env_enablement() is None
    monkeypatch.setenv('KOKOROIO_ACCESS_TOKEN', 'secret')
    monkeypatch.setenv('KOKOROIO_BOT_SCREEN_NAME', 'hermes')
    monkeypatch.setenv('KOKOROIO_HOME_CHANNEL', 'HOME00001')
    seed = adapter_mod.env_enablement()
    assert seed == {'bot_screen_name': 'hermes', 'home_channel': {'chat_id': 'HOME00001', 'name': 'Home'}}


def test_is_connected_and_validate_config(monkeypatch):
    assert not adapter_mod.is_connected(PlatformConfig())
    assert adapter_mod.is_connected(PlatformConfig(extra={'access_token': 't'}))
    assert adapter_mod.validate_config(PlatformConfig(token='t'))
    assert not adapter_mod.validate_config(PlatformConfig(token='t', extra={'url': 'kokoro.io'}))
    monkeypatch.setenv('KOKOROIO_ACCESS_TOKEN', 'secret')
    assert adapter_mod.is_connected(PlatformConfig())


def test_yaml_bridge(monkeypatch):
    seeded = adapter_mod.apply_yaml_config(
        {}, {'require_mention': False, 'free_response_channels': ['a', 'b'], 'bot_screen_name': 'hermes'}
    )
    assert seeded == {'require_mention': False, 'free_response_channels': ['a', 'b'], 'bot_screen_name': 'hermes'}


# --- Hermes Desktop settings (plugin.yaml config_schema) --------------------------------------

PLUGIN_DIR = Path(kokoroio.__file__).parent


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    """A fresh Hermes home and the plugin registered through a real PluginContext."""
    from hermes_cli.plugins import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    ctx = Ctx()
    ctx.get_config = PluginContext(PluginManifest(name='kokoroio', kind='platform'), None).get_config
    kokoroio.register(ctx)
    yield ctx
    kokoroio.register(Ctx())  # back to a context without get_config for the other tests


def save_form(**values):
    """What the Desktop form's Save does for non-secret fields."""
    from hermes_cli.plugins_settings import save_plugin_settings

    assert sorted(save_plugin_settings('kokoroio', PLUGIN_DIR, values)) == sorted(values)


def test_desktop_renders_a_settings_form_from_the_manifest(desktop):
    from hermes_cli.plugins_manifest import validate_config_schema
    from hermes_cli.plugins_settings import plugin_settings_fields

    fields = {f['key']: f for f in plugin_settings_fields('kokoroio', PLUGIN_DIR)}
    assert list(fields) == [
        'access_token',
        'bot_screen_name',
        'allowed_users',
        'home_channel',
        'require_mention',
        'free_response_channels',
        'allowed_channels',
        'reactions',
        'url',
    ]
    assert fields['access_token']['type'] == 'secret'
    assert fields['access_token']['env'] == 'KOKOROIO_ACCESS_TOKEN'
    assert 'value' not in fields['access_token']
    assert (fields['require_mention']['type'], fields['require_mention']['value']) == ('boolean', True)
    assert (fields['url']['type'], fields['url']['value']) == ('string', 'https://kokoro.io')
    assert all(f['label'] and f['description'] for f in fields.values())

    from utils import fast_safe_load  # how Hermes reads plugin.yaml

    schema = fast_safe_load((PLUGIN_DIR / 'plugin.yaml').read_text())['config_schema']
    sample = {'bot_screen_name': 'b', 'allowed_users': 'U1', 'require_mention': False, 'reactions': True}
    assert validate_config_schema('kokoroio', schema, sample) == []


def test_desktop_settings_apply_below_env_and_the_yaml_block(desktop, monkeypatch):
    save_form(
        bot_screen_name='FormBot',
        require_mention=False,
        free_response_channels='general, random',
        allowed_channels='general',
        reactions=False,
        url='https://chat.example.com/',
    )
    adapter = adapter_mod.KokoroIOAdapter(PlatformConfig(enabled=True))
    assert adapter._screen_name == 'formbot'
    assert adapter._require_mention() is False
    assert adapter._reactions_enabled() is False
    assert adapter._base_url == 'https://chat.example.com'
    assert adapter._setting('free_response_channels', adapter_mod.ENV_FREE_CHANNELS) == 'general, random'

    # A kokoroio: block in config.yaml beats the form, and an env var beats both.
    yaml_adapter = adapter_mod.KokoroIOAdapter(PlatformConfig(enabled=True, extra={'require_mention': True}))
    assert yaml_adapter._require_mention() is True
    monkeypatch.setenv('KOKOROIO_REACTIONS', 'true')
    monkeypatch.setenv('KOKOROIO_URL', 'https://kokoro.io')
    assert adapter._reactions_enabled() is True
    assert adapter_mod._token_and_url(PlatformConfig())[1] == 'https://kokoro.io'

    # Edits apply to a running adapter without a restart; a cleared field falls back to the default.
    save_form(require_mention=True, bot_screen_name='Renamed')
    assert adapter._require_mention() is True
    assert adapter._screen_name == 'renamed'
    save_form(bot_screen_name='')
    assert adapter._screen_name == ''


def test_desktop_form_gates_inbound_messages(desktop):
    save_form(free_response_channels='general')

    async def body():
        async with FakeKokoro() as fake:
            config = PlatformConfig(enabled=True, extra={'access_token': fake.token, 'url': fake.url})
            adapter = adapter_mod.KokoroIOAdapter(config)
            adapter.received = []

            async def capture(event):
                adapter.received.append(event)

            adapter.handle_message = capture
            assert await adapter.connect() is True
            try:
                await fake.push('message_created', message(31, content='no mention needed'))
                await eventually(lambda: adapter.received)
                return adapter.received[0].text
            finally:
                await adapter.disconnect()

    assert run(body()) == 'no mention needed'


def test_desktop_allowed_users_reach_the_gateway_allowlist(desktop):
    adapter = adapter_mod.KokoroIOAdapter(PlatformConfig(enabled=True))
    assert 'allowed_users' not in adapter.config.extra
    save_form(allowed_users='USERPROF1, USERPROF2')
    adapter._sync_allowed_users()
    assert adapter.config.extra['allowed_users'] == 'USERPROF1, USERPROF2'
    save_form(allowed_users='')
    adapter._sync_allowed_users()
    assert 'allowed_users' not in adapter.config.extra

    # A list in the kokoroio: block is left alone.
    save_form(allowed_users='USERPROF1')
    yaml_adapter = adapter_mod.KokoroIOAdapter(PlatformConfig(enabled=True, extra={'allowed_users': ['OTHER']}))
    yaml_adapter._sync_allowed_users()
    assert yaml_adapter.config.extra['allowed_users'] == ['OTHER']


def test_desktop_home_channel_is_used_when_the_env_has_none(desktop, monkeypatch):
    save_form(home_channel='FORMHOME1')
    assert adapter_mod.env_enablement() is None  # no token anywhere: the platform stays off
    monkeypatch.setenv('KOKOROIO_ACCESS_TOKEN', 'secret')
    assert adapter_mod.env_enablement() == {'home_channel': {'chat_id': 'FORMHOME1', 'name': 'Home'}}
    monkeypatch.setenv('KOKOROIO_HOME_CHANNEL', 'ENVHOME01')
    assert adapter_mod.env_enablement()['home_channel']['chat_id'] == 'ENVHOME01'


def test_a_context_without_get_config_reads_no_form(registered):
    assert adapter_mod._plugin_config is None
    assert adapter_mod._plugin_setting('require_mention') is None


# --- connection -----------------------------------------------------------------------------


def test_connect_subscribes_with_the_token_header():
    async def body():
        async with connected() as (fake, adapter):
            assert fake.subscriptions == 1
            headers = fake.ws_headers[0]
            assert headers['X-Access-Token'] == 'bot-token'
            assert headers['Sec-WebSocket-Protocol'] == 'actioncable-v1-json'
            assert adapter.is_connected

    run(body())


def test_connect_fails_permanently_when_the_bot_is_refused():
    async def body():
        async with FakeKokoro() as fake:
            fake.token = 'other-token'
            adapter = make_adapter(FakeKokoro(), url=fake.url)
            assert await adapter.connect() is False
            return adapter

    adapter = run(body())
    assert adapter.has_fatal_error
    assert adapter.fatal_error_code == 'kokoroio_auth_error'
    assert adapter.fatal_error_retryable is False


def test_connect_failure_to_reach_the_server_is_retryable():
    async def body():
        async with FakeKokoro() as fake:
            url = fake.url
        adapter = make_adapter(FakeKokoro(), url=url)
        assert await adapter.connect() is False
        return adapter

    adapter = run(body())
    assert adapter.fatal_error_code == 'connect_failed'
    assert adapter.fatal_error_retryable is True


def test_reconnects_after_the_server_closes_the_socket(monkeypatch):
    monkeypatch.setattr(adapter_mod, 'RECONNECT_BASE_DELAY', 0.05)

    async def body():
        async with connected() as (fake, adapter):
            await fake.drop_connections()
            await eventually(lambda: fake.subscriptions == 2)
            await fake.push('message_created', message(5, content=f'{mention()} back'))
            await eventually(lambda: adapter.received)
            assert adapter.received[0].text == 'back'

    run(body())


def test_reconnects_when_pings_stop(monkeypatch):
    monkeypatch.setattr(adapter_mod, 'PING_TIMEOUT', 0.3)
    monkeypatch.setattr(adapter_mod, 'RECONNECT_BASE_DELAY', 0.05)

    async def body():
        async with connected() as (fake, adapter):
            fake.pinging = False
            await eventually(lambda: fake.connections >= 2)
            fake.pinging = True
            await eventually(lambda: fake.subscriptions >= 2)

    run(body())


def test_unauthorized_on_reconnect_stops_and_reports_a_fatal_error(monkeypatch):
    monkeypatch.setattr(adapter_mod, 'RECONNECT_BASE_DELAY', 0.05)

    async def body():
        async with connected() as (fake, adapter):
            notified = asyncio.Event()

            async def on_fatal(_adapter):
                notified.set()

            adapter.set_fatal_error_handler(on_fatal)
            fake.token = 'rotated'
            await fake.drop_connections()
            await asyncio.wait_for(notified.wait(), timeout=5)
            assert adapter.fatal_error_code == 'kokoroio_auth_error'
            assert adapter.fatal_error_retryable is False
            connections = fake.connections
            await asyncio.sleep(0.3)
            assert fake.connections == connections  # no reconnect loop against a refused token

    run(body())


# --- inbound --------------------------------------------------------------------------------


def test_mentioned_channel_message_reaches_the_gateway():
    async def body():
        async with connected() as (fake, adapter):
            await fake.push('message_created', message(11, content=f'{mention()} what is up?'))
            await eventually(lambda: adapter.received)
            return adapter.received[0]

    event = run(body())
    assert isinstance(event, MessageEvent)
    assert (event.text, event.message_type, event.message_id) == ('what is up?', MessageType.TEXT, '11')
    source = event.source
    assert (source.platform, source.chat_id, source.chat_name, source.chat_type) == (
        Platform('kokoroio'),
        CHANNEL,
        'general',
        'group',
    )
    assert (source.user_id, source.user_name, source.is_bot) == (USER_PROFILE, 'Alice', False)


def test_unmentioned_duplicate_and_unknown_events_are_dropped():
    async def body():
        async with connected() as (fake, adapter):
            await fake.push('message_created', message(20, content='chatter'))
            await fake.push('reaction_added', {'event': 'reaction_added', 'emoji': '👍'})
            await fake.push('something_new', {})
            await fake.push('message_created', message(21, content=f'{mention()} one'))
            await fake.push('message_created', message(21, content=f'{mention()} one'))
            await fake.push('message_created', message(22, kind='direct_message', content='/new'))
            await eventually(lambda: len(adapter.received) >= 2)
            await asyncio.sleep(0.1)
            return adapter.received

    received = run(body())
    assert [(e.message_id, e.text, e.message_type) for e in received] == [
        ('21', 'one', MessageType.TEXT),
        ('22', '/new', MessageType.COMMAND),
    ]


def test_free_response_channel_from_config():
    async def body():
        async with connected(free_response_channels=['general']) as (fake, adapter):
            await fake.push('message_created', message(30, content='no mention needed'))
            await eventually(lambda: adapter.received)
            return adapter.received[0].text

    assert run(body()) == 'no mention needed'


def test_uploaded_images_are_downloaded_for_authorized_senders(monkeypatch):
    monkeypatch.setattr(adapter_mod, 'ssrf_checked_aiohttp_get', lambda session, url, **kw: session.get(url, **kw))

    async def body():
        async with connected() as (fake, adapter):
            adapter.set_authorization_check(lambda *args, **kwargs: True)
            image = {
                'url': None,
                'position': 0,
                'data': {'type': 'UploadedImage'},
                'image': {'url': f'{fake.url}/images/cat.png', 'content_type': 'image/png'},
            }
            await fake.push('message_created', message(40, content=mention(), embed_contents=[image]))
            await eventually(lambda: adapter.received)
            return adapter.received[0]

    event = run(body())
    assert event.message_type == MessageType.PHOTO
    assert event.media_types == ['image/png']
    assert Path(event.media_urls[0]).read_bytes() == PNG


def test_images_from_unverified_senders_are_not_downloaded():
    async def body():
        async with connected() as (fake, adapter):
            image = {
                'url': None,
                'position': 0,
                'data': {},
                'image': {'url': f'{fake.url}/images/cat.png', 'content_type': 'image/png'},
            }
            await fake.push('message_created', message(41, content=f'{mention()} look', embed_contents=[image]))
            await eventually(lambda: adapter.received)
            return adapter.received[0]

    event = run(body())
    assert (event.text, event.media_urls, event.message_type) == ('look', [], MessageType.TEXT)


# --- outbound -------------------------------------------------------------------------------


def test_send_posts_and_splits_long_text():
    async def body():
        async with connected() as (fake, adapter):
            short = await adapter.send(CHANNEL, 'see [docs](https://example.com)')
            long = await adapter.send(CHANNEL, 'word ' * 2000)
            return fake, short, long

    fake, short, long = run(body())
    posts = fake.calls('POST', '/api/v1/bot/channels/')
    assert short.success and short.message_id
    assert posts[0]['json'] == {'message': 'see docs (https://example.com)'}
    assert long.success and len(posts) == 4
    assert all(len(p['json']['message']) <= 4000 for p in posts[1:])


def test_streamed_reply_updates_then_completes_one_message():
    async def body():
        async with connected() as (fake, adapter):
            first = await adapter.send(CHANNEL, 'Hel', metadata={'expect_edits': True})
            mid = first.message_id
            one = await adapter.edit_message(CHANNEL, mid, 'Hello')
            two = await adapter.edit_message(CHANNEL, mid, 'Hello wor')
            final = await adapter.edit_message(CHANNEL, mid, 'Hello world', finalize=True)
            after = await adapter.edit_message(CHANNEL, mid, 'late')
            return fake, mid, (first, one, two, final, after)

    fake, mid, (first, one, two, final, after) = run(body())
    assert fake.calls('POST', '/api/v1/bot/channels/')[0]['json'] == {'message': 'Hel', 'streaming': True}
    assert [c['json'] for c in fake.calls('PATCH')] == [
        {'message': 'Hello', 'sequence': 1},
        {'message': 'Hello wor', 'sequence': 2},
    ]
    assert fake.calls('POST', f'/api/v1/bot/messages/{mid}/complete')[0]['json'] == {'message': 'Hello world'}
    assert all(r.success for r in (first, one, two, final))
    assert not after.success
    assert fake.messages[int(mid)]['streaming'] is False


def test_throttled_update_is_skipped_not_failed():
    async def body():
        async with connected() as (fake, adapter):
            first = await adapter.send(CHANNEL, '', metadata={'expect_edits': True})
            fake.update_status = 429
            return await adapter.edit_message(CHANNEL, first.message_id, 'more')

    result = run(body())
    assert result.success and result.raw_response == {'skipped': True}


def test_finished_or_unknown_messages_cannot_be_edited():
    async def body():
        async with connected() as (fake, adapter):
            plain = await adapter.send(CHANNEL, 'final answer')
            return await adapter.edit_message(CHANNEL, plain.message_id, 'changed', finalize=True), fake

    result, fake = run(body())
    assert not result.success
    assert not fake.calls('PATCH') and not fake.calls('POST', '/api/v1/bot/messages/')


def test_disconnect_finishes_streams_left_open():
    async def body():
        async with FakeKokoro() as fake:
            adapter = make_adapter(fake)
            assert await adapter.connect()
            first = await adapter.send(CHANNEL, 'partial', metadata={'expect_edits': True})
            await adapter.disconnect()
            return fake, int(first.message_id)

    fake, mid = run(body())
    assert fake.messages[mid]['streaming'] is False
    assert fake.messages[mid]['content'] == 'partial'


def test_delete_message_only_removes_streaming_messages():
    async def body():
        async with connected() as (fake, adapter):
            streaming = await adapter.send(CHANNEL, 'draft', metadata={'expect_edits': True})
            plain = await adapter.send(CHANNEL, 'kept')
            return (
                fake,
                await adapter.delete_message(CHANNEL, streaming.message_id),
                await adapter.delete_message(CHANNEL, plain.message_id),
                int(streaming.message_id),
            )

    fake, deleted, kept, mid = run(body())
    assert (deleted, kept) == (True, False)
    assert fake.messages[mid]['status'] == 'deleted_by_publisher'


def test_send_image_file_uploads_then_attaches(tmp_path):
    image = tmp_path / 'chart.png'
    image.write_bytes(PNG)

    async def body():
        async with connected() as (fake, adapter):
            result = await adapter.send_image(CHANNEL, image.as_uri(), caption='a chart')
            return fake, result

    fake, result = run(body())
    assert result.success
    assert fake.calls('POST', '/api/v1/image_uploads')[0]['upload']['filename'] == 'chart.png'
    assert fake.calls('POST', '/api/v1/bot/channels/')[0]['json'] == {
        'message': 'a chart',
        'image_signed_ids': ['signed-chart.png'],
    }


def test_api_errors_map_to_send_results():
    async def body():
        async with connected() as (fake, adapter):
            fake.token = 'rotated'  # the REST call now gets 401
            return await adapter.send(CHANNEL, 'hello')

    result = run(body())
    assert not result.success and result.error_kind == 'forbidden' and not result.retryable


def test_processing_reactions():
    async def body():
        async with connected() as (fake, adapter):
            event = MessageEvent(text='hi', message_id='77')
            await adapter.on_processing_start(event)
            await adapter.on_processing_complete(event, ProcessingOutcome.FAILURE)
            await adapter.on_processing_start(event)
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
            return [(r['method'], r['match']['emoji']) for r in fake.requests]

    assert run(body()) == [('PUT', '👀'), ('DELETE', '👀'), ('PUT', '❌'), ('PUT', '👀'), ('DELETE', '👀')]


def test_processing_reactions_can_be_turned_off():
    async def body():
        async with connected(reactions=False) as (fake, adapter):
            await adapter.on_processing_start(MessageEvent(text='hi', message_id='77'))
            return fake.requests

    assert run(body()) == []


def test_screen_name_is_learned_from_the_bots_own_message():
    async def body():
        async with FakeKokoro() as fake:
            adapter = make_adapter(fake, bot_screen_name='')
            assert await adapter.connect()
            try:
                await fake.push('message_created', message(50, content=f'{mention()} early'))
                await asyncio.sleep(0.2)
                assert adapter.received == []
                await adapter.send(CHANNEL, 'hello')
                await fake.push('message_created', message(51, content=f'{mention()} now'))
                await eventually(lambda: adapter.received)
                return adapter.received[0].text
            finally:
                await adapter.disconnect()

    assert run(body()) == 'now'


def test_get_chat_info_uses_channels_seen_in_messages():
    async def body():
        async with connected() as (fake, adapter):
            await fake.push('message_created', message(60, content=f'{mention()} hi'))
            await eventually(lambda: adapter.received)
            return await adapter.get_chat_info(CHANNEL), await adapter.get_chat_info('UNKNOWN')

    known, unknown = run(body())
    assert known == {'name': 'general', 'type': 'group', 'chat_id': CHANNEL}
    assert unknown == {'name': 'UNKNOWN', 'type': 'group', 'chat_id': 'UNKNOWN'}


# --- standalone send (cron without a gateway) -------------------------------------------------


def test_standalone_send(tmp_path):
    image = tmp_path / 'report.png'
    image.write_bytes(PNG)

    async def body():
        async with FakeKokoro() as fake:
            config = PlatformConfig(extra={'access_token': fake.token, 'url': fake.url})
            result = await adapter_mod.standalone_send(
                config, CHANNEL, 'daily report', media_files=[{'path': str(image)}]
            )
            return fake, result

    fake, result = run(body())
    assert result['success'] is True and result['platform'] == 'kokoroio'
    assert fake.calls('POST', '/api/v1/bot/channels/')[0]['json'] == {
        'message': 'daily report',
        'image_signed_ids': ['signed-report.png'],
    }


def test_standalone_send_without_a_token_is_retryable_nothing_sent():
    result = run(adapter_mod.standalone_send(PlatformConfig(), CHANNEL, 'x'))
    assert result.get('success') is not True
    assert result.get('retryable') is True


def test_disconnect_drops_the_streaming_cursor_from_an_unfinished_reply():
    async def body():
        async with FakeKokoro() as fake:
            adapter = make_adapter(fake)
            assert await adapter.connect()
            first = await adapter.send(CHANNEL, 'Hel ▉', metadata={'expect_edits': True})
            await adapter.edit_message(CHANNEL, first.message_id, 'Hello wor ▉')
            await adapter.disconnect()
            return fake.messages[int(first.message_id)]

    stored = run(body())
    assert (stored['streaming'], stored['content']) == (False, 'Hello wor')


def test_a_failed_connect_releases_the_token_lock():
    released = []

    async def body():
        async with FakeKokoro() as fake:
            refused = make_adapter(fake)
            refused._token = 'stale-token'
            original = refused._release_platform_lock

            def release():
                released.append(refused._platform_lock_identity)
                original()

            refused._release_platform_lock = release
            assert await refused.connect() is False

    run(body())
    assert released == ['stale-token']
