import asyncio

import aiohttp
import pytest

from kokoroio.rest import KokoroAPIError, KokoroClient
from tests.fake_kokoro import PNG, FakeKokoro


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=10))


async def with_client(body, token='bot-token'):
    async with FakeKokoro() as fake, aiohttp.ClientSession() as session:
        return await body(fake, KokoroClient(session, fake.url + '/', token))


def test_create_message_posts_json_with_the_token():
    async def body(fake, client):
        data = await client.create_message('CH1', 'hello', image_signed_ids=['s1'], nsfw=False)
        request = fake.calls('POST', '/api/v1/bot/channels/')[0]
        return data, request

    data, request = run(with_client(body))
    assert data['raw_content'] == 'hello'
    assert request['match'] == {'channel_id': 'CH1'}
    assert request['headers']['X-Access-Token'] == 'bot-token'
    assert request['json'] == {'message': 'hello', 'image_signed_ids': ['s1'], 'nsfw': False}


def test_streaming_lifecycle():
    async def body(fake, client):
        created = await client.create_message('CH1', '', streaming=True)
        mid = str(created['id'])
        await client.update_streaming_message(mid, 'Hel', 1)
        done = await client.complete_streaming_message(mid, 'Hello')
        return fake, created, done

    fake, created, done = run(with_client(body))
    assert created['streaming'] is True
    assert fake.calls('POST', '/api/v1/bot/channels/')[0]['json'] == {'message': '', 'streaming': True}
    assert fake.calls('PATCH')[0]['json'] == {'message': 'Hel', 'sequence': 1}
    assert fake.calls('POST', '/api/v1/bot/messages/')[0]['json'] == {'message': 'Hello'}
    assert (done['streaming'], done['raw_content']) == (False, 'Hello')


def test_complete_without_message_sends_an_empty_object():
    async def body(fake, client):
        created = await client.create_message('CH1', 'kept', streaming=True)
        await client.complete_streaming_message(str(created['id']))
        return fake.calls('POST', '/api/v1/bot/messages/')[0]['json']

    assert run(with_client(body)) == {}


def test_reactions_percent_encode_the_emoji():
    async def body(fake, client):
        await client.add_reaction('7', '\U0001f440')
        await client.remove_reaction('7', '\U0001f440')
        return [(r['method'], r['path'], r['match']['emoji']) for r in fake.requests]

    assert run(with_client(body)) == [
        ('PUT', '/api/v1/bot/messages/7/reactions/\U0001f440', '\U0001f440'),
        ('DELETE', '/api/v1/bot/messages/7/reactions/\U0001f440', '\U0001f440'),
    ]


def test_upload_image_returns_the_signed_id():
    async def body(fake, client):
        signed = await client.upload_image(PNG, 'a.png', 'image/png')
        return signed, fake.calls('POST', '/api/v1/image_uploads')[0]['upload']

    signed, upload = run(with_client(body))
    assert signed == 'signed-a.png'
    assert upload == {'filename': 'a.png', 'content_type': 'image/png', 'size': len(PNG)}


def test_http_errors_carry_status_message_and_retry_after():
    async def unauthorized(fake, client):
        with pytest.raises(KokoroAPIError) as info:
            await client.create_message('CH1', 'x')
        return info.value

    error = run(with_client(unauthorized, token='wrong'))
    assert (error.status, error.message) == (401, 'Invalid bot token')

    async def throttled(fake, client):
        created = await client.create_message('CH1', '', streaming=True)
        fake.update_status = 429
        with pytest.raises(KokoroAPIError) as info:
            await client.update_streaming_message(str(created['id']), 'x', 1)
        return info.value

    error = run(with_client(throttled))
    assert (error.status, error.retry_after) == (429, 2.0)
