"""Constants for the ha-monitor integration.

Kept dependency-free (no Home Assistant imports) so it can be imported in unit
tests without a full HA install.
"""

# The integration domain. Must match the directory name and manifest `domain`.
DOMAIN = "ha_monitor"

# Human-readable name, used in the config flow UI and logs.
NAME = "HA Monitor"

# Default outbound poll interval (seconds) for the DataUpdateCoordinator.
# All polling is HA-initiated and outbound; see overview.md for the security model.
DEFAULT_SCAN_INTERVAL = 300

# Config-entry keys.
CONF_BACKEND_URL = "backend_url"
CONF_API_KEY = "api_key"
CONF_INSTANCE_ID = "instance_id"

# Per-command HMAC signing secret, provisioned at pairing alongside api_key.
# Distinct from api_key (which authenticates the HA->backend channel): this key
# authenticates command *payloads* the backend hands back, for separation of
# duties and independent rotation. See command-polling-design.md §3 (RD-3).
CONF_COMMAND_SIGNING_KEY = "command_signing_key"

# Per-category privacy toggles. Each defaults to the most private setting (off).
CONF_ENABLE_METRICS = "enable_metrics"
CONF_ENABLE_LOGS = "enable_logs"
CONF_ENABLE_INTEGRATIONS = "enable_integrations"
CONF_ENABLE_COMMANDS = "enable_commands"

DEFAULT_ENABLE_METRICS = False
DEFAULT_ENABLE_LOGS = False
DEFAULT_ENABLE_INTEGRATIONS = False
DEFAULT_ENABLE_COMMANDS = False

# Minimum log level for forwarded log lines.
# Only lines at or above this severity are forwarded; lower-severity lines are
# dropped before batching.  Continuation lines (stack traces etc.) inherit the
# level of the preceding parsed line and are kept/dropped accordingly.
#
# Standard level names match Python's logging module: DEBUG, INFO, WARNING,
# ERROR, CRITICAL.  HA uses the same names in its log output.
CONF_LOG_LEVEL = "log_level"
DEFAULT_LOG_LEVEL = "WARNING"

# Coordinator data keys — used as keys in the dict returned by _async_update_data.
KEY_INTEGRATIONS = "integrations"
KEY_COMMANDS = "commands"

# ---------------------------------------------------------------------------
# Command channel (command-polling-design.md).
# ---------------------------------------------------------------------------

# Hard-coded command allowlist (exact-match, no dynamic dispatch). The backend
# supplies only *which* allowlisted command to run — never *what commands
# exist*. Anything not in this frozenset is dropped, logged, and never queued.
# Derived from command-polling-design.md §2 (reads + first-class mutations).
# NOTE: this slice validates and queues only; no command is executed here.
COMMAND_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Self-scoped / read-only (Tier M unless noted).
        "ping",
        "collect_now",
        "set_scan_interval",  # Tier T
        "reload_integration",  # Tier T, hard-pinned to ha_monitor only
        "list_addons",
        "list_integrations",
        "list_automations",
        "list_devices",
        "list_entities",
        "set_log_capture",  # Tier T
        # Mutating operations (all Tier T).
        "addon_set_state",
        "addon_update",
        "integration_set_enabled",
        "automation_set_enabled",
        "automation_trigger",
        "device_set_enabled",
        "entity_call_service",
    }
)

# Cap on commands accepted from a single poll response, applied before deep
# parsing so an oversized batch cannot exhaust memory (design §3, step 2).
MAX_COMMANDS_PER_POLL = 100

# Bounded in-memory queue of validated-but-unexecuted commands. On overflow the
# oldest entry is dropped (deque maxlen) — a silent/backed-up execution stage
# must never grow HA state unboundedly (design §5).
MAX_COMMAND_QUEUE = 256

# Bound on retained nonces for the in-process replay check (design §4).
MAX_SEEN_NONCES = 4096

# Ordered list of standard log levels (ascending severity).
LOG_LEVEL_OPTIONS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
