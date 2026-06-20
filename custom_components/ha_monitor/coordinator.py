"""DataUpdateCoordinator for the ha-monitor integration.

Polls the SaaS backend on a fixed interval. The actual data path (payload
construction) lands in Priority 4; this file is the skeleton wiring.

HA imports are placed under TYPE_CHECKING so this module is importable in
unit tests without a full Home Assistant install.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from .const import DEFAULT_SCAN_INTERVAL

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .client import HaMonitorClient

_LOGGER = logging.getLogger(__name__)


class HaMonitorCoordinator:
    """Coordinator that pushes data to the ha-monitor SaaS backend.

    Wraps ``DataUpdateCoordinator`` behaviour without importing it at module
    load time. The real HA base-class wiring is completed when the coordinator
    is instantiated inside a live HA environment (see ``__init__.py``).
    """

    # Used by callers that want to know the configured interval.
    update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: HaMonitorClient,
    ) -> None:
        # Import the HA base class here so tests can inject a lightweight mock
        # without needing a real HA install.
        try:
            from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

            super().__init__(  # type: ignore[call-arg]
                hass,
                _LOGGER,
                name="ha_monitor",
                update_interval=self.update_interval,
            )
        except ImportError:
            # Running outside HA (e.g. unit tests): no-op base init.
            pass

        self.hass = hass
        self.entry = entry
        self.client = client

    async def _async_update_data(self) -> dict:
        """Fetch data from the SaaS backend.

        Stub — actual payload construction is Priority 4.
        """
        await self.client.async_push_data({})
        return {}
