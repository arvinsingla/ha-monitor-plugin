"""DataUpdateCoordinator for the ha-monitor integration.

Polls the SaaS backend on a fixed interval. Collects System Monitor sensor
states from hass.states (dynamic entity resolution — no hardcoded IDs) and
pushes them as a structured payload.

HA imports are placed under TYPE_CHECKING so this module is importable in
unit tests without a full HA install.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import TYPE_CHECKING

from .command_validator import NonceStore, validate_command
from .const import (
    CONF_COMMAND_SIGNING_KEY,
    CONF_ENABLE_COMMANDS,
    CONF_ENABLE_INTEGRATIONS,
    CONF_ENABLE_LOGS,
    CONF_ENABLE_METRICS,
    CONF_LOG_LEVEL,
    DEFAULT_ENABLE_COMMANDS,
    DEFAULT_ENABLE_INTEGRATIONS,
    DEFAULT_ENABLE_LOGS,
    DEFAULT_ENABLE_METRICS,
    DEFAULT_LOG_LEVEL,
    DEFAULT_SCAN_INTERVAL,
    KEY_COMMANDS,
    KEY_INTEGRATIONS,
    MAX_COMMAND_QUEUE,
    MAX_COMMANDS_PER_POLL,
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

        # Command channel state (command-polling-design.md). This slice polls,
        # validates, and *queues* commands — it executes nothing.
        #   - _nonce_store: in-process replay guard (at-most-once per process).
        #   - command_queue: bounded, oldest-dropped queue of validated-but-
        #     unexecuted commands, awaiting the execution slice.
        self._nonce_store = NonceStore()
        self.command_queue: deque[dict] = deque(maxlen=MAX_COMMAND_QUEUE)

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

    def _commands_enabled(self) -> bool:
        """Return True if the command-channel privacy toggle is on.

        Defaults to off (the most private setting): the command channel is the
        highest-risk surface, so it is opt-in.
        """
        return bool(
            self.entry.options.get(
                CONF_ENABLE_COMMANDS,
                self.entry.data.get(CONF_ENABLE_COMMANDS, DEFAULT_ENABLE_COMMANDS),
            )
        )

    def _command_signing_key(self) -> str:
        """Return the per-instance HMAC signing key, or '' if not provisioned."""
        return str(
            self.entry.options.get(
                CONF_COMMAND_SIGNING_KEY,
                self.entry.data.get(CONF_COMMAND_SIGNING_KEY, ""),
            )
            or ""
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

    async def async_poll_commands(self) -> list[dict]:
        """Poll the backend for pending commands, validate them, and queue them.

        Outbound-only: HA GETs the backend (``client.async_get_commands``); the
        backend never calls in. Each raw command runs the fail-closed validation
        layers in ``command_validator`` (envelope -> HMAC -> nonce/replay ->
        allowlist). A command that passes every layer is logged and appended to
        the bounded ``command_queue`` — it is **NOT executed** in this slice. A
        command that fails any layer is logged at WARNING with the reason (id +
        reason only, never the payload body) — never silently dropped.

        Returns the list of freshly queued command records (may be empty). Never
        raises: a down/hostile backend must never degrade HA.
        """
        instance_id = self.entry.data.get("instance_id", "")

        if not self._commands_enabled():
            _LOGGER.debug(
                "Commands disabled for instance %s — skipping command poll",
                instance_id,
            )
            return []

        signing_key = self._command_signing_key()
        if not signing_key:
            # HMAC is mandatory (design RD-3): with no key we cannot verify any
            # command, so verify nothing rather than trust the backend.
            _LOGGER.warning(
                "Commands enabled but no command_signing_key configured for "
                "instance %s — skipping command poll (HMAC is mandatory)",
                instance_id,
            )
            return []

        raw_commands = await self.client.async_get_commands()

        if len(raw_commands) > MAX_COMMANDS_PER_POLL:
            _LOGGER.warning(
                "Command batch of %d exceeds cap %d for instance %s — "
                "processing the first %d and dropping the rest",
                len(raw_commands),
                MAX_COMMANDS_PER_POLL,
                instance_id,
                MAX_COMMANDS_PER_POLL,
            )
            raw_commands = raw_commands[:MAX_COMMANDS_PER_POLL]

        queued: list[dict] = []
        for raw in raw_commands:
            result = validate_command(
                raw, signing_key=signing_key, nonce_store=self._nonce_store
            )
            if not result.accepted:
                _LOGGER.warning(
                    "ha-monitor: rejected command (id=%r) for instance %s: %s",
                    result.command_id,
                    instance_id,
                    result.reason,
                )
                continue

            # Record the nonce as processed *now*, before queuing, so a replay in
            # the same batch (or a redelivery whose ack was lost) is rejected —
            # at-most-once processing.
            self._nonce_store.record(result.nonce)

            record = {
                "command_id": result.command_id,
                "nonce": result.nonce,
                "parameters": result.parameters,
                "received_at": datetime.now(timezone.utc).isoformat(),
            }
            self.command_queue.append(record)
            queued.append(record)
            _LOGGER.info(
                "ha-monitor: queued validated command %r for instance %s "
                "(NOT executed — queued for later)",
                result.command_id,
                instance_id,
            )

        return queued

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

        # --- Command polling path (validate + queue only; execute nothing) ---
        if not self._commands_enabled():
            _LOGGER.debug(
                "Command polling disabled for instance %s — skipping",
                instance_id,
            )
        else:
            queued = await self.async_poll_commands()
            result[KEY_COMMANDS] = queued

        return result
