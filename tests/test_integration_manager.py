"""Tests for integration management (IntegrationManager + coordinator wiring).

All tests run without a live Home Assistant install. The hass object and
config entries are provided as lightweight mocks. No blocking I/O occurs —
hass.config_entries methods are either synchronous stubs or AsyncMock.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.ha_monitor.const import (
    CONF_ENABLE_INTEGRATIONS,
    CONF_ENABLE_LOGS,
    CONF_ENABLE_METRICS,
    DEFAULT_ENABLE_INTEGRATIONS,
    DOMAIN,
    KEY_INTEGRATIONS,
)


# ---------------------------------------------------------------------------
# Mock helpers
# ---------------------------------------------------------------------------


def _make_config_entry(
    entry_id: str | None = None,
    domain: str = "hue",
    title: str = "Philips Hue",
    state_value: str = "loaded",
    disabled_by: object = None,
) -> MagicMock:
    """Return a minimal config-entry mock."""
    entry = MagicMock()
    entry.entry_id = entry_id or str(uuid.uuid4())
    entry.domain = domain
    entry.title = title
    entry.state = MagicMock()
    entry.state.value = state_value
    entry.disabled_by = disabled_by
    return entry


def _make_hass(entries: list[MagicMock] | None = None) -> MagicMock:
    """Return a minimal hass mock whose config_entries exposes *entries*."""
    hass = MagicMock()
    hass.states.async_all.return_value = []

    _entries = entries or []

    # async_entries() is synchronous — return the list directly.
    hass.config_entries.async_entries.return_value = _entries

    # async_get_entry(entry_id) — look up by entry_id.
    def _get_entry(entry_id: str) -> MagicMock | None:
        return next((e for e in _entries if e.entry_id == entry_id), None)

    hass.config_entries.async_get_entry.side_effect = _get_entry

    # async_reload is a coroutine.
    hass.config_entries.async_reload = AsyncMock(return_value=None)

    # async_set_disabled_by is a coroutine.
    hass.config_entries.async_set_disabled_by = AsyncMock(return_value=None)

    return hass


def _make_coordinator_entry(
    enable_metrics: bool = False,
    enable_logs: bool = False,
    enable_integrations: bool = False,
    instance_id: str | None = None,
) -> MagicMock:
    """Return a mock ConfigEntry with the given privacy toggles."""
    entry = MagicMock()
    entry.options = {
        CONF_ENABLE_METRICS: enable_metrics,
        CONF_ENABLE_LOGS: enable_logs,
        CONF_ENABLE_INTEGRATIONS: enable_integrations,
    }
    entry.data = {
        "instance_id": instance_id or str(uuid.uuid4()),
        "backend_url": "https://example.com",
        "api_key": "test-key",
    }
    return entry


def _make_mock_client() -> MagicMock:
    client = MagicMock()
    client.async_push_data = AsyncMock(return_value=None)
    client.async_push_logs = AsyncMock(return_value=None)
    client.async_push_integrations = AsyncMock(return_value=None)
    return client


def _make_coordinator(
    enable_integrations: bool = False,
    hass_entries: list[MagicMock] | None = None,
    log_collector=None,
):
    """Return (coordinator, mock_client, hass)."""
    from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

    hass = _make_hass(entries=hass_entries)
    entry = _make_coordinator_entry(enable_integrations=enable_integrations)
    mock_client = _make_mock_client()

    coord = HaMonitorCoordinator(
        hass=hass,
        entry=entry,
        client=mock_client,
        log_collector=log_collector or MagicMock(async_collect=AsyncMock(return_value=[])),
    )
    return coord, mock_client, hass


# ---------------------------------------------------------------------------
# IntegrationManager.async_list_entries
# ---------------------------------------------------------------------------


class TestAsyncListEntries:
    def test_returns_list(self):
        """async_list_entries always returns a list."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        hass = _make_hass(entries=[])
        result = IntegrationManager.async_list_entries(hass)
        assert isinstance(result, list)

    def test_returns_expected_fields(self):
        """Each item contains entry_id, domain, title, state, disabled_by."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(
            entry_id="abc123",
            domain="hue",
            title="Philips Hue",
            state_value="loaded",
            disabled_by=None,
        )
        hass = _make_hass(entries=[entry])
        result = IntegrationManager.async_list_entries(hass)

        assert len(result) == 1
        item = result[0]
        assert item["entry_id"] == "abc123"
        assert item["domain"] == "hue"
        assert item["title"] == "Philips Hue"
        assert item["state"] == "loaded"
        assert item["disabled_by"] is None

    def test_excludes_ha_monitor_entry(self):
        """The ha-monitor entry itself is excluded from results."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        self_entry = _make_config_entry(domain=DOMAIN, title="HA Monitor")
        other_entry = _make_config_entry(domain="hue", title="Philips Hue")
        hass = _make_hass(entries=[self_entry, other_entry])

        result = IntegrationManager.async_list_entries(hass)

        assert len(result) == 1
        assert result[0]["domain"] == "hue"

    def test_excludes_only_ha_monitor_domain(self):
        """Only entries whose domain matches DOMAIN are excluded."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entries = [
            _make_config_entry(domain=DOMAIN),
            _make_config_entry(domain="zwave_js"),
            _make_config_entry(domain="matter"),
        ]
        hass = _make_hass(entries=entries)
        result = IntegrationManager.async_list_entries(hass)

        domains = [item["domain"] for item in result]
        assert DOMAIN not in domains
        assert "zwave_js" in domains
        assert "matter" in domains

    def test_empty_when_no_entries(self):
        """Returns an empty list when there are no config entries."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        hass = _make_hass(entries=[])
        result = IntegrationManager.async_list_entries(hass)
        assert result == []

    def test_empty_when_only_ha_monitor_entry(self):
        """Returns an empty list when only the ha-monitor entry exists."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        self_entry = _make_config_entry(domain=DOMAIN)
        hass = _make_hass(entries=[self_entry])
        result = IntegrationManager.async_list_entries(hass)
        assert result == []

    def test_multiple_entries_all_included(self):
        """All non-ha_monitor entries are included."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entries = [
            _make_config_entry(domain="hue"),
            _make_config_entry(domain="zwave_js"),
            _make_config_entry(domain="tuya"),
        ]
        hass = _make_hass(entries=entries)
        result = IntegrationManager.async_list_entries(hass)
        assert len(result) == 3

    def test_disabled_by_is_forwarded(self):
        """disabled_by value (non-None) is forwarded as-is."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(domain="hue", disabled_by="user")
        hass = _make_hass(entries=[entry])
        result = IntegrationManager.async_list_entries(hass)
        assert result[0]["disabled_by"] == "user"

    def test_state_value_is_string(self):
        """state field is the string value, not the enum object."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(domain="hue", state_value="not_loaded")
        hass = _make_hass(entries=[entry])
        result = IntegrationManager.async_list_entries(hass)
        assert result[0]["state"] == "not_loaded"
        assert isinstance(result[0]["state"], str)

    def test_uses_async_entries(self):
        """async_list_entries calls hass.config_entries.async_entries()."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        hass = _make_hass(entries=[])
        IntegrationManager.async_list_entries(hass)
        hass.config_entries.async_entries.assert_called_once()


# ---------------------------------------------------------------------------
# IntegrationManager.async_reload_entry
# ---------------------------------------------------------------------------


class TestAsyncReloadEntry:
    @pytest.mark.asyncio
    async def test_happy_path_calls_async_reload(self):
        """async_reload_entry calls hass.config_entries.async_reload with entry_id."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="entry-001", domain="hue")
        hass = _make_hass(entries=[entry])

        result = await IntegrationManager.async_reload_entry(hass, "entry-001")

        hass.config_entries.async_reload.assert_awaited_once_with("entry-001")
        assert result == {"success": True, "entry_id": "entry-001"}

    @pytest.mark.asyncio
    async def test_unknown_entry_id_returns_error(self):
        """An unknown entry_id returns an error dict and does NOT call async_reload."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        hass = _make_hass(entries=[])  # no entries

        result = await IntegrationManager.async_reload_entry(hass, "nonexistent-id")

        hass.config_entries.async_reload.assert_not_awaited()
        assert result["success"] is False
        assert "error" in result
        assert "nonexistent-id" in result["error"]

    @pytest.mark.asyncio
    async def test_exception_during_reload_returns_error(self):
        """If async_reload raises, the result is {"success": False, "error": ...}."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="entry-002", domain="zwave_js")
        hass = _make_hass(entries=[entry])
        hass.config_entries.async_reload = AsyncMock(
            side_effect=RuntimeError("reload failed badly")
        )

        result = await IntegrationManager.async_reload_entry(hass, "entry-002")

        assert result["success"] is False
        assert "reload failed badly" in result["error"]

    @pytest.mark.asyncio
    async def test_success_result_contains_entry_id(self):
        """Success result always includes the entry_id that was reloaded."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        eid = "my-unique-entry"
        entry = _make_config_entry(entry_id=eid, domain="tuya")
        hass = _make_hass(entries=[entry])

        result = await IntegrationManager.async_reload_entry(hass, eid)

        assert result["entry_id"] == eid

    @pytest.mark.asyncio
    async def test_validates_entry_before_reload(self):
        """async_get_entry is called to validate the ID before reload."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="e1", domain="hue")
        hass = _make_hass(entries=[entry])

        await IntegrationManager.async_reload_entry(hass, "e1")

        hass.config_entries.async_get_entry.assert_called_once_with("e1")


# ---------------------------------------------------------------------------
# Coordinator privacy gate for integrations
# ---------------------------------------------------------------------------


class TestIntegrationsPrivacyGate:
    @pytest.mark.asyncio
    async def test_integrations_disabled_not_in_result(self):
        """When CONF_ENABLE_INTEGRATIONS is False, KEY_INTEGRATIONS is absent."""
        coord, _, _ = _make_coordinator(enable_integrations=False)
        result = await coord._async_update_data()
        assert KEY_INTEGRATIONS not in result

    @pytest.mark.asyncio
    async def test_integrations_enabled_in_result(self):
        """When CONF_ENABLE_INTEGRATIONS is True, KEY_INTEGRATIONS is present."""
        other_entry = _make_config_entry(domain="hue")
        coord, _, _ = _make_coordinator(
            enable_integrations=True, hass_entries=[other_entry]
        )
        result = await coord._async_update_data()
        assert KEY_INTEGRATIONS in result

    @pytest.mark.asyncio
    async def test_integrations_enabled_returns_list(self):
        """When enabled, KEY_INTEGRATIONS value is a list."""
        other_entry = _make_config_entry(domain="hue")
        coord, _, _ = _make_coordinator(
            enable_integrations=True, hass_entries=[other_entry]
        )
        result = await coord._async_update_data()
        assert isinstance(result[KEY_INTEGRATIONS], list)

    @pytest.mark.asyncio
    async def test_integrations_enabled_excludes_self(self):
        """ha_monitor entry is excluded even when integration management is on."""
        self_entry = _make_config_entry(domain=DOMAIN)
        other_entry = _make_config_entry(domain="hue")
        coord, _, hass = _make_coordinator(
            enable_integrations=True, hass_entries=[self_entry, other_entry]
        )
        result = await coord._async_update_data()
        domains = [e["domain"] for e in result[KEY_INTEGRATIONS]]
        assert DOMAIN not in domains
        assert "hue" in domains

    @pytest.mark.asyncio
    async def test_integrations_default_is_off(self):
        """Without any toggle, integrations are disabled by default."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass(entries=[])
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._integrations_enabled() is DEFAULT_ENABLE_INTEGRATIONS
        assert coord._integrations_enabled() is False

    @pytest.mark.asyncio
    async def test_integrations_options_takes_precedence_over_data(self):
        """entry.options beats entry.data for the integrations toggle."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass(entries=[])
        entry = MagicMock()
        # options says disabled, data says enabled — options must win.
        entry.options = {CONF_ENABLE_INTEGRATIONS: False}
        entry.data = {CONF_ENABLE_INTEGRATIONS: True, "instance_id": str(uuid.uuid4())}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._integrations_enabled() is False

    @pytest.mark.asyncio
    async def test_integrations_via_data_fallback(self):
        """entry.data is used when options does not contain the key."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass(entries=[])
        entry = MagicMock()
        entry.options = {}
        entry.data = {CONF_ENABLE_INTEGRATIONS: True, "instance_id": str(uuid.uuid4())}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._integrations_enabled() is True


# ---------------------------------------------------------------------------
# IntegrationManager.async_set_disabled_by
# ---------------------------------------------------------------------------


class TestAsyncSetDisabledBy:
    @pytest.mark.asyncio
    async def test_happy_path_enable(self):
        """async_set_disabled_by with disabled_by=None enables the entry."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="entry-001", domain="hue")
        hass = _make_hass(entries=[entry])

        result = await IntegrationManager.async_set_disabled_by(hass, "entry-001", None)

        hass.config_entries.async_set_disabled_by.assert_awaited_once_with(
            "entry-001", None
        )
        assert result == {"success": True, "entry_id": "entry-001"}

    @pytest.mark.asyncio
    async def test_happy_path_disable(self):
        """async_set_disabled_by with disabled_by='user' disables the entry."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="entry-002", domain="zwave_js")
        hass = _make_hass(entries=[entry])

        result = await IntegrationManager.async_set_disabled_by(
            hass, "entry-002", "user"
        )

        hass.config_entries.async_set_disabled_by.assert_awaited_once_with(
            "entry-002", "user"
        )
        assert result == {"success": True, "entry_id": "entry-002"}

    @pytest.mark.asyncio
    async def test_unknown_entry_id_returns_error(self):
        """An unknown entry_id returns an error dict without calling async_set_disabled_by."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        hass = _make_hass(entries=[])

        result = await IntegrationManager.async_set_disabled_by(
            hass, "nonexistent-id", None
        )

        hass.config_entries.async_set_disabled_by.assert_not_awaited()
        assert result["success"] is False
        assert "error" in result
        assert "nonexistent-id" in result["error"]

    @pytest.mark.asyncio
    async def test_cannot_disable_own_domain(self):
        """Attempting to disable the ha-monitor entry itself returns an error."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        self_entry = _make_config_entry(entry_id="self-entry", domain=DOMAIN)
        hass = _make_hass(entries=[self_entry])

        result = await IntegrationManager.async_set_disabled_by(
            hass, "self-entry", "user"
        )

        hass.config_entries.async_set_disabled_by.assert_not_awaited()
        assert result["success"] is False
        assert "ha-monitor" in result["error"]

    @pytest.mark.asyncio
    async def test_exception_returns_error(self):
        """If async_set_disabled_by raises, the result is {"success": False, "error": ...}."""
        from custom_components.ha_monitor.integration_manager import IntegrationManager

        entry = _make_config_entry(entry_id="entry-003", domain="tuya")
        hass = _make_hass(entries=[entry])
        hass.config_entries.async_set_disabled_by = AsyncMock(
            side_effect=RuntimeError("set_disabled_by failed")
        )

        result = await IntegrationManager.async_set_disabled_by(
            hass, "entry-003", "user"
        )

        assert result["success"] is False
        assert "set_disabled_by failed" in result["error"]


# ---------------------------------------------------------------------------
# Coordinator: integrations backend push
# ---------------------------------------------------------------------------


class TestIntegrationsBackendPush:
    @pytest.mark.asyncio
    async def test_push_called_when_integrations_enabled(self):
        """When integrations enabled, client.async_push_integrations is called once."""
        other_entry = _make_config_entry(domain="hue")
        coord, mock_client, _ = _make_coordinator(
            enable_integrations=True, hass_entries=[other_entry]
        )

        await coord._async_update_data()

        mock_client.async_push_integrations.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_push_not_called_when_integrations_disabled(self):
        """When integrations disabled, client.async_push_integrations is NOT called."""
        other_entry = _make_config_entry(domain="hue")
        coord, mock_client, _ = _make_coordinator(
            enable_integrations=False, hass_entries=[other_entry]
        )

        await coord._async_update_data()

        mock_client.async_push_integrations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_push_payload_contains_required_fields(self):
        """Push payload contains instance_id, timestamp, integrations list, entry_count."""
        other_entry = _make_config_entry(domain="hue")
        coord, mock_client, _ = _make_coordinator(
            enable_integrations=True, hass_entries=[other_entry]
        )

        await coord._async_update_data()

        mock_client.async_push_integrations.assert_awaited_once()
        call_args = mock_client.async_push_integrations.call_args
        payload = call_args[0][0]

        assert "instance_id" in payload
        assert "timestamp" in payload
        assert "integrations" in payload
        assert "entry_count" in payload
        assert isinstance(payload["integrations"], list)

    @pytest.mark.asyncio
    async def test_entry_count_matches_entries(self):
        """entry_count in the payload matches the number of entries from async_list_entries."""
        entries = [
            _make_config_entry(domain="hue"),
            _make_config_entry(domain="zwave_js"),
            _make_config_entry(domain="tuya"),
        ]
        coord, mock_client, _ = _make_coordinator(
            enable_integrations=True, hass_entries=entries
        )

        await coord._async_update_data()

        call_args = mock_client.async_push_integrations.call_args
        payload = call_args[0][0]

        assert payload["entry_count"] == 3
        assert len(payload["integrations"]) == 3


# ---------------------------------------------------------------------------
# Blocking I/O lint for integration_manager.py
# ---------------------------------------------------------------------------


class TestBlockingIoLintIntegrationManager:
    """Ensure integration_manager.py uses no blocking I/O primitives."""

    def _read_source(self) -> str:
        from pathlib import Path

        base = Path(__file__).parent.parent / "custom_components" / "ha_monitor"
        return (base / "integration_manager.py").read_text()

    def test_no_import_requests(self):
        assert "import requests" not in self._read_source()

    def test_no_time_sleep(self):
        assert "time.sleep" not in self._read_source()

    def test_no_requests_get(self):
        assert "requests.get" not in self._read_source()

    def test_no_requests_post(self):
        assert "requests.post" not in self._read_source()
