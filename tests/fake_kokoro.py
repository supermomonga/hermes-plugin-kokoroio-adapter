"""A local stand-in for kokoro.io: the Bot REST endpoints and the Action Cable ``/cable`` socket."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from aiohttp import WSMsgType, web

from tests.helpers import BOT_PROFILE

PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
    b'\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7V\x85\x1e\x00\x00\x00\x00IEND\xaeB`\x82'
)


class FakeKokoro:
    def __init__(self, token: str = 'bot-token'):
        self.token = token
        self.ping_interval = 0.05
        self.pinging = True
        self.requests: list[dict[str, Any]] = []
        self.messages: dict[int, dict[str, Any]] = {}
        self.update_status: int | None = None  # force a status on PATCH (e.g. 429)
        self.connections = 0
        self.subscriptions = 0
        self.ws_headers: list[dict[str, str]] = []
        self._sockets: list[web.WebSocketResponse] = []
        self._identifiers: dict[web.WebSocketResponse, str] = {}
        self._next_id = 1000
        self.url = ''
        self._runner: web.AppRunner | None = None

        app = web.Application()
        app.router.add_get('/cable', self._cable)
        app.router.add_post('/api/v1/bot/channels/{channel_id}/messages', self._create)
        app.router.add_patch('/api/v1/bot/messages/{message_id}', self._update)
        app.router.add_post('/api/v1/bot/messages/{message_id}/complete', self._complete)
        app.router.add_put('/api/v1/bot/messages/{message_id}/reactions/{emoji}', self._reaction)
        app.router.add_delete('/api/v1/bot/messages/{message_id}/reactions/{emoji}', self._reaction)
        app.router.add_post('/api/v1/image_uploads', self._upload)
        app.router.add_get('/images/{name}', self._image)
        self._app = app

    async def __aenter__(self) -> FakeKokoro:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f'http://127.0.0.1:{port}'
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.drop_connections()
        if self._runner is not None:
            await self._runner.cleanup()

    # --- helpers for tests ---

    async def push(self, event: str, data: Any) -> None:
        for ws in list(self._sockets):
            if not ws.closed and ws in self._identifiers:
                await ws.send_json({'identifier': self._identifiers[ws], 'message': {'event': event, 'data': data}})

    async def drop_connections(self) -> None:
        for ws in list(self._sockets):
            with contextlib.suppress(Exception):
                await ws.close()

    def calls(self, method: str, path_prefix: str = '') -> list[dict[str, Any]]:
        return [r for r in self.requests if r['method'] == method and r['path'].startswith(path_prefix)]

    # --- WebSocket ---

    async def _cable(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(protocols=('actioncable-v1-json',))
        await ws.prepare(request)
        self.connections += 1
        self.ws_headers.append(dict(request.headers))
        if request.headers.get('X-Access-Token') != self.token:
            await ws.send_json({'type': 'disconnect', 'reason': 'unauthorized', 'reconnect': False})
            await ws.close()
            return ws
        self._sockets.append(ws)
        await ws.send_json({'type': 'welcome'})
        pinger = asyncio.create_task(self._ping(ws))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                command = json.loads(msg.data)
                identifier = command.get('identifier')
                # Like Action Cable: the identifier is parsed, and echoed back exactly as the client sent it.
                if command.get('command') == 'subscribe' and json.loads(identifier) == {'channel': 'BotEventsChannel'}:
                    self.subscriptions += 1
                    self._identifiers[ws] = identifier
                    await ws.send_json({'type': 'confirm_subscription', 'identifier': identifier})
        finally:
            pinger.cancel()
            self._sockets.remove(ws)
            self._identifiers.pop(ws, None)
        return ws

    async def _ping(self, ws: web.WebSocketResponse) -> None:
        with contextlib.suppress(Exception):
            while not ws.closed:
                if self.pinging:
                    await ws.send_json({'type': 'ping', 'message': 0})
                await asyncio.sleep(self.ping_interval)

    # --- REST ---

    def _authorized(self, request: web.Request) -> bool:
        return request.headers.get('X-Access-Token') == self.token

    async def _record(self, request: web.Request) -> dict[str, Any]:
        entry: dict[str, Any] = {
            'method': request.method,
            'path': request.path,
            'match': dict(request.match_info),
            'headers': dict(request.headers),
        }
        if request.content_type == 'application/json':
            entry['json'] = await request.json()
        self.requests.append(entry)
        return entry

    def _message(self, mid: int) -> dict[str, Any]:
        stored = self.messages[mid]
        return {
            'id': mid,
            'streaming': stored['streaming'],
            'raw_content': stored['content'],
            'status': stored['status'],
            'channel': {'id': stored['channel']},
            'profile': {'id': BOT_PROFILE, 'type': 'bot', 'screen_name': 'hermes', 'display_name': 'Hermes'},
        }

    async def _create(self, request: web.Request) -> web.Response:
        entry = await self._record(request)
        if not self._authorized(request):
            return web.json_response({'message': 'Invalid bot token'}, status=401)
        body = entry.get('json') or {}
        self._next_id += 1
        self.messages[self._next_id] = {
            'content': body.get('message', ''),
            'streaming': bool(body.get('streaming')),
            'status': 'active',
            'channel': request.match_info['channel_id'],
            'images': body.get('image_signed_ids') or [],
        }
        return web.json_response(self._message(self._next_id), status=201)

    async def _update(self, request: web.Request) -> web.Response:
        entry = await self._record(request)
        if self.update_status:
            return web.json_response(
                {'message': 'Too many updates.'}, status=self.update_status, headers={'Retry-After': '2'}
            )
        mid = int(request.match_info['message_id'])
        if mid not in self.messages:
            return web.Response(status=404)
        if not self.messages[mid]['streaming']:
            return web.json_response({'message': 'The message is not streaming.'}, status=409)
        self.messages[mid]['content'] = entry['json']['message']
        return web.json_response(self._message(mid))

    async def _complete(self, request: web.Request) -> web.Response:
        entry = await self._record(request)
        mid = int(request.match_info['message_id'])
        if mid not in self.messages:
            return web.Response(status=404)
        stored = self.messages[mid]
        if stored['streaming']:
            if 'message' in (entry.get('json') or {}):
                stored['content'] = entry['json']['message']
            stored['streaming'] = False
            if not stored['content'].strip():
                stored['status'] = 'deleted_by_publisher'
        return web.json_response(self._message(mid))

    async def _reaction(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.json_response({})

    async def _upload(self, request: web.Request) -> web.Response:
        entry = await self._record(request)
        form = await request.post()
        upload = form['file']
        entry['upload'] = {
            'filename': upload.filename,
            'content_type': upload.content_type,
            'size': len(upload.file.read()),
        }
        return web.json_response(
            {
                'signed_id': f'signed-{upload.filename}',
                'content_type': upload.content_type,
                'animated': False,
                'animation_format': None,
            },
            status=201,
        )

    async def _image(self, request: web.Request) -> web.Response:
        return web.Response(body=PNG, content_type='image/png')
