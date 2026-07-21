"""Command envelope validation for the ha-monitor command channel.

Pure and dependency-free (no Home Assistant imports) so the security-critical
validation surface is unit-testable without a full HA install, mirroring
``const`` and ``integration_manager``.

This module implements the fail-closed validation layers for a single inbound
command fetched by the *outbound* command poll. In fixed order:

  1. **Envelope schema** — the command is a dict with the required fields, of the
     right types, and NO unknown keys (extra keys are how injected behaviour
     sneaks in — they are a rejection, never ignored).
  2. **HMAC verification** — mandatory. The signature is recomputed over the
     canonicalized ``command_id + nonce + parameters`` with the per-instance
     ``command_signing_key`` and constant-time-compared. An unsigned or
     bad-signature command is a hard rejection (command-polling-design.md §3,
     RD-3).
  3. **Nonce / replay check** — a nonce already recorded in the store is
     rejected, so a command is never processed twice even if the ack back to the
     backend was lost (design §4).
  4. **Allowlist gate** — ``command_id`` must be an exact member of the
     hard-coded ``COMMAND_ALLOWLIST``. No partial/glob/prefix match, no dynamic
     dispatch.

It VALIDATES ONLY. It never executes a command and has no side effects — it does
not even record the nonce (the caller records it when it accepts/queues the
command, so validation stays pure and re-runnable). This is the first slice of
the command path: the caller logs and queues an accepted command; execution is
a later slice.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .const import COMMAND_ALLOWLIST, MAX_SEEN_NONCES

_LOGGER = logging.getLogger(__name__)

# Envelope fields. Required + optional == the *complete* set of permitted keys;
# anything else is a rejection.
_REQUIRED_FIELDS = ("command_id", "nonce", "signature")
_OPTIONAL_FIELDS = ("parameters",)
_ALLOWED_FIELDS = frozenset(_REQUIRED_FIELDS + _OPTIONAL_FIELDS)


def canonical_message(command_id: str, nonce: str, parameters: dict) -> bytes:
    """Return the exact bytes both HA and the backend sign.

    Canonicalization rule (design §3): JSON with keys sorted lexicographically at
    every level, UTF-8, no insignificant whitespace. The signed top-level object
    fixes the field order ``command_id``, ``nonce``, ``parameters`` — which is
    already the lexicographic order, so ``sort_keys=True`` yields it for free.
    Command parameters are integers/strings/bools only (no floats), so there is
    no float-format ambiguity between the two sides.
    """
    payload = {
        "command_id": command_id,
        "nonce": nonce,
        "parameters": parameters,
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def compute_signature(
    signing_key: str, command_id: str, nonce: str, parameters: dict
) -> str:
    """Compute the HMAC-SHA256 hex digest over the canonical message."""
    return hmac.new(
        signing_key.encode("utf-8"),
        canonical_message(command_id, nonce, parameters),
        hashlib.sha256,
    ).hexdigest()


def verify_signature(
    signing_key: str,
    command_id: str,
    nonce: str,
    parameters: dict,
    signature: str,
) -> bool:
    """Constant-time-verify *signature* against the recomputed HMAC.

    Returns False (never raises) on any malformed input, so a hostile signature
    can only ever fail closed.
    """
    try:
        expected = compute_signature(signing_key, command_id, nonce, parameters)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, signature)


class NonceStore:
    """In-memory, bounded replay guard for command nonces.

    This slice keeps replay state in process memory: it guarantees at-most-once
    processing within a running instance, which is what backs "a command must not
    be processed twice even if the ack fails" for the lifetime of the process.
    Cross-restart persistence (HA Store, design §4) is a follow-up slice; the
    interface (``seen`` / ``record``) is deliberately storage-agnostic so it can
    be swapped without touching the validator or coordinator.

    Bounded by ``MAX_SEEN_NONCES`` with oldest-first eviction. Eviction can only
    ever *forget* an old nonce (re-admitting a very old replay), never
    false-reject a fresh one — the conservative direction.
    """

    def __init__(self, maxlen: int = MAX_SEEN_NONCES) -> None:
        self._order: deque[str] = deque(maxlen=maxlen)
        self._seen: set[str] = set()

    def seen(self, nonce: str) -> bool:
        """Return True if *nonce* has already been recorded."""
        return nonce in self._seen

    def record(self, nonce: str) -> None:
        """Record *nonce* as processed, evicting the oldest if at capacity."""
        if nonce in self._seen:
            return
        if len(self._order) == self._order.maxlen and self._order.maxlen:
            evicted = self._order[0]  # deque.append will drop this one
            self._seen.discard(evicted)
        self._order.append(nonce)
        self._seen.add(nonce)


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating a single command envelope.

    ``command_id`` / ``nonce`` / ``parameters`` are populated best-effort even on
    rejection (when they could be safely extracted) so the caller can log a
    useful, PII-free rejection — never silently drop.
    """

    accepted: bool
    reason: str | None = None
    command_id: str | None = None
    nonce: str | None = None
    parameters: dict = field(default_factory=dict)


def _reject(
    reason: str, command_id: str | None = None, nonce: str | None = None
) -> ValidationResult:
    return ValidationResult(
        accepted=False, reason=reason, command_id=command_id, nonce=nonce
    )


def validate_command(
    raw: Any,
    *,
    signing_key: str,
    nonce_store: NonceStore,
) -> ValidationResult:
    """Validate one raw command object through the fail-closed layers.

    Returns a :class:`ValidationResult`. Never raises, never executes, and never
    mutates *nonce_store* — the caller records the nonce when it accepts the
    command. The first failing layer short-circuits; no later layer runs.
    """
    # --- Layer 1: envelope schema ---
    if not isinstance(raw, dict):
        return _reject(f"envelope is not an object (got {type(raw).__name__})")

    extra_keys = set(raw) - _ALLOWED_FIELDS
    if extra_keys:
        return _reject(f"unknown envelope field(s): {sorted(extra_keys)!r}")

    for req in _REQUIRED_FIELDS:
        if req not in raw:
            return _reject(f"missing required field {req!r}")

    command_id = raw["command_id"]
    nonce = raw["nonce"]
    signature = raw["signature"]

    # bool is a subclass of str/int in surprising places elsewhere; here all
    # three must be genuine non-empty strings.
    for name, value in (
        ("command_id", command_id),
        ("nonce", nonce),
        ("signature", signature),
    ):
        if not isinstance(value, str) or not value:
            return _reject(f"field {name!r} must be a non-empty string")

    parameters = raw.get("parameters", {})
    if not isinstance(parameters, dict):
        return _reject(
            "field 'parameters' must be an object",
            command_id=command_id,
            nonce=nonce,
        )

    # --- Layer 2: HMAC verification (mandatory) ---
    if not verify_signature(signing_key, command_id, nonce, parameters, signature):
        return _reject(
            "HMAC signature verification failed",
            command_id=command_id,
            nonce=nonce,
        )

    # --- Layer 3: nonce / replay check ---
    if nonce_store.seen(nonce):
        return _reject(
            "replayed nonce (already processed)",
            command_id=command_id,
            nonce=nonce,
        )

    # --- Layer 4: allowlist gate ---
    if command_id not in COMMAND_ALLOWLIST:
        return _reject(
            "command_id not on allowlist",
            command_id=command_id,
            nonce=nonce,
        )

    return ValidationResult(
        accepted=True,
        command_id=command_id,
        nonce=nonce,
        parameters=parameters,
    )
