# ha-monitor-plugin

A privacy-focused [Home Assistant](https://www.home-assistant.io/) custom
component (`ha_monitor`). It runs inside a Home Assistant instance as an
in-instance agent: it collects telemetry and forwards it to a SaaS backend over
an authenticated, encrypted channel.

## Security model: one-directional, HA-initiated communication

**The backend never communicates directly with the Home Assistant server.** There
is no inbound channel into the HA host — no open ports, no WebSocket the backend
can dial, no callbacks. Every interaction is initiated *outbound* by HA over
HTTPS:

- **Metrics → push.** HA pushes anonymized metrics/logs out to the backend on a
  schedule.
- **Commands → pull.** HA periodically asks the backend "are there commands for
  me to run?", executes any from a constrained allowlist, and reports results
  back — again, outbound.

Privacy is a first-class constraint: data minimization, opt-in per data category
(every category defaults to **off**), anonymized instance identifiers, no secrets
or PII in logs/payloads, and TLS in transit.

> **Status:** early scaffold. This is the Priority-1 HACS-compatible skeleton —
> setup/teardown wiring and tests only. The config flow, `DataUpdateCoordinator`,
> and async SaaS client land in later work.

## Installation

### HACS (custom repository)

1. In HACS → Integrations → ⋮ → **Custom repositories**, add
   `https://github.com/arvinsingla/ha-monitor-plugin` as an **Integration**.
2. Install **HA Monitor**, then restart Home Assistant.
3. Settings → Devices & Services → **Add Integration** → **HA Monitor**.

### Manual

Copy `custom_components/ha_monitor/` into your Home Assistant
`config/custom_components/` directory and restart.

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements_test.txt
pytest
```

Async discipline (enforced from day one): anything touching the network uses
aiohttp + `await`; anything blocking (files, `psutil`, subprocess, sync libs)
goes through `hass.async_add_executor_job(...)`. Never `time.sleep`, never sync
`requests`, no heavy imports at module top level.
