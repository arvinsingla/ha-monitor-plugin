# Self-hosting the ha-monitor Backend

This guide walks a complete stranger through standing up a conforming ha-monitor
backend from scratch. Once running, your backend is interchangeable with the
hosted service — the component treats the backend URL as fully user-configurable
and the client/backend API contract is a stable, published interface.

> **Soft dependency on PR #10 (API contract).** A dedicated `docs/api-contract.md`
> is coming in PR #10 and will be the authoritative reference for the full
> request/response schema. Until it lands, this guide derives the endpoint
> contracts from `custom_components/ha_monitor/client.py` and the design
> documents in `docs/`. Everything here will stay current with those sources.

---

## 1. Overview

The ha-monitor backend is a **passive HTTPS endpoint** that receives telemetry
pushed by Home Assistant and optionally queues commands for HA to pull. All
communication is **one-directional and HA-initiated**: HA makes outbound HTTPS
requests on a fixed schedule; the backend never dials into the HA host, opens a
WebSocket back, or sends callbacks. A firewall rule of "allow outbound 443 from
HA, deny all inbound to HA host" is sufficient for full functionality.

The backend's jobs are:

1. Accept and store telemetry pushes (metrics, logs, integrations) authenticated
   by a Bearer token.
2. (Optional) Serve a pending-commands queue that HA polls. Each command must be
   HMAC-signed so HA can verify it came from a legitimate backend, not a
   man-in-the-middle.
3. Accept command-result reports from HA after each command executes.

---

## 2. Required endpoints

All paths are under a configurable base URL (e.g. `https://monitor.example.com`).
Every request from HA carries:

```
Authorization: Bearer <api_key>
Content-Type: application/json
```

A missing or invalid Bearer token must return `401`. Any non-2xx response is
logged as a warning by HA but never crashes or degrades Home Assistant itself —
the component swallows backend errors by design.

---

### 2.1 `POST /api/v1/metrics`

Receives a batch of System Monitor sensor readings.

**Request body:**

```json
{
  "instance_id": "<opaque uuid4>",
  "timestamp": "<ISO-8601 UTC>",
  "metrics": {
    "cpu": [
      { "entity_id": "sensor.processor_use", "state": "12.5", "unit": "%" }
    ],
    "memory": [
      { "entity_id": "sensor.memory_use_percent", "state": "47.3", "unit": "%" }
    ],
    "disk": [
      { "entity_id": "sensor.disk_use_percent_home", "state": "61.0", "unit": "%" }
    ],
    "network": [
      { "entity_id": "sensor.network_in_eth0", "state": "1024", "unit": "kB/s" },
      { "entity_id": "sensor.network_out_eth0", "state": "256", "unit": "kB/s" }
    ]
  }
}
```

The four `metrics` keys (`cpu`, `memory`, `disk`, `network`) are always present;
individual arrays may be empty if no matching System Monitor entities are
installed.

**Response:** any 2xx (e.g. `200 OK` or `204 No Content`). Body is ignored.

**Auth:** Bearer token (see §3).

**Storage:** persist the payload keyed by `instance_id` and `timestamp`. A
time-series store (InfluxDB, TimescaleDB, a simple append table in SQLite) is
appropriate. See §4 for a minimal schema.

---

### 2.2 `POST /api/v1/logs`

Receives a batch of HA log lines. Only sent when the user has enabled log
forwarding (off by default) and there are new lines since the last push.

**Request body:**

```json
{
  "instance_id": "<opaque uuid4>",
  "timestamp": "<ISO-8601 UTC>",
  "lines": [
    "2026-07-28 10:00:01 WARNING homeassistant.core: ...",
    "2026-07-28 10:00:01 WARNING homeassistant.core: ..."
  ],
  "line_count": 2
}
```

`lines` contains pre-formatted log strings from HA's log buffer. The component
filters by a user-configured minimum severity (default: `WARNING`) before
batching.

**Response:** any 2xx. Body is ignored.

**Auth:** Bearer token.

**Storage:** append `lines` to a per-instance log store, keyed by `instance_id`
and `timestamp`.

---

### 2.3 `POST /api/v1/integrations`

Receives a snapshot of the configured HA integrations (names and counts, no
configuration values). Only sent when the user has enabled integration management
(off by default).

**Request body:**

```json
{
  "instance_id": "<opaque uuid4>",
  "timestamp": "<ISO-8601 UTC>",
  "integrations": [
    {
      "domain": "hue",
      "title": "Philips Hue",
      "state": "loaded",
      "entry_id": "<opaque entry id>"
    }
  ],
  "entry_count": 1
}
```

Each object in `integrations` represents one config entry. Fields are from the HA
`ConfigEntry` object; see `integration_manager.py` for the exact field set.

**Response:** any 2xx. Body is ignored.

**Auth:** Bearer token.

**Storage:** upsert the latest snapshot per `instance_id`; or append with
`timestamp` if you want history.

---

### 2.4 `GET /api/v1/commands` (command polling)

HA polls this endpoint when the user has enabled the commands category (off by
default). The backend returns a list of pending commands for the instance.

**Query parameter:** `instance_id=<uuid>` (the HA instance making the request).

**Response body on success (`200 OK`):**

```json
{
  "commands": [
    {
      "command_id": "<backend-assigned stable id>",
      "nonce": "<random, unique per command>",
      "signature": "<HMAC-SHA256 hex digest — see §3.2>",
      "command": "<command name>",
      "parameters": {}
    }
  ]
}
```

An empty queue returns `{"commands": []}`.

**IMPORTANT — HMAC signing is mandatory.** Every command object must be signed
(see §3.2). The component rejects any command whose signature fails verification
before executing it. An unsigned or bad-signature command is reported back as
`rejected` and never executed.

**Auth:** Bearer token.

After HA executes a command it reports the result (§2.5). The backend should
remove or mark the command as dispatched once it receives the result so it is not
redelivered.

---

### 2.5 `POST /api/v1/commands/results`

HA reports the outcome of each executed (or rejected) command.

**Request body:**

```json
{
  "instance_id": "<opaque uuid4>",
  "command_id": "<echoed from the command>",
  "nonce": "<echoed nonce>",
  "status": "success | rejected | unsupported | unknown | error",
  "output": { "...": "optional, command-specific" },
  "completed_at": "<ISO-8601 UTC>"
}
```

**Response:** any 2xx. HA will retry on non-2xx for triggered (mutating)
operations until the backend acknowledges. Fire-and-forget (read/metric) results
are not retried.

**Auth:** Bearer token.

**Storage:** update the command lifecycle record with the received status. A
`success` or terminal status means the command can be cleaned from the pending
queue. Retain the `command_id` / `nonce` pair in your nonce store for at least 30
days (see §4.3) to cover any redelivery window.

---

## 3. Authentication setup

### 3.1 Bearer token (`api_key`)

The Bearer token is how HA authenticates each outbound request to the backend.

**Generate:**

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

This produces a 43-character URL-safe random string. Use any length >= 32 bytes
of entropy; shorter tokens weaken the security guarantee.

**Provision on the backend:** store the token (hashed with bcrypt or scrypt is
best; plaintext is acceptable for a personal self-hosted instance) and validate
the `Authorization: Bearer <token>` header on every inbound request. Return `401`
on mismatch.

**Configure in HA:** when you add the ha-monitor integration via the UI config
flow, paste the token into the **API Key** field. The component stores it in the
config entry and sends it as `Authorization: Bearer <api_key>` on every push.

> One token per HA instance is the recommended pattern. Rotate by generating a
> new token, updating the backend, then updating the HA config entry (Settings →
> Integrations → HA Monitor → Reconfigure).

---

### 3.2 HMAC command-signing key (`command_signing_key`)

The signing key is separate from the Bearer token. Its purpose is **payload
authenticity for commands**: it proves that each command in the poll response was
generated by the backend that holds the shared secret, not injected by a
man-in-the-middle. Because commands can mutate real HA state (reload integrations,
change scan interval, etc.), HMAC verification is mandatory — the component
hard-rejects any command that does not pass signature verification.

**Separation of duties:** the Bearer token authenticates the *channel* (HA →
backend); the signing key authenticates *payloads* (backend → HA). A leak or
rotation of one does not affect the other.

**Generate:**

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

This produces 64 hex characters (256 bits of entropy). Store it securely (an
environment variable, a secrets manager, or a locked config file — not in source
control).

**How to sign a command (backend side):**

1. Build the canonical signed material as a UTF-8 JSON string with **keys sorted
   lexicographically at every level**, no insignificant whitespace, in this fixed
   top-level field order: `command_id`, then `nonce`, then `parameters` (omit
   `parameters` key if the command takes none).

2. Compute `HMAC-SHA256(key=command_signing_key, msg=canonical_bytes)`.

3. Hex-encode the digest and include it in the command object as `"signature"`.

Example in Python:

```python
import hashlib, hmac, json

def sign_command(signing_key: str, command_id: str, nonce: str, parameters: dict | None = None) -> str:
    payload: dict = {"command_id": command_id, "nonce": nonce}
    if parameters:
        # Sort keys at every level
        payload["parameters"] = json.loads(
            json.dumps(parameters, sort_keys=True, separators=(",", ":"))
        )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(signing_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
```

**Configure in HA:** the `command_signing_key` is entered in the HA config flow
alongside the API key. The component reads it from the config entry and uses it to
verify every inbound command signature with a constant-time comparison.

> **Note:** if you are only using the push-only endpoints (metrics, logs,
> integrations) and not enabling commands, you do not need to provision a signing
> key. Leave the commands category disabled in the HA config flow.

---

## 4. Storage requirements

### 4.1 Time-series payloads

Each metrics push is a point-in-time snapshot. Store it keyed by `(instance_id,
timestamp)`. A minimal SQLite schema:

```sql
CREATE TABLE metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id TEXT    NOT NULL,
    received_at TEXT    NOT NULL,  -- ISO-8601 UTC from the payload timestamp
    payload     TEXT    NOT NULL   -- raw JSON blob
);
CREATE INDEX idx_metrics_instance ON metrics(instance_id, received_at);
```

The same pattern applies to `logs` and `integrations` tables. For a
production deployment a time-series database (InfluxDB, TimescaleDB) or a
columnar store is more appropriate, but SQLite is sufficient for a personal
self-hosted instance.

### 4.2 Pending commands queue

Store commands you intend to deliver to an instance, with a lifecycle state:

```sql
CREATE TABLE commands (
    command_id  TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    nonce       TEXT NOT NULL UNIQUE,
    command     TEXT NOT NULL,
    parameters  TEXT,            -- JSON blob, NULL if none
    signature   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | delivered | acked | terminal
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX idx_commands_instance_status ON commands(instance_id, status);
```

`GET /api/v1/commands` returns all rows where `status = 'pending'` for the
querying instance. Transition to `acked` or a terminal state when a result report
arrives via `POST /api/v1/commands/results`.

### 4.3 Nonce store (replay prevention)

The component verifies that each command nonce has not been seen before.
**The backend must also track nonces** to prevent the backend itself from
accidentally redelivering an already-executed command with the same nonce (e.g.
after a crash or database restore).

Minimum requirements for the backend nonce store:

| Property | Requirement |
|---|---|
| **Key** | `(instance_id, nonce)` — unique pair |
| **Value** | Timestamp of first use |
| **Minimum TTL** | **30 days** from first use. A nonce must be remembered long enough to cover any plausible redelivery window, even if the HA instance was offline for weeks. |
| **Uniqueness** | The nonce must be globally unique per command. Generate with `secrets.token_urlsafe(16)` or equivalent (>=16 bytes entropy). |
| **Enforcement** | Reject a command generation request that would reuse an already-seen nonce. The nonce is assigned when the command is created, not when it is delivered. |

A simple implementation: add a `nonce_used_at` column to the `commands` table and
enforce the `UNIQUE` constraint on `nonce`. Rows must not be deleted within 30
days of `nonce_used_at`. For higher throughput a dedicated nonce table or a Redis
set with a 30-day TTL is appropriate.

---

## 5. Minimal acceptance test ("hello, metrics")

After your backend is running, follow these steps to confirm the component can
talk to it end-to-end.

### Step 1: configure the component

In Home Assistant: **Settings → Devices & Services → Add Integration** → search
for **HA Monitor**.

Fill in the config flow:

- **Backend URL:** `https://your-backend.example.com` (no trailing slash)
- **API Key:** the Bearer token you generated in §3.1

On the privacy toggles screen, enable at least **Metrics** (the simplest
category — no additional setup required).

Complete the flow. HA will create the config entry and start the coordinator.

### Step 2: watch the HA log

Open **Settings → System → Logs** (or `homeassistant.log`). Within 5 minutes
(one default scan interval) you should see a `DEBUG`-level line like:

```
async_push_data succeeded (HTTP 200) for instance <uuid>
```

If you see a `WARNING` line like `ha-monitor backend returned non-2xx status 401`
the Bearer token does not match. If you see a transport error (`aiohttp`
exception), check TLS and network reachability.

To force an immediate push without waiting for the interval, reload the
integration: **Settings → Devices & Services → HA Monitor → (three-dot menu) →
Reload**.

### Step 3: confirm receipt on the backend

Query your backend's metrics store for a row with the `instance_id` from the HA
config entry (visible in Settings → Devices & Services → HA Monitor → entry
detail). For example with SQLite:

```bash
sqlite3 /var/lib/ha-monitor/db.sqlite \
  "SELECT received_at, json_extract(payload, '$.metrics.cpu[0].state') AS cpu \
   FROM metrics ORDER BY received_at DESC LIMIT 3;"
```

A row with a CPU reading confirms the full push path is working.

---

## 6. Reference implementation note

A reference backend implementation is planned for the
[arvinsingla GitHub organisation](https://github.com/arvinsingla). It will ship
as a standalone service that implements every endpoint documented here and can be
run with a single `docker compose up` for personal self-hosting, or deployed to a
cloud provider for multi-instance use.

Until the reference implementation is published, the contract described in this
guide — plus the detailed design in `docs/command-polling-design.md` and
`docs/privacy-security-model.md` — is sufficient to build a conforming backend
in any language or framework.

---

## See also

- `docs/privacy-security-model.md` — threat model, instance anonymisation,
  scrubbing rules, and TLS requirements.
- `docs/command-polling-design.md` — adaptive polling interval, full command
  allowlist, HMAC canonicalisation, idempotency/lifecycle model, and result
  retention windows.
- `docs/api-contract.md` _(coming in PR #10)_ — machine-readable request/response
  schemas for all endpoints.
- `custom_components/ha_monitor/client.py` — canonical source of truth for the
  paths and headers the component sends.
