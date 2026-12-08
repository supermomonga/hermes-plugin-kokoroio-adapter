"""kokoro.io Bot REST API client (``/api/v1/bot/...`` and image uploads) on aiohttp.

Every request authenticates with the bot's access token in ``X-Access-Token``. No Hermes imports.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

DEFAULT_BASE_URL = 'https://kokoro.io'
USER_AGENT = 'hermes-plugin-kokoroio-adapter'


class KokoroAPIError(Exception):
    """The API answered with an HTTP error status."""

    def __init__(self, status: int, message: str = '', *, retry_after: float | None = None):
        self.status = status
        self.message = message
        self.retry_after = retry_after
        super().__init__(f'kokoro.io API error {status}' + (f': {message}' if message else ''))


def _error_message(body: str) -> str:
    try:
        decoded = json.loads(body)
    except ValueError:
        return body[:200]
    if isinstance(decoded, dict) and isinstance(decoded.get('message'), str):
        return decoded['message'][:200]
    return body[:200]


def _retry_after(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


class KokoroClient:
    """Thin wrapper over the bot endpoints. ``session`` is an ``aiohttp.ClientSession`` the caller owns."""

    def __init__(self, session: Any, base_url: str, token: str, *, timeout: float = 30.0):
        self._session = session
        self._base_url = base_url.rstrip('/')
        self._token = token
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {'X-Access-Token': self._token, 'Accept': 'application/json', 'User-Agent': USER_AGENT}

    async def _request(self, method: str, path: str, *, json_body: Any = None, data: Any = None) -> Any:
        import aiohttp

        kwargs: dict[str, Any] = {'headers': self._headers(), 'timeout': aiohttp.ClientTimeout(total=self._timeout)}
        if json_body is not None:
            kwargs['json'] = json_body
        if data is not None:
            kwargs['data'] = data
        async with self._session.request(method, f'{self._base_url}{path}', **kwargs) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise KokoroAPIError(
                    resp.status, _error_message(body), retry_after=_retry_after(resp.headers.get('Retry-After'))
                )
            if not body:
                return None
            try:
                return json.loads(body)
            except ValueError:
                return None

    async def create_message(
        self,
        channel_id: str,
        message: str,
        *,
        streaming: bool = False,
        image_signed_ids: list[str] | None = None,
        display_name: str | None = None,
        expand_embed_contents: bool | None = None,
        nsfw: bool | None = None,
    ) -> dict[str, Any]:
        """``POST /api/v1/bot/channels/{channel_id}/messages`` -> the created Message."""
        body: dict[str, Any] = {'message': message}
        if streaming:
            body['streaming'] = True
        if image_signed_ids:
            body['image_signed_ids'] = list(image_signed_ids)
        if display_name:
            body['display_name'] = display_name
        if expand_embed_contents is not None:
            body['expand_embed_contents'] = expand_embed_contents
        if nsfw is not None:
            body['nsfw'] = nsfw
        return (
            await self._request('POST', f'/api/v1/bot/channels/{quote(channel_id, safe="")}/messages', json_body=body)
            or {}
        )

    async def update_streaming_message(
        self, message_id: str, message: str, sequence: int | None = None
    ) -> dict[str, Any]:
        """``PATCH /api/v1/bot/messages/{id}`` with the full content generated so far."""
        body: dict[str, Any] = {'message': message}
        if sequence is not None:
            body['sequence'] = sequence
        return await self._request('PATCH', f'/api/v1/bot/messages/{quote(message_id, safe="")}', json_body=body) or {}

    async def complete_streaming_message(self, message_id: str, message: str | None = None) -> dict[str, Any]:
        """``POST /api/v1/bot/messages/{id}/complete``; ``message`` replaces the content when given."""
        body = {} if message is None else {'message': message}
        return (
            await self._request('POST', f'/api/v1/bot/messages/{quote(message_id, safe="")}/complete', json_body=body)
            or {}
        )

    async def add_reaction(self, message_id: str, emoji: str) -> dict[str, Any]:
        return (
            await self._request(
                'PUT', f'/api/v1/bot/messages/{quote(message_id, safe="")}/reactions/{quote(emoji, safe="")}'
            )
            or {}
        )

    async def remove_reaction(self, message_id: str, emoji: str) -> dict[str, Any]:
        return (
            await self._request(
                'DELETE', f'/api/v1/bot/messages/{quote(message_id, safe="")}/reactions/{quote(emoji, safe="")}'
            )
            or {}
        )

    async def upload_image(self, data: bytes, filename: str, content_type: str) -> str:
        """``POST /api/v1/image_uploads`` -> the signed ID to pass in ``image_signed_ids``."""
        import aiohttp

        form = aiohttp.FormData()
        form.add_field('file', data, filename=filename, content_type=content_type)
        result = await self._request('POST', '/api/v1/image_uploads', data=form) or {}
        signed_id = result.get('signed_id') if isinstance(result, dict) else None
        if not isinstance(signed_id, str) or not signed_id:
            raise KokoroAPIError(502, 'image upload returned no signed_id')
        return signed_id
