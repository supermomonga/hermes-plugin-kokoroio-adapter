import json

import pytest

from kokoroio import cable

IDENT = json.dumps({'channel': 'BotEventsChannel'})


def test_subscribe_command_names_the_bot_events_channel():
    command = json.loads(cable.subscribe_command())
    assert command['command'] == 'subscribe'
    assert json.loads(command['identifier']) == {'channel': 'BotEventsChannel'}


@pytest.mark.parametrize(
    ('base', 'expected'),
    [
        ('https://kokoro.io', 'wss://kokoro.io/cable'),
        ('https://kokoro.io/', 'wss://kokoro.io/cable'),
        ('http://localhost:3000', 'ws://localhost:3000/cable'),
    ],
)
def test_cable_url(base, expected):
    assert cable.cable_url(base) == expected


def test_cable_url_rejects_other_schemes():
    with pytest.raises(ValueError):
        cable.cable_url('kokoro.io')


@pytest.mark.parametrize(
    ('raw', 'kind'),
    [
        ({'type': 'welcome'}, cable.WELCOME),
        ({'type': 'ping', 'message': 1700000000}, cable.PING),
        ({'type': 'confirm_subscription', 'identifier': IDENT}, cable.CONFIRM),
        ({'type': 'reject_subscription', 'identifier': IDENT}, cable.REJECT),
        ({'type': 'confirm_subscription', 'identifier': json.dumps({'channel': 'ChatChannel'})}, cable.UNKNOWN),
        ({'type': 'something_new'}, cable.UNKNOWN),
        (
            {'identifier': json.dumps({'channel': 'ChatChannel'}), 'message': {'event': 'message_created'}},
            cable.UNKNOWN,
        ),
        ({'identifier': IDENT, 'message': 'not an object'}, cable.UNKNOWN),
        ({'identifier': IDENT, 'message': {'data': {}}}, cable.UNKNOWN),
    ],
)
def test_parse_frame_kinds(raw, kind):
    assert cable.parse_frame(json.dumps(raw)).kind == kind


def test_identifier_key_order_and_spacing_do_not_matter():
    identifier = '{ "channel" : "BotEventsChannel" }'
    frame = cable.parse_frame(json.dumps({'type': 'confirm_subscription', 'identifier': identifier}))
    assert frame.kind == cable.CONFIRM


def test_parse_event_frame():
    data = {'id': 1, 'raw_content': 'hi'}
    frame = cable.parse_frame(json.dumps({'identifier': IDENT, 'message': {'event': 'message_created', 'data': data}}))
    assert (frame.kind, frame.event, frame.data) == (cable.EVENT, 'message_created', data)


def test_parse_disconnect_frames():
    unauthorized = cable.parse_frame(json.dumps({'type': 'disconnect', 'reason': 'unauthorized', 'reconnect': False}))
    assert (unauthorized.kind, unauthorized.reason, unauthorized.reconnect) == (cable.DISCONNECT, 'unauthorized', False)
    restart = cable.parse_frame(json.dumps({'type': 'disconnect', 'reason': 'server_restart'}))
    assert (restart.reason, restart.reconnect) == ('server_restart', True)


@pytest.mark.parametrize('raw', ['', 'not json', '[1, 2]', b'\xff', None])
def test_parse_frame_rejects_non_objects(raw):
    assert cable.parse_frame(raw) is None
