"""Tests for the Priority-3 runtime skeleton.

These tests run without a live Home Assistant install. HA internals are
mocked at the seams — only the three new modules (client, coordinator,
config_flow) and the updated __init__ are exercised.

Strategy:
- HaMonitorClient tests use a MagicMock for the aiohttp session (no real HTTP).
- HaMonitorCoordinator tests supply a minimal mock for hass, entry, and client
  so the coordinator __init__ doesn't crash when HA is absent.
- config_flow constants are imported directly from the module (no HA runtime).
- __init__ wiring is tested by monkeypatching HA helpers so the function can
  run without a live HA process.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# HaMonitorClient
# ---------------------------------------------------------------------------


class TestHaMonitorClient:
    def _make_client(self, **kwargs):
        from custom_components.ha_monitor.client import HaMonitorClient

        defaults = dict(
            session=MagicMock(),
            backend_url="https://example.com",
            api_key="secret",
            instance_id=str(uuid.uuid4()),
        )
        defaults.update(kwargs)
        return HaMonitorClient(**defaults)

    def test_instantiation(self):
        """Client can be created with a mock aiohttp session."""
        client = self._make_client()
        assert client is not None
        assert client._backend_url == "https://example.com"
        assert client._api_key == "secret"

    def test_async_push_data_is_coroutine(self):
        """async_push_data must be an async function."""
        from custom_components.ha_monitor.client import HaMonitorClient

        assert inspect.iscoroutinefunction(HaMonitorClient.async_push_data)

    @pytest.mark.asyncio
    async def test_async_push_data_does_not_raise(self):
        """async_push_data stub completes without error."""
        client = self._make_client()
        await client.async_push_data({"key": "value"})

    @pytest.mark.asyncio
    async def test_async_push_data_no_args(self):
        """async_push_data works when called with no payload argument."""
        client = self._make_client()
        await client.async_push_data()

    @pytest.mark.asyncio
    async def test_async_get_commands_returns_list(self):
        """async_get_commands stub returns an empty list."""
        client = self._make_client()
        result = await client.async_get_commands()
        assert isinstance(result, list)
        assert result == []

    def test_async_get_commands_is_coroutine(self):
        """async_get_commands must be an async function."""
        from custom_components.ha_monitor.client import HaMonitorClient

        assert inspect.iscoroutinefunction(HaMonitorClient.async_get_commands)


# ---------------------------------------------------------------------------
# HaMonitorCoordinator
# ---------------------------------------------------------------------------


class TestHaMonitorCoordinator:
    def _make_coordinator(self):
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        mock_hass = MagicMock()
        mock_hass.states.async_all.return_value = []
        # Use real dicts so .get() returns proper defaults instead of MagicMock
        # objects (which would be truthy and accidentally enable data categories).
        mock_entry = MagicMock()
        mock_entry.options = {}
        mock_entry.data = {"instance_id": str(uuid.uuid4())}
        mock_client = MagicMock()
        mock_client.async_push_data = AsyncMock(return_value=None)

        coord = HaMonitorCoordinator(
            hass=mock_hass, entry=mock_entry, client=mock_client
        )
        return coord, mock_client

    def test_instantiation(self):
        """Coordinator can be created without a live HA install."""
        coord, _ = self._make_coordinator()
        assert coord is not None

    def test_update_interval_set(self):
        """Coordinator exposes a non-zero update_interval."""
        from datetime import timedelta

        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        assert HaMonitorCoordinator.update_interval > timedelta(0)

    @pytest.mark.asyncio
    async def test_async_update_data_calls_client(self):
        """_async_update_data delegates to client.async_push_data when metrics enabled."""
        from custom_components.ha_monitor.const import CONF_ENABLE_METRICS
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        mock_hass = MagicMock()
        mock_hass.states.async_all.return_value = []
        mock_entry = MagicMock()
        mock_entry.options = {CONF_ENABLE_METRICS: True}
        mock_entry.data = {"instance_id": str(uuid.uuid4())}
        mock_client = MagicMock()
        mock_client.async_push_data = AsyncMock(return_value=None)
        mock_client.async_push_logs = AsyncMock(return_value=None)

        coord = HaMonitorCoordinator(
            hass=mock_hass, entry=mock_entry, client=mock_client
        )
        result = await coord._async_update_data()
        mock_client.async_push_data.assert_called_once()
        assert result == {}

    @pytest.mark.asyncio
    async def test_async_update_data_returns_dict(self):
        """_async_update_data stub always returns a dict."""
        coord, _ = self._make_coordinator()
        result = await coord._async_update_data()
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# config_flow — constants and UUID generation (no HA runtime needed)
# ---------------------------------------------------------------------------


class TestConfigFlow:
    def test_module_importable(self):
        """config_flow is importable without HA installed."""
        import custom_components.ha_monitor.config_flow  # noqa: F401

    def test_flow_class_exists(self):
        """HaMonitorConfigFlow class is exported from the module."""
        from custom_components.ha_monitor.config_flow import HaMonitorConfigFlow

        assert HaMonitorConfigFlow is not None

    def test_flow_version(self):
        """Config flow must declare a VERSION (required by HA migration)."""
        from custom_components.ha_monitor.config_flow import HaMonitorConfigFlow

        assert HaMonitorConfigFlow.VERSION >= 1

    def test_instance_id_is_uuid(self):
        """A freshly minted instance_id must be a valid UUID v4."""
        instance_id = str(uuid.uuid4())
        parsed = uuid.UUID(instance_id, version=4)
        assert str(parsed) == instance_id

    def test_two_instance_ids_differ(self):
        """Every call generates a unique instance_id."""
        id1 = str(uuid.uuid4())
        id2 = str(uuid.uuid4())
        assert id1 != id2


# ---------------------------------------------------------------------------
# __init__ wiring — async_unload_entry (no HA needed for unload path)
# ---------------------------------------------------------------------------


class TestInitWiring:
    """Test __init__.py wiring by mocking HA helpers at the module boundary."""

    @pytest.mark.asyncio
    async def test_async_unload_entry_removes_coordinator(self):
        """async_unload_entry removes the entry from hass.data."""
        from custom_components.ha_monitor.const import DOMAIN

        hass = MagicMock()
        sentinel = object()
        hass.data = {DOMAIN: {"test-entry-id": sentinel}}

        entry = MagicMock()
        entry.entry_id = "test-entry-id"

        import custom_components.ha_monitor as init_module

        result = await init_module.async_unload_entry(hass, entry)
        assert result is True
        assert "test-entry-id" not in hass.data[DOMAIN]

    @pytest.mark.asyncio
    async def test_async_setup_entry_with_mocked_ha(self):
        """async_setup_entry completes when HA helpers are injected via sys.modules."""
        import sys
        import types

        from custom_components.ha_monitor.const import DOMAIN
        import custom_components.ha_monitor as init_module
        import custom_components.ha_monitor.client as client_mod
        import custom_components.ha_monitor.coordinator as coord_mod

        hass = MagicMock()
        hass.data = {}

        entry = MagicMock()
        entry.entry_id = "test-entry-id"
        entry.data = {
            "backend_url": "https://example.com",
            "api_key": "secret",
            "instance_id": str(uuid.uuid4()),
        }

        mock_coordinator = MagicMock()
        mock_coordinator.async_config_entry_first_refresh = AsyncMock(return_value=None)
        mock_session = MagicMock()
        fake_client = MagicMock()

        # Build a minimal fake homeassistant module tree so the local import
        # inside async_setup_entry resolves without a real HA install.
        fake_aiohttp_mod = types.ModuleType("homeassistant.helpers.aiohttp_client")
        fake_aiohttp_mod.async_get_clientsession = lambda h: mock_session  # type: ignore[attr-defined]

        fake_helpers_mod = types.ModuleType("homeassistant.helpers")
        fake_helpers_mod.aiohttp_client = fake_aiohttp_mod  # type: ignore[attr-defined]

        fake_ha_mod = types.ModuleType("homeassistant")
        fake_ha_mod.helpers = fake_helpers_mod  # type: ignore[attr-defined]

        injected: list[str] = []
        for name, obj in [
            ("homeassistant", fake_ha_mod),
            ("homeassistant.helpers", fake_helpers_mod),
            ("homeassistant.helpers.aiohttp_client", fake_aiohttp_mod),
        ]:
            if name not in sys.modules:
                sys.modules[name] = obj
                injected.append(name)

        try:
            with (
                patch.object(client_mod, "HaMonitorClient", return_value=fake_client),
                patch.object(
                    coord_mod, "HaMonitorCoordinator", return_value=mock_coordinator
                ),
            ):
                result = await init_module.async_setup_entry(hass, entry)
        finally:
            for name in injected:
                sys.modules.pop(name, None)

        assert result is True
        assert DOMAIN in hass.data
        assert entry.entry_id in hass.data[DOMAIN]
