"""The ha-monitor integration.

Privacy-focused Home Assistant custom component. All communication is HA-initiated
and outbound; the backend can never reach into the HA host. See overview.md /
README for the full security model.

This is the Priority-1 skeleton: setup/teardown wiring only. The config flow,
DataUpdateCoordinator, and async SaaS client land in later tasks (Priority 3+).
Home Assistant imports are guarded under TYPE_CHECKING so the package can be
imported in unit tests without a full HA install.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ha-monitor from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    # Coordinator + SaaS client are wired here in a later task.
    hass.data[DOMAIN][entry.entry_id] = {}
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True
