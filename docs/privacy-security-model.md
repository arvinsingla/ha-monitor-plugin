# Privacy & Security Model

> Status: design document — decisions made here constrain all future implementation.
> Update this file when a decision changes; the code must stay consistent with it.

## Core principle: one-directional, HA-initiated communication

The backend never dials into the Home Assistant host. There is no inbound channel —
no open ports, no WebSocket the backend can initiate, no callback URLs. Every
interaction is an outbound HTTPS request made by HA:

- **Metrics → push.** The `DataUpdateCoordinator` runs on a schedule and pushes
  the enabled telemetry categories to the backend.
- **Commands → pull.** On the same schedule, HA asks the backend "are there
  commands for me?" and executes only those on the constrained allowlist. Results
  are reported back outbound.

This means a firewall rule of "allow outbound 443, deny all inbound to HA host"
is sufficient for full functionality. The attack surface on the HA side is zero
inbound ports.

---

## Instance anonymization

**Goal:** the backend can distinguish one HA instance from another (for routing
commands, aggregating per-instance metrics) without being able to identify *who*
owns the instance.

**Mechanism — stable opaque identifier:**

1. On first config-flow setup, the integration generates a random UUID4 and
   stores it in the config entry as `instance_id`.
2. Every outbound payload includes `instance_id` and nothing else that identifies
   the host (no hostname, no external IP, no user account).
3. The UUID is not derived from any hardware identifier, MAC address, or
   user-supplied data — it is purely random and therefore unlinkable by
   construction.
4. If the user deletes and reinstalls the integration a new UUID is generated;
   continuity is deliberately broken so reinstalls are not re-linked.

**What is never sent:** hostname, LAN IP, WAN IP, HA version string (unless the
user explicitly opts in to the `enable_integrations` category, which includes
only integration names and counts — not versions or configuration values),
usernames, passwords, API tokens, entity IDs, area/device names, or any
free-text value that could carry PII.

---

## Log scrubbing and redaction rules

Logs emitted by the integration (via the standard `logging` module, picked up by
HA's log system) must never contain:

| Category | Examples | Rule |
|---|---|---|
| Secrets | `api_key`, bearer tokens, passwords | Never log config-entry secrets; log only `"[REDACTED]"` if a log line must reference a secret field |
| PII in payloads | Entity states, person names, location data | Log payload *shape* (key count, byte size) not values |
| Backend responses verbatim | May echo user data | Log status code and error code only; truncate body to 200 chars in DEBUG |
| Instance-linkable data | Hostname, WAN IP | Never log; if HA supplies these in context objects, discard them |

Implementation rule: before adding any `_LOGGER.*` call, ask "does this value
come from user config, entity state, or network I/O?" If yes, redact or omit.

**Scrubbing at the payload boundary (not just in logs):** the serializer that
builds the outbound JSON payload is the single gate. It must operate on an
allow-list of fields (not a deny-list of sensitive fields), so new HA attributes
cannot accidentally leak into payloads as the integration grows.

---

## Command allowlist and validation

Commands let the backend request an action on the HA instance (e.g. restart a
service, clear a log file). Because this is a privileged channel, it is locked
down by default and opt-in.

### Allowlist (exhaustive — nothing outside this list is ever executed)

| Command ID | Action | Parameters |
|---|---|---|
| `ping` | No-op health check, returns timestamp | none |
| `reload_integration` | Calls `async_reload_entry` for `ha_monitor` only | none |
| `set_scan_interval` | Updates `DEFAULT_SCAN_INTERVAL` in the config entry | `interval_seconds: int` (60–3600) |

All other command IDs are rejected with a logged warning and a `400 Unknown
command` response back to the backend. **The allowlist is hard-coded in source;
it cannot be extended by the backend at runtime.**

### Validation steps (in order, all must pass)

1. **Category gate.** `CONF_ENABLE_COMMANDS` must be `True`; otherwise all
   commands are silently dropped before any parsing.
2. **Payload schema.** The JSON body is validated against a strict schema
   (required fields: `command_id: str`, `nonce: str`; optional:
   `parameters: dict`). Any extra fields cause rejection.
3. **Nonce replay prevention.** Each command includes a backend-generated nonce.
   The integration keeps an in-memory LRU cache of the last 1 000 nonces seen;
   a repeated nonce is rejected. Cache is cleared on HA restart (acceptable —
   commands are low-frequency).
4. **Command-ID lookup.** Exact string match against the allowlist table above.
   No partial matching, no glob, no dynamic dispatch.
5. **Parameter validation.** Each allowlisted command defines its own parameter
   schema. `set_scan_interval` enforces `isinstance(interval_seconds, int)` and
   range `[60, 3600]`. `ping` and `reload_integration` reject any parameters.
6. **Execution in HA event loop.** All execution is `async`; no `subprocess`,
   `os.system`, or blocking calls. `reload_integration` calls the HA API, not
   shell commands.

### What the backend cannot do via commands

- Execute arbitrary shell commands.
- Read or write files on the HA host.
- Control any entity, device, or automation outside `ha_monitor` itself.
- Modify the command allowlist or disable validation.
- Bypass the `CONF_ENABLE_COMMANDS` gate.

---

## TLS and transport

- All outbound requests use `aiohttp` (HA's standard HTTP client); TLS
  verification is on by default and must not be disabled without an explicit
  user config option marked clearly as insecure.
- The `api_key` config-entry value is sent as a bearer token in the
  `Authorization` header, never in a query string or URL path.
- Certificate pinning is not implemented in v1; standard OS/HA trust store
  validation is considered sufficient for this threat model.

---

## Threat model summary

| Threat | Mitigation |
|---|---|
| Backend compromise → attacker controls commands | Allowlist + category gate; no shell access possible |
| Network MITM reads telemetry | TLS in transit; secrets never in payload |
| Telemetry re-identifies users | Opaque UUID + payload allow-list; no PII categories |
| Replay attack on commands | Nonce LRU cache |
| Log file leaks secrets | Redaction rules at log call-sites |
| Payload accidentally grows to include PII | Allow-list serializer (not deny-list) |

---

## Open questions (decide before implementation)

1. **Nonce persistence across restarts.** Current design: nonce cache is
   in-memory, cleared on restart. Risk: a nonce replayed after a restart would
   succeed. Mitigations: (a) short nonce TTL enforced server-side (e.g. 5 min),
   (b) persist nonce cache to HA storage. Decision needed before the command
   executor lands.

2. **`enable_integrations` payload shape.** Do we send integration names as
   strings, or hash them? Hashing prevents the backend from mapping names to
   known integrations, but also makes aggregation/analytics impossible. Decide
   before the integrations collector is written.

3. **Rate limiting on outbound push.** If HA is offline for a long time and
   comes back, does it send a burst of queued metrics or drop them? Current lean:
   drop (simplest, no storage needed). Confirm before the coordinator is
   implemented.
