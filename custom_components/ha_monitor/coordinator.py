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
    CONF_ENABLE_INTEGRATIONS,
    CONF_ENABLE_LOGS,
    CONF_ENABLE_METRICS,
    CONF_LOG_LEVEL,
    DEFAULT_ENABLE_INTEGRATIONS,
    DEFAULT_ENABLE_LOGS,
    DEFAULT_ENABLE_METRICS,
    DEFAULT_LOG_LEVEL,
    DEFAULT_SCAN_INTERVAL,
    KEY_INTEGRATIONS,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .client import HaMonitorClient
    from .integration_manager import IntegrationManager
    from .log_collector import LogCollector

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
        log_collector: LogCollector | None = None,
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

        # Lazily constructed on first use if not injected (allows tests to
        # inject a mock without importing the real LogCollector).
        self._log_collector: LogCollector | None = log_collector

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

    def _logs_enabled(self) -> bool:
        """Return True if the log-forwarding privacy toggle is on."""
        return bool(
            self.entry.options.get(
                CONF_ENABLE_LOGS,
                self.entry.data.get(CONF_ENABLE_LOGS, DEFAULT_ENABLE_LOGS),
            )
        )

    def _integrations_enabled(self) -> bool:
        """Return True if the integration-management privacy toggle is on."""
        return bool(
            self.entry.options.get(
                CONF_ENABLE_INTEGRATIONS,
                self.entry.data.get(
                    CONF_ENABLE_INTEGRATIONS, DEFAULT_ENABLE_INTEGRATIONS
                ),
            )
        )

    def _min_log_level(self) -> str:
        """Return the configured minimum log level name (e.g. 'WARNING')."""
        return str(
            self.entry.options.get(
                CONF_LOG_LEVEL,
                self.entry.data.get(CONF_LOG_LEVEL, DEFAULT_LOG_LEVEL),
            )
        )

    def _get_log_collector(self) -> LogCollector:
        """Return the LogCollector, creating it lazily on first use."""
        if self._log_collector is None:
            from .log_collector import LogCollector

            self._log_collector = LogCollector(
                self.hass, min_log_level=self._min_log_level()
            )
        return self._log_collector

    async def _async_update_data(self) -> dict:
        """Collect sensor states and log entries; push them to the SaaS backend.

        Privacy gates:
        - If CONF_ENABLE_METRICS is False, skips the metrics push entirely.
        - If CONF_ENABLE_LOGS is False, skips the log-forwarding push entirely.
        - If CONF_ENABLE_INTEGRATIONS is False, skips integration enumeration.
        Each category is independently gated.
        """
        instance_id = self.entry.data.get("instance_id", "")
        result: dict = {}

        # --- Metrics path ---
        if not self._metrics_enabled():
            _LOGGER.debug(
                "Metrics disabled for instance %s — skipping metrics push",
                instance_id,
            )
        else:
            metrics = _collect_metrics(self.hass)
            metrics_payload = {
                "instance_id": instance_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "metrics": metrics,
            }
            await self.client.async_push_data(metrics_payload)

        # --- Logs path ---
        if not self._logs_enabled():
            _LOGGER.debug(
                "Log forwarding disabled for instance %s — skipping log push",
                instance_id,
            )
        else:
            collector = self._get_log_collector()
            lines = await collector.async_collect()
            if lines:
                logs_payload = {
                    "instance_id": instance_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "lines": lines,
                    "line_count": len(lines),
                }
                await self.client.async_push_logs(logs_payload)
            else:
                _LOGGER.debug(
                    "No new log lines for instance %s — skipping log push",
                    instance_id,
                )

        # --- Integrations path ---
        if not self._integrations_enabled():
            _LOGGER.debug(
                "Integration management disabled for instance %s — skipping",
                instance_id,
            )
        else:
            from .integration_manager import IntegrationManager

            entries = IntegrationManager.async_list_entries(self.hass)
            result[KEY_INTEGRATIONS] = entries
            _LOGGER.debug(
                "Collected %d integration entries for instance %s",
                len(entries),
                instance_id,
            )
            integrations_payload = {
                "instance_id": instance_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "integrations": entries,
                "entry_count": len(entries),
            }
            await self.client.async_push_integrations(integrations_payload)

        return result
