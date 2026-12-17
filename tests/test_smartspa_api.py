"""Tests for the SmartSpa gateway API client (post-July-2026 Bestway Connect).

Covers the auth workflow, data updates, and the backend-specific quirks
documented in https://github.com/cdpuk/ha-bestway/issues/135:

* control ``data`` must be a stringified JSON (attrs-object silently no-ops)
* writes are 1/0 but filter/heater read back 2 while running
* code 505 (token invalidated server-side) triggers one re-login + retry
* device list arrives in loosely documented shapes
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.bestway.const import Backend
from custom_components.bestway.model import (
    BestwayDevice,
    BestwayDeviceType,
    BubblesLevel,
    HeaterState,
    TemperatureUnit,
)
from custom_components.bestway.smartspa.api import (
    SMARTSPA_APP_ID,
    SmartSpaApi,
    SmartSpaAuthException,
    SmartSpaException,
    _content_md5,
    _envelope,
)


def _device(device_id: str, product_key: str, product_series: str) -> BestwayDevice:
    """A BestwayDevice matching a routing entry, for fetch_data() tests.

    In production, self.devices is always populated by refresh_bindings()
    before fetch_data() runs; these tests exercise fetch_data() in
    isolation, so they need to populate it manually.
    """
    return BestwayDevice(
        protocol_version=3,
        device_id=device_id,
        product_name=product_series,
        alias="Test Spa",
        mcu_soft_version="",
        mcu_hard_version="",
        wifi_soft_version="",
        wifi_hard_version="",
        is_online=True,
        backend=Backend.SMARTSPA,
        product_id=product_key,
        product_series=product_series,
    )


def create_mock_response(status: int, json_data: dict):
    """Create a properly mocked aiohttp response with context manager support."""
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=json_data)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    return response


@pytest.fixture
def mock_session():
    """Create mock aiohttp ClientSession.

    post/request are sync callables returning async-context-manager
    responses, matching how aiohttp is actually used (``async with
    session.post(...)``).
    """
    session = AsyncMock()
    session.post = MagicMock()
    session.request = MagicMock()
    return session


@pytest.fixture
def api(mock_session):
    """Create a SmartSpaApi with a valid token and one known device."""
    client = SmartSpaApi(
        session=mock_session,
        account="user@example.com",
        password="hunter2",
        api_base="https://smart-spa-eu-app.bestwaycorp.com",
        token="valid_token",
    )
    client._routing["6879c4d585ab"] = ("F12D9Q", "6879c4d585ab")
    return client


# ---------------------------------------------------------------------- auth


async def test_authenticate_success(mock_session):
    """Login posts the envelope and returns data.userToken."""
    mock_session.post.return_value = create_mock_response(
        200, {"code": "200", "data": {"userToken": "tok123"}, "error": False}
    )

    token = await SmartSpaApi.authenticate(
        mock_session, "user@example.com", "hunter2", "https://host"
    )

    assert token == "tok123"
    args, kwargs = mock_session.post.call_args
    assert args[0] == "https://host/app/smart_home/login/pwd"
    body = json.loads(kwargs["data"].decode())
    # Envelope shape: appKey + data + version
    assert body["appKey"] == SMARTSPA_APP_ID
    assert body["version"] == "1.0"
    assert body["data"]["account"] == "user@example.com"
    # Content-MD5 must match base64(md5(body))
    sent_body = kwargs["data"].decode()
    assert kwargs["headers"]["Content-MD5"] == _content_md5(sent_body)
    assert kwargs["headers"]["X-Gizwits-Application-Id"] == SMARTSPA_APP_ID


async def test_authenticate_bad_credentials(mock_session):
    """A non-200 code raises an auth error with the server message."""
    mock_session.post.return_value = create_mock_response(
        200, {"code": "401", "message": "bad password", "data": None}
    )

    with pytest.raises(SmartSpaAuthException):
        await SmartSpaApi.authenticate(mock_session, "u", "p", "https://host")


async def test_authenticate_missing_token(mock_session):
    """code 200 without a userToken is still an auth failure."""
    mock_session.post.return_value = create_mock_response(
        200, {"code": "200", "data": {"something": "else"}}
    )

    with pytest.raises(SmartSpaAuthException):
        await SmartSpaApi.authenticate(mock_session, "u", "p", "https://host")


async def test_request_relogin_on_505(api, mock_session):
    """code 505 (token invalidated server-side) re-authenticates and retries once.

    Without this, control writes silently stop working when the gateway
    expires the token (reads happen to recover on their own, writes don't).
    """
    mock_session.request.side_effect = [
        create_mock_response(200, {"code": "505", "message": "not logged in"}),
        create_mock_response(200, {"code": "200", "data": True}),
    ]
    api.authenticate = AsyncMock(return_value="fresh_token")

    result = await api._request("POST", "app/device/control/F12D9Q/6879c4d585ab", {})

    assert result["data"] is True
    api.authenticate.assert_awaited_once()
    assert api._token == "fresh_token"
    # Second attempt must carry the fresh token
    _, second_kwargs = mock_session.request.call_args
    assert second_kwargs["headers"]["Authorization"] == "fresh_token"


async def test_request_505_twice_raises(api, mock_session):
    """If re-login doesn't help, the request fails rather than looping."""
    mock_session.request.side_effect = [
        create_mock_response(200, {"code": "505"}),
        create_mock_response(200, {"code": "505"}),
    ]
    api.authenticate = AsyncMock(return_value="fresh_token")

    with pytest.raises(SmartSpaException):
        await api._request("GET", "app/smart_home/users/devices")


def test_bare_token_in_authorization_header(api):
    """Token goes bare into Authorization (Bearer/x-gizwits-user-token fail)."""
    headers = api._headers(None)
    assert headers["Authorization"] == "valid_token"
    assert not headers["Authorization"].startswith("Bearer")
    assert "Content-MD5" not in headers  # no body -> no MD5


# ----------------------------------------------------------------- discovery


async def test_refresh_bindings_real_world_shape(api):
    """Parse the device list shape observed on the live EU gateway."""
    api._routing.clear()
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": [
                {
                    "sno": "11247711082452855093",
                    "productKey": "F12D9Q",
                    "mac": "6879C4D585AB",
                    "name": "Loovemachine",
                    "roomId": 3234,
                    "did": "11247711082452855093",
                    "onlineStatus": 1,
                }
            ],
        }
    )

    await api.refresh_bindings()

    assert len(api.devices) == 1
    device = api.devices["6879c4d585ab"]
    assert device.alias == "Loovemachine"
    assert device.product_id == "F12D9Q"
    # Known productKey maps to series even without a productName field
    assert device.product_series == "HYDROJET_PRO"
    # mac is lowercased for API paths
    assert api._routing["6879c4d585ab"] == ("F12D9Q", "6879c4d585ab")
    # The live gateway reports availability as `onlineStatus`
    assert device.is_online is True


async def test_refresh_bindings_wrapped_list_shapes(api):
    """Device list may arrive wrapped in a dict under various keys."""
    for wrapper in ({"list": []}, {"devices": []}, {"deviceList": []}):
        wrapper_key = next(iter(wrapper))
        api.devices.clear()
        api._routing.clear()
        api._request = AsyncMock(
            return_value={
                "code": "200",
                "data": {
                    wrapper_key: [{"productKey": "FTEW0E", "mac": "aabbccddeeff"}]
                },
            }
        )
        await api.refresh_bindings()
        assert len(api.devices) == 1, f"failed for wrapper key {wrapper_key!r}"
        assert api.devices["aabbccddeeff"].product_series == "ULTRAFIT_AIRJET"


async def test_refresh_bindings_cached_after_success(api):
    """Discovery only hits the API once; later calls use the cache."""
    api._routing.clear()
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": [{"productKey": "F12D9Q", "mac": "6879c4d585ab"}],
        }
    )
    await api.refresh_bindings()
    await api.refresh_bindings()
    api._request.assert_awaited_once()


# --------------------------------------------------------------------- state


async def test_fetch_data_normalizes_shadow(api):
    """Shadow fields map to the friendly names entities read."""
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": {
                "water_temperature": 33,
                "temperature_setting": 39,
                "temperature_unit": 1,
                "power_state": 1,
                "heater_state": 0,
                "filter_state": 2,
                "wave_state": 0,
                "hydrojet_state": 0,
                "ConnectType": "online",
                "error_code": 0,
                "warning": 0,
            },
        }
    )

    results = await api.fetch_data()

    attrs = results.devices["6879c4d585ab"].attrs
    assert attrs["Tnow"] == 33
    assert attrs["Tset"] == 39
    assert attrs["power"] is True
    # Quirk: filter reads back 2 while running; entities treat truthy as on
    assert attrs["filter"] == 2
    assert attrs["is_online"] is True


async def test_fetch_data_binary_wave_maps_to_max(api):
    """Binary wave_state read-back maps to 100 for the 3-way select.

    On/off bubble hardware (F12D9Q HydroJet Pro, UltraFit) reads back
    wave_state 1 while running. The 3-way select renders unknown values
    as OFF, which makes OFF unselectable while bubbles physically run.
    Mapping binary "on" to 100 shows MAX and keeps OFF selectable.
    """
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": {"wave_state": 1, "ConnectType": "online"},
        }
    )

    results = await api.fetch_data()

    assert results.devices["6879c4d585ab"].attrs["wave"] == 100


async def test_fetch_data_heater_readback_two_maps_to_heating(api):
    """heater_state reads 2 while heating.

    No backend-local patch is needed for this: the shared V01 translator
    already treats any non-zero heat value other than 4 (TARGET_REACHED) as
    HeaterState.HEATING, so raw readback value 2 comes through untouched in
    attrs while the typed field renders correctly.
    """
    api.devices["6879c4d585ab"] = _device("6879c4d585ab", "F12D9Q", "HYDROJET_PRO")
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": {"heater_state": 2, "ConnectType": "online"},
        }
    )

    results = await api.fetch_data()

    status = results.devices["6879c4d585ab"]
    assert status.attrs["heat"] == 2
    assert status.heater is HeaterState.HEATING


async def test_fetch_data_survives_one_failing_device(api):
    """One device erroring must not break the poll for the others."""
    api._routing["aabbccddeeff"] = ("FTEW0E", "aabbccddeeff")

    async def request_side_effect(method, path, body=None):
        if "6879c4d585ab" in path:
            raise SmartSpaException("boom")
        return {"code": "200", "data": {"water_temperature": 30}}

    api._request = AsyncMock(side_effect=request_side_effect)

    results = await api.fetch_data()

    # The failing device gets no entry at all. A placeholder with empty attrs
    # would be truthy, pass `if not device.status` guards, and then raise
    # KeyError downstream; absence makes its entities unavailable instead.
    assert "6879c4d585ab" not in results.devices
    assert results.devices["aabbccddeeff"].attrs["Tnow"] == 30


async def test_fetch_data_propagates_auth_failure(api):
    """An auth failure must not be swallowed as a per-device error.

    _request() only raises SmartSpaAuthException once its own re-login has
    already failed, so the stored credentials are genuinely bad. Treating that
    like a transient per-device glitch would hide it behind a warning and leave
    the integration silently returning stale data forever. The coordinator maps
    it to ConfigEntryAuthFailed instead.
    """
    api._request = AsyncMock(side_effect=SmartSpaAuthException("no session"))

    with pytest.raises(SmartSpaAuthException):
        await api.fetch_data()


# -------------------------------------------------------------- raw Airjet

_RAW_AIRJET_KEY = "fbc861733103419b9c2a09c71584cfe5"
_RAW_AIRJET_ID = "aabbccddeeff"

# Shape captured from a live original Airjet paired through Bestway Connect.
_RAW_AIRJET_SHADOW = {
    "power": 1,
    "filter_power": 1,
    "heat_power": 1,
    "heat_temp_reach": 0,
    "wave_power": 0,
    "locked": 1,
    "temp_now": 37,
    "temp_set": 38,
    "temp_set_unit": "摄氏",
    "earth": 0,
    "system_err1": 0,
    "system_err2": 0,
}


@pytest.fixture
async def raw_airjet_api(api):
    """An api whose account holds a single original Airjet."""
    api._routing.clear()
    api._request = AsyncMock(
        return_value={
            "code": "200",
            "data": [
                {
                    "productKey": _RAW_AIRJET_KEY,
                    "mac": _RAW_AIRJET_ID,
                    "onlineStatus": 1,
                }
            ],
        }
    )
    await api.refresh_bindings()
    return api


async def test_raw_airjet_status_is_populated(raw_airjet_api):
    """An original Airjet's raw shadow names reach the typed status."""
    raw_airjet_api._request = AsyncMock(
        return_value={"code": "200", "data": dict(_RAW_AIRJET_SHADOW)}
    )

    status = (await raw_airjet_api.fetch_data()).devices[_RAW_AIRJET_ID]

    assert (
        raw_airjet_api.devices[_RAW_AIRJET_ID].device_type
        is BestwayDeviceType.AIRJET_SPA
    )
    assert status.power is True
    assert status.filtering is True
    assert status.heater is HeaterState.HEATING
    assert status.current_temperature == 37
    assert status.target_temperature == 38
    assert status.temperature_unit is TemperatureUnit.CELSIUS
    assert status.bubbles is BubblesLevel.OFF
    assert status.locked is True
    assert status.errors == []


async def test_raw_airjet_reports_faults(raw_airjet_api):
    """A fault flag in the raw shadow shows up as an error."""
    raw_airjet_api._request = AsyncMock(
        return_value={"code": "200", "data": {**_RAW_AIRJET_SHADOW, "system_err2": 1}}
    )

    status = (await raw_airjet_api.fetch_data()).devices[_RAW_AIRJET_ID]

    assert status.errors == ["system_err2"]


async def test_raw_airjet_writes_use_raw_names(raw_airjet_api):
    """Commands go out under the names the device's own shadow uses."""
    raw_airjet_api._request = AsyncMock(return_value={"code": "200", "data": True})

    await raw_airjet_api.set_power(_RAW_AIRJET_ID, True)
    await raw_airjet_api.set_filter(_RAW_AIRJET_ID, True)
    await raw_airjet_api.set_heat(_RAW_AIRJET_ID, False)
    await raw_airjet_api.set_bubbles(_RAW_AIRJET_ID, BubblesLevel.MAX)
    await raw_airjet_api.set_target_temperature(_RAW_AIRJET_ID, 37)
    await raw_airjet_api.set_locked(_RAW_AIRJET_ID, False)

    sent = [
        json.loads(call[0][2]["data"])
        for call in raw_airjet_api._request.call_args_list
    ]
    assert sent == [
        {"power": 1},
        {"filter_power": 1},
        {"heat_power": 0},
        {"wave_power": 1},
        {"temp_set": 37},
        {"locked": 0},
    ]


# ------------------------------------------------------------------- control


async def test_control_data_is_stringified_json(api):
    """The control body's data field MUST be a JSON string.

    The attrs-object variant returns 200/data:true and silently does
    nothing - this is the core trap the #135 thread lost weeks to.
    """
    api._request = AsyncMock(return_value={"code": "200", "data": True})

    ok = await api.set_device_state("6879c4d585ab", {"filter_state": 1})

    assert ok is True
    _, path, body = api._request.call_args[0]
    assert path == "app/device/control/F12D9Q/6879c4d585ab"
    assert isinstance(body["data"], str)
    assert json.loads(body["data"]) == {"filter_state": 1}
    assert "attrs" not in body


async def test_control_semantic_setters_collapse_to_1_0(api):
    """The semantic setters pass plain bool/BubblesLevel; this gateway
    writes plain 1/0 for every state datapoint regardless.
    """
    api._request = AsyncMock(return_value={"code": "200", "data": True})

    await api.set_filter("6879c4d585ab", True)
    await api.set_heat("6879c4d585ab", True)
    await api.set_bubbles("6879c4d585ab", BubblesLevel.MAX)
    await api.set_target_temperature("6879c4d585ab", 39)

    sent = [json.loads(call[0][2]["data"]) for call in api._request.call_args_list]
    assert sent[0] == {"filter_state": 1}
    assert sent[1] == {"heater_state": 1}
    assert sent[2] == {"wave_state": 1}
    # temperature passes through untranslated
    assert sent[3] == {"temperature_setting": 39}


async def test_control_off_values(api):
    """Off writes send 0 (the bubbles-off path from the PR thread)."""
    api._request = AsyncMock(return_value={"code": "200", "data": True})

    await api.set_bubbles("6879c4d585ab", BubblesLevel.OFF)
    await api.set_filter("6879c4d585ab", False)

    sent = [json.loads(call[0][2]["data"]) for call in api._request.call_args_list]
    assert sent[0] == {"wave_state": 0}
    assert sent[1] == {"filter_state": 0}


async def test_control_unknown_device_returns_false(api):
    """Writes to unknown devices fail cleanly without a request."""
    api._request = AsyncMock()

    ok = await api.set_device_state("ffffffffffff", {"power_state": 1})

    assert ok is False


# ---------------------------------------------------------------------------
# Semantic setters: same 1/0 collapsing as the legacy names, exercised
# directly rather than through a device-family method name.
# ---------------------------------------------------------------------------


async def test_set_power_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_power("6879c4d585ab", True)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"power_state": 1}


async def test_set_filter_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_filter("6879c4d585ab", False)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"filter_state": 0}


async def test_set_heat_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_heat("6879c4d585ab", True)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"heater_state": 1}


async def test_set_locked_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_locked("6879c4d585ab", True)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"locked": 1}


async def test_set_jets_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_jets("6879c4d585ab", True)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"hydrojet_state": 1}


async def test_set_target_temperature_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_target_temperature("6879c4d585ab", 39)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"temperature_setting": 39}


@pytest.mark.parametrize(
    "level", [BubblesLevel.OFF, BubblesLevel.MEDIUM, BubblesLevel.MAX]
)
async def test_set_bubbles_semantic_is_binary(api, level: BubblesLevel):
    """Three-way bubbles are lost on this backend: only OFF writes 0."""
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_bubbles("6879c4d585ab", level)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"wave_state": 0 if level is BubblesLevel.OFF else 1}


async def test_set_pool_timer_semantic(api):
    api._request = AsyncMock(return_value={"code": "200", "data": True})
    await api.set_pool_timer("6879c4d585ab", 6)
    sent = json.loads(api._request.call_args[0][2]["data"])
    assert sent == {"time": 6}


def test_envelope_shape():
    """The request envelope carries appKey/data/version."""
    body = _envelope(json.dumps({"power_state": 1}))
    assert body["appKey"] == SMARTSPA_APP_ID
    assert body["version"] == "1.0"
    assert isinstance(body["data"], str)


def test_write_value_returns_int():
    """_to_write_value always returns int (mypy: no Any leaks)."""
    assert SmartSpaApi._to_write_value("filter_state", True) == 1
    assert SmartSpaApi._to_write_value("filter_state", 2) == 1
    assert SmartSpaApi._to_write_value("wave_state", 100) == 1
    assert SmartSpaApi._to_write_value("wave_state", 0) == 0
    assert SmartSpaApi._to_write_value("temperature_setting", 39) == 39
    for value in (True, 2, 100, 0):
        assert isinstance(SmartSpaApi._to_write_value("filter_state", value), int)
