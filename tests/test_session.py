import asyncio
from collections.abc import AsyncIterator

import aiohttp
import pytest

from home_disconnect import session as session_module
from home_disconnect.errors import (
    AlreadyConnectedError,
    AuthenticationError,
    ConnectionClosedError,
    ConnectionFailedError,
    HomeDisconnectError,
)
from home_disconnect.messages import Action, Message, ResponseError
from home_disconnect.session import ConnectionState, HandshakeError, Session

from .fake_appliance import FIRST_MESSAGE_ID, IV64, PSK64, SESSION_ID, FakeAppliance


@pytest.fixture
async def client_session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as client:
        yield client


@pytest.fixture
async def appliance() -> AsyncIterator[FakeAppliance]:
    fake = FakeAppliance()
    await fake.start()
    yield fake
    await fake.stop()


def make_session(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance, **kwargs: object
) -> Session:
    assert appliance.server is not None
    return Session(
        client_session,
        "127.0.0.1",
        PSK64,
        IV64,
        app_name="Test",
        app_id="test-id",
        port=appliance.server.port,
        **kwargs,  # type: ignore[arg-type]
    )


async def test_handshake_without_iz(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        assert session.connected
        assert session.service_versions == {"ci": 2, "ei": 2, "ni": 1, "ro": 1}
        assert session.device_info == {"deviceID": "123", "vib": "TEST"}
        assert session.network_info[0]["interfaceID"] == 0
        resources = [(m["resource"], m["action"]) for m in appliance.received]
        assert resources == [
            ("/ei/initialValues", "RESPONSE"),
            ("/ci/services", "GET"),
            ("/ci/authentication", "GET"),
            ("/ci/info", "GET"),
            ("/ei/deviceReady", "NOTIFY"),
            ("/ni/info", "GET"),
        ]
        reply = appliance.received[0]
        assert reply["sID"] == SESSION_ID
        assert reply["data"] == [
            {"deviceType": "Application", "deviceName": "Test", "deviceID": "test-id"}
        ]
        assert appliance.received[1]["msgID"] == FIRST_MESSAGE_ID
        assert appliance.received[2]["version"] == 2  # noqa: PLR2004
        assert "nonce" in appliance.received[2]["data"][0]
    finally:
        await session.close()
    assert session.state.value == "closed"


async def test_handshake_with_iz_skips_authentication(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.services = {"ci": 3, "ei": 2, "iz": 1, "ro": 1}
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        resources = [m["resource"] for m in appliance.received]
        assert "/ci/authentication" not in resources
        assert "/ci/info" not in resources
        assert "/ni/info" not in resources
        assert session.device_info["vib"] == "IZTEST"
    finally:
        await session.close()


async def test_refused_ni_info_doesnt_fail_the_handshake(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.responses["/ni/info"] = {"code": 403}
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        assert session.connected
        assert session.network_info == []
    finally:
        await session.close()


async def test_failed_handshake_raises(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.responses["/ci/info"] = {"code": 400}
    states: list[ConnectionState] = []

    async def on_state(state: ConnectionState) -> None:
        states.append(state)

    session = make_session(client_session, appliance, on_state_change=on_state)
    with pytest.raises(HandshakeError):
        await session.connect()
    assert states == [ConnectionState.CONNECTING, ConnectionState.DISCONNECTED]
    await session.close()


async def test_unreachable_appliance_raises(client_session: aiohttp.ClientSession) -> None:
    fake = FakeAppliance()
    port = await fake.start()
    await fake.stop()
    session = Session(
        client_session, "127.0.0.1", PSK64, IV64, app_name="Test", app_id="id", port=port
    )
    with pytest.raises(ConnectionFailedError):
        await session.connect()
    assert session.state is ConnectionState.DISCONNECTED


async def test_request_and_error_codes(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.responses["/ro/allMandatoryValues"] = {"data": [{"uid": 539, "value": 2}]}
    appliance.responses["/ro/values"] = {"code": 400}
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        response = await session.request(Message("/ro/allMandatoryValues"))
        assert response.data == [{"uid": 539, "value": 2}]
        assert response.version == 1
        with pytest.raises(ResponseError) as raised:
            await session.request(Message("/ro/values", Action.POST, [{"uid": 1, "value": 0}]))
        assert raised.value.code == 400  # noqa: PLR2004
    finally:
        await session.close()


async def test_request_times_out(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance, request_timeout=0.2)
    await session.connect()
    try:
        with pytest.raises(TimeoutError):
            await session.request(Message("/ro/unanswered"))
    finally:
        await session.close()


async def test_send_and_request_check_the_action(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        with pytest.raises(Exception, match="use send"):
            await session.request(Message("/ei/deviceReady", Action.NOTIFY))
        with pytest.raises(Exception, match="use request"):
            await session.send(Message("/ro/values"))
    finally:
        await session.close()


async def test_request_before_connect_raises(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance)
    with pytest.raises(ConnectionClosedError):
        await session.request(Message("/ro/values"))


async def test_notifications_go_to_the_callback(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    received: asyncio.Queue[Message] = asyncio.Queue()

    async def on_message(message: Message) -> None:
        await received.put(message)

    session = make_session(client_session, appliance, on_message=on_message)
    await session.connect()
    try:
        await appliance.send(
            {
                "sID": SESSION_ID,
                "msgID": 2,
                "resource": "/ro/values",
                "version": 1,
                "action": "NOTIFY",
                "data": [{"uid": 552, "value": 3}],
            }
        )
        message = await asyncio.wait_for(received.get(), 5)
        assert message.action is Action.NOTIFY
        assert message.data == [{"uid": 552, "value": 3}]
    finally:
        await session.close()


async def test_callback_errors_dont_break_the_loop(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.responses["/ro/allMandatoryValues"] = {"data": []}

    async def on_message(message: Message) -> None:
        raise RuntimeError(message.resource)

    session = make_session(client_session, appliance, on_message=on_message)
    await session.connect()
    try:
        await appliance.send(
            {"sID": SESSION_ID, "msgID": 2, "resource": "/ro/values", "action": "NOTIFY"}
        )
        response = await session.request(Message("/ro/allMandatoryValues"))
        assert response.data == []
    finally:
        await session.close()


async def test_reconnects_after_a_drop(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    states: list[ConnectionState] = []
    reconnected = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        states.append(state)
        if state is ConnectionState.CONNECTED and len(states) > 2:  # noqa: PLR2004
            reconnected.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    try:
        await appliance.drop()
        await asyncio.wait_for(reconnected.wait(), 5)
        assert states == [
            ConnectionState.CONNECTING,
            ConnectionState.CONNECTED,
            ConnectionState.RECONNECTING,
            ConnectionState.CONNECTED,
        ]
        assert appliance.connections == 2  # noqa: PLR2004
        assert session.connected
    finally:
        await session.close()


async def test_reconnect_backs_off_while_the_appliance_is_gone(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    delays: list[float] = []
    enough = asyncio.Event()

    async def recording_wait(delay: float) -> bool:
        delays.append(delay)
        if len(delays) == 4:  # noqa: PLR2004
            enough.set()
        await asyncio.sleep(0)
        return False

    session = make_session(client_session, appliance)
    await session.connect()
    try:
        monkeypatch.setattr(session, "_wait_to_retry", recording_wait)
        appliance.accepting = False
        await appliance.drop()
        await asyncio.wait_for(enough.wait(), 5)
        assert delays[:4] == [0.05, 0.1, 0.2, 0.4]
        assert session.state is ConnectionState.RECONNECTING
    finally:
        await session.close()
    assert session.state.value == "closed"


async def test_no_reconnect_when_disabled(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    disconnected = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.DISCONNECTED:
            disconnected.set()

    session = make_session(client_session, appliance, reconnect=False, on_state_change=on_state)
    await session.connect()
    await appliance.drop()
    await asyncio.wait_for(disconnected.wait(), 5)
    assert appliance.connections == 1
    assert session.close_code is not None
    await session.close()


async def test_pending_request_fails_when_the_connection_drops(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance, reconnect=False)
    await session.connect()
    try:
        request = asyncio.create_task(session.request(Message("/ro/unanswered")))
        await asyncio.sleep(0.05)
        await appliance.drop()
        with pytest.raises(ConnectionClosedError):
            await request
    finally:
        await session.close()


async def test_drop_reconnects(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    back = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.CONNECTED and appliance.connections > 1:
            back.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    try:
        await session.drop()
        await asyncio.wait_for(back.wait(), 5)
        assert session.connected
        assert appliance.connections == 2  # noqa: PLR2004
    finally:
        await session.close()


async def test_drop_with_backoff_keeps_backing_off(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An appliance that keeps accepting connections it then can't use is retried less and
    # less often; a plain drop starts the backoff over.
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    delays: list[float] = []
    connected = asyncio.Event()

    async def recording_wait(delay: float) -> bool:
        delays.append(delay)
        await asyncio.sleep(0)
        return False

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.CONNECTED:
            connected.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    monkeypatch.setattr(session, "_wait_to_retry", recording_wait)
    await session.connect()
    try:
        for backoff in (True, True, True, False, True):
            connected.clear()
            await session.drop(backoff=backoff)
            await asyncio.wait_for(connected.wait(), 5)
        assert delays == [0.05, 0.1, 0.2, 0.05, 0.1]
    finally:
        await session.close()


async def test_drop_with_backoff_goes_past_a_low_reconnect_max_delay(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A low reconnect_max_delay is for appliances that turn their Wi-Fi off. One that accepts
    # connections but can't use them backs off up to RECONNECT_MAX_DELAY instead.
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(session_module, "RECONNECT_MAX_DELAY", 0.3)
    delays: list[float] = []
    connected = asyncio.Event()

    async def recording_wait(delay: float) -> bool:
        delays.append(delay)
        await asyncio.sleep(0)
        return False

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.CONNECTED:
            connected.set()

    session = make_session(
        client_session, appliance, on_state_change=on_state, reconnect_max_delay=0.15
    )
    monkeypatch.setattr(session, "_wait_to_retry", recording_wait)
    await session.connect()
    try:
        for backoff in (True, True, True, True, True, False):
            connected.clear()
            await session.drop(backoff=backoff)
            await asyncio.wait_for(connected.wait(), 5)
        assert delays == [0.05, 0.1, 0.2, 0.3, 0.3, 0.05]
    finally:
        await session.close()


async def test_handshake_for_older_appliances(client_session: aiohttp.ClientSession) -> None:
    # ci and ei version 1, initialValues version 1, no ni.
    fake = FakeAppliance(services={"ro": 1, "ei": 1, "ci": 1}, initial_version=1)
    port = await fake.start()
    session = Session(
        client_session, "127.0.0.1", PSK64, IV64, app_name="Test", app_id="id", port=port
    )
    try:
        await session.connect()
        sent = [(m["resource"], m["action"], m["version"]) for m in fake.received]
        assert sent == [
            ("/ei/initialValues", "RESPONSE", 1),
            ("/ci/services", "GET", 1),
            ("/ci/authentication", "GET", 1),
            ("/ci/info", "GET", 1),
        ]
        assert fake.received[0]["data"][0]["deviceType"] == 2  # noqa: PLR2004
    finally:
        await session.close()
        await fake.stop()


async def test_handshake_versions_follow_the_services(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        versions = {m["resource"]: m["version"] for m in appliance.received}
        assert versions["/ci/authentication"] == 2  # noqa: PLR2004
        assert versions["/ci/info"] == 2  # noqa: PLR2004
        assert versions["/ei/deviceReady"] == 2  # noqa: PLR2004
        assert versions["/ni/info"] == 1
    finally:
        await session.close()


async def test_wrong_aes_key_is_an_authentication_error(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    appliance.psk = bytes(32)
    session = make_session(client_session, appliance)
    with pytest.raises(AuthenticationError):
        await session.connect()
    assert session.state is ConnectionState.DISCONNECTED
    await session.close()


async def test_connect_twice_raises(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance)
    await session.connect()
    try:
        with pytest.raises(AlreadyConnectedError):
            await session.connect()
        assert session.connected
    finally:
        await session.close()
    # Once closed, it can connect again.
    await session.connect()
    assert session.connected
    await session.close()


async def test_close_during_reconnect_is_immediate(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    # Fork issue #30: closing while the appliance is unreachable mustn't wait out the backoff.
    reconnecting = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.RECONNECTING:
            reconnecting.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    appliance.accepting = False
    await appliance.drop()
    await asyncio.wait_for(reconnecting.wait(), 5)
    loop = asyncio.get_running_loop()
    start = loop.time()
    await session.close()
    assert loop.time() - start < 0.5  # noqa: PLR2004
    assert session.state.value == "closed"


async def test_unexpected_receive_error_reconnects(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # After the machine sleeps, the appliance may already have given up on the connection;
    # the next receive() fails inside aiohttp. The session must notice and reconnect, not sit
    # there reporting "connected" (seen on ha-dev: hours without a reconnect).
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    reconnected = asyncio.Event()
    states: list[ConnectionState] = []

    async def on_state(state: ConnectionState) -> None:
        states.append(state)
        if state is ConnectionState.CONNECTED and ConnectionState.RECONNECTING in states:
            reconnected.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    try:
        transport = session._transport  # noqa: SLF001
        websocket = transport._websocket  # noqa: SLF001
        assert websocket is not None

        async def broken_receive(*_: object, **__: object) -> None:
            msg = "something unexpected"
            raise RuntimeError(msg)

        monkeypatch.setattr(websocket, "receive", broken_receive)
        await appliance.send({"sID": SESSION_ID, "msgID": 9, "resource": "/ro/values",
                              "action": "NOTIFY", "data": []})  # fmt: skip
        await asyncio.wait_for(reconnected.wait(), 5)
        assert session.connected
        assert appliance.connections == 2  # noqa: PLR2004
    finally:
        await session.close()


async def test_retry_now_skips_the_wait(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fork issue #119: a hob refused connections for hours, then announced itself when it was
    # turned on; the next attempt shouldn't wait out the backoff.
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 60)
    reconnecting = asyncio.Event()
    reconnected = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.RECONNECTING:
            reconnecting.set()
        elif state is ConnectionState.CONNECTED and reconnecting.is_set():
            reconnected.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    try:
        await appliance.drop()
        await asyncio.wait_for(reconnecting.wait(), 5)
        session.retry_now()
        await asyncio.wait_for(reconnected.wait(), 5)
        assert appliance.connections == 2  # noqa: PLR2004
    finally:
        await session.close()


async def test_retry_now_starts_the_backoff_over(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    delays: list[float] = []
    enough = asyncio.Event()

    async def recording_wait(delay: float) -> bool:
        # The third wait is ended by retry_now(); the ones after it start from the beginning.
        delays.append(delay)
        if len(delays) == 5:  # noqa: PLR2004
            enough.set()
        await asyncio.sleep(0)
        return len(delays) == 3  # noqa: PLR2004

    session = make_session(client_session, appliance)
    await session.connect()
    try:
        monkeypatch.setattr(session, "_wait_to_retry", recording_wait)
        appliance.accepting = False
        await appliance.drop()
        await asyncio.wait_for(enough.wait(), 5)
        assert delays[:5] == [0.05, 0.1, 0.2, 0.1, 0.2]
    finally:
        await session.close()


async def test_retry_now_does_nothing_unless_reconnecting(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 60)
    reconnecting = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.RECONNECTING:
            reconnecting.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.connect()
    try:
        session.retry_now()  # connected: nothing to skip, and nothing left over for later
        await appliance.drop()
        await asyncio.wait_for(reconnecting.wait(), 5)
        await asyncio.sleep(0.2)
        assert session.state is ConnectionState.RECONNECTING
        assert appliance.connections == 1
    finally:
        await session.close()


async def test_start_connects_in_the_background(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    states: list[ConnectionState] = []
    connected = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        states.append(state)
        if state is ConnectionState.CONNECTED:
            connected.set()

    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.start()
    try:
        await asyncio.wait_for(connected.wait(), 5)
        assert states == [ConnectionState.CONNECTING, ConnectionState.CONNECTED]
        assert session.service_versions
    finally:
        await session.close()


async def test_start_keeps_trying_until_the_appliance_is_back(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A washer that turned its Wi-Fi off before Home Assistant started: start() mustn't give up.
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 60)
    states: list[ConnectionState] = []
    reconnecting = asyncio.Event()
    connected = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        states.append(state)
        if state is ConnectionState.RECONNECTING:
            reconnecting.set()
        elif state is ConnectionState.CONNECTED:
            connected.set()

    appliance.accepting = False
    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.start()
    try:
        await asyncio.wait_for(reconnecting.wait(), 5)
        assert not session.connected
        appliance.accepting = True
        session.retry_now()
        await asyncio.wait_for(connected.wait(), 5)
        assert states == [
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
            ConnectionState.CONNECTED,
        ]
    finally:
        await session.close()


async def test_start_retries_after_a_failed_handshake(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    reconnecting = asyncio.Event()

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.RECONNECTING:
            reconnecting.set()

    appliance.responses["/ci/info"] = {"code": 400}
    session = make_session(client_session, appliance, on_state_change=on_state)
    await session.start()
    try:
        await asyncio.wait_for(reconnecting.wait(), 5)
        assert session.state is ConnectionState.RECONNECTING
    finally:
        await session.close()
    assert session.state.value == "closed"


async def test_reconnect_max_delay_caps_the_backoff(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.05)
    delays: list[float] = []
    enough = asyncio.Event()

    async def recording_wait(delay: float) -> bool:
        delays.append(delay)
        if len(delays) == 4:  # noqa: PLR2004
            enough.set()
        await asyncio.sleep(0)
        return False

    appliance.accepting = False
    session = make_session(client_session, appliance, reconnect_max_delay=0.15)
    monkeypatch.setattr(session, "_wait_to_retry", recording_wait)
    await session.start()
    try:
        await asyncio.wait_for(enough.wait(), 5)
        assert delays[:4] == [0.05, 0.1, 0.15, 0.15]
    finally:
        await session.close()


async def test_start_refuses_without_reconnect_or_twice(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    session = make_session(client_session, appliance, reconnect=False)
    with pytest.raises(HomeDisconnectError):
        await session.start()
    assert session.state is ConnectionState.DISCONNECTED

    session = make_session(client_session, appliance)
    await session.start()
    try:
        with pytest.raises(AlreadyConnectedError):
            await session.start()
        with pytest.raises(AlreadyConnectedError):
            await session.connect()
    finally:
        await session.close()


async def test_failed_attempts_go_to_the_connect_error_callback(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rejected key keeps failing in the background; the caller needs to see why to ask for a
    # new key instead of retrying forever.
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.01)
    errors: list[Exception] = []
    two_failures = asyncio.Event()
    wanted = 2

    async def on_error(err: Exception) -> None:
        errors.append(err)
        if len(errors) >= wanted:
            two_failures.set()

    appliance.psk = bytes(32)
    session = make_session(client_session, appliance, on_connect_error=on_error)
    await session.start()
    try:
        await asyncio.wait_for(two_failures.wait(), 5)
        assert all(isinstance(err, AuthenticationError) for err in errors)
        assert session.state is ConnectionState.RECONNECTING
    finally:
        await session.close()


async def test_connect_error_callback_errors_dont_stop_reconnecting(
    client_session: aiohttp.ClientSession,
    appliance: FakeAppliance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "RECONNECT_INITIAL_DELAY", 0.01)
    connected = asyncio.Event()

    async def on_error(err: Exception) -> None:
        appliance.accepting = True
        raise RuntimeError(err)

    async def on_state(state: ConnectionState) -> None:
        if state is ConnectionState.CONNECTED:
            connected.set()

    appliance.accepting = False
    session = make_session(
        client_session, appliance, on_connect_error=on_error, on_state_change=on_state
    )
    await session.start()
    try:
        await asyncio.wait_for(connected.wait(), 5)
    finally:
        await session.close()


async def test_connect_raises_instead_of_calling_the_connect_error_callback(
    client_session: aiohttp.ClientSession, appliance: FakeAppliance
) -> None:
    errors: list[Exception] = []

    async def on_error(err: Exception) -> None:
        errors.append(err)

    appliance.psk = bytes(32)
    session = make_session(client_session, appliance, on_connect_error=on_error)
    with pytest.raises(AuthenticationError):
        await session.connect()
    assert errors == []
    await session.close()
