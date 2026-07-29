# ha-monitor Client ↔ Backend API Contract

> **Status:** published — this is the stable interface self-hosted and hosted
> backends must implement. Update this document when the contract changes;
> the component and any backend must stay consistent with it.

---

## 1. Purpose and Interchangeability Guarantee

ha-monitor ships as an **open-core, self-hostable project**. The hosted service
run by Arvin is one deployment of the same open backend code. The HA component
is designed to work identically against either. This document is the guarantee
that makes that true: a backend that conforms to this contract is
interchangeable with the hosted service from the component's perspective.

Consequences for backend implementors:

- The component treats `backend_url` as fully user-configurable. You may run
  the backend at any URL; the component will send to it without modification.
- No feature of the component depends on anything only the hosted backend can
  do. Everything specified here must be implementable by a self-hoster.
- The hosted backend is one deployment of the same open code; it has no
  privileged API surface beyond what is documented here.

**Communication direction:** All traffic is outbound from HA. The backend is a
passive HTTP endpoint HA talks *to*. The backend never dials into the HA host —
no inbound connections, no callbacks, no WebSocket the backend initiates. A
firewall rule of "allow outbound 443, deny all inbound to the HA host" is
sufficient for full functionality.

---

## 2. Transport and Base URL

| Property | Value |
|---|---|
| Protocol | HTTPS (TLS). HTTP is not supported in production. |
| Base URL | User-configured `backend_url` (e.g. `https://ha-monitor.example.com`) |
| Path prefix | `/api/v1/` (see §9 Versioning) |
| Content type | `application/json` on all requests and responses |
| Client | HA's shared `aiohttp` session; TLS verification on by default |

All request bodies are UTF-8 JSON. All response bodies that carry data are
UTF-8 JSON. Empty 2xx responses (no body) are also acceptable.

---

## 3. Authentication

### 3.1 Channel authentication — Bearer token

Every outbound request from the component carries an `Authorization` header:

```
Authorization: Bearer <api_key>
```

`api_key` is provisioned at pairing and stored in the HA config entry. It
authenticates the HA instance to the backend (proves "this request comes from a
registered instance"), but does **not** authenticate individual command payloads
(see §3.2).

The backend must:
- Reject requests with a missing or invalid bearer token with `401 Unauthorized`.
- Never accept `api_key` in a query string or URL path.

### 3.2 Command payload authentication — HMAC-SHA256

Because commands can mutate state on the HA host, each individual command
object is independently signed by the backend with a **separate**
`command_signing_key`. This key authenticates the payload itself (not the
channel), so a TLS-terminating proxy or a misconfigured trust store cannot
inject a forged command.

`command_signing_key` is:
- Provisioned alongside `api_key` at pairing (adds one config field, not a new
  exchange round-trip).
- **Distinct from `api_key`**: separation of duties — the bearer token
  authenticates the channel (HA → backend), the signing key authenticates
  payloads (backend → HA). Each can be rotated independently.

#### HMAC computation

The backend signs each command with HMAC-SHA256 over a canonicalized message:

**Canonical message construction:**

```python
import json, hmac, hashlib

payload = {
    "command_id": command_id,   # str
    "nonce": nonce,             # str
    "parameters": parameters,   # dict (empty dict if none)
}
message = json.dumps(
    payload,
    sort_keys=True,       # lexicographic key order at every level
    separators=(",", ":"), # no insignificant whitespace
    ensure_ascii=False,
).encode("utf-8")

signature = hmac.new(
    command_signing_key.encode("utf-8"),
    message,
    hashlib.sha256,
).hexdigest()
```

**Rules:**
- Keys are sorted **lexicographically at every nesting level** — the top-level
  field order `command_id`, `nonce`, `parameters` is already lexicographic, so
  `sort_keys=True` produces it.
- No float values in command parameters (integers and strings only) — eliminates
  float-serialization ambiguity between HA and the backend.
- The `parameters` field is always present in the signed payload, even when the
  command takes no parameters (use `{}` as the value).
- The HA component verifies this signature **constant-time** before any other
  validation layer. A missing or invalid signature is a hard rejection; the
  command is never executed.

---

## 4. Endpoints

### 4.1 Metrics Push

**`POST /api/v1/metrics`**

Sent by HA on each coordinator cycle when the `enable_metrics` privacy toggle
is on. Carries anonymized system metric readings from the System Monitor
integration's sensor entities.

#### Request

```http
POST /api/v1/metrics HTTP/1.1
Authorization: Bearer <api_key>
Content-Type: application/json
```

```json
{
  "instance_id": "a3f8c2d1-4b7e-4f9a-8c6d-2e1f3a0b5d9c",
  "timestamp": "2026-07-21T04:30:00.123456+00:00",
  "metrics": {
    "cpu": [
      {
        "entity_id": "sensor.processor_use",
        "state": "12.5",
        "unit": "%"
      }
    ],
    "memory": [
      {
        "entity_id": "sensor.memory_use_percent",
        "state": "47.3",
        "unit": "%"
      }
    ],
    "disk": [
      {
        "entity_id": "sensor.disk_use_percent_config",
        "state": "38.1",
        "unit": "%"
      }
    ],
    "network": [
      {
        "entity_id": "sensor.network_in_eth0",
        "state": "1024.0",
        "unit": "MB"
      },
      {
        "entity_id": "sensor.network_out_eth0",
        "state": "256.0",
        "unit": "MB"
      }
    ]
  }
}
```

**Top-level fields:**

| Field | Type | Description |
|---|---|---|
| `instance_id` | string | Opaque UUID4 identifying this HA instance (see §7). |
| `timestamp` | string | ISO-8601 UTC timestamp of collection. |
| `metrics` | object | Map of category → array of sensor readings. |

**Metric reading object:**

| Field | Type | Description |
|---|---|---|
| `entity_id` | string | HA entity ID of the System Monitor sensor. |
| `state` | string | Current state value as a string. |
| `unit` | string | Unit of measurement (may be empty string). |

**Metric categories:** `cpu`, `memory`, `disk`, `network`. Additional categories
may be added in future minor versions; the backend must ignore unknown
categories (forwards-compatible extension, see §9).

#### Response

```http
HTTP/1.1 200 OK
```

An empty 200 (or any 2xx) is accepted. The component does not read the response
body for the metrics endpoint. On non-2xx the component logs a warning and
returns cleanly — a down backend never degrades HA.

---

### 4.2 Log Push

**`POST /api/v1/logs`**

Sent by HA on each coordinator cycle when the `enable_logs` privacy toggle is
on and new log lines exist since the last push. Uses a tail-style incremental
reader (position-tracked; resets on log rotation/truncation). Lines are
filtered to the user-configured minimum log level before sending.

**Privacy note:** Log lines are forwarded intact in v1. Enabling log forwarding
presents a clear disclaimer; boundary scrubbing is deferred to a later version.

#### Request

```http
POST /api/v1/logs HTTP/1.1
Authorization: Bearer <api_key>
Content-Type: application/json
```

```json
{
  "instance_id": "a3f8c2d1-4b7e-4f9a-8c6d-2e1f3a0b5d9c",
  "timestamp": "2026-07-21T04:30:00.456789+00:00",
  "lines": [
    "2026-07-21 04:29:55.123 WARNING (MainThread) [homeassistant.components.zwave_js] Connection lost",
    "2026-07-21 04:29:58.456 ERROR (MainThread) [homeassistant.core] Error calling listener"
  ],
  "line_count": 2
}
```

**Top-level fields:**

| Field | Type | Description |
|---|---|---|
| `instance_id` | string | Opaque instance UUID. |
| `timestamp` | string | ISO-8601 UTC timestamp of collection. |
| `lines` | array of strings | Log lines at or above the user's configured minimum level. Continuation lines (stack traces) are included when they follow a qualifying header line. |
| `line_count` | integer | Length of `lines` array. |

**Batch limits:** at most 500 lines per push cycle. The component drops excess
lines (oldest-first) rather than queuing or bursting.

#### Response

```http
HTTP/1.1 200 OK
```

Any 2xx is accepted. The component does not read the response body.

---

### 4.3 Integration Push

**`POST /api/v1/integrations`**

Sent by HA on each coordinator cycle when the `enable_integrations` privacy
toggle is on. Carries a read-only snapshot of non-ha_monitor config entry
states. The ha-monitor entry itself is excluded to avoid self-reporting.

#### Request

```http
POST /api/v1/integrations HTTP/1.1
Authorization: Bearer <api_key>
Content-Type: application/json
```

```json
{
  "instance_id": "a3f8c2d1-4b7e-4f9a-8c6d-2e1f3a0b5d9c",
  "timestamp": "2026-07-21T04:30:00.789012+00:00",
  "integrations": [
    {
      "entry_id": "abc123def456",
      "domain": "hue",
      "title": "Philips Hue",
      "state": "loaded",
      "disabled_by": null
    },
    {
      "entry_id": "xyz789uvw012",
      "domain": "zwave_js",
      "title": "Z-Wave JS",
      "state": "loaded",
      "disabled_by": null
    }
  ],
  "entry_count": 2
}
```

**Top-level fields:**

| Field | Type | Description |
|---|---|---|
| `instance_id` | string | Opaque instance UUID. |
| `timestamp` | string | ISO-8601 UTC timestamp. |
| `integrations` | array | Config entry snapshots. |
| `entry_count` | integer | Length of `integrations` array. |

**Integration entry object:**

| Field | Type | Description |
|---|---|---|
| `entry_id` | string | HA config-entry identifier. |
| `domain` | string | Integration domain (e.g. `"hue"`). |
| `title` | string | Human-readable name from the config entry. |
| `state` | string | `ConfigEntryState` value (e.g. `"loaded"`, `"setup_error"`, `"not_loaded"`). |
| `disabled_by` | string or null | Reason the entry is disabled, or `null` if enabled. |

**What is not sent:** integration versions, configuration values, secrets,
entity counts, or any per-entity data. Only name, domain, and load state.

#### Response

```http
HTTP/1.1 200 OK
```

Any 2xx is accepted. The component does not read the response body.

---

### 4.4 Command Poll

**`GET /api/v1/commands`**

Called by HA on each coordinator cycle when the `enable_commands` privacy
toggle is on **and** a valid `command_signing_key` is configured. The backend
responds with zero or more pending commands for this instance.

The bearer token on this request implicitly identifies the instance — the
backend uses it to return only commands for that instance.

#### Request

```http
GET /api/v1/commands HTTP/1.1
Authorization: Bearer <api_key>
Content-Type: application/json
```

No request body.

#### Response — command envelope

The backend must return either:

**Form A — object with `commands` key (preferred):**

```json
{
  "commands": [
    {
      "command_id": "cmd_01J9A8B2C3D4E5F6G7H8I9J0K1",
      "nonce": "nonce_7f3a8b2c1d4e5f6a",
      "signature": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2",
      "parameters": {}
    }
  ]
}
```

**Form B — bare array:**

```json
[
  {
    "command_id": "cmd_01J9A8B2C3D4E5F6G7H8I9J0K1",
    "nonce": "nonce_7f3a8b2c1d4e5f6a",
    "signature": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2",
    "parameters": {}
  }
]
```

The component accepts both forms. When there are no commands, return
`{"commands": []}` or `[]`.

**Command object fields:**

| Field | Required | Type | Description |
|---|---|---|---|
| `command_id` | yes | string | Backend-assigned stable identifier for this command. Constant across redeliveries of the same logical command (enables dedup). |
| `nonce` | yes | string | Single-use nonce for replay protection. Must be unique across all commands ever issued to this instance. |
| `signature` | yes | string | HMAC-SHA256 hex digest over the canonical message (see §3.2). |
| `parameters` | no | object | Command-specific parameters (see §5). Omit or use `{}` for commands that take none. |

**Unknown fields in the command object are a hard rejection** — extra keys are
never silently ignored. The backend must not include fields beyond the four
above.

**Batch limit:** the component processes at most 100 commands per poll response.
Excess commands (beyond position 100) are dropped. Keep batch sizes well below
this limit in normal operation.

#### Response on empty queue

```json
{"commands": []}
```

HTTP 200 with an empty array is the normal "nothing pending" response.

#### Response on non-2xx

The component logs a warning and returns `[]` — a down backend never degrades
HA.

---

### 4.5 Command Result Reporting

> **Note:** The result-reporting endpoint path is not yet defined in
> `client.py`. The two-tier model and payload shape are settled (see
> `command-polling-design.md §5`); the concrete endpoint is a **decision
> needed** item — see §10.

**Design intent (payload shape is final, endpoint TBD):**

Results are reported back to the backend via outbound POST from HA. The
two-tier model determines how:

**Tier M (metric/read commands):** Results are piggybacked onto the next
outbound push or poll cycle in a `results: [...]` array on the relevant request
body. No dedicated POST; best-effort; lossy-tolerant.

**Tier T (triggered/mutating commands):** Results are posted immediately (or on
the next cycle) to a dedicated endpoint, held in a bounded queue, and re-sent
until the backend returns 2xx. The result is persisted by HA before the POST
attempt.

**Result payload shape** (for both tiers):

```json
{
  "instance_id": "a3f8c2d1-4b7e-4f9a-8c6d-2e1f3a0b5d9c",
  "command_id": "cmd_01J9A8B2C3D4E5F6G7H8I9J0K1",
  "nonce": "nonce_7f3a8b2c1d4e5f6a",
  "status": "success",
  "output": {
    "note": "command-specific, scrubbed, bounded-size output"
  },
  "completed_at": "2026-07-21T04:30:01.234567+00:00"
}
```

**`status` enum:**

| Value | Meaning |
|---|---|
| `success` | Command executed successfully. |
| `rejected` | Command failed validation (bad signature, replay, invalid params, etc.). |
| `unsupported` | `command_id` not on the allowlist; backend should stop re-sending. |
| `unknown` | HA crashed between dispatch and result persistence; outcome uncertain; will not auto-retry non-idempotent mutations. |
| `error` | Execution attempted but the HA API call failed. |

**`output`:** Optional, command-specific, PII-scrubbed, size-bounded per command.
For read commands (e.g. `list_integrations`) this is the same shape as the
corresponding push payload — nothing new leaks. For mutating commands it may be
empty or a minimal success/failure message.

---

## 5. Command Allowlist and Parameters

The component maintains a hard-coded allowlist. **The backend cannot modify
the allowlist at runtime.** Any `command_id` not in this list is dropped and
reported back as `unsupported`.

### 5.1 Self-scoped and read-only commands (Tier M)

| `command_id` | Parameters | Effect |
|---|---|---|
| `ping` | none | No-op health check; returns a timestamp. |
| `collect_now` | none | Triggers one immediate metrics collection + push cycle. Cannot enable a disabled category. |
| `set_scan_interval` | `interval_seconds: int` in `[60, 3600]` | Updates the coordinator poll interval. |
| `reload_integration` | none | Calls `async_reload_entry` for `ha_monitor` only. Hard-pinned; cannot target another integration. |
| `list_addons` | none | Returns installed Supervisor add-on slugs + states. No-op (with status) where Supervisor is absent. |
| `list_integrations` | none | Returns the same payload shape as §4.3. |
| `list_automations` | none | Returns automation entity IDs + enabled state. |
| `list_devices` | none | Returns device registry IDs + names/areas. |
| `list_entities` | none | Returns entity IDs + domains + current state within the opted-in scope. |
| `set_log_capture` | `enabled: bool` | Toggles `enable_logs` — the same toggle the user controls. |

`set_scan_interval` and `set_log_capture` are read-only in their *effect class*
but their outcome matters to the backend, so they are treated as Tier T for
result-reporting purposes.

### 5.2 Mutating commands (Tier T)

| `command_id` | Parameters | Effect |
|---|---|---|
| `addon_set_state` | `slug: str` (installed), `action: enum {start, stop, restart}` | Start/stop/restart a Supervisor add-on. |
| `addon_update` | `slug: str` (installed), `confirm: true` | Update an add-on to its latest version. |
| `integration_set_enabled` | `entry_id: str` (existing), `enabled: bool` | Enable or disable a config entry. Cannot target `ha_monitor` itself. |
| `automation_set_enabled` | `entity_id: str` (existing `automation.*`), `enabled: bool` | Enable or disable an automation. |
| `automation_trigger` | `entity_id: str` (existing `automation.*`) | Fire an existing automation. |
| `device_set_enabled` | `device_id: str` (existing), `enabled: bool` | Enable or disable a device. |
| `entity_call_service` | `entity_id: str` (existing), `service: enum` (closed set), `data: dict` (schema-validated) | Call an allowlisted service on an entity. `service` is a hard-coded enum — not free `domain.service`. |

**Parameter validation rules (applied by HA, must be respected by the backend):**

- Type is strictly checked; `bool` values are not accepted as `int` and vice versa.
  No coercion.
- Bounds are enforced by **rejection**, not silent clamping: `interval_seconds`
  outside `[60, 3600]` is rejected, not snapped.
- Target IDs (`slug`, `entry_id`, `entity_id`, `device_id`) are validated against
  the **live HA registry** at execution time. An ID that does not exist is
  rejected.
- Commands that take no parameters reject any `parameters` key.
- `entity_call_service.service` is a hard-coded closed enum in source — never
  free `domain.service`. `homeassistant.*`, `shell_command.*`, and
  `python_script.*` are explicitly excluded.

**Explicitly out of scope (never execute):** arbitrary shell commands, file
reads/writes, add-on or integration deletion, install of new add-ons, editing
integration options or secrets, script/automation body editing, any
`homeassistant.*` / `python_script.*` / `shell_command.*` service calls.

---

## 6. Validation Layers

The component applies validation in this fixed order. Any failing layer
short-circuits; later layers do not run. The result is reported back as
`rejected` (or `unsupported` for layer 5).

1. **Category gate.** `CONF_ENABLE_COMMANDS` must be `True`. If not, the entire
   poll response is discarded without parsing.
2. **Envelope schema.** Each command object must be a JSON object with exactly
   the required fields (`command_id`, `nonce`, `signature`) and optional
   `parameters`. Unknown fields are a hard rejection.
3. **HMAC verification.** The signature is recomputed over the canonical message
   and compared constant-time. An invalid or missing signature is a hard
   rejection. Nothing unsigned ever reaches later layers.
4. **Replay / nonce check.** Nonces are recorded in a persisted store (survives
   HA restarts). A nonce already seen is rejected regardless of content.
5. **Allowlist gate.** `command_id` must be an exact match against the
   hard-coded allowlist (§5). No glob, prefix match, or dynamic dispatch.
6. **Per-command parameter validation.** Type, bounds, enum membership, and
   registry existence checks per command.

---

## 7. Instance Identity

Every outbound payload includes an `instance_id`: a random UUID4 generated
locally by the component on first setup. It identifies the HA instance to
the backend for routing commands and aggregating per-instance metrics.

Properties of `instance_id`:
- Generated by `uuid.uuid4()` on first config-flow setup.
- Stored in the HA config entry; never derived from hardware identifiers,
  MAC addresses, or user-supplied data.
- Unlinkable to the host by construction — the backend learns no identifying
  information about the HA host.
- A new UUID is generated on re-installation (continuity deliberately broken).
- The user may optionally supply an existing UUID during setup (migration
  use-case) — see `privacy-security-model.md` §Instance anonymization.

**What is never sent:** hostname, LAN IP, WAN IP, HA version, usernames,
passwords, API tokens, entity IDs, area or device names, or free-text values
that could carry PII.

---

## 8. Error Semantics

### 8.1 HTTP status codes

**Requests from HA to the backend (push/poll):**

| Code | Meaning |
|---|---|
| 2xx | Success. HA logs at DEBUG and continues. |
| 401 | Unauthorized — bad or missing bearer token. HA logs at WARNING. |
| 403 | Forbidden — instance is known but not permitted. HA logs at WARNING. |
| 429 | Rate limited. HA logs at WARNING; future versions may apply backoff. |
| 4xx (other) | Client error. HA logs at WARNING and returns cleanly. |
| 5xx | Server error. HA logs at WARNING and returns cleanly. |

**On any non-2xx:** the component logs a warning and returns cleanly. A down or
misbehaving backend never degrades Home Assistant.

**On network failure / timeout:** the component catches all exceptions, logs at
WARNING, and returns cleanly.

### 8.2 Error response body (backend → HA)

The component does not currently read error response bodies for push endpoints.
For the command-pull endpoint, the component reads only the successful JSON body.

Backends may optionally return a structured error body (not currently consumed
by v1 of the component, but useful for debugging):

```json
{
  "error": "invalid_token",
  "message": "Bearer token not recognised."
}
```

### 8.3 HA-side error isolation

The component is designed so backend errors can never cascade into HA:

- All outbound HTTP calls use `try/except Exception` with warning logs and
  clean returns.
- The metrics/log/integrations push paths are fire-and-forget: no return value
  is read, no retry is attempted.
- The command-poll path returns `[]` on any error.
- The command-queue is bounded (`MAX_COMMAND_QUEUE = 256`); oldest entries are
  silently dropped on overflow.

---

## 9. Versioning

All endpoints are namespaced under `/api/v1/`. The version segment is part of
the URL, not a header.

### Backwards compatibility rules

**Minor / additive changes (no version bump):**

- Adding new optional fields to request payloads.
- Adding new categories to the `metrics` object.
- Adding new `command_id` values to the backend's command queue (HA drops
  unknown IDs as `unsupported` — the backend sees the rejection and stops
  re-sending).
- Adding optional fields to response bodies.
- New command-result `status` enum values (callers must handle unknown values).

**Breaking changes (require a new `/api/v2/` prefix and a migration plan):**

- Removing or renaming required fields in any request body.
- Changing the meaning of existing fields.
- Changing the HMAC canonicalization rule.
- Removing endpoints.
- Changing the command-envelope schema in a non-additive way.

### Current version: v1

All endpoints described in this document are v1. There is no v2 at this time.

Self-hosted backends should implement the full `/api/v1/` surface described
here. A backend that implements only a subset (e.g. only metrics) is valid —
HA will log warnings for failed pushes but continue to function. The per-
category privacy toggles mean users can opt out of any category the backend
does not support.

---

## 10. Open Items / Decisions Needed

The following items are settled in the design documents but not yet reflected
in `client.py`. They are noted here so backend implementors can plan ahead.

### 10.1 Command result reporting endpoint path (DECISION NEEDED)

The result-reporting payload shape is final (§4.5), and the two-tier model is
settled (`command-polling-design.md §5`). However, `client.py` does not yet
contain an `async_post_command_results` method, and the endpoint path has not
been assigned.

**Options under consideration:**
- A dedicated `POST /api/v1/commands/results` endpoint (simplest for Tier T).
- Piggybacking Tier M results in a `results: [...]` array on the next
  `POST /api/v1/metrics` request.

Until this is resolved, backends should plan for a dedicated results endpoint
at `/api/v1/commands/results` and for a `results` key in the metrics payload.

### 10.2 Command signing key provisioning protocol (DECISION NEEDED)

The component expects `command_signing_key` to be configured in the HA config
entry at setup time. The mechanism by which a backend communicates this key to
the user during registration (e.g. a setup wizard, a generated token displayed
on the backend's UI) is not specified here. Backend implementors must define
and document their own pairing flow.

### 10.3 Persisted nonce store (implementation gap, not a contract gap)

The design (`command-polling-design.md §4`) requires nonces to be persisted to
HA storage so replay protection survives restarts. The current implementation
uses an in-memory `NonceStore`. This is an HA-side implementation gap and does
not affect the backend contract, but backend implementors should be aware that
the at-most-once guarantee is currently process-lifetime only.

---

## 11. Quick Reference

### Endpoint summary

| Method | Path | Purpose | Auth |
|---|---|---|---|
| `POST` | `/api/v1/metrics` | Push system metrics | Bearer |
| `POST` | `/api/v1/logs` | Push HA log lines | Bearer |
| `POST` | `/api/v1/integrations` | Push integration snapshot | Bearer |
| `GET` | `/api/v1/commands` | Pull pending commands | Bearer |
| `POST` | `/api/v1/commands/results` | Push command results (TBD — see §10.1) | Bearer |

### Headers on every request

```
Authorization: Bearer <api_key>
Content-Type: application/json
```

### Common `instance_id` field

Every push payload and every result payload includes `instance_id` (opaque
UUID4) as its first field. The `GET /api/v1/commands` request carries no body;
instance identity is implicit in the bearer token.

### HMAC quick-reference

- Algorithm: HMAC-SHA256
- Key: `command_signing_key` (UTF-8 encoded)
- Message: `json.dumps({"command_id":..., "nonce":..., "parameters":...}, sort_keys=True, separators=(",",":"), ensure_ascii=False)` encoded UTF-8
- Output: lowercase hex digest (64 characters)
- Comparison: constant-time (`hmac.compare_digest`)

---

*For the security model and threat model see
[`privacy-security-model.md`](./privacy-security-model.md). For the
command-polling design rationale see
[`command-polling-design.md`](./command-polling-design.md).*
