"""Async SaaS client for the ha-monitor integration.

All I/O is outbound and HA-initiated. No requests, no sync network calls,
no blocking I/O.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)

_METRICS_PATH = "/api/v1/metrics"
_LOGS_PATH = "/api/v1/logs"
_INTEGRATIONS_PATH = "/api/v1/integrations"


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
        self._backend_url = backend_url.rstrip("/")
        self._api_key = api_key
        self._instance_id = instance_id

    async def async_push_data(self, payload: dict | None = None) -> None:
        """Push a data payload to the backend via HTTP POST.

        On non-2xx responses: logs a warning and returns cleanly — a down
        backend must never degrade Home Assistant.
        """
        if payload is None:
            payload = {}

        url = f"{self._backend_url}{_METRICS_PATH}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._session.post(url, json=payload, headers=headers) as resp:
                if resp.status < 200 or resp.status >= 300:
                    _LOGGER.warning(
                        "ha-monitor backend returned non-2xx status %s for instance %s",
                        resp.status,
                        self._instance_id,
                    )
                else:
                    _LOGGER.debug(
                        "async_push_data succeeded (HTTP %s) for instance %s",
                        resp.status,
                        self._instance_id,
                    )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "async_push_data failed for instance %s: %s",
                self._instance_id,
                exc,
            )

    async def async_push_logs(self, payload: dict | None = None) -> None:
        """Push a log batch payload to the backend via HTTP POST.

        On non-2xx responses: logs a warning and returns cleanly — a down
        backend must never degrade Home Assistant.
        """
        if payload is None:
            payload = {}

        url = f"{self._backend_url}{_LOGS_PATH}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._session.post(url, json=payload, headers=headers) as resp:
                if resp.status < 200 or resp.status >= 300:
                    _LOGGER.warning(
                        "ha-monitor backend returned non-2xx status %s for logs (instance %s)",
                        resp.status,
                        self._instance_id,
                    )
                else:
                    _LOGGER.debug(
                        "async_push_logs succeeded (HTTP %s) for instance %s",
                        resp.status,
                        self._instance_id,
                    )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "async_push_logs failed for instance %s: %s",
                self._instance_id,
                exc,
            )

    async def async_push_integrations(self, payload: dict | None = None) -> None:
        """Push an integrations payload to the backend via HTTP POST.

        On non-2xx responses: logs a warning and returns cleanly — a down
        backend must never degrade Home Assistant.
        """
        if payload is None:
            payload = {}

        url = f"{self._backend_url}{_INTEGRATIONS_PATH}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._session.post(url, json=payload, headers=headers) as resp:
                if resp.status < 200 or resp.status >= 300:
                    _LOGGER.warning(
                        "ha-monitor backend returned non-2xx status %s for integrations (instance %s)",
                        resp.status,
                        self._instance_id,
                    )
                else:
                    _LOGGER.debug(
                        "async_push_integrations succeeded (HTTP %s) for instance %s",
                        resp.status,
                        self._instance_id,
                    )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "async_push_integrations failed for instance %s: %s",
                self._instance_id,
                exc,
            )

    async def async_get_commands(self) -> list:
        """Retrieve pending commands from the backend.

        Stub — returns an empty list until the commands path is implemented.
        """
        _LOGGER.debug(
            "async_get_commands called (stub) for instance %s", self._instance_id
        )
        return []
