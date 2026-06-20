"""Async SaaS client for the ha-monitor integration.

All I/O is outbound and HA-initiated. No requests, no sync network calls,
no blocking I/O. The actual data path (payload construction, HTTP POST) lands
in Priority 4; this file is the stub/skeleton wiring.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)


class HaMonitorClient:
    """Async client that pushes data to the ha-monitor SaaS backend.

    Always receives the shared aiohttp session from HA
    (``async_get_clientsession(hass)``) — never creates its own.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        backend_url: str,
        api_key: str,
        instance_id: str,
    ) -> None:
        self._session = session
        self._backend_url = backend_url
        self._api_key = api_key
        self._instance_id = instance_id

    async def async_push_data(self, payload: dict | None = None) -> None:
        """Push a data payload to the backend.

        Stub — no live HTTP in this task (Priority 4). Logs so tests can
        verify the method is reached.
        """
        _LOGGER.debug(
            "async_push_data called (stub) for instance %s", self._instance_id
        )

    async def async_get_commands(self) -> list:
        """Retrieve pending commands from the backend.

        Stub — returns an empty list until the data path lands in Priority 4.
        """
        _LOGGER.debug(
            "async_get_commands called (stub) for instance %s", self._instance_id
        )
        return []
