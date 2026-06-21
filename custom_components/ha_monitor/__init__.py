"""The ha-monitor integration.

Privacy-focused Home Assistant custom component. All communication is HA-initiated
and outbound; the backend can never reach into the HA host. See overview.md /
README for the full security model.

HA imports are guarded under TYPE_CHECKING so the package can be imported in
unit tests without a full HA install.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .const import (
    CONF_API_KEY,
    CONF_BACKEND_URL,
    CONF_INSTANCE_ID,
    DOMAIN,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ha-monitor from a config entry."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from .client import HaMonitorClient
    from .coordinator import HaMonitorCoordinator

    hass.data.setdefault(DOMAIN, {})

    session = async_get_clientsession(hass)
    client = HaMonitorClient(
        session=session,
        backend_url=entry.data[CONF_BACKEND_URL],
        api_key=entry.data[CONF_API_KEY],
        instance_id=entry.data[CONF_INSTANCE_ID],
    )

    coordinator = HaMonitorCoordinator(hass=hass, entry=entry, client=client)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    The aiohttp session is managed by HA and does not need teardown here.
    The coordinator has no teardown of its own.
    """
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True
