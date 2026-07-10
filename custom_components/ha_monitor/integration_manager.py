"""Integration management for the ha-monitor component.

Provides read-only enumeration of config entries and the ability to reload
a specific entry by ID.

Design notes:
- hass.config_entries.async_entries() is synchronous and non-blocking; no
  executor dispatch is needed.
- hass.config_entries.async_reload() is a coroutine; always awaited.
- The ha-monitor entry itself is excluded from the enumeration so the
  component does not self-report.
- enable/disable (async_set_disabled_by) is intentionally deferred to a
  later version.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class IntegrationManager:
    """Enumerate config entries and reload them on request."""

    @staticmethod
    def async_list_entries(hass: HomeAssistant) -> list[dict]:
        """Return a list of dicts describing each non-ha_monitor config entry.

        Fields per entry:
            entry_id   — the unique config-entry identifier
            domain     — the integration domain (e.g. "hue", "zwave_js")
            title      — human-readable name from the config entry
            state      — string value of the ConfigEntryState enum
            disabled_by — None or the reason the entry is disabled

        hass.config_entries.async_entries() is synchronous; safe to call
        from the event loop without an executor.
        """
        entries = hass.config_entries.async_entries()
        result: list[dict] = []
        for entry in entries:
            # Skip the ha-monitor entry itself to avoid self-reporting.
            if entry.domain == DOMAIN:
                continue
            result.append(
                {
                    "entry_id": entry.entry_id,
                    "domain": entry.domain,
                    "title": entry.title,
                    "state": entry.state.value,
                    "disabled_by": entry.disabled_by,
                }
            )
        return result

    @staticmethod
    async def async_reload_entry(hass: HomeAssistant, entry_id: str) -> dict:
        """Reload a config entry by ID.

        Validates that *entry_id* refers to an existing entry before
        attempting the reload. Unknown IDs return an error dict without
        touching the config-entries registry.

        Returns:
            {"success": True, "entry_id": entry_id}  on success.
            {"success": False, "error": "<message>"}  on failure.
        """
        # Validate the entry exists first.
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            _LOGGER.warning(
                "ha-monitor: reload requested for unknown entry_id %r — ignoring",
                entry_id,
            )
            return {"success": False, "error": f"unknown entry_id: {entry_id!r}"}

        try:
            await hass.config_entries.async_reload(entry_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error(
                "ha-monitor: failed to reload entry %r: %s",
                entry_id,
                exc,
            )
            return {"success": False, "error": str(exc)}

        return {"success": True, "entry_id": entry_id}
