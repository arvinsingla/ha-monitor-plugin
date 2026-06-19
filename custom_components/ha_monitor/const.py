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

# Per-category privacy toggles. Each defaults to the most private setting (off).
CONF_ENABLE_METRICS = "enable_metrics"
CONF_ENABLE_LOGS = "enable_logs"
CONF_ENABLE_INTEGRATIONS = "enable_integrations"
CONF_ENABLE_COMMANDS = "enable_commands"

DEFAULT_ENABLE_METRICS = False
DEFAULT_ENABLE_LOGS = False
DEFAULT_ENABLE_INTEGRATIONS = False
DEFAULT_ENABLE_COMMANDS = False
