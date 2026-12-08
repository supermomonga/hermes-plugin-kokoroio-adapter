"""kokoro.io gateway adapter for Hermes Agent.

Inbound events arrive over the kokoro.io Bot WebSocket API (Action Cable ``BotEventsChannel``), so
the bot needs no public callback URL. Replies go out through the Bot REST API. When Hermes
streaming is on, a reply grows inside one kokoro.io message: it is created with
``streaming: true``, updated with the full text so far, and finished with ``complete``.

Environment variables (``kokoroio:`` keys in config.yaml and Desktop setting keys in brackets):
    KOKOROIO_ACCESS_TOKEN            [access_token] Bot access token (required)
    KOKOROIO_URL                     [url] Server URL (default https://kokoro.io)
    KOKOROIO_BOT_SCREEN_NAME         [bot_screen_name] The bot's screen name, to recognize mentions
    KOKOROIO_REQUIRE_MENTION         [require_mention] Outside DMs, only answer mentions (default true)
    KOKOROIO_FREE_RESPONSE_CHANNELS  [free_response_channels] Channels answered without a mention
    KOKOROIO_ALLOWED_CHANNELS        [allowed_channels] When set, every other channel is ignored
    KOKOROIO_REACTIONS               [reactions] React with 👀 while working, ❌ on failure (default true)
    KOKOROIO_ALLOWED_USERS           [allowed_users] Comma-separated profile IDs allowed to talk to the bot
    KOKOROIO_ALLOW_ALL_USERS         Allow everyone in the bot's channels
    KOKOROIO_HOME_CHANNEL            [home_channel] Channel ID for cron / notification delivery

The Hermes Desktop form (Settings ▸ Plugins ▸ kokoroio, the ``config_schema`` in plugin.yaml) saves
under ``plugins.entries.kokoroio.settings``; the token goes to ``.env`` as KOKOROIO_ACCESS_TOKEN. A
setting is read from the env first, then the ``kokoroio:`` block, then the Desktop form.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import mimetypes
import random
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import (
    apply_yaml_bridge,
    env_is_connected,
    extra_or_secret,
    get_scoped_secret,
    request_never_left,
    seed_extra_from_env,
    send_error,
)
from gateway.platforms.base import (
    BasePlatformAdapter,
    SendResult,
    cache_image_from_bytes_async,
    gateway_trust_env,
    read_httpx_body_with_limit,
    resolve_channel_prompt,
)
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.platforms.helpers import MessageDeduplicator, cancel_task, ssrf_checked_aiohttp_get

from . import cable
from .inbound import (
    MAX_MESSAGE_LENGTH,
    ImageRef,
    format_outbound,
    gate_message,
    normalize_screen_name,
    parse_list,
    parse_message,
)
from .rest import DEFAULT_BASE_URL, USER_AGENT, KokoroAPIError, KokoroClient

logger = logging.getLogger(__name__)

PLATFORM_NAME = 'kokoroio'
LABEL = 'kokoro.io'

ENV_TOKEN = 'KOKOROIO_ACCESS_TOKEN'
ENV_URL = 'KOKOROIO_URL'
ENV_SCREEN_NAME = 'KOKOROIO_BOT_SCREEN_NAME'
ENV_REQUIRE_MENTION = 'KOKOROIO_REQUIRE_MENTION'
ENV_FREE_CHANNELS = 'KOKOROIO_FREE_RESPONSE_CHANNELS'
ENV_ALLOWED_CHANNELS = 'KOKOROIO_ALLOWED_CHANNELS'
ENV_REACTIONS = 'KOKOROIO_REACTIONS'
ENV_ALLOWED_USERS = 'KOKOROIO_ALLOWED_USERS'
ENV_ALLOW_ALL = 'KOKOROIO_ALLOW_ALL_USERS'
ENV_HOME = 'KOKOROIO_HOME_CHANNEL'

ACK_EMOJI = '\U0001f440'  # 👀
FAIL_EMOJI = '❌'  # ❌

# The server pings every 3 seconds; this much silence means the socket is dead.
PING_TIMEOUT = 15.0
SUBSCRIBE_TIMEOUT = 20.0
RECONNECT_BASE_DELAY, RECONNECT_MAX_DELAY, RECONNECT_JITTER = 1.0, 60.0, 0.2
EVENT_QUEUE_SIZE = 1000
# Streaming messages remembered for edits; older ones are auto-finished by the server after 5 minutes.
STREAM_TRACK_LIMIT = 256
STREAM_CURSOR = '\u2589'  # ▉, the end of Hermes' default streaming cursor " ▉"

_FALSE = {'false', '0', 'no', 'off'}


class _AuthRejected(Exception):
    """The server refused the bot: disabled, deleted, or the token changed."""


def _flag(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower() if value is not None else ''
    return default if not text else text not in _FALSE


def _message_id(data: Any) -> str:
    value = data.get('id') if isinstance(data, dict) else None
    return str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) and str(value) else ''


# ``ctx.get_config`` of the plugin context, set by register(): it reads the Hermes Desktop form
# (``plugins.entries.<plugin id>.settings``) of the active profile.
_plugin_config: Callable[[str, Any], Any] | None = None


def _plugin_setting(key: str) -> Any:
    """A value saved in the Desktop form, or None when it is not set (a blank field is not set)."""
    getter = _plugin_config
    if getter is None:
        return None
    try:
        value = getter(key, None)
    except Exception:
        logger.debug('kokoro.io: cannot read plugin setting %r', key, exc_info=True)
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _config_value(extra: dict | None, key: str, env: str, default: Any = '', *, blank_is_unset: bool = True) -> Any:
    """The env var, then the ``kokoroio:`` block (``extra``), then the Desktop form, then ``default``."""
    saved = _plugin_setting(key)
    return extra_or_secret(extra or {}, key, env, default if saved is None else saved, blank_is_unset=blank_is_unset)


def _token_and_url(config: Any) -> tuple[str, str]:
    """(token, base URL): explicit env first, then this profile's config."""
    extra = getattr(config, 'extra', None) or {}
    token = str(extra_or_secret(extra, 'access_token', ENV_TOKEN) or getattr(config, 'token', None) or '').strip()
    url = str(_config_value(extra, 'url', ENV_URL, DEFAULT_BASE_URL) or DEFAULT_BASE_URL).strip().rstrip('/')
    return token, url or DEFAULT_BASE_URL


def _api_failure(exc: BaseException) -> SendResult:
    """A REST failure as a ``SendResult``. Only failures that provably created nothing are retryable."""
    if isinstance(exc, KokoroAPIError):
        kind = {401: 'forbidden', 403: 'forbidden', 404: 'not_found', 429: 'rate_limited'}.get(exc.status)
        if kind is None and exc.status == 400 and 'too long' in exc.message.lower():
            kind = 'too_long'
        return SendResult(
            success=False,
            error=str(exc),
            retryable=exc.status == 429,
            retry_after=exc.retry_after,
            error_kind=kind or 'unknown',
        )
    never_left = request_never_left(exc)
    return SendResult(
        success=False,
        error=f'kokoro.io request failed: {type(exc).__name__}: {exc}',
        retryable=never_left,
        error_kind='transient' if never_left else 'unknown',
    )


def _transport_errors() -> tuple[type[BaseException], ...]:
    import aiohttp

    return (aiohttp.ClientError, TimeoutError, OSError)


def check_requirements() -> bool:
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        logger.warning('kokoro.io: aiohttp is not installed')
        return False
    return True


def validate_config(config: Any) -> bool:
    token, url = _token_and_url(config)
    if not token:
        logger.debug('kokoro.io: %s is not set', ENV_TOKEN)
        return False
    try:
        cable.cable_url(url)
    except ValueError:
        logger.warning('kokoro.io: %s must start with http:// or https://', ENV_URL)
        return False
    return True


_env_token_is_set = env_is_connected(ENV_TOKEN)


def is_connected(config: Any) -> bool:
    """Configured when the token is in the env (``.env``) or in this platform's config."""
    if _env_token_is_set(config):
        return True
    extra = getattr(config, 'extra', None) or {}
    return bool(str(getattr(config, 'token', None) or extra.get('access_token') or '').strip())


class KokoroIOAdapter(BasePlatformAdapter):
    """Gateway adapter for kokoro.io bots."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    # Streaming messages must be finished with ``complete`` even when the text did not change.
    REQUIRES_EDIT_FINALIZE = True
    splits_long_messages = True  # send() chunks with truncate_message(MAX_MESSAGE_LENGTH)
    supports_code_blocks = True
    serial_receive_loop = True  # one worker hands events to the gateway in arrival order

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        self._token, self._base_url = _token_and_url(config)
        self._cable_url = ''
        self._learned_screen_name = ''  # from the bot's own post, when no screen name is configured
        # The gateway's allowlist check reads ``extra['allowed_users']`` when no env allowlist is set.
        # Unless the ``kokoroio:`` block sets it, it follows the Desktop form (see _sync_allowed_users).
        self._allowed_users_from_form = 'allowed_users' not in (config.extra or {})
        self._sync_allowed_users()
        self._session: Any = None  # aiohttp.ClientSession
        self._client: KokoroClient | None = None
        self._ws: Any = None
        self._ws_task: asyncio.Task | None = None
        self._worker_task: asyncio.Task | None = None
        self._events: asyncio.Queue[cable.Frame] | None = None
        self._closing = False
        self._dedup = MessageDeduplicator()
        self._channels: dict[str, tuple[str, str]] = {}  # channel ID -> (name, chat type)
        # Streaming message ID -> [last sequence, last text sent].
        self._streams: OrderedDict[str, list] = OrderedDict()

    @property
    def name(self) -> str:
        return LABEL

    # --- settings (read per use so a config reload applies without a reconnect) ---

    def _setting(self, key: str, env: str, default: Any = '') -> Any:
        return _config_value(self.config.extra, key, env, default, blank_is_unset=False)

    @property
    def _screen_name(self) -> str:
        configured = normalize_screen_name(_config_value(self.config.extra, 'bot_screen_name', ENV_SCREEN_NAME))
        return configured or self._learned_screen_name

    def _sync_allowed_users(self) -> None:
        """Mirror the Desktop form's allowed users into ``extra`` so edits apply without a restart."""
        if not self._allowed_users_from_form:
            return
        saved = _plugin_setting('allowed_users')
        if self.config.extra is None:
            self.config.extra = {}
        if saved is None:
            self.config.extra.pop('allowed_users', None)
        else:
            self.config.extra['allowed_users'] = saved

    def _require_mention(self) -> bool:
        return _flag(self._setting('require_mention', ENV_REQUIRE_MENTION, None), True)

    def _reactions_enabled(self) -> bool:
        return _flag(self._setting('reactions', ENV_REACTIONS, None), True)

    # --- lifecycle ---

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        import aiohttp

        if not self._token:
            logger.error('kokoro.io: %s is not set', ENV_TOKEN)
            self._set_fatal_error('config_missing', f'{ENV_TOKEN} is not set', retryable=False)
            return False
        try:
            self._cable_url = cable.cable_url(self._base_url)
        except ValueError as exc:
            self._set_fatal_error('config_invalid', str(exc), retryable=False)
            return False
        if not self._acquire_platform_lock(PLATFORM_NAME, self._token, 'kokoro.io bot token'):
            return False

        self._closing = False
        self._session = aiohttp.ClientSession(trust_env=gateway_trust_env())
        self._client = KokoroClient(self._session, self._base_url, self._token)
        # Before the handshake: an event can arrive between the confirmation and the listener.
        self._events = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        try:
            ws = await self._open_socket()
        except Exception as exc:
            await self._close_transport()
            with contextlib.suppress(Exception):
                self._release_platform_lock()
            if isinstance(exc, _AuthRejected):
                logger.error('kokoro.io: the server rejected the bot (%s)', exc)
                self._set_fatal_error('kokoroio_auth_error', self._auth_error_text(exc), retryable=False)
            else:
                logger.error('kokoro.io: could not connect to %s: %s', self._cable_url, exc)
                self._set_fatal_error('connect_failed', f'kokoro.io WebSocket connection failed: {exc}', retryable=True)
            return False

        self._worker_task = asyncio.create_task(self._event_worker())
        self._ws_task = asyncio.create_task(self._ws_loop(ws))
        self._mark_connected()
        self._wire_plugin_handlers(None)
        if not self._screen_name and self._require_mention():
            logger.warning(
                'kokoro.io: %s is not set, so mentions of the bot cannot be recognized; outside DMs the bot '
                'only answers in free-response channels until it learns its name from its first message',
                ENV_SCREEN_NAME,
            )
        logger.info('kokoro.io: connected to %s', self._base_url)
        return True

    async def disconnect(self) -> None:
        self._closing = True
        await cancel_task(self._ws_task)
        await cancel_task(self._worker_task)
        self._ws_task = self._worker_task = None
        await self._finish_open_streams()
        await self._close_transport()
        with contextlib.suppress(Exception):
            self._release_platform_lock()
        self._mark_disconnected()
        logger.info('kokoro.io: disconnected')

    async def _close_transport(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        session, self._session = self._session, None
        self._client = None
        if session is not None and not session.closed:
            with contextlib.suppress(Exception):
                await session.close()

    async def _finish_open_streams(self) -> None:
        """Finish streaming messages left open so viewers are not left with a half-written reply."""
        client = self._client
        streams, self._streams = list(self._streams.items()), OrderedDict()
        if client is None:
            return
        for message_id, (_sequence, text) in streams:
            # The last preview may end with Hermes' typing cursor (" ▉").
            final = text.rstrip().removesuffix(STREAM_CURSOR).rstrip()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.complete_streaming_message(message_id, final), timeout=5.0)

    @staticmethod
    def _auth_error_text(exc: BaseException) -> str:
        return (
            f'kokoro.io refused the bot connection ({exc}). The bot is disabled or deleted, or '
            f"{ENV_TOKEN} is not that bot's current access token."
        )

    # --- WebSocket ---

    def _ws_headers(self) -> dict[str, str]:
        return {'X-Access-Token': self._token, 'User-Agent': USER_AGENT}

    async def _receive_frame(self, ws: Any, timeout: float) -> cable.Frame | None:
        """Next Action Cable frame; ``None`` once the socket is closed. Raises ``TimeoutError``."""
        import aiohttp

        msg = await ws.receive(timeout=timeout)
        if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
            return cable.parse_frame(msg.data) or cable.Frame(cable.UNKNOWN)
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.ERROR,
        ):
            return None
        return cable.Frame(cable.UNKNOWN)

    @staticmethod
    def _check_refusal(frame: cable.Frame) -> None:
        if frame.kind == cable.REJECT:
            raise _AuthRejected('subscription rejected; is this a bot token?')
        if frame.kind == cable.DISCONNECT and (frame.reason == cable.UNAUTHORIZED or not frame.reconnect):
            raise _AuthRejected(frame.reason or 'disconnected')

    async def _open_socket(self) -> Any:
        """Connect to ``/cable`` and subscribe to ``BotEventsChannel``; returns the socket once confirmed."""
        ws = await self._session.ws_connect(
            self._cable_url, headers=self._ws_headers(), protocols=cable.SUBPROTOCOLS, autoping=True
        )
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + SUBSCRIBE_TIMEOUT
            subscribed = sent = False
            while not subscribed:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError('no subscription confirmation from kokoro.io')
                frame = await self._receive_frame(ws, remaining)
                if frame is None:
                    raise ConnectionError('kokoro.io closed the WebSocket during the handshake')
                self._check_refusal(frame)
                if frame.kind == cable.DISCONNECT:
                    raise ConnectionError(f'kokoro.io disconnected during the handshake ({frame.reason})')
                if frame.kind == cable.WELCOME and not sent:
                    await ws.send_str(cable.subscribe_command())
                    sent = True
                elif frame.kind == cable.CONFIRM:
                    subscribed = True
                elif frame.kind == cable.EVENT:
                    self._enqueue(frame)
        except BaseException:
            with contextlib.suppress(Exception):
                await ws.close()
            raise
        self._ws = ws
        return ws

    async def _listen(self, ws: Any) -> None:
        """Read frames until the socket closes, goes quiet, or the server asks to reconnect."""
        while not self._closing:
            try:
                frame = await self._receive_frame(ws, PING_TIMEOUT)
            except TimeoutError:
                logger.warning('kokoro.io: no ping for %.0fs; reconnecting', PING_TIMEOUT)
                return
            if frame is None:
                logger.info('kokoro.io: WebSocket closed by the server')
                return
            self._check_refusal(frame)
            if frame.kind == cable.EVENT:
                self._enqueue(frame)
            elif frame.kind == cable.DISCONNECT:
                logger.info('kokoro.io: server asked to reconnect (%s)', frame.reason or 'no reason')
                return

    async def _ws_loop(self, ws: Any) -> None:
        """Keep the subscription alive, reconnecting with exponential backoff and jitter."""
        delay = RECONNECT_BASE_DELAY
        while not self._closing:
            if ws is None:
                try:
                    ws = await self._open_socket()
                except asyncio.CancelledError:
                    raise
                except _AuthRejected as exc:
                    await self._fail_auth(exc)
                    return
                except Exception as exc:
                    logger.warning('kokoro.io: reconnect failed (%s); retrying in %.0fs', exc, delay)
                    await asyncio.sleep(delay + delay * RECONNECT_JITTER * random.random())
                    delay = min(delay * 2, RECONNECT_MAX_DELAY)
                    continue
                logger.info('kokoro.io: WebSocket reconnected; events sent while it was down are lost')
                delay = RECONNECT_BASE_DELAY
            try:
                await self._listen(ws)
            except asyncio.CancelledError:
                raise
            except _AuthRejected as exc:
                await self._fail_auth(exc)
                return
            except Exception as exc:
                logger.warning('kokoro.io: WebSocket error: %s', exc)
            finally:
                self._ws = None
                with contextlib.suppress(Exception):
                    await ws.close()
            ws = None
            if self._closing:
                return
            await asyncio.sleep(delay + delay * RECONNECT_JITTER * random.random())
            delay = min(delay * 2, RECONNECT_MAX_DELAY)

    async def _fail_auth(self, exc: BaseException) -> None:
        logger.error('kokoro.io: the server rejected the bot (%s); stopping', exc)
        self._set_fatal_error('kokoroio_auth_error', self._auth_error_text(exc), retryable=False)
        await self._notify_fatal_error()

    def _enqueue(self, frame: cable.Frame) -> None:
        if self._events is None:
            self._events = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        try:
            self._events.put_nowait(frame)
        except asyncio.QueueFull:
            logger.warning('kokoro.io: event queue full; dropping a %s event', frame.event)

    async def _event_worker(self) -> None:
        assert self._events is not None
        while True:
            frame = await self._events.get()
            try:
                await self._handle_event(frame.event, frame.data)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('kokoro.io: failed to handle a %s event', frame.event)

    async def _handle_event(self, event: str, data: Any) -> None:
        if event == 'message_created':
            await self._on_message_created(data)
        else:  # reaction_added / reaction_removed, and event types added later
            logger.debug('kokoro.io: ignoring %s event', event)

    # --- inbound ---

    def _remember_channel(self, channel_id: str, name: str, chat_type: str) -> None:
        self._channels[channel_id] = (name or channel_id, chat_type)

    async def _on_message_created(self, data: Any) -> None:
        msg = parse_message(data, self._base_url)
        if msg is None or self._dedup.is_duplicate(msg.message_id):
            return
        self._remember_channel(msg.channel_id, msg.channel_name, msg.chat_type)
        self._sync_allowed_users()
        text = gate_message(
            msg,
            screen_name=self._screen_name,
            require_mention=self._require_mention(),
            free_response_channels=parse_list(self._setting('free_response_channels', ENV_FREE_CHANNELS)),
            allowed_channels=parse_list(self._setting('allowed_channels', ENV_ALLOWED_CHANNELS)),
        )
        if text is None:
            logger.debug('kokoro.io: not for the bot: message %s in channel %s', msg.message_id, msg.channel_id)
            return
        media_urls: list[str] = []
        media_types: list[str] = []
        # Downloading spends bandwidth and disk on a sender-chosen file: only for authorized senders.
        if (
            msg.images
            and self._is_sender_authorized(msg.user_id, msg.chat_type, msg.channel_id, is_bot=msg.is_bot) is True
        ):
            media_urls, media_types = await self._download_images(msg.images)
        if not text and not media_urls:
            return
        if text.startswith('/'):
            message_type = MessageType.COMMAND
        elif media_urls:
            message_type = MessageType.PHOTO
        else:
            message_type = MessageType.TEXT
        source = self.build_source(
            chat_id=msg.channel_id,
            chat_name=msg.channel_name or None,
            chat_type=msg.chat_type,
            user_id=msg.user_id,
            user_name=msg.user_name,
            is_bot=msg.is_bot,
            message_id=msg.message_id,
        )
        await self.handle_message(
            MessageEvent(
                text=text,
                message_type=message_type,
                source=source,
                raw_message=data,
                message_id=msg.message_id,
                media_urls=media_urls,
                media_types=media_types,
                channel_prompt=resolve_channel_prompt(self.config.extra or {}, msg.channel_id, None),
            )
        )

    async def _download_images(self, images: tuple[ImageRef, ...]) -> tuple[list[str], list[str]]:
        import aiohttp

        paths: list[str] = []
        types: list[str] = []
        for image in images:
            try:
                async with ssrf_checked_aiohttp_get(
                    self._session, image.url, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    if resp.status >= 400:
                        logger.warning('kokoro.io: image download failed (HTTP %d)', resp.status)
                        continue
                    data = await read_httpx_body_with_limit(
                        resp, media_type='image', body=resp.content.iter_chunked(65536)
                    )
                    content_type = (resp.content_type or image.content_type or 'image/png').split(';')[0]
            except Exception as exc:
                logger.warning('kokoro.io: image download failed: %s', exc)
                continue
            ext = mimetypes.guess_extension(content_type) or Path(urlparse(image.url).path).suffix or '.png'
            paths.append(await cache_image_from_bytes_async(data, ext))
            types.append(content_type)
        return paths, types

    # --- outbound ---

    def _learn_identity(self, data: Any) -> None:
        """Pick up the bot's screen name from its own message when it was not configured."""
        if self._screen_name or not isinstance(data, dict):
            return
        profile = data.get('profile')
        if isinstance(profile, dict) and profile.get('type') == 'bot':
            name = normalize_screen_name(profile.get('screen_name'))
            if name:
                self._learned_screen_name = name
                logger.info('kokoro.io: recognizing mentions of @%s', name)

    def _track_stream(self, message_id: str, text: str) -> None:
        self._streams[message_id] = [0, text]
        while len(self._streams) > STREAM_TRACK_LIMIT:
            self._streams.popitem(last=False)

    def format_message(self, content: str) -> str:
        return format_outbound(content)

    async def send(
        self, chat_id: str, content: str, reply_to: str | None = None, metadata: dict[str, Any] | None = None
    ) -> SendResult:
        """Post ``content`` (kokoro.io has no threads, so ``reply_to`` is ignored).

        ``metadata["expect_edits"]`` marks the first piece of a streamed reply: it becomes a
        streaming message that ``edit_message`` updates and finishes.
        """
        client = self._client
        if client is None:
            return SendResult(
                success=False, error='kokoro.io adapter is not connected', retryable=True, error_kind='transient'
            )
        text = self.format_message(content or '')
        if (metadata or {}).get('expect_edits'):
            try:
                data = await client.create_message(chat_id, text[:MAX_MESSAGE_LENGTH], streaming=True)
            except (KokoroAPIError, *_transport_errors()) as exc:
                return _api_failure(exc)
            message_id = _message_id(data)
            if not message_id:
                return SendResult(success=False, error='kokoro.io returned no message id')
            self._learn_identity(data)
            self._track_stream(message_id, text[:MAX_MESSAGE_LENGTH])
            return SendResult(success=True, message_id=message_id, raw_response=data)
        if not text.strip():
            return SendResult(success=True)
        result = SendResult(success=True)
        for chunk in self.truncate_message(text, MAX_MESSAGE_LENGTH):
            try:
                data = await client.create_message(chat_id, chunk)
            except (KokoroAPIError, *_transport_errors()) as exc:
                return _api_failure(exc)
            self._learn_identity(data)
            result = SendResult(success=True, message_id=_message_id(data) or None, raw_response=data)
        return result

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, finalize: bool = False) -> SendResult:
        """Update a streaming message with the full text so far, or finish it (``finalize``).

        kokoro.io cannot edit finished messages, so anything else reports failure and the caller
        sends a new message instead.
        """
        message_id = str(message_id)
        client = self._client
        if client is None or message_id not in self._streams:
            return SendResult(success=False, error='kokoro.io can only edit a message that is still streaming')
        text = self.format_message(content or '')
        try:
            if finalize:
                data = await client.complete_streaming_message(message_id, text)
                self._streams.pop(message_id, None)
            else:
                state = self._streams[message_id]
                state[0] += 1
                data = await client.update_streaming_message(message_id, text, state[0])
                state[1] = text
        except KokoroAPIError as exc:
            if exc.status == 429 and not finalize:
                # The next update carries the full text, so a dropped update costs nothing.
                return SendResult(success=True, message_id=message_id, raw_response={'skipped': True})
            if exc.status in (404, 409):  # deleted, or already finished (e.g. timed out)
                self._streams.pop(message_id, None)
            return _api_failure(exc)
        except _transport_errors() as exc:
            return _api_failure(exc)
        return SendResult(success=True, message_id=message_id, raw_response=data)

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Only streaming messages can be removed: finishing one with no text deletes it."""
        message_id = str(message_id)
        client = self._client
        if client is None or message_id not in self._streams:
            return False
        try:
            await client.complete_streaming_message(message_id, '')
        except (KokoroAPIError, *_transport_errors()) as exc:
            logger.debug('kokoro.io: could not delete streaming message %s: %s', message_id, exc)
            return False
        self._streams.pop(message_id, None)
        return True

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResult:
        client = self._client
        if client is None:
            return SendResult(
                success=False, error='kokoro.io adapter is not connected', retryable=True, error_kind='transient'
            )
        path = Path(image_path)
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            return SendResult(success=False, error=f'cannot read image: {exc}', error_kind='not_found')
        content_type = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        text = self.format_message(caption or '')[:MAX_MESSAGE_LENGTH]
        try:
            signed_id = await client.upload_image(data, path.name, content_type)
            sent = await client.create_message(chat_id, text, image_signed_ids=[signed_id])
        except (KokoroAPIError, *_transport_errors()) as exc:
            return _api_failure(exc)
        self._learn_identity(sent)
        return SendResult(success=True, message_id=_message_id(sent) or None, raw_response=sent)

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResult:
        """Local files are uploaded; a web URL is posted as text, which kokoro.io expands into a preview."""
        if image_url.startswith('file://'):
            return await self.send_image_file(chat_id, unquote(urlparse(image_url).path), caption, reply_to, metadata)
        text = f'{caption}\n{image_url}' if caption else image_url
        return await self.send(
            chat_id, text, reply_to, metadata={k: v for k, v in (metadata or {}).items() if k != 'expect_edits'}
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        name, chat_type = self._channels.get(chat_id, (chat_id, 'group'))
        return {'name': name, 'type': chat_type, 'chat_id': chat_id}

    # --- reactions while the agent works ---

    async def _react(self, message_id: str, emoji: str, *, add: bool) -> bool:
        client = self._client
        if client is None or not message_id:
            return False
        try:
            if add:
                await client.add_reaction(str(message_id), emoji)
            else:
                await client.remove_reaction(str(message_id), emoji)
        except (KokoroAPIError, *_transport_errors()) as exc:
            logger.debug('kokoro.io: reaction %s on message %s failed: %s', emoji, message_id, exc)
            return False
        return True

    async def on_processing_start(self, event: MessageEvent) -> None:
        if self._reactions_enabled() and event.message_id:
            await self._react(event.message_id, ACK_EMOJI, add=True)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        if not (self._reactions_enabled() and event.message_id):
            return
        await self._react(event.message_id, ACK_EMOJI, add=False)
        if outcome == ProcessingOutcome.FAILURE:
            await self._react(event.message_id, FAIL_EMOJI, add=True)


# --- out-of-process delivery (cron without a running gateway) ----------------------------------


async def standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: str | None = None,
    media_files: list | None = None,
    force_document: bool = False,
) -> dict[str, Any]:
    """Post through the REST API without a live adapter. Images in ``media_files`` are attached."""
    try:
        import aiohttp
    except ImportError:
        return send_error('aiohttp is not installed', nothing_sent=True)
    token, base_url = _token_and_url(pconfig)
    if not token:
        return send_error(f'kokoro.io standalone send: {ENV_TOKEN} is not set', nothing_sent=True)
    sent_any = False
    try:
        async with aiohttp.ClientSession(trust_env=gateway_trust_env()) as session:
            client = KokoroClient(session, base_url, token)
            signed_ids: list[str] = []
            for media in media_files or []:
                path = media.get('path') if isinstance(media, dict) else media
                content_type = mimetypes.guess_type(str(path or ''))[0] or ''
                if not path or not content_type.startswith('image/') or not Path(path).is_file():
                    continue
                data = await asyncio.to_thread(Path(path).read_bytes)
                signed_ids.append(await client.upload_image(data, Path(path).name, content_type))
            chunks = BasePlatformAdapter.truncate_message(format_outbound(message or ''), MAX_MESSAGE_LENGTH)
            chunks = [c for c in chunks if c.strip()] or ([''] if signed_ids else [])
            message_id = None
            for index, chunk in enumerate(chunks):
                data = await client.create_message(chat_id, chunk, image_signed_ids=signed_ids if index == 0 else None)
                sent_any = True
                message_id = _message_id(data) or message_id
    except KokoroAPIError as exc:
        return send_error(f'kokoro.io send failed: {exc}', nothing_sent=not sent_any and exc.status == 429)
    except Exception as exc:
        return send_error(
            f'kokoro.io send failed: {type(exc).__name__}: {exc}', nothing_sent=not sent_any and request_never_left(exc)
        )
    if not sent_any:
        return send_error('kokoro.io send: nothing to send', nothing_sent=True)
    return {'success': True, 'platform': PLATFORM_NAME, 'chat_id': chat_id, 'message_id': message_id}


# --- configuration bridges -------------------------------------------------------------------------

_ENV_SEED = (
    (ENV_URL, 'url', None),
    (ENV_SCREEN_NAME, 'bot_screen_name', None),
    (ENV_REQUIRE_MENTION, 'require_mention', None),
    (ENV_FREE_CHANNELS, 'free_response_channels', None),
    (ENV_ALLOWED_CHANNELS, 'allowed_channels', None),
    (ENV_REACTIONS, 'reactions', None),
)

# (config.yaml ``kokoroio:`` key, env var, kind) for apply_yaml_bridge.
_YAML_BRIDGE = (
    ('url', ENV_URL, 'str'),
    ('bot_screen_name', ENV_SCREEN_NAME, 'str'),
    ('require_mention', ENV_REQUIRE_MENTION, 'lower'),
    ('free_response_channels', ENV_FREE_CHANNELS, 'csv'),
    ('allowed_channels', ENV_ALLOWED_CHANNELS, 'csv'),
    ('reactions', ENV_REACTIONS, 'lower'),
)


def env_enablement() -> dict | None:
    """Non-secret settings and the home channel from env (or the Desktop form); the token stays in the env."""
    if not is_connected(PlatformConfig()):
        return None
    seed = seed_extra_from_env(_ENV_SEED, home_env=ENV_HOME)
    home = _plugin_setting('home_channel')
    if 'home_channel' not in seed and home is not None:
        name = str(get_scoped_secret(f'{ENV_HOME}_NAME', '') or '').strip() or 'Home'
        seed['home_channel'] = {'chat_id': str(home).strip(), 'name': name}
    return seed or None


def apply_yaml_config(yaml_cfg: dict, platform_cfg: dict) -> dict | None:
    return apply_yaml_bridge(platform_cfg or {}, _YAML_BRIDGE)


PLATFORM_HINT = (
    'You are chatting on kokoro.io, a group chat service. Messages render CommonMark Markdown: fenced '
    'code blocks (syntax highlighted), inline code, bold, headings, lists and blockquotes. Tables, '
    'strikethrough, italics and [text](url) links are not rendered, so write URLs bare; kokoro.io links '
    'them and shows previews, including images. People are mentioned as @screen_name. A message holds '
    'at most 4000 characters; longer replies are split. To send an image, include '
    'MEDIA:/absolute/path/to/image in your response.'
)


def register(ctx: Any) -> None:
    """Plugin entry point, called by the Hermes plugin system."""
    global _plugin_config
    getter = getattr(ctx, 'get_config', None)
    _plugin_config = getter if callable(getter) else None
    kwargs: dict[str, Any] = dict(
        name=PLATFORM_NAME,
        label=LABEL,
        adapter_factory=KokoroIOAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=[ENV_TOKEN],
        install_hint='Needs aiohttp, which Hermes already ships',
        env_enablement_fn=env_enablement,
        apply_yaml_config_fn=apply_yaml_config,
        cron_deliver_env_var=ENV_HOME,
        standalone_sender_fn=standalone_send,
        allowed_users_env=ENV_ALLOWED_USERS,
        allow_all_env=ENV_ALLOW_ALL,
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji='💬',
        allow_update_command=True,
        platform_hint=PLATFORM_HINT,
    )
    # Fields newer cores understand; older cores reject unknown keyword arguments.
    from gateway.platform_registry import PlatformEntry

    known = {f.name for f in dataclasses.fields(PlatformEntry)}
    for key, value in (
        ('dashboard_description', 'Connect Hermes to kokoro.io channels as a bot.'),
        ('docs_url', 'https://github.com/supermomonga/hermes-plugin-kokoroio-adapter'),
        ('dashboard_env_vars', (ENV_TOKEN, ENV_SCREEN_NAME, ENV_ALLOWED_USERS, ENV_HOME)),
        # Only streaming messages can be edited, so tool progress would pile up as separate messages.
        ('display_tier', 'medium'),
        ('display_overrides', {'tool_progress': 'off'}),
        ('allowlist_suppresses_pairing', True),
    ):
        if key in known:
            kwargs[key] = value
    ctx.register_platform(**kwargs)
