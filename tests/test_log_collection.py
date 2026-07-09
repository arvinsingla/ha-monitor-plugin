"""Tests for the log-collection path (Priority 5).

Tests run without a live Home Assistant install. hass, aiohttp session, config
entry, and the log file are all mocked or supplied via tmp_path. No blocking
I/O occurs inside the event loop — the executor dispatch is tested by checking
that async_add_executor_job is called.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers shared across test classes
# ---------------------------------------------------------------------------


def _make_hass(config_dir: str = "/tmp/ha") -> MagicMock:
    """Minimal hass mock with config.config_dir and async_add_executor_job."""
    hass = MagicMock()
    hass.config.config_dir = config_dir
    # async_add_executor_job should run the callable synchronously in tests.
    async def _executor(fn, *args):
        return fn(*args)
    hass.async_add_executor_job = _executor
    hass.states.async_all.return_value = []
    return hass


def _make_entry(
    enable_metrics: bool = False,
    enable_logs: bool = False,
    instance_id: str | None = None,
) -> MagicMock:
    """Mock config entry with the given toggles."""
    from custom_components.ha_monitor.const import CONF_ENABLE_LOGS, CONF_ENABLE_METRICS

    entry = MagicMock()
    entry.options = {
        CONF_ENABLE_METRICS: enable_metrics,
        CONF_ENABLE_LOGS: enable_logs,
    }
    entry.data = {
        "instance_id": instance_id or str(uuid.uuid4()),
        "backend_url": "https://example.com",
        "api_key": "test-key",
    }
    return entry


def _make_mock_client() -> MagicMock:
    mock_client = MagicMock()
    mock_client.async_push_data = AsyncMock(return_value=None)
    mock_client.async_push_logs = AsyncMock(return_value=None)
    return mock_client


def _make_coordinator(
    enable_metrics: bool = False,
    enable_logs: bool = False,
    log_collector=None,
    hass=None,
):
    """Return (coordinator, mock_client)."""
    from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

    if hass is None:
        hass = _make_hass()
    entry = _make_entry(enable_metrics=enable_metrics, enable_logs=enable_logs)
    mock_client = _make_mock_client()

    coord = HaMonitorCoordinator(
        hass=hass,
        entry=entry,
        client=mock_client,
        log_collector=log_collector,
    )
    return coord, mock_client


def _make_log_collector(hass=None, log_path: str | None = None, min_log_level: str = "DEBUG"):
    """Return a LogCollector with the given hass and optional log path override.

    Defaults min_log_level to DEBUG so existing tests receive all lines
    unchanged (no filtering side-effects on pre-existing tests).
    """
    from custom_components.ha_monitor.log_collector import LogCollector

    if hass is None:
        hass = _make_hass()
    collector = LogCollector(hass, min_log_level=min_log_level)
    if log_path is not None:
        collector._log_path = Path(log_path)
    return collector


# ---------------------------------------------------------------------------
# LogCollector unit tests
# ---------------------------------------------------------------------------


class TestLogCollector:
    def test_instantiation(self):
        """LogCollector can be created with a mock hass."""
        collector = _make_log_collector()
        assert collector is not None

    def test_resolve_log_path_uses_config_dir(self, tmp_path):
        """_resolve_log_path returns <config_dir>/home-assistant.log."""
        hass = _make_hass(config_dir=str(tmp_path))
        collector = _make_log_collector(hass=hass)
        path = collector._resolve_log_path()
        assert path == tmp_path / "home-assistant.log"

    def test_resolve_log_path_cached(self, tmp_path):
        """_resolve_log_path returns the same Path object on repeated calls."""
        hass = _make_hass(config_dir=str(tmp_path))
        collector = _make_log_collector(hass=hass)
        p1 = collector._resolve_log_path()
        p2 = collector._resolve_log_path()
        assert p1 is p2

    def test_read_new_lines_missing_file_returns_empty(self):
        """Returns [] if the log file does not exist."""
        collector = _make_log_collector(log_path="/nonexistent/path/home-assistant.log")
        lines = collector._read_new_lines()
        assert lines == []

    def test_read_new_lines_reads_content(self, tmp_path):
        """_read_new_lines returns the lines written to the log file."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("line one\nline two\nline three\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))
        lines = collector._read_new_lines()
        assert lines == ["line one", "line two", "line three"]

    def test_read_new_lines_advances_offset(self, tmp_path):
        """Second call returns only lines written after the first call."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("first\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))

        lines1 = collector._read_new_lines()
        assert lines1 == ["first"]

        # Append more lines.
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write("second\nthird\n")

        lines2 = collector._read_new_lines()
        assert lines2 == ["second", "third"]

    def test_read_new_lines_no_duplicate_on_repeat(self, tmp_path):
        """Lines are not returned twice if the file hasn't changed."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("only line\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))

        collector._read_new_lines()  # consume
        lines = collector._read_new_lines()  # should be empty
        assert lines == []

    def test_read_new_lines_reset_on_truncation(self, tmp_path):
        """If the log file is truncated, the offset resets and new content is returned."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("old line\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))
        collector._read_new_lines()  # set offset to end

        # Truncate and write fresh content.
        log_file.write_text("new line after rotation\n", encoding="utf-8")
        # Force inode mismatch by setting last_inode to something different.
        collector._last_inode = -1

        lines = collector._read_new_lines()
        assert lines == ["new line after rotation"]

    def test_read_new_lines_capped_at_max_batch(self, tmp_path):
        """Never returns more than MAX_LINES_PER_BATCH lines per call."""
        from custom_components.ha_monitor.log_collector import MAX_LINES_PER_BATCH

        log_file = tmp_path / "home-assistant.log"
        content = "\n".join(f"line {i}" for i in range(MAX_LINES_PER_BATCH + 100))
        log_file.write_text(content + "\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))

        lines = collector._read_new_lines()
        assert len(lines) == MAX_LINES_PER_BATCH

    def test_read_new_lines_strips_newline(self, tmp_path):
        """Lines are returned without trailing newline characters."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("line with newline\n", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))

        lines = collector._read_new_lines()
        assert lines == ["line with newline"]
        assert "\n" not in lines[0]

    def test_read_new_lines_handles_empty_file(self, tmp_path):
        """An empty log file returns no lines."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("", encoding="utf-8")
        collector = _make_log_collector(log_path=str(log_file))

        lines = collector._read_new_lines()
        assert lines == []

    @pytest.mark.asyncio
    async def test_async_collect_dispatches_via_executor(self, tmp_path):
        """async_collect calls hass.async_add_executor_job (not blocking inline)."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("test line\n", encoding="utf-8")

        executor_calls = []

        async def recording_executor(fn, *args):
            executor_calls.append(fn)
            return fn(*args)

        hass = _make_hass(config_dir=str(tmp_path))
        hass.async_add_executor_job = recording_executor

        collector = _make_log_collector(hass=hass, log_path=str(log_file))
        lines = await collector.async_collect()

        assert len(executor_calls) == 1
        assert lines == ["test line"]

    @pytest.mark.asyncio
    async def test_async_collect_returns_list(self, tmp_path):
        """async_collect always returns a list."""
        hass = _make_hass(config_dir=str(tmp_path))
        collector = _make_log_collector(
            hass=hass, log_path="/nonexistent/home-assistant.log"
        )
        result = await collector.async_collect()
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_async_collect_empty_when_no_new_lines(self, tmp_path):
        """async_collect returns [] when there are no new lines."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text("existing\n", encoding="utf-8")
        hass = _make_hass(config_dir=str(tmp_path))
        collector = _make_log_collector(hass=hass, log_path=str(log_file))

        await collector.async_collect()  # consume existing
        result = await collector.async_collect()  # should be empty
        assert result == []


# ---------------------------------------------------------------------------
# Privacy gate tests — coordinator wiring
# ---------------------------------------------------------------------------


class TestLogPrivacyGate:
    @pytest.mark.asyncio
    async def test_logs_disabled_client_not_called(self):
        """When CONF_ENABLE_LOGS is False, client.async_push_logs is NOT called."""
        coord, mock_client = _make_coordinator(enable_logs=False)
        await coord._async_update_data()
        mock_client.async_push_logs.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_enabled_with_lines_client_is_called(self):
        """When CONF_ENABLE_LOGS is True and lines exist, async_push_logs IS called."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["INFO line one"])
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()
        mock_client.async_push_logs.assert_called_once()

    @pytest.mark.asyncio
    async def test_logs_enabled_empty_lines_client_not_called(self):
        """When CONF_ENABLE_LOGS is True but no new lines, async_push_logs is NOT called."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=[])
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()
        mock_client.async_push_logs.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_payload_has_instance_id(self):
        """Logs payload contains 'instance_id'."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["some log line"])
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()

        call_args = mock_client.async_push_logs.call_args
        payload = call_args[0][0]
        assert "instance_id" in payload

    @pytest.mark.asyncio
    async def test_logs_payload_has_timestamp(self):
        """Logs payload contains 'timestamp'."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["some log line"])
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()

        call_args = mock_client.async_push_logs.call_args
        payload = call_args[0][0]
        assert "timestamp" in payload

    @pytest.mark.asyncio
    async def test_logs_payload_has_lines(self):
        """Logs payload contains 'lines' list with the collected log lines."""
        sample_lines = ["INFO ha.core: startup", "WARNING ha.core: something"]
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=sample_lines)
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()

        call_args = mock_client.async_push_logs.call_args
        payload = call_args[0][0]
        assert payload["lines"] == sample_lines

    @pytest.mark.asyncio
    async def test_logs_payload_has_line_count(self):
        """Logs payload contains 'line_count' matching the number of lines."""
        sample_lines = ["line 1", "line 2", "line 3"]
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=sample_lines)
        coord, mock_client = _make_coordinator(
            enable_logs=True, log_collector=mock_collector
        )
        await coord._async_update_data()

        call_args = mock_client.async_push_logs.call_args
        payload = call_args[0][0]
        assert payload["line_count"] == 3

    @pytest.mark.asyncio
    async def test_metrics_and_logs_independent(self):
        """Both metrics and logs can be enabled simultaneously without conflict."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["log line"])
        coord, mock_client = _make_coordinator(
            enable_metrics=True,
            enable_logs=True,
            log_collector=mock_collector,
        )
        await coord._async_update_data()

        mock_client.async_push_data.assert_called_once()
        mock_client.async_push_logs.assert_called_once()

    @pytest.mark.asyncio
    async def test_metrics_enabled_logs_disabled(self):
        """Metrics push happens but logs push does not when only metrics is enabled."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["log line"])
        coord, mock_client = _make_coordinator(
            enable_metrics=True,
            enable_logs=False,
            log_collector=mock_collector,
        )
        await coord._async_update_data()

        mock_client.async_push_data.assert_called_once()
        mock_client.async_push_logs.assert_not_called()

    @pytest.mark.asyncio
    async def test_both_disabled_neither_called(self):
        """When both categories are disabled, neither push method is called."""
        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["line"])
        coord, mock_client = _make_coordinator(
            enable_metrics=False,
            enable_logs=False,
            log_collector=mock_collector,
        )
        await coord._async_update_data()

        mock_client.async_push_data.assert_not_called()
        mock_client.async_push_logs.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_privacy_gate_uses_options_over_data(self):
        """options takes precedence over data for the logs toggle."""
        from custom_components.ha_monitor.const import CONF_ENABLE_LOGS
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        mock_collector = MagicMock()
        mock_collector.async_collect = AsyncMock(return_value=["line"])

        hass = _make_hass()
        entry = MagicMock()
        # options says disabled, data says enabled — options wins
        entry.options = {CONF_ENABLE_LOGS: False}
        entry.data = {CONF_ENABLE_LOGS: True, "instance_id": str(uuid.uuid4())}

        mock_client = _make_mock_client()
        coord = HaMonitorCoordinator(
            hass=hass, entry=entry, client=mock_client, log_collector=mock_collector
        )
        await coord._async_update_data()
        mock_client.async_push_logs.assert_not_called()


# ---------------------------------------------------------------------------
# Coordinator _logs_enabled helper
# ---------------------------------------------------------------------------


class TestLogsEnabledHelper:
    def test_logs_disabled_by_default(self):
        """_logs_enabled returns False when the toggle is absent (default)."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import DEFAULT_ENABLE_LOGS

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._logs_enabled() is DEFAULT_ENABLE_LOGS
        assert coord._logs_enabled() is False

    def test_logs_enabled_via_options(self):
        """_logs_enabled returns True when options enable the toggle."""
        from custom_components.ha_monitor.const import CONF_ENABLE_LOGS
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {CONF_ENABLE_LOGS: True}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._logs_enabled() is True

    def test_logs_enabled_via_data_fallback(self):
        """_logs_enabled returns True from entry.data when options is empty."""
        from custom_components.ha_monitor.const import CONF_ENABLE_LOGS
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {}
        entry.data = {CONF_ENABLE_LOGS: True}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._logs_enabled() is True


# ---------------------------------------------------------------------------
# LogCollector lazy construction in coordinator
# ---------------------------------------------------------------------------


class TestCoordinatorLogCollectorLazy:
    def test_get_log_collector_returns_instance(self):
        """_get_log_collector returns a LogCollector when none was injected."""
        from custom_components.ha_monitor.log_collector import LogCollector
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = _make_entry()
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        # No log_collector injected.
        assert coord._log_collector is None
        collector = coord._get_log_collector()
        assert isinstance(collector, LogCollector)

    def test_get_log_collector_is_cached(self):
        """_get_log_collector returns the same instance on repeated calls."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = _make_entry()
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        c1 = coord._get_log_collector()
        c2 = coord._get_log_collector()
        assert c1 is c2

    def test_injected_collector_is_used_directly(self):
        """When a log_collector is injected, _get_log_collector returns it."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

        hass = _make_hass()
        entry = _make_entry()
        mock_client = _make_mock_client()
        sentinel_collector = MagicMock()

        coord = HaMonitorCoordinator(
            hass=hass, entry=entry, client=mock_client, log_collector=sentinel_collector
        )
        assert coord._get_log_collector() is sentinel_collector


# ---------------------------------------------------------------------------
# HaMonitorClient — logs endpoint tests
# ---------------------------------------------------------------------------


class TestClientLogsEndpoint:
    def _make_client(self, backend_url: str = "https://example.com", api_key: str = "secret"):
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

    @pytest.mark.asyncio
    async def test_push_logs_posts_to_correct_url(self):
        """async_push_logs POSTs to {backend_url}/api/v1/logs."""
        client, mock_session, _ = self._make_client()
        await client.async_push_logs({"lines": ["test"]})

        call_url = mock_session.post.call_args[0][0]
        assert call_url == "https://example.com/api/v1/logs"

    @pytest.mark.asyncio
    async def test_push_logs_sends_authorization_header(self):
        """async_push_logs includes the Bearer token in Authorization header."""
        client, mock_session, _ = self._make_client(api_key="my-log-key")
        await client.async_push_logs({"lines": []})

        call_kwargs = mock_session.post.call_args[1]
        headers = call_kwargs.get("headers", {})
        assert headers.get("Authorization") == "Bearer my-log-key"

    @pytest.mark.asyncio
    async def test_push_logs_sends_json_body(self):
        """async_push_logs passes the payload as the 'json' kwarg."""
        client, mock_session, _ = self._make_client()
        payload = {"instance_id": "abc", "lines": ["a", "b"]}
        await client.async_push_logs(payload)

        call_kwargs = mock_session.post.call_args[1]
        assert call_kwargs.get("json") == payload

    @pytest.mark.asyncio
    async def test_push_logs_non_2xx_does_not_raise(self):
        """async_push_logs handles a non-2xx response without raising."""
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
        await client.async_push_logs({"lines": ["x"]})  # must not raise

    @pytest.mark.asyncio
    async def test_push_logs_connection_error_does_not_raise(self):
        """async_push_logs handles a network error without raising."""
        from custom_components.ha_monitor.client import HaMonitorClient

        mock_session = MagicMock()
        mock_session.post.side_effect = Exception("network down")

        client = HaMonitorClient(
            session=mock_session,
            backend_url="https://example.com",
            api_key="key",
            instance_id=str(uuid.uuid4()),
        )
        await client.async_push_logs({"lines": ["y"]})  # must not raise

    @pytest.mark.asyncio
    async def test_push_logs_no_args(self):
        """async_push_logs works when called with no payload argument."""
        client, mock_session, _ = self._make_client()
        await client.async_push_logs()  # must not raise

        call_kwargs = mock_session.post.call_args[1]
        assert call_kwargs.get("json") == {}

    @pytest.mark.asyncio
    async def test_push_logs_strips_trailing_slash(self):
        """Backend URL with trailing slash results in a clean /api/v1/logs path."""
        client, mock_session, _ = self._make_client(backend_url="https://example.com/")
        await client.async_push_logs({})

        call_url = mock_session.post.call_args[0][0]
        assert call_url == "https://example.com/api/v1/logs"
        assert "//" not in call_url.replace("https://", "")

    @pytest.mark.asyncio
    async def test_push_logs_and_push_data_use_different_endpoints(self):
        """async_push_data and async_push_logs hit distinct URL paths."""
        from custom_components.ha_monitor.client import HaMonitorClient

        mock_resp = MagicMock()
        mock_resp.status = 200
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

        await client.async_push_data({})
        url_data = mock_session.post.call_args[0][0]

        await client.async_push_logs({})
        url_logs = mock_session.post.call_args[0][0]

        assert url_data != url_logs
        assert url_data.endswith("/metrics")
        assert url_logs.endswith("/logs")


# ---------------------------------------------------------------------------
# Log-level parsing tests
# ---------------------------------------------------------------------------


class TestParseLevelFunction:
    """Unit tests for the _parse_level helper."""

    def test_parses_warning_line(self):
        """Extracts WARNING from a standard HA log header."""
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:00.123 WARNING (MainThread) [component] message"
        assert _parse_level(line) == "WARNING"

    def test_parses_error_line(self):
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:01.000 ERROR (MainThread) [homeassistant.core] oops"
        assert _parse_level(line) == "ERROR"

    def test_parses_critical_line(self):
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:02 CRITICAL (MainThread) [ha] fatal"
        assert _parse_level(line) == "CRITICAL"

    def test_parses_info_line(self):
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:03.456 INFO (MainThread) [ha.loader] loaded"
        assert _parse_level(line) == "INFO"

    def test_parses_debug_line(self):
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:04.789 DEBUG (MainThread) [ha.core] verbose"
        assert _parse_level(line) == "DEBUG"

    def test_continuation_line_returns_none(self):
        """A stack-trace / indented continuation line has no level token."""
        from custom_components.ha_monitor.log_collector import _parse_level

        assert _parse_level("  File '/usr/lib/python3/logging/__init__.py', line 42") is None
        assert _parse_level("Traceback (most recent call last):") is None
        assert _parse_level("    raise ValueError('bad')") is None

    def test_empty_line_returns_none(self):
        from custom_components.ha_monitor.log_collector import _parse_level

        assert _parse_level("") is None

    def test_unknown_token_returns_none(self):
        """A date-prefixed line with an unrecognised token is not a valid header."""
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:00.000 VERBOSE (MainThread) [x] y"
        assert _parse_level(line) is None

    def test_no_subseconds_is_parsed(self):
        """Timestamps without fractional seconds are handled."""
        from custom_components.ha_monitor.log_collector import _parse_level

        line = "2026-07-09 12:00:00 WARNING (MainThread) [x] msg"
        assert _parse_level(line) == "WARNING"


# ---------------------------------------------------------------------------
# filter_lines_by_level tests
# ---------------------------------------------------------------------------


class TestFilterLinesByLevel:
    """Tests for the filter_lines_by_level function."""

    # Sample HA-formatted log lines at various severities.
    _DEBUG = "2026-07-09 12:00:00 DEBUG (MainThread) [ha] verbose"
    _INFO = "2026-07-09 12:00:01 INFO (MainThread) [ha] info line"
    _WARNING = "2026-07-09 12:00:02 WARNING (MainThread) [ha] something odd"
    _ERROR = "2026-07-09 12:00:03 ERROR (MainThread) [ha] failed"
    _CRITICAL = "2026-07-09 12:00:04 CRITICAL (MainThread) [ha] fatal"
    _CONTINUATION = "  Traceback (most recent call last):"
    _CONT2 = "    raise RuntimeError('x')"

    def _filter(self, lines, min_level):
        from custom_components.ha_monitor.log_collector import filter_lines_by_level
        return filter_lines_by_level(lines, min_level)

    def test_warning_threshold_drops_debug_and_info(self):
        lines = [self._DEBUG, self._INFO, self._WARNING, self._ERROR]
        result = self._filter(lines, "WARNING")
        assert self._DEBUG not in result
        assert self._INFO not in result
        assert self._WARNING in result
        assert self._ERROR in result

    def test_warning_threshold_keeps_warning_exactly(self):
        """WARNING line is at the threshold and must be kept."""
        result = self._filter([self._WARNING], "WARNING")
        assert result == [self._WARNING]

    def test_error_threshold_drops_warning(self):
        lines = [self._WARNING, self._ERROR, self._CRITICAL]
        result = self._filter(lines, "ERROR")
        assert self._WARNING not in result
        assert self._ERROR in result
        assert self._CRITICAL in result

    def test_debug_threshold_keeps_all(self):
        lines = [self._DEBUG, self._INFO, self._WARNING, self._ERROR, self._CRITICAL]
        result = self._filter(lines, "DEBUG")
        assert result == lines

    def test_critical_threshold_drops_all_but_critical(self):
        lines = [self._DEBUG, self._INFO, self._WARNING, self._ERROR, self._CRITICAL]
        result = self._filter(lines, "CRITICAL")
        assert result == [self._CRITICAL]

    def test_continuation_kept_with_parent_above_threshold(self):
        """Stack trace after an ERROR line is kept when ERROR >= threshold."""
        lines = [self._ERROR, self._CONTINUATION, self._CONT2]
        result = self._filter(lines, "WARNING")
        assert result == lines

    def test_continuation_dropped_with_parent_below_threshold(self):
        """Stack trace after a DEBUG line is dropped when DEBUG < WARNING."""
        lines = [self._DEBUG, self._CONTINUATION, self._CONT2]
        result = self._filter(lines, "WARNING")
        assert result == []

    def test_continuation_at_start_is_kept(self):
        """A continuation line with no preceding header is kept (safe default)."""
        lines = [self._CONTINUATION, self._CONT2]
        result = self._filter(lines, "WARNING")
        assert result == lines

    def test_mixed_entries_correct_attribution(self):
        """Continuation lines follow their own entry's severity, not a later one."""
        lines = [
            self._DEBUG,
            self._CONTINUATION,     # belongs to DEBUG — should be dropped at WARNING
            self._ERROR,
            self._CONT2,            # belongs to ERROR — should be kept
        ]
        result = self._filter(lines, "WARNING")
        assert self._DEBUG not in result
        assert self._CONTINUATION not in result
        assert self._ERROR in result
        assert self._CONT2 in result

    def test_empty_list_returns_empty(self):
        assert self._filter([], "WARNING") == []

    def test_unknown_min_level_keeps_all(self):
        """An unrecognised min_level (severity 0) keeps every line."""
        lines = [self._DEBUG, self._INFO, self._WARNING]
        result = self._filter(lines, "NONEXISTENT")
        assert result == lines


# ---------------------------------------------------------------------------
# LogCollector level-filtering integration
# ---------------------------------------------------------------------------


class TestLogCollectorLevelFiltering:
    """Integration tests: LogCollector respects min_log_level end-to-end."""

    _WARNING_LINE = "2026-07-09 12:00:02 WARNING (MainThread) [ha] odd"
    _INFO_LINE = "2026-07-09 12:00:01 INFO (MainThread) [ha] info"
    _ERROR_LINE = "2026-07-09 12:00:03 ERROR (MainThread) [ha] err"

    def test_default_level_is_warning(self):
        """LogCollector default min_log_level is WARNING."""
        from custom_components.ha_monitor.log_collector import LogCollector

        collector = LogCollector(_make_hass())
        assert collector._min_log_level == "WARNING"

    def test_filters_below_min_level(self, tmp_path):
        """INFO lines are dropped when min_log_level=WARNING."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._INFO_LINE + "\n" + self._WARNING_LINE + "\n", encoding="utf-8"
        )
        collector = _make_log_collector(log_path=str(log_file), min_log_level="WARNING")
        lines = collector._read_new_lines()
        assert self._INFO_LINE not in lines
        assert self._WARNING_LINE in lines

    def test_keeps_at_and_above_min_level(self, tmp_path):
        """WARNING and ERROR are both kept when min_log_level=WARNING."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._WARNING_LINE + "\n" + self._ERROR_LINE + "\n", encoding="utf-8"
        )
        collector = _make_log_collector(log_path=str(log_file), min_log_level="WARNING")
        lines = collector._read_new_lines()
        assert self._WARNING_LINE in lines
        assert self._ERROR_LINE in lines

    def test_debug_level_keeps_all(self, tmp_path):
        """min_log_level=DEBUG keeps every line."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._INFO_LINE + "\n" + self._WARNING_LINE + "\n", encoding="utf-8"
        )
        collector = _make_log_collector(log_path=str(log_file), min_log_level="DEBUG")
        lines = collector._read_new_lines()
        assert self._INFO_LINE in lines
        assert self._WARNING_LINE in lines

    def test_continuation_kept_with_error_parent(self, tmp_path):
        """Traceback after ERROR is forwarded when min_log_level=WARNING."""
        traceback_line = "  File '/ha/core.py', line 42, in run"
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._ERROR_LINE + "\n" + traceback_line + "\n", encoding="utf-8"
        )
        collector = _make_log_collector(log_path=str(log_file), min_log_level="WARNING")
        lines = collector._read_new_lines()
        assert self._ERROR_LINE in lines
        assert traceback_line in lines

    def test_continuation_dropped_with_debug_parent(self, tmp_path):
        """Traceback after DEBUG is dropped when min_log_level=WARNING."""
        traceback_line = "  File '/ha/core.py', line 42, in run"
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._INFO_LINE + "\n" + traceback_line + "\n", encoding="utf-8"
        )
        collector = _make_log_collector(log_path=str(log_file), min_log_level="WARNING")
        lines = collector._read_new_lines()
        assert self._INFO_LINE not in lines
        assert traceback_line not in lines

    @pytest.mark.asyncio
    async def test_async_collect_respects_min_level(self, tmp_path):
        """async_collect propagates level filtering through the executor path."""
        log_file = tmp_path / "home-assistant.log"
        log_file.write_text(
            self._INFO_LINE + "\n" + self._ERROR_LINE + "\n", encoding="utf-8"
        )
        hass = _make_hass()
        collector = _make_log_collector(
            hass=hass, log_path=str(log_file), min_log_level="ERROR"
        )
        lines = await collector.async_collect()
        assert self._INFO_LINE not in lines
        assert self._ERROR_LINE in lines


# ---------------------------------------------------------------------------
# Coordinator min_log_level helper
# ---------------------------------------------------------------------------


class TestCoordinatorMinLogLevel:
    """Tests for the _min_log_level helper and LogCollector construction."""

    def test_default_log_level_is_warning(self):
        """_min_log_level returns WARNING when the option is absent."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import DEFAULT_LOG_LEVEL

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._min_log_level() == DEFAULT_LOG_LEVEL
        assert coord._min_log_level() == "WARNING"

    def test_log_level_from_options(self):
        """_min_log_level reads CONF_LOG_LEVEL from entry.options."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import CONF_LOG_LEVEL

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {CONF_LOG_LEVEL: "ERROR"}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._min_log_level() == "ERROR"

    def test_log_level_from_data_fallback(self):
        """_min_log_level falls back to entry.data when options is empty."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import CONF_LOG_LEVEL

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {}
        entry.data = {CONF_LOG_LEVEL: "DEBUG"}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._min_log_level() == "DEBUG"

    def test_options_takes_precedence_over_data(self):
        """options beats data for CONF_LOG_LEVEL."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import CONF_LOG_LEVEL

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {CONF_LOG_LEVEL: "CRITICAL"}
        entry.data = {CONF_LOG_LEVEL: "DEBUG"}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        assert coord._min_log_level() == "CRITICAL"

    def test_get_log_collector_uses_min_log_level(self):
        """Lazily created LogCollector receives the configured min_log_level."""
        from custom_components.ha_monitor.coordinator import HaMonitorCoordinator
        from custom_components.ha_monitor.const import CONF_LOG_LEVEL

        hass = _make_hass()
        entry = MagicMock()
        entry.options = {CONF_LOG_LEVEL: "ERROR"}
        entry.data = {}
        mock_client = _make_mock_client()

        coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
        collector = coord._get_log_collector()
        assert collector._min_log_level == "ERROR"


# ---------------------------------------------------------------------------
# Blocking I/O lint for new files
# ---------------------------------------------------------------------------


class TestBlockingIoLintLogs:
    """Ensure log collection files use no blocking I/O primitives."""

    def _read_source(self, filename: str) -> str:
        from pathlib import Path

        base = Path(__file__).parent.parent / "custom_components" / "ha_monitor"
        return (base / filename).read_text()

    def test_log_collector_no_import_requests(self):
        src = self._read_source("log_collector.py")
        assert "import requests" not in src

    def test_log_collector_no_time_sleep(self):
        src = self._read_source("log_collector.py")
        assert "time.sleep" not in src

    def test_coordinator_no_import_requests(self):
        src = self._read_source("coordinator.py")
        assert "import requests" not in src

    def test_coordinator_no_time_sleep(self):
        src = self._read_source("coordinator.py")
        assert "time.sleep" not in src

    def test_log_collector_uses_executor(self):
        """log_collector.py must use async_add_executor_job for file reads."""
        src = self._read_source("log_collector.py")
        assert "async_add_executor_job" in src

    def test_log_collector_no_sync_open_in_async(self):
        """All open() calls in log_collector are in the sync helper, not async methods."""
        src = self._read_source("log_collector.py")
        # The async method should not call open() directly — it uses executor.
        # We check that async_collect does not contain an 'open(' call.
        # We find the async_collect method body by splitting on it.
        idx = src.find("async def async_collect")
        assert idx != -1
        async_collect_body = src[idx:]
        assert "open(" not in async_collect_body
