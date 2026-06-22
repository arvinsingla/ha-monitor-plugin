"""Tests for the Priority-4 metrics path.

Tests run without a live Home Assistant install. hass, aiohttp session, and
config entry are all mocked at the seam.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_state(entity_id: str, state: str = "42", unit: str = "%") -> MagicMock:
    """Return a minimal mock resembling a homeassistant.core.State object."""
    s = MagicMock()
    s.entity_id = entity_id
    s.state = state
    s.attributes = {"unit_of_measurement": unit}
    return s


def _make_hass(states: list[MagicMock] | None = None) -> MagicMock:
    """Return a minimal mock hass with states.async_all() configured."""
    hass = MagicMock()
    hass.states.async_all.return_value = states or []
    return hass


def _make_entry(enable_metrics: bool, instance_id: str | None = None) -> MagicMock:
    """Return a mock config entry with the given metrics toggle."""
    from custom_components.ha_monitor.const import CONF_ENABLE_METRICS

    entry = MagicMock()
    entry.options = {CONF_ENABLE_METRICS: enable_metrics}
    entry.data = {
        "instance_id": instance_id or str(uuid.uuid4()),
        "backend_url": "https://example.com",
        "api_key": "test-key",
    }
    return entry


def _make_coordinator(enable_metrics: bool, states: list[MagicMock] | None = None):
    """Return (coordinator, mock_client) with the given settings."""
    from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

    hass = _make_hass(states)
    entry = _make_entry(enable_metrics)
    mock_client = MagicMock()
    mock_client.async_push_data = AsyncMock(return_value=None)

    coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
    return coord, mock_client


def _make_client(backend_url: str = "https://example.com", api_key: str = "secret"):
    """Return (client, mock_session)."""
    from custom_components.ha_monitor.client import HaMonitorClient

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.post.return_value = mock_resp

    client = HaMonitorClient(
        session=mock_session,
        backend_url=backend_url,
        api_key=api_key,
        instance_id=str(uuid.uuid4()),
    )
    return client, mock_session, mock_resp


# ---------------------------------------------------------------------------
# Privacy gate tests
# ---------------------------------------------------------------------------


class TestPrivacyGate:
    @pytest.mark.asyncio
    async def test_metrics_disabled_client_not_called(self):
        """When CONF_ENABLE_METRICS is False, client.async_push_data is NOT called."""
        coord, mock_client = _make_coordinator(enable_metrics=False)
        result = await coord._async_update_data()
        mock_client.async_push_data.assert_not_called()
        assert result == {}

    @pytest.mark.asyncio
    async def test_metrics_enabled_client_is_called(self):
        """When CONF_ENABLE_METRICS is True, client.async_push_data IS called."""
        coord, mock_client = _make_coordinator(enable_metrics=True)
        result = await coord._async_update_data()
        mock_client.async_push_data.assert_called_once()
        assert result == {}

    @pytest.mark.asyncio
    async def test_metrics_enabled_payload_has_instance_id(self):
        """Payload passed to client contains 'instance_id'."""
        coord, mock_client = _make_coordinator(enable_metrics=True)
        await coord._async_update_data()

        call_args = mock_client.async_push_data.call_args
        payload = call_args[0][0]  # first positional argument
        assert "instance_id" in payload

    @pytest.mark.asyncio
    async def test_metrics_enabled_payload_has_metrics_key(self):
        """Payload passed to client contains 'metrics'."""
        coord, mock_client = _make_coordinator(enable_metrics=True)
        await coord._async_update_data()

        call_args = mock_client.async_push_data.call_args
        payload = call_args[0][0]
        assert "metrics" in payload

    @pytest.mark.asyncio
    async def test_metrics_enabled_payload_has_timestamp(self):
        """Payload passed to client contains 'timestamp'."""
        coord, mock_client = _make_coordinator(enable_metrics=True)
        await coord._async_update_data()

        call_args = mock_client.async_push_data.call_args
        payload = call_args[0][0]
        assert "timestamp" in payload

    @pytest.mark.asyncio
    async def test_privacy_gate_uses_options_over_data(self):
        """options takes precedence over data for the metrics toggle."""
        from custom_components.ha_monitor.const import CONF_ENABLE_METRICS
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = MagicMock()
        # options says disabled, data says enabled — options wins
        entry.options = {CONF_ENABLE_METRICS: False}
        entry.data = {CONF_ENABLE_METRICS: True, "instance_id": str(uuid.uuid4())}

        mock_client = MagicMock()
        mock_client.async_push_data = AsyncMock(return_value=None)

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        await coord._async_update_data()
        mock_client.async_push_data.assert_not_called()


# ---------------------------------------------------------------------------
# Dynamic entity resolution tests
# ---------------------------------------------------------------------------


class TestEntityResolution:
    @pytest.mark.asyncio
    async def test_cpu_entity_resolved(self):
        """CPU entity is placed in the 'cpu' category."""
        states = [_make_state("sensor.processor_use", "35", "%")]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        assert len(payload["metrics"]["cpu"]) == 1
        assert payload["metrics"]["cpu"][0]["entity_id"] == "sensor.processor_use"

    @pytest.mark.asyncio
    async def test_memory_entity_resolved(self):
        """Memory entity is placed in the 'memory' category."""
        states = [_make_state("sensor.memory_use_percent", "60", "%")]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        assert len(payload["metrics"]["memory"]) == 1
        assert payload["metrics"]["memory"][0]["entity_id"] == "sensor.memory_use_percent"

    @pytest.mark.asyncio
    async def test_disk_entity_resolved_with_suffix(self):
        """Disk entities with partition suffixes are resolved dynamically."""
        states = [
            _make_state("sensor.disk_use_percent_home", "75", "%"),
            _make_state("sensor.disk_use_percent_", "50", "%"),
        ]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        assert len(payload["metrics"]["disk"]) == 2
        entity_ids = [e["entity_id"] for e in payload["metrics"]["disk"]]
        assert "sensor.disk_use_percent_home" in entity_ids

    @pytest.mark.asyncio
    async def test_network_in_and_out_resolved(self):
        """Both network_in_ and network_out_ entities go to the 'network' category."""
        states = [
            _make_state("sensor.network_in_eth0", "100", "MB/s"),
            _make_state("sensor.network_out_eth0", "50", "MB/s"),
        ]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        assert len(payload["metrics"]["network"]) == 2

    @pytest.mark.asyncio
    async def test_non_sensor_entities_excluded(self):
        """Non-sensor entities are ignored."""
        states = [
            _make_state("binary_sensor.processor_use", "on", ""),
            _make_state("switch.network_in_eth0", "on", ""),
            _make_state("sensor.memory_use_percent", "55", "%"),
        ]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        assert len(payload["metrics"]["memory"]) == 1
        assert len(payload["metrics"]["cpu"]) == 0

    @pytest.mark.asyncio
    async def test_missing_category_returns_empty_list(self):
        """If no entities match a category, that category has an empty list (no failure)."""
        states = []  # no entities at all
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        metrics = payload["metrics"]
        for category in ("cpu", "memory", "disk", "network"):
            assert category in metrics
            assert metrics[category] == []

    @pytest.mark.asyncio
    async def test_entity_state_and_unit_included(self):
        """State value and unit_of_measurement are included in the metric record."""
        states = [_make_state("sensor.processor_use", "42.5", "%")]
        coord, mock_client = _make_coordinator(enable_metrics=True, states=states)
        await coord._async_update_data()

        payload = mock_client.async_push_data.call_args[0][0]
        record = payload["metrics"]["cpu"][0]
        assert record["state"] == "42.5"
        assert record["unit"] == "%"


# ---------------------------------------------------------------------------
# collect_metrics unit tests (testing the helper directly)
# ---------------------------------------------------------------------------


class TestCollectMetrics:
    def test_collect_metrics_returns_all_categories(self):
        """_collect_metrics always returns a dict with all four categories."""
        from custom_components.ha_monitor.coordinator import _collect_metrics

        hass = _make_hass([])
        result = _collect_metrics(hass)
        for key in ("cpu", "memory", "disk", "network"):
            assert key in result
            assert isinstance(result[key], list)

    def test_collect_metrics_filters_correctly(self):
        """_collect_metrics routes entities to the right categories."""
        from custom_components.ha_monitor.coordinator import _collect_metrics

        states = [
            _make_state("sensor.processor_use", "10", "%"),
            _make_state("sensor.memory_use_percent", "20", "%"),
            _make_state("sensor.disk_use_percent_home", "30", "%"),
            _make_state("sensor.network_in_eth0", "40", "Mbit/s"),
            _make_state("sensor.network_out_eth0", "50", "Mbit/s"),
            _make_state("sensor.unrelated", "99", ""),
        ]
        hass = _make_hass(states)
        result = _collect_metrics(hass)

        assert len(result["cpu"]) == 1
        assert len(result["memory"]) == 1
        assert len(result["disk"]) == 1
        assert len(result["network"]) == 2

    def test_collect_metrics_entity_not_double_counted(self):
        """An entity matching multiple patterns is only counted once."""
        from custom_components.ha_monitor.coordinator import _collect_metrics

        # This shouldn't happen in practice, but the break guard handles it.
        states = [_make_state("sensor.disk_use_percent_home", "30", "%")]
        hass = _make_hass(states)
        result = _collect_metrics(hass)

        total = sum(len(v) for v in result.values())
        assert total == 1


# ---------------------------------------------------------------------------
# HaMonitorClient HTTP POST tests
# ---------------------------------------------------------------------------


class TestClientHttpPost:
    @pytest.mark.asyncio
    async def test_push_data_posts_to_correct_url(self):
        """async_push_data POSTs to {backend_url}/api/v1/metrics."""
        client, mock_session, _ = _make_client(backend_url="https://example.com")
        await client.async_push_data({"test": "data"})

        mock_session.post.assert_called_once()
        call_url = mock_session.post.call_args[0][0]
        assert call_url == "https://example.com/api/v1/metrics"

    @pytest.mark.asyncio
    async def test_push_data_sends_authorization_header(self):
        """async_push_data includes the Bearer token in the Authorization header."""
        client, mock_session, _ = _make_client(api_key="my-secret-key")
        await client.async_push_data({"test": "data"})

        call_kwargs = mock_session.post.call_args[1]
        headers = call_kwargs.get("headers", {})
        assert headers.get("Authorization") == "Bearer my-secret-key"

    @pytest.mark.asyncio
    async def test_push_data_sends_json_body(self):
        """async_push_data passes the payload as the 'json' kwarg."""
        client, mock_session, _ = _make_client()
        payload = {"instance_id": "abc", "metrics": {}}
        await client.async_push_data(payload)

        call_kwargs = mock_session.post.call_args[1]
        assert call_kwargs.get("json") == payload

    @pytest.mark.asyncio
    async def test_push_data_non_2xx_does_not_raise(self):
        """async_push_data handles a non-2xx response without raising."""
        from custom_components.ha_monitor.client import HaMonitorClient

        mock_resp = MagicMock()
        mock_resp.status = 503
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        client = HaMonitorClient(
            session=mock_session,
            backend_url="https://example.com",
            api_key="key",
            instance_id=str(uuid.uuid4()),
        )
        # Must not raise:
        await client.async_push_data({"data": "payload"})

    @pytest.mark.asyncio
    async def test_push_data_404_does_not_raise(self):
        """async_push_data handles a 404 response without raising."""
        from custom_components.ha_monitor.client import HaMonitorClient

        mock_resp = MagicMock()
        mock_resp.status = 404
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        client = HaMonitorClient(
            session=mock_session,
            backend_url="https://example.com",
            api_key="key",
            instance_id=str(uuid.uuid4()),
        )
        await client.async_push_data({"data": "payload"})

    @pytest.mark.asyncio
    async def test_push_data_connection_error_does_not_raise(self):
        """async_push_data handles a network error without raising."""
        from custom_components.ha_monitor.client import HaMonitorClient

        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("Connection refused")

        client = HaMonitorClient(
            session=mock_session,
            backend_url="https://example.com",
            api_key="key",
            instance_id=str(uuid.uuid4()),
        )
        # Must not raise:
        await client.async_push_data({"data": "payload"})

    @pytest.mark.asyncio
    async def test_push_data_strips_trailing_slash_from_url(self):
        """Backend URLs with a trailing slash result in a clean endpoint path."""
        client, mock_session, _ = _make_client(backend_url="https://example.com/")
        await client.async_push_data({})

        call_url = mock_session.post.call_args[0][0]
        assert call_url == "https://example.com/api/v1/metrics"
        assert "//" not in call_url.replace("https://", "")


# ---------------------------------------------------------------------------
# Blocking I/O lint tests
# ---------------------------------------------------------------------------


class TestBlockingIoLint:
    """Ensure none of the async source files use blocking I/O primitives."""

    def _read_source(self, filename: str) -> str:
        from pathlib import Path

        base = Path(__file__).parent.parent / "custom_components" / "ha_monitor"
        return (base / filename).read_text()

    def test_coordinator_no_import_requests(self):
        src = self._read_source("coordinator.py")
        assert "import requests" not in src

    def test_client_no_import_requests(self):
        src = self._read_source("client.py")
        assert "import requests" not in src

    def test_coordinator_no_time_sleep(self):
        src = self._read_source("coordinator.py")
        assert "time.sleep" not in src

    def test_client_no_time_sleep(self):
        src = self._read_source("client.py")
        assert "time.sleep" not in src
