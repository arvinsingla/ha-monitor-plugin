"""Smoke tests for the ha-monitor skeleton.

Deliberately dependency-light: they import only the HA-free `const` module and
assert the scaffold's invariants. Their job is to prove the package imports and
that the privacy defaults are wired to the most-private setting.
"""

import json
from pathlib import Path

from custom_components.ha_monitor import const

MANIFEST = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "ha_monitor"
    / "manifest.json"
)


def test_domain_matches_manifest():
    """The const DOMAIN must match the manifest domain and directory name."""
    manifest = json.loads(MANIFEST.read_text())
    assert const.DOMAIN == "ha_monitor"
    assert manifest["domain"] == const.DOMAIN


def test_manifest_declares_config_flow_and_iot_class():
    """HACS/HA require these for a config-flow polling integration."""
    manifest = json.loads(MANIFEST.read_text())
    assert manifest["config_flow"] is True
    assert manifest["iot_class"] == "local_polling"
    assert manifest["version"]
    assert manifest["codeowners"]


def test_privacy_defaults_are_off():
    """Every data category must default to the most private setting (off)."""
    assert const.DEFAULT_ENABLE_METRICS is False
    assert const.DEFAULT_ENABLE_LOGS is False
    assert const.DEFAULT_ENABLE_INTEGRATIONS is False
    assert const.DEFAULT_ENABLE_COMMANDS is False
