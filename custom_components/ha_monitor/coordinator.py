"""DataUpdateCoordinator for the ha-monitor integration.

Polls the SaaS backend on a fixed interval. Collects System Monitor sensor
states from hass.states (dynamic entity resolution — no hardcoded IDs) and
pushes them as a structured payload.

HA imports are placed under TYPE_CHECKING so this module is importable in
unit tests without a full HA install.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import TYPE_CHECKING

from .const import (
    CONF_ENABLE_METRICS,
    DEFAULT_ENABLE_METRICS,
    DEFAULT_SCAN_INTERVAL,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .client import HaMonitorClient

_LOGGER = logging.getLogger(__name__)

# Prefix patterns used to dynamically resolve System Monitor entity IDs.
# These are matched with str.startswith() against entity_id strings.
_METRIC_PREFIXES: dict[str, list[str]] = {
    "cpu": ["sensor.processor_use"],
    "memory": ["sensor.memory_use_percent"],
    "disk": ["sensor.disk_use_percent"],
    "network": ["sensor.network_in_", "sensor.network_out_"],
}


def _collect_metrics(hass: HomeAssistant) -> dict:
    """Collect System Monitor sensor states from hass.states.

    Iterates all states and filters by known entity-ID prefix patterns.
    Safe to call from the event loop — hass.states.async_all() is non-blocking.
    Returns a dict keyed by category (cpu, memory, disk, network).
    """
    all_states = hass.states.async_all()

    result: dict[str, list[dict]] = {category: [] for category in _METRIC_PREFIXES}

    for state in all_states:
        entity_id: str = state.entity_id
        if not entity_id.startswith("sensor."):
            continue

        for category, prefixes in _METRIC_PREFIXES.items():
            if any(entity_id.startswith(prefix) for prefix in prefixes):
                result[category].append(
                    {
                        "entity_id": entity_id,
                        "state": state.state,
                        "unit": state.attributes.get("unit_of_measurement", ""),
                    }
                )
                break  # each entity belongs to at most one category

    return result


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

    def _metrics_enabled(self) -> bool:
        """Return True if the metrics privacy toggle is on."""
        # Check options first (user may have changed settings after initial setup),
        # then fall back to entry.data, then the default.
        return bool(
            self.entry.options.get(
                CONF_ENABLE_METRICS,
                self.entry.data.get(CONF_ENABLE_METRICS, DEFAULT_ENABLE_METRICS),
            )
        )

    async def _async_update_data(self) -> dict:
        """Collect sensor states and push them to the SaaS backend.

        Privacy gate: if CONF_ENABLE_METRICS is False, returns {} immediately
        without reading any states or calling the client.
        """
        if not self._metrics_enabled():
            _LOGGER.debug(
                "Metrics disabled for instance %s — skipping push",
                self.entry.data.get("instance_id", "unknown"),
            )
            return {}

        metrics = _collect_metrics(self.hass)

        payload = {
            "instance_id": self.entry.data.get("instance_id", ""),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metrics": metrics,
        }

        await self.client.async_push_data(payload)
        return {}
