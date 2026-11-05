"""Data update coordinator for the Bestway API."""

from datetime import timedelta
from logging import getLogger
from time import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .aws_iot.api import AwsIotAuthException, AwsIotException
from .backend import BackendApi
from .features import features_for
from .model import BestwayApiResults, BestwayDeviceType
from .smartspa.api import SmartSpaAuthException
from .websocket_base import BaseWebSocketClient

_LOGGER = getLogger(__name__)


class BestwayUpdateCoordinator(DataUpdateCoordinator[BestwayApiResults]):
    """Update coordinator that polls the device status for all devices in an account."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: BackendApi,
    ) -> None:
        """Initialize my coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Bestway API",
            update_interval=timedelta(seconds=30),
        )
        self.api = api
        self._ws_last_update: dict[str, float] = {}  # Track WebSocket update times
        self._logged_inventory: frozenset[tuple[str, BestwayDeviceType]] = frozenset()
        # One entry per backend connection: a single Gizwits socket, or one
        # AWS IoT socket per device.
        self.websockets: list[BaseWebSocketClient] = []

    async def _async_update_data(self) -> BestwayApiResults:
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """
        # No aggregate timeout: every backend already bounds each individual
        # HTTP call (`asyncio.timeout(TIMEOUT)` in all three API clients), so
        # nothing here can hang indefinitely. A cycle-wide cap only serves to
        # guillotine the recovery paths - AWS IoT re-authenticating and
        # re-polling, SmartSpa re-logging-in and retrying - which at a 20s
        # per-call budget legitimately exceed any cap short enough to be
        # worth having.
        try:
            await self.api.refresh_bindings()
            self._log_device_inventory()
            return await self.api.fetch_data()
        except SmartSpaAuthException as err:
            # Re-login already failed inside the API; the stored credentials no
            # longer work. A re-auth config flow is out of scope for now, but HA
            # should at least surface this as an auth problem rather than a
            # generic update failure.
            raise ConfigEntryAuthFailed(str(err)) from err
        except AwsIotAuthException as err:
            # The token was rejected and refreshing it in place failed too.
            # Surfacing an auth problem starts the reauth flow, which derives
            # a new token from the stored visitor ID without asking the user.
            raise ConfigEntryAuthFailed(str(err)) from err
        except AwsIotException as err:
            # Covers an unreachable cloud and the "not one device refreshed"
            # case. UpdateFailed marks entities unavailable, which is the
            # honest answer; the alternative is serving cached state that is
            # known to be stale.
            raise UpdateFailed(str(err)) from err

    def _log_device_inventory(self) -> None:
        """Log each discovered device and the entity feature set it resolves to.

        `refresh_bindings()` runs every poll, so this only speaks up when the
        set of devices or their derived types changes. `device_type` is derived
        rather than reported (see `BestwayDevice.device_type`) and is the sole
        input to `features_for()`, so a device landing on an unexpected type is
        the first thing to check when entities are missing.
        """
        inventory = frozenset(
            (device_id, device.device_type)
            for device_id, device in self.api.devices.items()
        )
        if inventory == self._logged_inventory:
            return
        self._logged_inventory = inventory

        options = self.config_entry.options if self.config_entry else {}
        for device_id, device in self.api.devices.items():
            _LOGGER.info(
                "Device %s (%s): type=%s, product_id=%s, product_series=%s, "
                "protocol=v%d, backend=%s",
                device_id,
                device.alias,
                device.device_type.name,
                device.product_id or "-",
                device.product_series or "-",
                device.protocol_version,
                device.backend,
            )
            _LOGGER.debug(
                "Features for %s: %s", device_id, features_for(device, options)
            )

    def handle_websocket_update(self, device_id: str, attrs: dict[str, Any]) -> None:
        """Handle a real-time device update from a WebSocket.

        Delegates the merge-and-translate work to the backend, which owns
        the raw state cache these deltas are partial updates against, then
        triggers immediate entity updates. This provides sub-second update
        latency compared to 30-second polling.
        """
        _LOGGER.debug(
            "WebSocket update for device %s with %d attributes", device_id, len(attrs)
        )

        results = self.api.handle_partial_update(device_id, attrs)

        # Track last WebSocket update time for this device
        self._ws_last_update[device_id] = time()

        # Trigger immediate entity updates
        self.async_set_updated_data(results)

    def handle_websocket_disconnect(self) -> None:
        """Handle WebSocket disconnection.

        Increases polling frequency to 30 seconds as fallback when
        WebSocket connection is lost. This ensures the integration
        continues functioning reliably even without real-time updates.
        """
        _LOGGER.warning("WebSocket disconnected, reverting to 30-second polling")
        self.update_interval = timedelta(seconds=30)

    def set_websocket_active(self) -> None:
        """Set polling interval for WebSocket-active mode.

        Reduces polling frequency to 5 minutes when WebSocket is providing
        real-time updates. Polling continues as a safety net to catch any
        missed updates or handle WebSocket connection issues.
        """
        _LOGGER.info("WebSocket active, reducing polling to 5-minute intervals")
        self.update_interval = timedelta(seconds=300)
