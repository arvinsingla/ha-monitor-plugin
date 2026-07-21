"""Tests for the command-polling + validation path.

Covers, without a live Home Assistant install:
  - HMAC canonicalization / signing / constant-time verification
  - the fail-closed validator layers (envelope, HMAC, nonce/replay, allowlist)
  - the bounded in-memory NonceStore
  - client.async_get_commands (outbound GET, graceful failure, shape handling)
  - coordinator.async_poll_commands (gate, missing key, accept+queue, reject,
    batch cap, and the "execute nothing" guarantee)
  - blocking-I/O lint on the new source

The command path validates and queues; it must never execute a command.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ha_monitor.command_validator import (
    NonceStore,
    ValidationResult,
    canonical_message,
    compute_signature,
    validate_command,
    verify_signature,
)
from custom_components.ha_monitor.const import (
    CONF_COMMAND_SIGNING_KEY,
    CONF_ENABLE_COMMANDS,
    KEY_COMMANDS,
    MAX_COMMANDS_PER_POLL,
    MAX_SEEN_NONCES,
)

_KEY = "super-secret-signing-key"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _signed_command(
    command_id: str = "ping",
    nonce: str | None = None,
    parameters: dict | None = None,
    key: str = _KEY,
) -> dict:
    """Return a well-formed, correctly HMAC-signed command envelope."""
    nonce = nonce or str(uuid.uuid4())
    params = {} if parameters is None else parameters
    cmd = {
        "command_id": command_id,
        "nonce": nonce,
        "signature": compute_signature(key, command_id, nonce, params),
    }
    if parameters is not None:
        cmd["parameters"] = parameters
    return cmd


def _make_entry(
    enable_commands: bool = True,
    signing_key: str | None = _KEY,
    instance_id: str | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.options = {CONF_ENABLE_COMMANDS: enable_commands}
    data: dict = {
        "instance_id": instance_id or str(uuid.uuid4()),
        "backend_url": "https://example.com",
        "api_key": "test-key",
    }
    if signing_key is not None:
        data[CONF_COMMAND_SIGNING_KEY] = signing_key
    entry.data = data
    return entry


def _make_coordinator(
    raw_commands: list | None = None,
    enable_commands: bool = True,
    signing_key: str | None = _KEY,
):
    """Return (coordinator, mock_client) with async_get_commands stubbed."""
    from custom_components.ha_monitor.coordinator import HaMonitorCoordinator

    hass = MagicMock()
    hass.states.async_all.return_value = []
    entry = _make_entry(enable_commands=enable_commands, signing_key=signing_key)

    mock_client = MagicMock()
    mock_client.async_get_commands = AsyncMock(return_value=raw_commands or [])

    coord = HaMonitorCoordinator(hass=hass, entry=entry, client=mock_client)
    return coord, mock_client


# ---------------------------------------------------------------------------
# HMAC helpers
# ---------------------------------------------------------------------------


class TestHmac:
    def test_canonical_message_is_deterministic_and_key_sorted(self):
        a = canonical_message("ping", "n1", {"b": 2, "a": 1})
        b = canonical_message("ping", "n1", {"a": 1, "b": 2})
        assert a == b  # key order in the input dict must not matter
        # command_id, nonce, parameters is also the lexicographic order.
        assert a == b'{"command_id":"ping","nonce":"n1","parameters":{"a":1,"b":2}}'

    def test_verify_accepts_correct_signature(self):
        sig = compute_signature(_KEY, "ping", "n1", {})
        assert verify_signature(_KEY, "ping", "n1", {}, sig) is True

    def test_verify_rejects_wrong_key(self):
        sig = compute_signature("other-key", "ping", "n1", {})
        assert verify_signature(_KEY, "ping", "n1", {}, sig) is False

    def test_verify_rejects_tampered_parameters(self):
        sig = compute_signature(_KEY, "set_scan_interval", "n1", {"interval_seconds": 60})
        # attacker bumps the value but reuses the signature
        assert (
            verify_signature(
                _KEY, "set_scan_interval", "n1", {"interval_seconds": 3600}, sig
            )
            is False
        )

    def test_verify_never_raises_on_bad_input(self):
        assert verify_signature(_KEY, "ping", "n1", {}, "not-a-real-sig") is False


# ---------------------------------------------------------------------------
# NonceStore
# ---------------------------------------------------------------------------


class TestNonceStore:
    def test_records_and_detects(self):
        store = NonceStore()
        assert store.seen("n1") is False
        store.record("n1")
        assert store.seen("n1") is True

    def test_double_record_is_idempotent(self):
        store = NonceStore()
        store.record("n1")
        store.record("n1")
        assert store.seen("n1") is True

    def test_evicts_oldest_when_full(self):
        store = NonceStore(maxlen=2)
        store.record("a")
        store.record("b")
        store.record("c")  # evicts "a"
        assert store.seen("a") is False
        assert store.seen("b") is True
        assert store.seen("c") is True

    def test_default_maxlen_is_bounded(self):
        assert NonceStore()._order.maxlen == MAX_SEEN_NONCES


# ---------------------------------------------------------------------------
# Validator layers
# ---------------------------------------------------------------------------


class TestValidator:
    def _validate(self, raw, store: NonceStore | None = None) -> ValidationResult:
        return validate_command(
            raw, signing_key=_KEY, nonce_store=store or NonceStore()
        )

    def test_accepts_well_formed_signed_command(self):
        res = self._validate(_signed_command("ping"))
        assert res.accepted is True
        assert res.command_id == "ping"

    def test_accepts_command_with_parameters(self):
        cmd = _signed_command("set_scan_interval", parameters={"interval_seconds": 120})
        res = self._validate(cmd)
        assert res.accepted is True
        assert res.parameters == {"interval_seconds": 120}

    def test_rejects_non_dict_envelope(self):
        res = self._validate(["not", "a", "dict"])
        assert res.accepted is False
        assert "object" in res.reason

    def test_rejects_unknown_field(self):
        cmd = _signed_command("ping")
        cmd["evil"] = "payload"
        res = self._validate(cmd)
        assert res.accepted is False
        assert "unknown" in res.reason.lower()

    def test_rejects_missing_required_field(self):
        cmd = _signed_command("ping")
        del cmd["signature"]
        res = self._validate(cmd)
        assert res.accepted is False
        assert "signature" in res.reason

    def test_rejects_empty_command_id(self):
        cmd = {"command_id": "", "nonce": "n1", "signature": "x"}
        res = self._validate(cmd)
        assert res.accepted is False

    def test_rejects_non_string_nonce(self):
        cmd = {"command_id": "ping", "nonce": 123, "signature": "x"}
        res = self._validate(cmd)
        assert res.accepted is False

    def test_rejects_non_dict_parameters(self):
        cmd = {
            "command_id": "ping",
            "nonce": "n1",
            "signature": "x",
            "parameters": [1, 2, 3],
        }
        res = self._validate(cmd)
        assert res.accepted is False
        assert "parameters" in res.reason

    def test_rejects_bad_signature(self):
        cmd = _signed_command("ping")
        cmd["signature"] = "0" * 64
        res = self._validate(cmd)
        assert res.accepted is False
        assert "HMAC" in res.reason

    def test_rejects_unsigned_with_wrong_key(self):
        cmd = _signed_command("ping", key="attacker-key")
        res = self._validate(cmd)
        assert res.accepted is False
        assert "HMAC" in res.reason

    def test_rejects_replayed_nonce(self):
        store = NonceStore()
        cmd = _signed_command("ping", nonce="fixed-nonce")
        first = self._validate(cmd, store=store)
        assert first.accepted is True
        # simulate the caller recording the nonce on accept
        store.record("fixed-nonce")
        second = self._validate(cmd, store=store)
        assert second.accepted is False
        assert "replay" in second.reason.lower()

    def test_rejects_unknown_command_id(self):
        # signed correctly, but the id is not on the allowlist
        cmd = _signed_command("rm_rf_slash")
        res = self._validate(cmd)
        assert res.accepted is False
        assert "allowlist" in res.reason.lower()

    def test_hmac_checked_before_allowlist(self):
        # An off-allowlist id with a BAD signature is rejected for HMAC, proving
        # HMAC runs first (fail-closed order).
        cmd = _signed_command("rm_rf_slash", key="attacker-key")
        res = self._validate(cmd)
        assert res.accepted is False
        assert "HMAC" in res.reason

    def test_validate_does_not_mutate_nonce_store(self):
        store = NonceStore()
        self._validate(_signed_command("ping", nonce="n-pure"), store=store)
        # validation is pure — the caller, not the validator, records nonces
        assert store.seen("n-pure") is False


# ---------------------------------------------------------------------------
# Client: async_get_commands
# ---------------------------------------------------------------------------


def _make_client_get(json_body=None, status: int = 200, raise_exc=None):
    from custom_components.ha_monitor.client import HaMonitorClient

    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.json = AsyncMock(return_value=json_body)
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    if raise_exc is not None:
        mock_session.get.side_effect = raise_exc
    else:
        mock_session.get.return_value = mock_resp

    client = HaMonitorClient(
        session=mock_session,
        backend_url="https://example.com",
        api_key="secret",
        instance_id=str(uuid.uuid4()),
    )
    return client, mock_session


class TestClientGetCommands:
    @pytest.mark.asyncio
    async def test_gets_correct_url(self):
        client, mock_session = _make_client_get(json_body=[])
        await client.async_get_commands()
        assert mock_session.get.call_args[0][0] == "https://example.com/api/v1/commands"

    @pytest.mark.asyncio
    async def test_sends_bearer_token(self):
        client, mock_session = _make_client_get(json_body=[])
        await client.async_get_commands()
        headers = mock_session.get.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer secret"

    @pytest.mark.asyncio
    async def test_returns_list_body(self):
        body = [{"command_id": "ping"}]
        client, _ = _make_client_get(json_body=body)
        assert await client.async_get_commands() == body

    @pytest.mark.asyncio
    async def test_unwraps_commands_object(self):
        client, _ = _make_client_get(json_body={"commands": [{"command_id": "ping"}]})
        assert await client.async_get_commands() == [{"command_id": "ping"}]

    @pytest.mark.asyncio
    async def test_non_2xx_returns_empty(self):
        client, _ = _make_client_get(json_body=[{"x": 1}], status=503)
        assert await client.async_get_commands() == []

    @pytest.mark.asyncio
    async def test_connection_error_returns_empty(self):
        client, _ = _make_client_get(raise_exc=Exception("connection refused"))
        assert await client.async_get_commands() == []

    @pytest.mark.asyncio
    async def test_unexpected_shape_returns_empty(self):
        client, _ = _make_client_get(json_body="a string, not a list")
        assert await client.async_get_commands() == []


# ---------------------------------------------------------------------------
# Coordinator: async_poll_commands
# ---------------------------------------------------------------------------


class TestCoordinatorPolling:
    @pytest.mark.asyncio
    async def test_disabled_gate_skips_poll(self):
        coord, client = _make_coordinator(enable_commands=False)
        result = await coord.async_poll_commands()
        assert result == []
        client.async_get_commands.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_signing_key_skips_poll(self):
        coord, client = _make_coordinator(signing_key=None)
        result = await coord.async_poll_commands()
        assert result == []
        client.async_get_commands.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_command_queued(self):
        cmd = _signed_command("ping")
        coord, _ = _make_coordinator(raw_commands=[cmd])
        queued = await coord.async_poll_commands()
        assert len(queued) == 1
        assert queued[0]["command_id"] == "ping"
        assert list(coord.command_queue) == queued

    @pytest.mark.asyncio
    async def test_invalid_command_not_queued(self):
        bad = _signed_command("ping", key="attacker-key")  # bad signature
        coord, _ = _make_coordinator(raw_commands=[bad])
        queued = await coord.async_poll_commands()
        assert queued == []
        assert len(coord.command_queue) == 0

    @pytest.mark.asyncio
    async def test_mixed_batch_partitions(self):
        good = _signed_command("list_addons")
        bad = _signed_command("not_allowed")  # off allowlist
        coord, _ = _make_coordinator(raw_commands=[good, bad])
        queued = await coord.async_poll_commands()
        assert [q["command_id"] for q in queued] == ["list_addons"]

    @pytest.mark.asyncio
    async def test_replay_within_process_rejected(self):
        cmd = _signed_command("ping", nonce="stable-nonce")
        coord, client = _make_coordinator(raw_commands=[cmd])
        first = await coord.async_poll_commands()
        assert len(first) == 1
        # backend redelivers the same command (lost ack) on the next poll
        client.async_get_commands.return_value = [cmd]
        second = await coord.async_poll_commands()
        assert second == []  # rejected as replay — processed at most once
        assert len(coord.command_queue) == 1

    @pytest.mark.asyncio
    async def test_batch_cap_enforced(self):
        cmds = [_signed_command("ping") for _ in range(MAX_COMMANDS_PER_POLL + 5)]
        coord, _ = _make_coordinator(raw_commands=cmds)
        queued = await coord.async_poll_commands()
        assert len(queued) == MAX_COMMANDS_PER_POLL

    @pytest.mark.asyncio
    async def test_execute_nothing_only_queues(self):
        # The coordinator must validate + queue, never execute. The only client
        # interaction is the outbound fetch; the command lands in the queue and
        # is not dispatched anywhere. hass is a bare mock — had the coordinator
        # tried to reload/call a service it would have gone through hass, which
        # we assert was never touched beyond states enumeration.
        cmd = _signed_command("reload_integration")
        coord, client = _make_coordinator(raw_commands=[cmd])
        queued = await coord.async_poll_commands()

        client.async_get_commands.assert_awaited_once()
        assert len(queued) == 1
        assert list(coord.command_queue) == queued
        # No execution path uses config_entries / services in this slice.
        coord.hass.config_entries.async_reload.assert_not_called()
        coord.hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_data_includes_commands_when_enabled(self):
        cmd = _signed_command("ping")
        coord, _ = _make_coordinator(raw_commands=[cmd])
        result = await coord._async_update_data()
        assert KEY_COMMANDS in result
        assert len(result[KEY_COMMANDS]) == 1

    @pytest.mark.asyncio
    async def test_update_data_omits_commands_when_disabled(self):
        coord, _ = _make_coordinator(enable_commands=False)
        result = await coord._async_update_data()
        assert KEY_COMMANDS not in result


# ---------------------------------------------------------------------------
# Blocking-I/O lint
# ---------------------------------------------------------------------------


class TestBlockingIoLint:
    def _read(self, filename: str) -> str:
        from pathlib import Path

        base = Path(__file__).parent.parent / "custom_components" / "ha_monitor"
        return (base / filename).read_text()

    def test_validator_no_blocking(self):
        src = self._read("command_validator.py")
        assert "import requests" not in src
        assert "time.sleep" not in src

    def test_client_commands_no_blocking(self):
        src = self._read("client.py")
        assert "import requests" not in src
        assert "time.sleep" not in src

    def test_coordinator_no_blocking(self):
        src = self._read("coordinator.py")
        assert "import requests" not in src
        assert "time.sleep" not in src
