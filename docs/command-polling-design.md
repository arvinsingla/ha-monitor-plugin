# Command Polling & Allowlist Design

> Status: design — the five formerly-open decisions are now **settled** (see the
> resolved-decision callouts in each section); the alternatives are kept for the
> record. Sister document:
> [`privacy-security-model.md`](./privacy-security-model.md), which this doc
> extends for the command channel specifically.

## Scope

This document covers the **command-polling + allowlist** layer: how HA pulls
commands from the backend, validates them, executes only allowlisted operations,
guarantees they run at most once, and reports results — all while preserving the
[one-directional, HA-initiated boundary](./privacy-security-model.md#core-principle-one-directional-ha-initiated-communication).

This is the highest-risk surface in the whole design. Metrics flow *out* and a
leak is a privacy problem; commands flow *in* (as data, never as a connection)
and a mistake is a remote-control problem. The governing assumption throughout
is **the backend may be compromised**. Every choice below is judged by what a
malicious backend can and cannot make the HA host do.

Commands **mutate real state** — add-ons, integrations, automations, devices, and
entities — because that mutation is the product's reason to exist; a read-only
remote channel has little value. Safety therefore does **not** come from
forbidding mutation. It comes from the layered controls this doc specifies: every
mutating operation is on a hard-coded allowlist (explicit enum, exact-match, no
dynamic dispatch), strictly parameter-validated, authenticated with a mandatory
per-command HMAC, run at-most-once via persisted idempotency, and never
auto-retried when its outcome is uncertain. The threat model is satisfied by
*bounding* mutation, not by banning it.

The privacy-security-model already fixes three things this doc builds on and does
not relitigate: the `CONF_ENABLE_COMMANDS` category gate (default off), the
hard-coded allowlist principle, and the persisted nonce store for replay
protection. This doc expands those into a complete polling/validation/reporting
design and adds the pieces that document does not yet cover: the polling
interval, per-command parameter validation, the command lifecycle, and result
reporting.

---

## 1. Polling interval

**Problem.** Commands are pulled, so latency from "backend has a command" to "HA
runs it" is bounded by the poll interval. Too long and commands feel
unresponsive; too short and idle instances hammer the backend and waste the
event loop. The interval is also a privacy signal: every poll is an outbound
request whose mere timing leaks a coarse "this instance is alive" heartbeat to
the backend (and to anyone observing egress).

### Decision: adaptive interval within hard bounds (v1), sharing the existing coordinator's *schedule* but not its *call*

Reuse the existing `HaMonitorCoordinator` tick as the clock, but treat command
polling as a distinct concern with its own backoff state. Concretely:

- **Baseline** equals `DEFAULT_SCAN_INTERVAL` (300 s). Metrics push and command
  poll ride the same coordinator tick by default, so an idle, healthy instance
  makes one combined outbound request per cycle — fewer connections, one
  heartbeat cadence, nothing new to observe.
- **Speed-up on pending work.** When a poll returns one or more commands, the
  next poll is scheduled sooner (e.g. floor of **30 s**) and stays fast while the
  backend keeps handing back work — a command often implies a human is actively
  driving the instance from the backend UI and wants quick turnaround. After N
  consecutive *empty* polls, decay back to baseline.
- **Slow-down on errors.** On transport/5xx/auth errors, exponential backoff with
  jitter up to a ceiling (e.g. **3600 s**). This protects a struggling backend
  and a flapping network, and matches the "a down backend must never degrade HA"
  rule from `overview.md`.
- **Bounds and why.** Floor **30 s**: below this, an idle fleet's poll volume and
  the liveness-heartbeat resolution both get expensive for little UX gain.
  Ceiling **3600 s**: a command should never wait more than an hour even in deep
  backoff. Both bounds are constants, not backend-supplied — the backend must not
  be able to dictate how often HA calls it (see §6).

**What drives adaptation:** pending-command count (speed up) and error rate (slow
down). A user-configured "urgency" option (e.g. `responsive` floor 30 s vs.
`economical` floor 300 s) is a reasonable knob but is a *clamp on the local
bounds*, never a channel for the backend to influence cadence.

**Coordinator integration.** Keep a **single coordinator** but give command
polling its own interval state machine layered on top of the tick, rather than
spawning a second `DataUpdateCoordinator`. One coordinator keeps retry/error
handling consistent (an explicit goal in `overview.md`) and avoids two
independent timers drifting. The command poller is a collaborator the coordinator
calls each cycle, which decides — from its own backoff/speed-up state — whether
this tick should actually issue a command poll.

### Alternative A — fixed interval

Just poll every `DEFAULT_SCAN_INTERVAL`. Dead simple, trivially testable, fully
predictable egress. Cost: worst-case command latency equals the interval, and a
backend outage still costs a poll every cycle. Considered for v1 but **not
chosen** — with mutation being a first-class v1 capability (§2), the
speed-up-on-pending-work behaviour is worth having from the start so operator
actions feel responsive. The adaptive logic is still isolated behind one method
so it stays contained and testable.

### Alternative B — separate command coordinator

A second `DataUpdateCoordinator` dedicated to commands, free to run a much
tighter interval than metrics. More responsive, cleanly separated, but two timers
to reason about, double the idle connections, and two backoff states to keep from
fighting. Rejected as default for the consistency reason above.

> **Resolved decision 1 — adaptive interval within hard bounds for v1.** v1 ships
> the **adaptive** interval (speed up on pending work, back off on error) rather
> than a fixed interval, with the logic isolated behind one method. The hard local
> bounds stand: **floor 30 s, ceiling 3600 s**, both source constants the backend
> cannot influence. The empty-poll decay count N and the optional user-facing
> `urgency` clamp remain implementation-tuning details, not blockers. Rationale:
> mutation is a first-class v1 capability (§2), so quick turnaround on
> operator-driven actions is worth building from the start.

---

## 2. Command allowlist

**Problem.** A command is the backend asking HA to *do* something — and for
ha-monitor, "do something" includes **mutating** add-ons, integrations,
automations, devices, and entities, because that mutation is the product's value
(§Scope). The allowlist is the entire security boundary of the command channel:
anything not on it must be impossible to execute, and everything on it — including
the mutating operations — must be **explicitly enumerated, exact-matched,
parameter-validated, signed, idempotent, and replay-protected**. The allowlist is
what makes mutation safe; it is not a reason to avoid mutation.

### The allowlist (exhaustive — nothing outside it is ever executed)

Derived from the ha-monitor scope (system metrics, plus management of add-ons,
integrations, automations, devices, and entities, and log control). Each entry
states the *exact* allowed operation, its parameters, and — critically — what it
is **not** allowed to do. Entries are grouped reads-first then mutations; the
**Tier** column ties each command to the result-reporting tier in §5 (M = metric/
read, fire-and-forget; T = triggered operation, must be acked + queued +
persisted) and to the idempotency rules in §4.

#### Self-scoped and read-only

| Command ID | Tier | Exact allowed operation | Parameters | Explicitly NOT allowed |
|---|---|---|---|---|
| `ping` | M | No-op health check; returns a timestamp. | none | Anything else. Reaches no HA API. |
| `collect_now` | M | Trigger one immediate metrics collection + push cycle (the data the user already opted into). | none | Cannot change *what* is collected; cannot enable a disabled category; only re-runs the existing opted-in collection. |
| `set_scan_interval` | T | Update the config-entry scan interval. | `interval_seconds: int` in `[60, 3600]` | Cannot set values outside the range; cannot disable polling (no 0/null); cannot touch other config. |
| `reload_integration` | T | Call `async_reload_entry` for **`ha_monitor` only**. | none | Cannot reload, enable, or disable any *other* integration. The config-entry id is not a parameter — it is hard-pinned to this integration. |
| `list_addons` | M | Read-only: return installed Supervisor add-on slugs + states. Supervisor-only; no-op with a clear status where Supervisor is absent (native macOS / HA Core). | none | Read-only. Cannot start/stop/install/update/uninstall. |
| `list_integrations` | M | Read-only: return enabled integration names/counts — exactly the `enable_integrations` payload shape, no more. | none | No versions, no config values, no entity data. Read-only. |
| `list_automations` | M | Read-only: return automation entity ids + enabled/disabled state. | none | Read-only. No configuration body, no trace data. |
| `list_devices` | M | Read-only: return device registry ids + names/areas. | none | Read-only. No diagnostics, no per-entity values. |
| `list_entities` | M | Read-only: return entity ids + domains + current state for the opted-in scope. | none | Read-only. Subject to the same scrubbing/scope as the metrics path. |
| `set_log_capture` | T | Toggle the local log-capture/forwarding category on or off (equivalent to the user's `CONF_ENABLE_LOGS` toggle). | `enabled: bool` | Cannot read arbitrary files; cannot change scrub rules; cannot raise log level; only flips the same opt-in the user controls. |

#### Mutating operations (first-class v1 — the product's value)

Each is a **triggered operation** (Tier T): it requires a backend ACK, is held in
the §5 bounded queue, is persisted before the ACK, and is **never auto-retried**
on an uncertain outcome (§4). Every target is supplied as a **scalar id that is
validated against the live registry before use** — never a path, never free text,
never a dispatch name — and the operation set per category is a closed enum, not
"any Supervisor/registry call."

| Command ID | Tier | Exact allowed operation | Parameters | Explicitly NOT allowed |
|---|---|---|---|---|
| `addon_set_state` | T | Start / stop / restart one installed Supervisor add-on. | `slug: str` (must match an installed add-on), `action: enum {start, stop, restart}` | No install/uninstall/update (separate, blast-radius-heavier op below). No arbitrary slug — must already be installed. |
| `addon_update` | T | Update one installed add-on to the latest available version. | `slug: str` (installed), `confirm: true` | No version pinning to arbitrary strings; no downgrade; no install of new add-ons. |
| `integration_set_enabled` | T | Enable or disable one config entry by id. | `entry_id: str` (must exist), `enabled: bool` | Cannot target `ha_monitor` itself (use `reload_integration`); cannot delete an entry; cannot edit its options/secrets. |
| `automation_set_enabled` | T | Turn one automation on or off. | `entity_id: str` (must be an `automation.*` that exists), `enabled: bool` | Cannot create, delete, or edit automation logic; cannot trigger it. |
| `automation_trigger` | T | Fire one existing automation. | `entity_id: str` (existing `automation.*`) | Cannot pass an arbitrary action/script body; only triggers a registered automation. |
| `device_set_enabled` | T | Enable or disable one device by registry id. | `device_id: str` (must exist), `enabled: bool` | Cannot remove a device; cannot rename/reassign area; cannot touch its config entry's secrets. |
| `entity_call_service` | T | Invoke one **allowlisted** service on one existing entity (e.g. `turn_on`, `turn_off`, `toggle`). | `entity_id: str` (existing), `service: enum` (closed set of safe domains/services), `data: dict` (schema-validated per service) | Service is an enum, **not** free `domain.service`; no `homeassistant.*` escape hatches, no `shell_command.*`, no `python_script.*`, no service that writes files or runs code. `data` is validated against a per-service schema. |

The `service` enum for `entity_call_service` is itself a hard-coded closed set in
source (the same auditable-in-one-file stance as the command enum). Adding a
service to it is a code change and a review, never a runtime/backend decision.

**Deliberately excluded from v1** — these stay off the list because they are
destructive or escape the bounded-mutation model, not because mutation per se is
disallowed:

- **Add-on / integration / device *deletion* and add-on *install* of new slugs.**
  Irreversible or capability-expanding; out of scope until there is a strong,
  separately-reviewed case (and likely a user re-confirmation flow).
- **Editing integration options/secrets or automation/script bodies.** That is
  config authoring, a much larger and free-text-shaped surface; out of scope for
  v1. v1 mutates *state* (enabled/running/triggered/service-invoked), not
  *definitions*.
- **Generic `homeassistant.*` / `python_script.*` / `shell_command.*` services.**
  These are code-execution-equivalent and never enter the `entity_call_service`
  enum.

The guiding rule for what earns a spot: **a mutation ships when it is expressible
as a closed enum of operations over a registry-validated target with a
schema-validated scalar payload, and is bounded and observable.** What stays off
is the *unbounded* or *definition-authoring* or *code-executing* shape — not
mutation itself.

### Implementation: hard-coded enum, no server-side negotiation

The allowlist is a hard-coded mapping in source (command id → handler +
parameter schema). **The backend cannot add, remove, or alter entries at
runtime.** This is the same stance as the privacy-security-model and is the right
default: it makes "what can the backend make HA do?" answerable by reading one
file, with no trust placed in backend-supplied configuration.

- **Alternative — server-supplied list with local signature verification.** The
  backend sends the allowlist signed by a key pinned in the component. More
  flexible (new commands without a component release). Rejected for v1: it adds a
  signing-key lifecycle, and it shifts the boundary from "auditable in source" to
  "trust the signer" — a strictly larger trusted surface for a feature we don't
  need yet. Handlers still have to ship in the component regardless, so the
  flexibility is mostly illusory.
- **Alternative — user-configurable subset.** The hard-coded list is the
  *maximum*; the user opts into a subset (e.g. allow reads + add-on control, deny
  `entity_call_service`). This is attractive and composes well with the category
  gate, and is more compelling now that mutating operations ship in v1. It remains
  a **v2 refinement**, not a v1 blocker — v1 ships the whole list (reads **and**
  mutations) behind the single `CONF_ENABLE_COMMANDS` gate (default off), and a
  per-category opt-in is layered on later without changing the enum.

### Unrecognized commands: fail-safe drop and log

An id that is not an exact string match against the enum is **dropped, never
executed**, logged once at WARNING (id only, never the payload body — see the
scrubbing rules), and reported back to the backend as a terminal
`unsupported` result so it stops re-sending. No partial matching, no glob, no
prefix matching, no dynamic dispatch, no `getattr`-by-name. A malformed *batch*
(some valid, some not) processes the valid ones and drops the rest individually;
one bad command never poisons a whole poll.

> **Resolved decision 2 — mutation is a first-class v1 capability.** Mutating
> add-ons, integrations, automations, devices, and entities is **essential** and
> ships in v1; it is the product's reason to exist, not something deferred. Safety
> comes from the controls around mutation, not from withholding it: every mutating
> command is on the hard-coded enum above (exact-match, no dynamic dispatch),
> strictly parameter-validated against the live registry, signed with a mandatory
> HMAC (§3), persisted-then-acked and de-duplicated (§4), reported as a triggered
> operation that the backend must ack (§5), and never auto-retried when uncertain
> (§4). What stays out of v1 is only the *destructive* / *definition-authoring* /
> *code-executing* shape (deletion, secret/config editing, generic
> `homeassistant.*`/`python_script.*`/`shell_command.*`). `set_log_capture` is in
> scope for v1 (it only flips the user's own opt-in). The user-configurable subset
> stays a v2 refinement; v1 ships the full enum behind `CONF_ENABLE_COMMANDS`.

---

## 3. Per-command validation and auth

**Problem.** In a pull model the backend cannot *forge* a request — the request
originated from HA, over TLS, authenticated by HA's bearer token. So the classic
"is this caller who they claim to be?" question is already answered by the
transport. The real threat is different: **the legitimately-contacted backend (or
a MITM that broke TLS) returns a crafted command payload.** Allowlisting the id is
necessary but not sufficient — `set_scan_interval` with `interval_seconds:
-1` or `99999999` is an allowlisted command with a hostile parameter.

### Recommended: strict layered validation, every layer fail-closed

Validation runs in this fixed order; any failure drops the command (reported as
`rejected`) and short-circuits — no later layer runs:

1. **Category gate.** `CONF_ENABLE_COMMANDS` must be `True`, else the entire poll
   response is discarded before parsing. (From the privacy-security-model.)
2. **Envelope schema.** Strict schema on each command object: required
   `command_id: str`, `nonce: str`, `signature: str`; optional `parameters: dict`.
   **Unknown fields are a rejection, not ignored** — extra keys are how injected
   behavior sneaks in. Reject oversized payloads and oversized batches (cap command
   count per poll) before deep parsing, so a giant response can't exhaust memory.
3. **HMAC signature check (mandatory).** Recompute the HMAC over the canonicalized
   `command_id + nonce + parameters` with the `command_signing_key` and
   constant-time-compare it to `signature` (see below). A missing or invalid
   signature is a hard rejection; nothing unsigned ever reaches the later layers.
4. **Replay/nonce check.** Against the persisted nonce store (see §4 and
   privacy-security-model design decision 1).
5. **Allowlist lookup.** Exact-match the id to the enum (§2).
6. **Per-command parameter validation.** Each command owns a strict schema. This
   is the load-bearing layer for hostile parameters:
   - **Type checks** — `interval_seconds` must be `int` (reject `bool`, `float`,
     numeric strings; no coercion).
   - **Bounds checks** — clamp by *rejection*, not silent clamping:
     `interval_seconds` outside `[60, 3600]` is rejected, not snapped to a bound,
     so a hostile value is visible rather than quietly accepted.
   - **Enum/shape checks** — `set_log_capture.enabled` must be a real `bool`;
     `addon_set_state.action`, `entity_call_service.service`, etc. must be members
     of their closed source-defined enums (a non-member is a rejection, never a
     dynamic dispatch); commands that take no parameters reject any `parameters`
     key.
   - **Registry-validated targets, never free-text-to-action.** Mutating commands
     do take target ids (`slug`, `entry_id`, `entity_id`, `device_id`), but a
     target is only ever a **scalar id checked against the live HA registry**
     before use — an id that does not already exist is rejected. No parameter is
     ever a path, a shell fragment, a URL, a free-form `domain.service` string, or
     an automation/script body. Where a target is fixed (`reload_integration` can
     only ever target `ha_monitor`) it is hard-pinned in code, never passed in.
     The distinction: selecting an *existing* registry object by validated id is
     allowed; constructing a new action, target, or code path from a parameter is
     not.
7. **Execution in the event loop.** `async` only. No `subprocess`, `os.system`,
   `eval`, `exec`, or blocking calls; blocking work (if any handler ever needs it)
   goes through `hass.async_add_executor_job`. Handlers call typed HA APIs, never
   shell.

### Per-command HMAC: mandatory in v1

TLS already gives confidentiality and server-identity for the connection HA
opened. A per-command HMAC adds **payload authenticity**: proof each command came
from the backend that holds the shared secret, surviving a TLS-terminating proxy
or a misconfigured trust store. Because v1 mutates real state (§2), payload
authenticity is no longer "defense-in-depth nice-to-have" — it is a primary
control, and HMAC is **mandatory**.

- **Mechanism.** The backend signs each command object (canonicalized id + nonce +
  canonicalized parameters) and HA verifies the signature **immediately after the
  envelope parses and before the nonce, allowlist, and parameter layers** (step 3
  of the validation order above). An invalid or missing signature is a hard
  rejection (reported `rejected`); an unsigned command is never executed.
  Verification is pure-local and cheap (a constant-time HMAC compare).
- **Secret derivation — a separate `command_signing_key`.** v1 provisions a
  dedicated `command_signing_key`, distinct from the `api_key` HA authenticates
  *with*. Two reasons it beats reusing `api_key`: (1) **separation of duties** —
  the bearer token authenticates the *channel* (HA → backend) while the signing
  key authenticates *payloads* (backend → HA); a leak or rotation of one should
  not silently re-key the other. (2) **rotation independence** — the signing key
  can be rotated on its own cadence without forcing every HA instance to
  re-authenticate. The key is provisioned alongside `api_key` at pairing, so this
  adds a field, not a new exchange round-trip.
- **Canonicalization rule.** HA and the backend must hash the *same* bytes, so the
  signed material is canonicalized deterministically: JSON with **keys sorted
  lexicographically at every level**, UTF-8, no insignificant whitespace, and a
  fixed field order for the top-level tuple (`command_id`, then `nonce`, then the
  canonicalized `parameters` object). Numbers serialize in a single agreed form
  (integers only in command parameters, so no float-format ambiguity). Both sides
  implement this one rule; a mismatch fails closed as a bad signature.
- **Alternative — rely on TLS alone (rejected for v1).** Acceptable only for a
  read-only channel. With first-class mutation, a TLS-terminating proxy or
  misconfigured trust store must not be able to inject a state-changing command, so
  HMAC is required, not optional.

> **Resolved decision 3 — HMAC is mandatory for v1.** Per-command HMAC signing is
> **required**, not optional or off-by-default; an unsigned or bad-signature
> command is rejected before any other validation. Secret derivation uses a
> **separate `command_signing_key`** (not a reuse of `api_key`) for
> separation-of-duties and independent rotation, provisioned at pairing.
> Canonicalization is **lexicographic key ordering at every level** over a fixed
> top-level field order, so HA and the backend compute an identical digest. This
> pairs with decision 2: now that commands mutate state, payload authenticity is a
> primary control.

---

## 4. Idempotency and replay protection

**Problem.** A command must run **at most once**, even though the network can fail
at the worst moment: HA executes the command, then the "done" ACK back to the
backend is lost. The backend, never having seen the ACK, hands the same command
back on the next poll. Without dedup, it runs twice. For an idempotent read like
`reload_integration` that's merely wasteful; for the mutating commands that ship in
v1 (§2) — `addon_set_state`, `automation_trigger`, `entity_call_service`, and the
rest — a double execution is harmful (a restart twice, an automation fired twice).
At-most-once is therefore a correctness requirement, not a nicety.

### Recommended: both client-side dedup by command id AND a persisted lifecycle record

Two layers, because each covers a gap the other can't:

- **Backend idempotency key (the command id / nonce).** Every command carries a
  stable, backend-assigned id that is constant across re-deliveries of the *same*
  logical command. This is what lets HA recognize "I've seen this one."
- **Client-side persisted dedup.** HA records the outcome of each command id in HA
  storage (the same store backing the nonce check). On seeing a command whose id
  is already recorded `acked` (or terminal), HA **does not re-execute** — it just
  re-sends the stored result. This survives restarts, so a crash-then-redeliver
  can't sneak a second execution past an in-memory-only cache.

### Command lifecycle

```
            poll returns command
                    │
                    ▼
   ┌──────────┐  validate ok   ┌────────────┐  handler done   ┌──────────┐  ACK 2xx   ┌────────┐
   │ PENDING  ├───────────────►│ DISPATCHED ├────────────────►│ EXECUTED ├───────────►│ ACKED  │
   └────┬─────┘                └────────────┘                 └────┬─────┘            └────────┘
        │ validate fails                                           │ persisted with result
        ▼                                                          │ BEFORE the ACK is sent
   ┌──────────┐                                                    ▼
   │ REJECTED │                                            (ACK may fail/retry here)
   └──────────┘
```

The non-negotiable ordering rule: **persist `EXECUTED` (id + result) durably
*before* attempting the ACK.** The ACK is then a retriable, idempotent re-send of
already-stored state, not the thing that decides whether execution "counted."

**Crash between dispatch and ack — the dangerous window.** If HA dies after the
handler runs but before the result is persisted, on restart the command id is not
recorded, the backend redelivers, and HA executes again. We make this window as
small and as safe as possible:

- **Persist intent before mutating, for every mutating command.** Write a
  `DISPATCHED` marker for the command id *before* invoking a state-changing
  handler. On restart, a command id stuck at `DISPATCHED` with no `EXECUTED`
  result is treated as **uncertain**, and for a mutating command the default is the
  conservative one: it is **`unknown` — reported back as `unknown` and never
  auto-retried**, so the backend (and a human) decides, rather than HA silently
  re-running a mutation that may already have taken effect. This is the dangerous
  case precisely because mutation is first-class in v1 (§2): the operations that
  could be redelivered are real restarts, enable/disable flips, automation
  triggers, and service calls.
- **Read-only and idempotent-by-nature commands** (`ping`, `list_*`,
  `collect_now`, `reload_integration`, and the idempotent value-setters
  `set_scan_interval` / `set_log_capture`, where re-running just reasserts the same
  value) are safe to simply re-run, so for those the uncertain state can default to
  re-execute. The conservative `unknown`-no-retry path is reserved for the
  **non-idempotent triggered mutations** — the Tier T mutating operations from §2
  whose effect compounds if repeated (`addon_set_state` restart, `addon_update`,
  `automation_trigger`, `entity_call_service`, and the enable/disable toggles where
  the backend cannot be sure which side it ran).

This is the standard "persist intent → act → persist result" pattern; the only
ha-monitor-specific choice is defaulting uncertain *non-idempotent mutations* to
`unknown` + no-retry, consistent with the two-tier result model in §5 (these are
exactly the triggered operations that must be acked).

- **Alternative — server-side idempotency only.** Trust the backend to never
  redeliver an acked command. Rejected as the *sole* mechanism: it puts a
  correctness-critical invariant in the (possibly-compromised) backend, and a lost
  ACK genuinely looks identical to "never executed" from the backend's side, so it
  *must* redeliver — meaning HA-side dedup is unavoidable.
- **Alternative — client-side only, no backend key.** Works, but without a stable
  backend-assigned id HA can't reliably tell a redelivery from a brand-new command
  with similar contents. The backend id is cheap and removes the ambiguity.

> **Resolved decision 4 — uncertain state reports `unknown` and never auto-retries
> mutations.** On the uncertain (`DISPATCHED`, crash-before-result) state, a
> non-idempotent triggered mutation (§2) is reported back as **`unknown`** and is
> **not** auto-retried; a human/backend decides. Idempotent commands (reads and
> value-setters) may still default to re-execute. This is consistent with decision
> 2 (mutations are real and dangerous to repeat) and decision 5 (these same
> triggered operations are the acked, persisted, bounded-queue tier). Dedup/outcome
> retention is the **longer** of the §5 numbers — see resolved decision 5 for the
> concrete dedup-retention window vs. the shorter unsent-result TTL.

---

## 5. Result reporting

**Problem.** The backend needs to learn each command's outcome, but every report
is an outbound call that must not become a back-channel, must survive the backend
being briefly unreachable, and must not pile up unboundedly if the backend never
collects. Crucially, not all results carry the same weight: a state/metric report
is just telemetry, while the outcome of a *triggered mutation* (§2) is a fact the
backend must not lose. v1 therefore uses a **two-tier result model** rather than a
single reporting policy.

### Result payload

Per command, minimal and PII-free (the §3/privacy scrubbing applies to any
`output`):

```json
{
  "instance_id": "<opaque uuid>",
  "command_id": "<backend-assigned id>",
  "nonce": "<echoed nonce>",
  "status": "success | rejected | unsupported | unknown | error",
  "output": { "...": "optional, scrubbed, bounded size" },
  "completed_at": "<ISO-8601 UTC timestamp>"
}
```

`status` is a small fixed enum; `output` is optional, schema-bounded per command
(e.g. `list_integrations` returns the same names/counts the metrics path already
sends — nothing new leaks), size-capped, and run through the allow-list serializer
so a handler can't accidentally widen the payload.

### Two tiers: fire-and-forget metrics vs. acked triggered operations

Which tier a result belongs to is fixed by the command's **Tier** column in §2 —
it is not backend-selectable.

**Tier M — state / metric reports: fire-and-forget.** The outcomes of read/metric
commands (`ping`, `list_*`, `collect_now`, and the state-report shape generally)
are *telemetry*. They are reported best-effort, piggybacked onto the next outbound
poll/metrics push in a `results: [...]` array, with **no ack required and no
persistence**. If one is lost to a transient outage it is simply lost — metrics
are allowed to be lossy, the same drop-don't-burst stance the metrics path already
takes. This keeps the common, high-volume case cheap and adds no durable state.

**Tier T — triggered operations: must be acked, queued, persisted.** The outcomes
of the mutating commands from §2 (and the idempotent value-setters
`set_scan_interval` / `set_log_capture`, whose effect the backend still needs to
confirm) are *facts the backend must not lose*. For these:

- The result is **persisted before the ACK is attempted** (the §4 ordering rule),
  so the durable outcome record exists independent of whether the report lands.
- It is held in a **bounded queue** and **re-sent until the backend ACKs** (2xx on
  the report). The persisted record *is* the §4 dedup entry — this is what backs
  the at-most-once guarantee; without it, a lost ACK would allow a re-execution.
- An ack failure never blocks command execution or the event loop; it just leaves
  the result queued for the next attempt.

A `report_immediately` flag may still trigger a single dedicated outbound POST
right after a Tier-T operation (still HA-initiated, bounded, best-effort) so an
operator sees the outcome without waiting a full interval; otherwise Tier-T
results also piggyback the next poll. Either way they remain queued-until-acked.

### Bounds, TTLs, and retention windows (three distinct numbers)

- **Bounded queue (Tier T).** Cap the number of unacked triggered-operation
  results (e.g. a few hundred); on overflow, drop **oldest first** and log a count.
  Bounded storage, no unbounded growth, never let a dead backend degrade HA
  (privacy-security-model design decision 3). Tier M is never queued, so it cannot
  contribute to this growth.
- **Unsent-result TTL (Tier T).** An unacked result older than a max age (e.g.
  **7 days**) is dropped — a result that stale is no longer actionable.
- **Dedup-retention window (separate and longer).** The outcome record left behind
  for §4 dedup is retained **longer than the unsent-result TTL** (e.g. **30 days**)
  so that any plausible redelivery is still recognized as already-executed even
  after the result itself has been acked and the report aged out. These are
  deliberately **two different numbers**: results expire sooner than the dedup
  memory they leave behind.

- **Alternative — one policy for everything (ack all, or fire-and-forget all).**
  Acking metrics is needless durable state and queue pressure for data that is fine
  to lose; fire-and-forgetting mutations would lose outcomes across a transient
  outage and — fatally — can't back the §4 dedup guarantee, since dedup *needs* the
  persisted Tier-T outcome. The two-tier split is what reconciles both.
- **Alternative — always immediate, never batched.** Lowest latency; more
  connections and a finer-grained liveness signal to observers. Available as the
  per-command `report_immediately` opt-in above rather than the default.

> **Resolved decision 5 — two-tier result model.** State/metric reports (Tier M)
> are **fire-and-forget**: best-effort, piggybacked, no ack, no persistence,
> lossy-tolerant. Triggered operations (Tier T — the mutating commands of §2 plus
> the value-setters) **must be acked by the backend**, are held in a **bounded
> queue** (drop oldest, ~few hundred), **persisted before the ACK** (backing the §4
> dedup guarantee), and re-sent until acked. Three separate numbers: bounded-queue
> cap; **unsent-result TTL ~7 days**; **dedup-retention window ~30 days** (longer,
> so redeliveries stay recognized after the result ages out). This is the same set
> of operations that decision 4 marks no-auto-retry-on-uncertain — triggered
> operations are exactly the acked, persisted tier.

---

## 6. Preserving the one-directional boundary

The whole point: no choice above may give the backend a way to *initiate* contact
into the HA host, even indirectly through a crafted response. Restating each
decision against that test.

| Decision | How it preserves the boundary | Where it could threaten it (and the guard) |
|---|---|---|
| **Adaptive interval (§1)** | Cadence is decided *locally* from local state (pending count, error rate, user urgency). Every poll is HA-initiated. | A backend could try to drive HA into a tight loop by always returning commands. **Guard:** the floor is a hard local constant the backend cannot lower; speed-up decays after empty polls; nothing in the response sets the interval. |
| **Hard-coded allowlist incl. mutation (§2)** | The set of possible actions — reads *and* mutations — is fixed in source; the backend supplies only *which* allowlisted action and a registry-validated target id, never *what actions exist*. | Server-supplied lists (rejected for v1) would let the backend expand capability; a mutation could overreach. **Guard:** enum in source; closed per-category operation sets; targets validated against the live registry; no deletion/config-authoring/code-exec ops; unknown ids dropped and reported, never dispatched. |
| **Layered validation + mandatory HMAC (§3)** | Validation is entirely local and fail-closed; the mandatory HMAC only *rejects* unsigned/forged payloads — it never opens a channel. | A crafted in-range payload, or a forged mutation, is the residual risk. **Guard:** mandatory signature with a separate `command_signing_key`; params are scalars in fixed ranges; targets are registry-validated ids; no path/free-text-service/URL/shell ever taken from a parameter. |
| **Idempotency + lifecycle (§4)** | Dedup is HA-side and persisted; the backend's redelivery is just more outbound polling HA already does. | "Persist result then ACK" means a lost ACK triggers redelivery — that's *expected* outbound polling, not an inbound channel. Non-idempotent mutations default to `unknown` + no-retry on uncertainty so a redelivery can't force a second mutation. |
| **Two-tier result reporting (§5)** | Results are pushed *out* by HA — Tier-M metrics fire-and-forget, Tier-T triggered operations queued-until-acked; immediate flush is still an HA-initiated POST. | The backend never calls in to collect — it waits for HA's next outbound report. Only Tier-T results persist; bounded queue + TTL keep a silent backend from growing state on the host. |

**The invariant, stated once:** the backend is a passive HTTP endpoint HA talks
*to*. Nothing in a command response opens a socket, registers a callback, lowers a
poll floor, widens the allowlist, supplies an execution target, or forces a retry.
A firewall rule of "allow outbound 443, deny all inbound to the HA host" remains
sufficient for the entire command channel — exactly as it is for metrics.

---

## Summary table

| Surface | Approach (v1) | Key risk | Resolved decision |
|---|---|---|---|
| **Polling interval (§1)** | Single coordinator; **adaptive** interval (speed up on pending, back off on error) within hard local bounds 30 s–3600 s. | Backend driving a tight poll loop | RD-1: **adaptive within hard bounds for v1**; floor 30 s / ceiling 3600 s; `urgency` is an optional local clamp. |
| **Allowlist (§2)** | Hard-coded enum, reads **and** mutations. v1 ships the reads (`ping`, `collect_now`, `list_addons/integrations/automations/devices/entities`, `set_log_capture`, `set_scan_interval`, `reload_integration` self-only) **and** the mutations (`addon_set_state`, `addon_update`, `integration_set_enabled`, `automation_set_enabled`, `automation_trigger`, `device_set_enabled`, `entity_call_service`). Unknown → drop, log, report `unsupported`. | A mutation overreaching its blast radius | RD-2: **mutation is first-class in v1**, bounded by enum + registry-validated targets; only destructive/config-authoring/code-exec ops excluded; subset opt-in is v2. |
| **Validation & auth (§3)** | Strict ordered, fail-closed layers; per-command param type+bounds checks (reject, don't clamp); registry-validated targets. **Mandatory** per-command HMAC. | In-range hostile parameter; MITM-crafted / forged mutation | RD-3: **HMAC mandatory**; separate `command_signing_key`; lexicographic canonicalization. |
| **Idempotency (§4)** | Backend idempotency id + HA-side persisted dedup. Persist result *before* ACK. Uncertain non-idempotent mutations → `unknown` + no auto-retry. | Double execution after a lost ACK or a crash | RD-4: **uncertain mutations report `unknown`, never auto-retry**; dedup retention is the longer §5 window. |
| **Result reporting (§5)** | Minimal scrubbed payload; **two tiers** — Tier-M metrics fire-and-forget (no ack, no persistence); Tier-T triggered ops queued-until-acked, persisted, bounded queue (drop oldest) + TTL. | Unbounded state from a silent backend; PII in `output` | RD-5: **two-tier model**; queue cap ~few hundred; unsent-result TTL ~7 d; dedup-retention ~30 d (separate, longer). |
| **One-directional boundary (§6)** | Every choice is local-decision + outbound-only; backend stays a passive endpoint. | An indirect inbound vector via a crafted response | (cross-cutting — each guard noted in §6) |

---

## Relationship to the privacy-security-model

This document is consistent with and extends
[`privacy-security-model.md`](./privacy-security-model.md):

- **Inherits unchanged:** the `CONF_ENABLE_COMMANDS` category gate (default off),
  the hard-coded-allowlist principle, the persisted nonce store for replay
  protection, the allow-list serializer, and the TLS/bearer-token transport.
- **Extends:** that doc's three-row allowlist grows substantially here — reads
  across five categories **and** first-class mutating operations over add-ons,
  integrations, automations, devices, and entities (§2). The mutations are bounded
  by the enum + registry-validated targets + mandatory HMAC + persisted
  idempotency rather than by being withheld. This doc also adds the polling-interval
  design, the full per-command parameter-validation layer, the command lifecycle +
  dedup model, and the two-tier result-reporting/retention model — none of which the
  privacy-security-model covers.
- **New controls to fold back into the security model (now settled):** mandatory
  per-command HMAC with a separate `command_signing_key`, adaptive polling within
  hard bounds, first-class-but-bounded mutation, and the two-tier result model.
  These resolved decisions should be folded back into `privacy-security-model.md`
  so the two documents stay in sync, as that doc's header requires. (The
  user-configurable allowlist subset remains a v2 refinement.)
