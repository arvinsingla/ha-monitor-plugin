"""Pytest configuration: make the repo root importable.

Lets tests import the component as `custom_components.ha_monitor.*` without
installing it. `custom_components` resolves as a namespace package.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
