# Command Polling & Allowlist Design

> Status: design proposal — recommendations and alternatives for human review.
> Nothing here is settled. Each section frames an open decision; the maintainer
> resolves them before code is written. Sister document:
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

### Recommended: adaptive interval within hard bounds, sharing the existing coordinator's *schedule* but not its *call*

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
backend outage still costs a poll every cycle. Good candidate for **v1** if
adaptive logic feels like premature complexity; adaptation is additive later.

### Alternative B — separate command coordinator

A second `DataUpdateCoordinator` dedicated to commands, free to run a much
tighter interval than metrics. More responsive, cleanly separated, but two timers
to reason about, double the idle connections, and two backoff states to keep from
fighting. Rejected as default for the consistency reason above.

> **Open decision 1.** Ship fixed (Alt A) for v1 and add adaptation later, or
> build adaptive from the start? Recommendation: **fixed for v1**, with the
> interval logic isolated behind one method so swapping in adaptation is a
> contained change. Also for review: the exact floor/ceiling (30 s / 3600 s), the
> empty-poll decay count N, and whether a user-facing `urgency` option is worth
> the config-flow surface in v1.

---

## 2. Command allowlist

**Problem.** A command is the backend asking HA to *do* something. The allowlist
is the entire security boundary of the command channel: anything not on it must
be impossible to execute, and everything on it must be narrow enough that even a
malicious backend can only do bounded, reversible, non-destructive things.

### The allowlist (exhaustive — nothing outside it is ever executed)

Derived from the ha-monitor scope (system metrics, add-on management, integration
management, log control). Each entry states the *exact* allowed operation, its
parameters, and — critically — what it is **not** allowed to do.

| Command ID | Exact allowed operation | Parameters | Explicitly NOT allowed |
|---|---|---|---|
| `ping` | No-op health check; returns a timestamp. | none | Anything else. Reaches no HA API. |
| `collect_now` | Trigger one immediate metrics collection + push cycle (the data the user already opted into). | none | Cannot change *what* is collected; cannot enable a disabled category; only re-runs the existing opted-in collection. |
| `set_scan_interval` | Update the config-entry scan interval. | `interval_seconds: int` in `[60, 3600]` | Cannot set values outside the range; cannot disable polling (no 0/null); cannot touch other config. |
| `reload_integration` | Call `async_reload_entry` for **`ha_monitor` only**. | none | Cannot reload, enable, or disable any *other* integration. The config-entry id is not a parameter — it is hard-pinned to this integration. |
| `list_addons` | Read-only: return installed Supervisor add-on slugs + states. Supervisor-only; no-op with a clear status where Supervisor is absent (native macOS / HA Core). | none | Read-only. Cannot start/stop/install/update/uninstall. |
| `list_integrations` | Read-only: return enabled integration names/counts — exactly the `enable_integrations` payload shape, no more. | none | No versions, no config values, no entity data. Read-only. |
| `set_log_capture` | Toggle the local log-capture/forwarding category on or off (equivalent to the user's `CONF_ENABLE_LOGS` toggle). | `enabled: bool` | Cannot read arbitrary files; cannot change scrub rules; cannot raise log level; only flips the same opt-in the user controls. |

**Deliberately excluded from v1**, even though the scope mentions them, because
they are state-changing and the blast radius of a poisoned command is too large
to accept before the channel has lived in production:

- **Add-on lifecycle** (start/stop/update/install). High blast radius, Supervisor
  privilege, irreversible (an update can't be cleanly rolled back). `list_addons`
  ships; mutation is deferred behind a separate, explicitly-reviewed decision.
- **Enable/disable arbitrary config entries** (`async_set_disabled_by` on others).
  Lets the backend turn off security/notification integrations — a sabotage
  vector. Out of scope until there is a strong, separately-reviewed case.

The guiding rule for what earns a spot: **read-only and self-scoped commands are
cheap to allow; anything that mutates state outside `ha_monitor` is guilty until
proven necessary.** Every mutating command must be reversible, bounded, and
non-destructive, or it stays off the list.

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
  *maximum*; the user opts into a subset (e.g. allow reads, deny `set_*`). This is
  attractive and composes well with the category gate. Recommended as a **v2
  refinement**, not a v1 blocker — v1 ships the whole list behind the single
  `CONF_ENABLE_COMMANDS` gate.

### Unrecognized commands: fail-safe drop and log

An id that is not an exact string match against the enum is **dropped, never
executed**, logged once at WARNING (id only, never the payload body — see the
scrubbing rules), and reported back to the backend as a terminal
`unsupported` result so it stops re-sending. No partial matching, no glob, no
prefix matching, no dynamic dispatch, no `getattr`-by-name. A malformed *batch*
(some valid, some not) processes the valid ones and drops the rest individually;
one bad command never poisons a whole poll.

> **Open decision 2.** Confirm the v1 allowlist membership above — specifically
> that all add-on/integration *mutation* is deferred and only reads ship. Also
> for review: is `set_log_capture` in scope for v1 or does log control wait for
> the log-forwarding feature itself to land? And: ship the user-configurable
> subset (Alt) in v1 or defer to v2?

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
   `command_id: str`, `nonce: str`; optional `parameters: dict`. **Unknown
   fields are a rejection, not ignored** — extra keys are how injected behavior
   sneaks in. Reject oversized payloads and oversized batches (cap command count
   per poll) before deep parsing, so a giant response can't exhaust memory.
3. **Replay/nonce check.** Against the persisted nonce store (see §4 and
   privacy-security-model design decision 1).
4. **Allowlist lookup.** Exact-match the id to the enum (§2).
5. **Per-command parameter validation.** Each command owns a strict schema. This
   is the load-bearing layer for hostile parameters:
   - **Type checks** — `interval_seconds` must be `int` (reject `bool`, `float`,
     numeric strings; no coercion).
   - **Bounds checks** — clamp by *rejection*, not silent clamping:
     `interval_seconds` outside `[60, 3600]` is rejected, not snapped to a bound,
     so a hostile value is visible rather than quietly accepted.
   - **Enum/shape checks** — `set_log_capture.enabled` must be a real `bool`;
     commands that take no parameters reject any `parameters` key.
   - **No free-text-to-action** — no parameter is ever a path, an entity id, a
     config-entry id, a shell fragment, or a URL. The handlers take scalars
     within fixed ranges; targets are hard-pinned in code (`reload_integration`
     can only ever target `ha_monitor`), never passed in.
6. **Execution in the event loop.** `async` only. No `subprocess`, `os.system`,
   `eval`, `exec`, or blocking calls; blocking work (if any handler ever needs it)
   goes through `hass.async_add_executor_job`. Handlers call typed HA APIs, never
   shell.

### Per-command HMAC / short-lived token: recommended, optional, additive

TLS already gives confidentiality and server-identity for the connection HA
opened. A per-command HMAC adds **payload authenticity**: proof each command came
from the backend that holds the shared secret, surviving a TLS-terminating proxy
or a misconfigured trust store.

- **Recommended:** support an **optional** HMAC. The backend signs each command
  object (id + nonce + canonicalized parameters) with a secret derived from /
  paired with the existing `api_key`; HA verifies before validation layer 4. The
  secret is already shared (it is what HA authenticates *with*), so this adds no
  new key exchange — it just uses the secret in both directions. Verification is
  pure-local and cheap. Make it optional so v1 can ship without it and turn it on
  once the backend supports signing.
- **Why optional, not mandatory, in v1:** the allowlist + strict parameter
  validation already bound the damage of a crafted payload to "an in-range
  scan-interval change or a self-reload." HMAC raises the bar against MITM but is
  not what stands between a compromised backend and the host — the allowlist is.
  It is defense-in-depth, sequenced after the cheaper, higher-leverage controls.
- **Alternative — rely on TLS alone.** Simplest; acceptable for the stated threat
  model (the privacy-security-model already deems standard trust-store TLS
  sufficient and defers cert pinning). HMAC is the natural first hardening step if
  that judgment tightens.

> **Open decision 3.** Mandatory, optional, or omitted HMAC for v1? Recommendation:
> **optional, off by default**, enabled when the backend supports signing. If
> adopted, decide secret derivation (reuse `api_key` vs. a separate
> `command_signing_key`) and the canonicalization rule for parameters (stable key
> ordering so HA and backend compute the same digest).

---

## 4. Idempotency and replay protection

**Problem.** A command must run **at most once**, even though the network can fail
at the worst moment: HA executes the command, then the "done" ACK back to the
backend is lost. The backend, never having seen the ACK, hands the same command
back on the next poll. Without dedup, it runs twice. For `reload_integration`
that's merely wasteful; for any future mutating command it could be harmful.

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

- **Persist intent before mutating, for any mutating command.** Write a
  `DISPATCHED` marker for the command id *before* invoking a state-changing
  handler. On restart, a command id stuck at `DISPATCHED` with no `EXECUTED`
  result is treated as **uncertain**: it is **not** re-executed by default;
  instead it is reported back as `unknown`/`incomplete` so the backend (and a
  human) decides, rather than HA silently retrying a mutation.
- **Read-only and idempotent-by-nature commands** (`ping`, `list_*`,
  `collect_now`, `reload_integration`) are safe to simply re-run, so for those the
  uncertain state can default to re-execute. The conservative `unknown`-report
  path is reserved for genuinely mutating commands.

This is the standard "persist intent → act → persist result" pattern; the only
ha-monitor-specific choice is defaulting uncertain *mutations* to no-retry.

- **Alternative — server-side idempotency only.** Trust the backend to never
  redeliver an acked command. Rejected as the *sole* mechanism: it puts a
  correctness-critical invariant in the (possibly-compromised) backend, and a lost
  ACK genuinely looks identical to "never executed" from the backend's side, so it
  *must* redeliver — meaning HA-side dedup is unavoidable.
- **Alternative — client-side only, no backend key.** Works, but without a stable
  backend-assigned id HA can't reliably tell a redelivery from a brand-new command
  with similar contents. The backend id is cheap and removes the ambiguity.

> **Open decision 4.** Confirm the default for the uncertain (`DISPATCHED`,
> crash-before-result) state: **report `unknown` and do not retry mutations**
> (recommended, conservative) vs. auto-retry idempotent ones only vs. always
> auto-retry. Also: retention of the dedup/outcome store — how long do we keep
> command-id outcomes before pruning (long enough that any plausible redelivery is
> still recognized; see §5)?

---

## 5. Result reporting

**Problem.** The backend needs to learn each command's outcome, but every report
is an outbound call that must not become a back-channel, must survive the backend
being briefly unreachable, and must not pile up unboundedly if the backend never
collects.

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

### Recommended: batch results onto the next poll, with an immediate-flush option

- **Default: piggyback.** Results ride the *next* outbound command poll (or
  metrics push) in a `results: [...]` array. No extra connections, no extra
  heartbeat cadence, and it reuses the one authenticated channel — best for the
  privacy/egress posture. The cost is up to one interval of reporting latency,
  which is fine for an async command channel.
- **Optional immediate flush.** For a `responsive`-urgency instance or a command
  flagged `report_immediately`, do a single dedicated POST right after execution.
  Still HA-initiated and outbound; it just doesn't wait for the next tick. Bounded
  and best-effort so a slow backend can't stall the loop.

### Retention / expiry for uncollected results

Results live in the same persisted store as the dedup record (they *are* the
`EXECUTED`/`ACKED` outcome from §4). Retention rules:

- A result is held until the backend ACKs receipt (2xx on the report), then marked
  `ACKED`; the outcome record is **retained beyond that** purely for dedup, long
  enough to recognize any plausible redelivery, then pruned.
- **Bounded queue.** Cap the number of unsent results (e.g. a few hundred); on
  overflow, drop **oldest first** and log a count. This mirrors the
  drop-don't-burst stance for metrics (privacy-security-model design decision 3):
  bounded storage, no unbounded growth, never let a dead backend degrade HA.
- **TTL.** Unsent results older than a max age (e.g. 7 days) are dropped — a result
  that stale is no longer actionable, and the dedup window is what actually needs
  to outlive it.

- **Alternative — fire-and-forget, no persistence.** Report once, never retry,
  never store. Simplest and lowest-storage, but loses results across a transient
  backend outage and — fatally — can't back the §4 dedup guarantee, since dedup
  *needs* the persisted outcome. Rejected for that reason.
- **Alternative — always immediate, never batched.** Lowest latency; more
  connections and a finer-grained liveness signal to observers. Available as the
  per-command/urgency opt-in above rather than the default.

> **Open decision 5.** Confirm batch-by-default with optional immediate flush (vs.
> always-immediate). Also for review: the bounded-queue cap, the unsent-result
> TTL, and the dedup-retention window — and whether dedup retention and result TTL
> should be two separate numbers (recommended: yes — results expire sooner than the
> dedup memory they leave behind).

---

## 6. Preserving the one-directional boundary

The whole point: no choice above may give the backend a way to *initiate* contact
into the HA host, even indirectly through a crafted response. Restating each
decision against that test.

| Decision | How it preserves the boundary | Where it could threaten it (and the guard) |
|---|---|---|
| **Adaptive interval (§1)** | Cadence is decided *locally* from local state (pending count, error rate, user urgency). Every poll is HA-initiated. | A backend could try to drive HA into a tight loop by always returning commands. **Guard:** the floor is a hard local constant the backend cannot lower; speed-up decays after empty polls; nothing in the response sets the interval. |
| **Hard-coded allowlist (§2)** | The set of possible actions is fixed in source; the backend supplies only *which* allowlisted action, never *what actions exist*. | Server-supplied lists (rejected for v1) would let the backend expand capability. **Guard:** enum in source; unknown ids dropped and reported, never dispatched. |
| **Layered validation + optional HMAC (§3)** | Validation is entirely local and fail-closed; HMAC (if on) only *rejects* unauthenticated payloads — it never opens a channel. | A crafted in-range payload is the residual risk. **Guard:** params are scalars in fixed ranges; targets hard-pinned in code; no path/id/URL/shell ever taken from a parameter. |
| **Idempotency + lifecycle (§4)** | Dedup is HA-side and persisted; the backend's redelivery is just more outbound polling HA already does. | "Persist result then ACK" means a lost ACK triggers redelivery — that's *expected* outbound polling, not an inbound channel. Mutations default to no-retry on uncertainty so a redelivery can't force a second mutation. |
| **Result reporting (§5)** | Results are pushed *out* by HA, batched onto polls HA already makes; immediate flush is still an HA-initiated POST. | The backend never calls in to collect — it waits for HA's next outbound report. Bounded queue + TTL keep a silent backend from growing state on the host. |

**The invariant, stated once:** the backend is a passive HTTP endpoint HA talks
*to*. Nothing in a command response opens a socket, registers a callback, lowers a
poll floor, widens the allowlist, supplies an execution target, or forces a retry.
A firewall rule of "allow outbound 443, deny all inbound to the HA host" remains
sufficient for the entire command channel — exactly as it is for metrics.

---

## Summary table

| Surface | Recommended approach | Key risk | Open decision |
|---|---|---|---|
| **Polling interval (§1)** | Single coordinator; adaptive interval (speed up on pending, back off on error) within hard local bounds 30 s–3600 s. Fixed-interval acceptable for v1. | Backend driving a tight poll loop | OD-1: fixed-for-v1 vs. adaptive-from-start; floor/ceiling; expose `urgency`? |
| **Allowlist (§2)** | Hard-coded enum. v1 ships `ping`, `collect_now`, `set_scan_interval`, `reload_integration` (self only), `list_addons`, `list_integrations`, `set_log_capture`. All add-on/integration *mutation* deferred. Unknown → drop, log, report `unsupported`. | A mutating command with too-large blast radius | OD-2: confirm membership; `set_log_capture` in v1?; user-selectable subset in v1 or v2? |
| **Validation & auth (§3)** | Strict ordered, fail-closed layers; per-command param type+bounds checks (reject, don't clamp); targets hard-pinned. Optional per-command HMAC over shared secret, off by default. | In-range hostile parameter; MITM-crafted payload | OD-3: HMAC mandatory/optional/omitted; secret derivation; param canonicalization |
| **Idempotency (§4)** | Backend idempotency id + HA-side persisted dedup. Persist result *before* ACK. Uncertain mutations default to no-retry + report `unknown`. | Double execution after a lost ACK or a crash | OD-4: uncertain-state default (no-retry mutations); dedup retention window |
| **Result reporting (§5)** | Minimal scrubbed payload; batched onto next poll by default; optional immediate flush; bounded queue (drop oldest) + TTL. | Unbounded state from a silent backend; PII in `output` | OD-5: batch vs. always-immediate; queue cap; result TTL vs. dedup retention |
| **One-directional boundary (§6)** | Every choice is local-decision + outbound-only; backend stays a passive endpoint. | An indirect inbound vector via a crafted response | (cross-cutting — each guard noted in §6) |

---

## Relationship to the privacy-security-model

This document is consistent with and extends
[`privacy-security-model.md`](./privacy-security-model.md):

- **Inherits unchanged:** the `CONF_ENABLE_COMMANDS` category gate (default off),
  the hard-coded-allowlist principle, the persisted nonce store for replay
  protection, the allow-list serializer, and the TLS/bearer-token transport.
- **Extends:** that doc's three-row allowlist grows to seven entries here, all
  still read-only or self-scoped; this doc adds the polling-interval design, the
  full per-command parameter-validation layer, the command lifecycle + dedup
  model, and the result-reporting/retention model — none of which the
  privacy-security-model covers.
- **Proposes for review (not yet in the security model):** optional per-command
  HMAC, adaptive polling, and the user-configurable allowlist subset. If accepted,
  fold the resolved decisions back into `privacy-security-model.md` so the two
  documents stay in sync, as that doc's header requires.
