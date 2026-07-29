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
_COMMANDS_PATH = "/api/v1/commands"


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
        """Fetch pending commands from the backend via an outbound HTTP GET.

        This is the *pull* side of the command channel: HA initiates the request
        (outbound-only — the backend never calls in), authenticated with the
        bearer token. The backend is a passive endpoint HA reads *from*.

        The response is expected to be either a JSON array of command objects or
        an object of the shape ``{"commands": [...]}``. The raw objects are
        returned unvalidated; envelope/HMAC/nonce/allowlist validation happens in
        the coordinator via ``command_validator``. This method never validates,
        never executes, and never raises: on any error or unexpected shape it
        logs and returns ``[]`` — a down or misbehaving backend must never
        degrade Home Assistant.
        """
        url = f"{self._backend_url}{_COMMANDS_PATH}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._session.get(url, headers=headers) as resp:
                if resp.status < 200 or resp.status >= 300:
                    _LOGGER.warning(
                        "ha-monitor backend returned non-2xx status %s for commands "
                        "(instance %s)",
                        resp.status,
                        self._instance_id,
                    )
                    return []
                body = await resp.json()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "async_get_commands failed for instance %s: %s",
                self._instance_id,
                exc,
            )
            return []

        if isinstance(body, dict):
            body = body.get("commands", [])
        if not isinstance(body, list):
            _LOGGER.warning(
                "ha-monitor commands response was not a list for instance %s "
                "(got %s) — ignoring",
                self._instance_id,
                type(body).__name__,
            )
            return []

        _LOGGER.debug(
            "async_get_commands fetched %d raw command(s) for instance %s",
            len(body),
            self._instance_id,
        )
        return body
