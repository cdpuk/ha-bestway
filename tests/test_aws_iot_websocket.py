"""Tests for AWS IoT WebSocket client."""

import asyncio
import json
import traceback
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.bestway.aws_iot.websocket import AwsIotWebSocket

_REAL_SLEEP = asyncio.sleep


async def _no_wait(_seconds: float) -> None:
    """Backoff sleeps without the waiting.

    Still yields to the event loop, so a reconnect scheduled as its own task
    gets a chance to run while the test is awaiting.
    """
    await _REAL_SLEEP(0)


@pytest.fixture
def mock_callback():
    """Create mock coordinator callback."""
    return MagicMock()


@pytest.fixture
def aws_websocket(mock_callback):
    """Create AwsIotWebSocket instance."""
    return AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
    )


@pytest.mark.asyncio
async def test_connect_calls_websockets_with_auth_header(aws_websocket):
    """Test connect uses Authorization header."""
    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            new_callable=AsyncMock,
        ) as mock_connect,
        patch("homeassistant.util.ssl.get_default_context"),
        patch.object(aws_websocket, "_listen_loop", return_value=None),
        patch.object(aws_websocket, "_heartbeat_loop", return_value=None),
    ):
        await aws_websocket.connect()

        # Verify Authorization header was passed
        call_kwargs = mock_connect.call_args.kwargs
        assert "additional_headers" in call_kwargs
        assert call_kwargs["additional_headers"]["Authorization"] == "test_token"
        assert aws_websocket._reconnect_count == 0

        # connect() succeeded, so it started the listen/heartbeat tasks.
        await aws_websocket.disconnect()


@pytest.mark.asyncio
async def test_handle_message_calls_callback_with_normalized_attrs(
    aws_websocket, mock_callback
):
    """Test shadow delta message triggers callback with normalized fields."""
    # Shadow delta message from AWS IoT
    message = {
        "state": {
            "reported": {
                "power_state": 1,
                "heater_state": 3,
                "temperature_setting": 37,
            }
        }
    }

    with patch(
        "custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"
    ) as mock_normalize:
        mock_normalize.return_value = {"power": True, "heat": 3, "Tset": 37}

        await aws_websocket._handle_message(message)

        # Verify callback was called with device_id and normalized attrs
        mock_callback.assert_called_once()
        call_args = mock_callback.call_args[0]
        assert call_args[0] == "test_device_123"  # device_id
        assert call_args[1] == {"power": True, "heat": 3, "Tset": 37}  # normalized


@pytest.mark.asyncio
async def test_handle_message_no_callback_error(aws_websocket):
    """Test message handling with missing callback doesn't crash."""
    aws_websocket._update_callback = None
    message = {"state": {"reported": {"power_state": 1}}}

    # Should not raise exception
    with patch("custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"):
        await aws_websocket._handle_message(message)


@pytest.mark.asyncio
async def test_handle_message_delta_shape(aws_websocket, mock_callback):
    """Delta-shape shadow messages (no nested reported/desired) reach the callback.

    AWS IoT also publishes update-delta notifications where the changed
    fields live directly under "state". Before the fix these were silently
    dropped.
    """
    message = {"state": {"power_state": 1, "filter_state": 1}, "version": 42}

    with patch(
        "custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"
    ) as mock_normalize:
        mock_normalize.return_value = {"power": True, "filter": 1}
        await aws_websocket._handle_message(message)

    mock_normalize.assert_called_once_with({"power_state": 1, "filter_state": 1})
    mock_callback.assert_called_once()
    assert mock_callback.call_args[0][1] == {"power": True, "filter": 1}


@pytest.mark.asyncio
async def test_handle_message_documents_shape(aws_websocket, mock_callback):
    """Documents-shape shadow snapshots (current.state.reported) reach the callback."""
    message = {
        "current": {
            "state": {
                "reported": {"power_state": 1},
                "desired": {"heater_state": 1},
            }
        }
    }

    with patch(
        "custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"
    ) as mock_normalize:
        mock_normalize.return_value = {"power": True, "heat": 1}
        await aws_websocket._handle_message(message)

    # desired wins over reported on key conflicts; here they're disjoint
    mock_normalize.assert_called_once_with({"power_state": 1, "heater_state": 1})
    mock_callback.assert_called_once()


@pytest.mark.asyncio
async def test_handle_message_desired_overrides_reported(aws_websocket, mock_callback):
    """When reported and desired disagree, desired wins (matches Bestway app)."""
    message = {
        "state": {
            "reported": {"filter_state": 0},
            "desired": {"filter_state": 1},
        }
    }

    with patch(
        "custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"
    ) as mock_normalize:
        mock_normalize.return_value = {"filter": 1}
        await aws_websocket._handle_message(message)

    mock_normalize.assert_called_once_with({"filter_state": 1})


@pytest.mark.asyncio
async def test_http_400_triggers_token_refresh(aws_websocket):
    """Test HTTP 400 error triggers token refresh and immediate retry."""
    token_refresh = AsyncMock(return_value="new_token_789")
    aws_websocket._token_refresh_callback = token_refresh

    with patch(
        "custom_components.bestway.aws_iot.websocket.websockets.connect",
        new_callable=AsyncMock,
    ) as mock_connect:
        # First call fails with HTTP 400, second succeeds
        mock_connect.side_effect = [
            Exception("HTTP 400 Bad Request"),
            AsyncMock(),  # Success on second call
        ]

        await aws_websocket.connect()

        # Verify token refresh was called
        token_refresh.assert_called_once()
        assert aws_websocket._token == "new_token_789"
        # Should have retried (2 connect attempts)
        assert mock_connect.call_count == 2
        # Reconnect count should still be 0 (immediate retry, no backoff)
        assert aws_websocket._reconnect_count == 0

        await aws_websocket.disconnect()


@pytest.mark.asyncio
async def test_disconnect_stops_running(aws_websocket):
    """Test disconnect stops the running flag and closes WebSocket."""
    mock_ws = AsyncMock()
    aws_websocket._websocket = mock_ws
    aws_websocket._running = True
    # No tasks to avoid await complexity in tests

    await aws_websocket.disconnect()

    assert aws_websocket._running is False
    assert aws_websocket._should_run is False
    assert mock_ws.close.called
    assert aws_websocket._websocket is None


@pytest.mark.asyncio
async def test_reconnect_uses_exponential_backoff(aws_websocket):
    """Test reconnection delay increases with each attempt."""
    aws_websocket._should_run = True
    aws_websocket._running = True  # a successful attempt ends the loop

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.asyncio.sleep"
        ) as mock_sleep,
        patch.object(aws_websocket, "_connect_once", new_callable=AsyncMock),
    ):
        # First reconnect (delay = 3s)
        aws_websocket._reconnect_count = 0
        await aws_websocket._schedule_reconnect()
        mock_sleep.assert_called_with(3)
        assert aws_websocket._reconnect_count == 1

        # Second reconnect (delay = 6s)
        await aws_websocket._schedule_reconnect()
        mock_sleep.assert_called_with(6)
        assert aws_websocket._reconnect_count == 2


@pytest.mark.asyncio
async def test_region_fallback_to_eu(aws_websocket):
    """Test unknown region falls back to EU endpoint."""
    aws_websocket._service_region = "unknown-region-99"

    url = aws_websocket.ws_url

    # Should use EU endpoint as fallback
    assert "eu-central-1" in url


@pytest.mark.asyncio
async def test_heartbeat_loop_sends_messages(aws_websocket):
    """Test heartbeat loop sends JSON heartbeat and WebSocket ping."""
    mock_ws = MagicMock()
    mock_ws.send = AsyncMock()
    mock_ws.ping = AsyncMock()

    aws_websocket._websocket = mock_ws
    aws_websocket._running = True

    # Mock asyncio.sleep to run one iteration then cancel
    with patch("asyncio.sleep", new=AsyncMock()) as mock_sleep:
        mock_sleep.side_effect = [None, asyncio.CancelledError()]

        try:
            await aws_websocket._heartbeat_loop()
        except asyncio.CancelledError:
            pass

        # Verify both heartbeat messages sent
        assert mock_ws.send.called
        assert mock_ws.ping.called

        # Verify JSON heartbeat format
        heartbeat_msg = json.loads(mock_ws.send.call_args[0][0])
        assert heartbeat_msg["action"] == "heartbeat"
        assert heartbeat_msg["req_event"] == "heartbeat_req"
        assert "seq_id" in heartbeat_msg


@pytest.mark.asyncio
async def test_listen_loop_processes_shadow_updates(aws_websocket):
    """Test listen loop processes incoming shadow delta messages."""
    updates_received = []

    def capture_callback(device_id, attrs):
        updates_received.append((device_id, attrs))

    aws_websocket._update_callback = capture_callback

    # Mock WebSocket to yield messages
    mock_ws = MagicMock()
    message1 = json.dumps({"state": {"reported": {"power_state": 1}}})
    message2 = json.dumps({"state": {"reported": {"heater_state": 3}}})

    async def message_generator():
        yield message1
        yield message2

    mock_ws.__aiter__ = lambda self: message_generator()
    aws_websocket._websocket = mock_ws

    with patch(
        "custom_components.bestway.aws_iot.websocket.v01_attrs_from_shadow"
    ) as mock_normalize:
        mock_normalize.side_effect = [
            {"power": True},
            {"heat": 3},
        ]

        await aws_websocket._listen_loop()

        # Verify both messages processed
        assert len(updates_received) == 2
        assert updates_received[0] == ("test_device_123", {"power": True})
        assert updates_received[1] == ("test_device_123", {"heat": 3})


@pytest.mark.asyncio
async def test_connection_closed_reconnects(aws_websocket):
    """A dropped socket has to be reconnected, not just handed to a scheduler.

    Regression coverage for #154: the listen loop did schedule a reconnect, but
    left `_running` True, so the attempt itself hit connect()'s "already
    running" guard and gave up - the socket stayed dead and the coordinator
    never went back to 30s polling. Mocking `_schedule_reconnect`, as this test
    used to, hides exactly that, so let the whole path run and record what the
    connection attempt sees.
    """
    from websockets.exceptions import ConnectionClosed

    mock_ws = AsyncMock()
    mock_ws.__aiter__.side_effect = ConnectionClosed(None, None)
    aws_websocket._websocket = mock_ws
    aws_websocket._should_run = True
    aws_websocket._running = True

    running_when_attempted: list[bool] = []

    async def fake_attempt() -> None:
        running_when_attempted.append(aws_websocket._running)
        aws_websocket._running = True  # the attempt succeeds

    with (
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
        patch.object(aws_websocket, "_connect_once", side_effect=fake_attempt),
    ):
        await aws_websocket._listen_loop()

        assert aws_websocket._reconnect_task is not None
        await aws_websocket._reconnect_task

    # The attempt only happens if the client stopped claiming to be running.
    assert running_when_attempted == [False]
    assert aws_websocket._running is True


@pytest.mark.asyncio
async def test_connect_callback_invoked_on_success(mock_callback):
    """connect_callback fires once the WebSocket connection is established."""
    connect_callback = MagicMock()
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
        connect_callback=connect_callback,
    )

    async def mock_connect_coro(*args, **kwargs):
        return AsyncMock()

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=mock_connect_coro,
        ),
        patch("homeassistant.util.ssl.get_default_context"),
        patch("custom_components.bestway.aws_iot.websocket.asyncio.create_task"),
    ):
        await ws.connect()

    connect_callback.assert_called_once()
    assert ws._running is True


@pytest.mark.asyncio
async def test_connect_callback_not_invoked_on_failure(mock_callback):
    """connect_callback must not fire when the connection fails."""
    connect_callback = MagicMock()
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
        connect_callback=connect_callback,
    )

    async def refuse(*_args: object, **_kwargs: object) -> None:
        ws._should_run = False  # let the retry chain end after the failure
        raise ConnectionError("Connection refused")

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=refuse,
        ),
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
    ):
        await ws.connect()

    connect_callback.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_callback_fires_once_across_retries(mock_callback):
    """disconnect_callback fires on the first failure, and only once.

    connect() now retries internally, so this also pins that the callback
    isn't repeated on every attempt while backing off.
    """
    disconnect_callback = MagicMock()
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
        disconnect_callback=disconnect_callback,
    )

    attempts = 0

    async def refuse(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            ws._should_run = False  # stop the chain so connect() can return
        raise ConnectionError("Connection refused")

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=refuse,
        ),
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
    ):
        await ws.connect()

    assert attempts == 3
    disconnect_callback.assert_called_once()


@pytest.mark.asyncio
async def test_connect_retries_after_a_failed_initial_attempt(mock_callback):
    """A failed first attempt must not leave the client permanently offline.

    The retry used to be gated on `_running`, which is still False before the
    first connection ever succeeded, so the whole backoff chain returned
    immediately and nothing was retried.
    """
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
    )

    attempts = 0

    async def flaky(*_args: object, **_kwargs: object) -> AsyncMock:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("Connection refused")
        return AsyncMock()

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=flaky,
        ),
        patch("homeassistant.util.ssl.get_default_context"),
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
        patch.object(ws, "_listen_loop", return_value=None),
        patch.object(ws, "_heartbeat_loop", return_value=None),
    ):
        await ws.connect()

    assert attempts == 2
    assert ws._running is True
    await ws.disconnect()


@pytest.mark.asyncio
async def test_disconnect_stops_a_pending_retry(mock_callback):
    """disconnect() during the backoff must not be followed by a connection."""
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
    )

    attempts = 0

    async def refuse(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise ConnectionError("Connection refused")

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=refuse,
        ),
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
    ):
        task = asyncio.create_task(ws.connect())
        await _REAL_SLEEP(0)  # let the first attempt run

        await ws.disconnect()
        await asyncio.wait_for(task, timeout=1)

    assert ws._should_run is False
    stopped_after = attempts
    assert stopped_after >= 1
    assert ws._running is False


@pytest.mark.asyncio
async def test_retry_chain_does_not_grow_the_stack(mock_callback):
    """Sustained failure must not nest: each attempt returns to one frame.

    Regression coverage for #155: a chain of connect() -> _schedule_reconnect()
    -> connect() adds two frames per attempt, so a device that stays offline for
    hours dies with a RecursionError instead of keeping on retrying. Backoff
    sits at 60s by then, which is exactly the quiet-hours case.
    """
    ws = AwsIotWebSocket(
        device_id="test_device_123",
        service_region="eu-central-1",
        token="test_token",
        update_callback=mock_callback,
    )

    depths: list[int] = []
    attempts = 0

    async def refuse(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        depths.append(len(traceback.extract_stack()))
        if attempts >= 40:
            ws._should_run = False  # let the chain end so connect() returns
        raise ConnectionError("Connection refused")

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=refuse,
        ),
        patch("custom_components.bestway.websocket_base.RECONNECT_DELAYS", [0]),
    ):
        await ws.connect()

    assert attempts == 40
    # The first attempt is one frame shallower (connect() calls it directly);
    # every retry after that has to sit at the same depth. A recursive chain
    # would add two frames per attempt, so this would grow instead.
    assert depths[1:] == [depths[1]] * (len(depths) - 1)


@pytest.mark.asyncio
async def test_open_timeout_passed_to_connect(aws_websocket):
    """websockets.connect must be given an open_timeout.

    Otherwise a firewall that silently drops packets leaves connect()
    hanging on the OS-level TCP timeout rather than failing fast.
    """

    async def refuse(*_args: object, **_kwargs: object) -> None:
        aws_websocket._should_run = False  # let the retry chain end
        raise ConnectionError("Connection refused")

    with (
        patch(
            "custom_components.bestway.aws_iot.websocket.websockets.connect",
            side_effect=refuse,
        ) as mock_connect,
        patch("custom_components.bestway.websocket_base.asyncio.sleep", _no_wait),
    ):
        await aws_websocket.connect()

    call_kwargs = mock_connect.call_args.kwargs
    assert call_kwargs.get("open_timeout") is not None


@pytest.mark.asyncio
async def test_update_token_is_used_by_the_next_connection(aws_websocket):
    """A token refreshed at runtime must reach the next connection attempt.

    Without this the socket keeps reconnecting with the token the cloud has
    already rejected, and never recovers.
    """
    aws_websocket.update_token("fresh_token")

    with (
        patch("websockets.connect") as mock_connect,
        patch("homeassistant.util.ssl.get_default_context"),
        patch.object(aws_websocket, "_listen_loop", return_value=None),
        patch.object(aws_websocket, "_heartbeat_loop", return_value=None),
    ):
        mock_connect.return_value = AsyncMock()

        await aws_websocket.connect()

    call_kwargs = mock_connect.call_args.kwargs
    assert call_kwargs["additional_headers"]["Authorization"] == "fresh_token"
