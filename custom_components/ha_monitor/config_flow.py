"""Config flow for the ha-monitor integration.

Two-step flow:
  1. Connection details: backend_url + api_key.
  2. Privacy toggles: per-category enable flags (all default False).

A random UUID is generated for ``instance_id`` and stored in the config
entry. It is never sent raw to the backend; the data path derives an
anonymous salted identifier from it (see docs/privacy-security-model.md).

No live network calls are made during setup — validation belongs in the
data path (Priority 4).

HA imports are placed under TYPE_CHECKING where possible so the module is
importable in tests without a full Home Assistant install.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_API_KEY,
    CONF_BACKEND_URL,
    CONF_ENABLE_COMMANDS,
    CONF_ENABLE_INTEGRATIONS,
    CONF_ENABLE_LOGS,
    CONF_ENABLE_METRICS,
    CONF_INSTANCE_ID,
    CONF_LOG_LEVEL,
    DEFAULT_ENABLE_COMMANDS,
    DEFAULT_ENABLE_INTEGRATIONS,
    DEFAULT_ENABLE_LOGS,
    DEFAULT_ENABLE_METRICS,
    DEFAULT_LOG_LEVEL,
    DOMAIN,
    LOG_LEVEL_OPTIONS,
    NAME,
)

if TYPE_CHECKING:
    from homeassistant.data_entry_flow import FlowResult

# voluptuous is part of HA's dependency set; guard it so tests can mock it.
try:
    import voluptuous as vol

    _HAS_VOL = True
except ImportError:  # pragma: no cover — only hit outside HA venv in tests
    vol = None  # type: ignore[assignment]
    _HAS_VOL = False

try:
    from homeassistant import config_entries
    from homeassistant.helpers.selector import (
        BooleanSelector,
        SelectSelector,
        SelectSelectorConfig,
        SelectSelectorMode,
        TextSelector,
        TextSelectorConfig,
        TextSelectorType,
    )

    _HA_AVAILABLE = True
except ImportError:
    _HA_AVAILABLE = False

    # Minimal stub so the class definition below doesn't blow up at import time.
    class _FallbackConfigFlow:  # type: ignore[misc]
        """Stub base class used when HA is not installed."""

        VERSION = 1

        def __init_subclass__(cls, **kwargs: Any) -> None:
            # Silently ignore keyword arguments like `domain=` that HA normally
            # handles via its metaclass.
            super().__init_subclass__()

        async def async_step_user(
            self, user_input: dict[str, Any] | None = None
        ) -> Any:
            raise NotImplementedError

    class config_entries:  # type: ignore[no-redef]
        class ConfigFlow(_FallbackConfigFlow):
            pass


# ---------------------------------------------------------------------------
# Step schemas (built lazily so vol import errors surface clearly)
# ---------------------------------------------------------------------------


def _connection_schema(
    defaults: dict[str, Any] | None = None,
) -> Any:  # -> vol.Schema
    if not _HAS_VOL:
        raise RuntimeError("voluptuous is required to build the schema")
    d = defaults or {}
    return vol.Schema(
        {
            vol.Required(CONF_BACKEND_URL, default=d.get(CONF_BACKEND_URL, "")): (
                TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
                if _HA_AVAILABLE
                else str
            ),
            vol.Required(CONF_API_KEY, default=d.get(CONF_API_KEY, "")): (
                TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                )
                if _HA_AVAILABLE
                else str
            ),
        }
    )


def _privacy_schema() -> Any:  # -> vol.Schema
    if not _HAS_VOL:
        raise RuntimeError("voluptuous is required to build the schema")
    bool_sel = BooleanSelector() if _HA_AVAILABLE else bool
    # Dropdown of standard log-level names (ascending severity).  Shown when
    # the user has enabled log forwarding so they can choose the minimum level
    # of messages to forward.
    level_sel = (
        SelectSelector(
            SelectSelectorConfig(
                options=LOG_LEVEL_OPTIONS,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        if _HA_AVAILABLE
        else str
    )
    return vol.Schema(
        {
            vol.Optional(
                CONF_ENABLE_METRICS, default=DEFAULT_ENABLE_METRICS
            ): bool_sel,
            vol.Optional(
                CONF_ENABLE_LOGS, default=DEFAULT_ENABLE_LOGS
            ): bool_sel,
            vol.Optional(
                CONF_LOG_LEVEL, default=DEFAULT_LOG_LEVEL
            ): level_sel,
            vol.Optional(
                CONF_ENABLE_INTEGRATIONS, default=DEFAULT_ENABLE_INTEGRATIONS
            ): bool_sel,
            vol.Optional(
                CONF_ENABLE_COMMANDS, default=DEFAULT_ENABLE_COMMANDS
            ): bool_sel,
        }
    )


# ---------------------------------------------------------------------------
# Config flow
# ---------------------------------------------------------------------------


class HaMonitorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg,misc]
    """Two-step config flow: connection info then privacy toggles."""

    VERSION = 1

    def __init__(self) -> None:
        self._connection_data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle step 1: collect backend_url and api_key."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._connection_data = dict(user_input)
            return await self.async_step_privacy()

        return self.async_show_form(
            step_id="user",
            data_schema=_connection_schema(),
            errors=errors,
        )

    async def async_step_privacy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle step 2: per-category privacy toggles."""
        if user_input is not None:
            entry_data = {
                **self._connection_data,
                **user_input,
                CONF_INSTANCE_ID: str(uuid.uuid4()),
            }
            return self.async_create_entry(title=NAME, data=entry_data)

        return self.async_show_form(
            step_id="privacy",
            data_schema=_privacy_schema(),
        )
