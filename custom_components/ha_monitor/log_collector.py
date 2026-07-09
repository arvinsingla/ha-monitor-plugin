"""Log collection for the ha-monitor integration.

Reads HA log entries from the HA log file (resolved via hass.config.config_dir),
scrubs them per the privacy model, and returns a bounded batch ready for upload.

V1 privacy decision (from docs/privacy-security-model.md):
  Forwarded logs are kept intact. Enabling log forwarding presents a clear
  disclaimer that log data may contain sensitive information and the user opts
  in with that understanding; boundary scrubbing of forwarded logs is deferred
  to a later version.

Blocking I/O discipline:
  All file reads go through hass.async_add_executor_job — never blocking calls
  in an async context.

Queue discipline:
  A bounded deque tracks which byte offset has been forwarded so we only read
  new lines since the last push (tail-style). If the log file is rotated or
  truncated the collector resets to the beginning.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Maximum number of log lines returned per collection cycle.
# Keeps individual payloads bounded — avoids a burst that could exhaust memory
# or blow through backend rate limits after a long offline period.
MAX_LINES_PER_BATCH = 500

# Standard HA log filename (relative to config_dir).
_HA_LOG_FILENAME = "home-assistant.log"

# ---------------------------------------------------------------------------
# Log-level filtering
# ---------------------------------------------------------------------------

# Numeric severity for each standard log-level name.  Mirrors Python's
# logging module values so comparisons are straightforward.
_LEVEL_SEVERITY: dict[str, int] = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

# HA log-line header pattern.
# Example: "2026-07-09 12:00:00.123 WARNING (MainThread) [component] message"
# The level token is the third whitespace-delimited word on the line.
_HA_LOG_LEVEL_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"  # date + time
    r"(?:\.\d+)?"                              # optional sub-seconds
    r" ([A-Z]+) "                              # level token (captured group 1)
)


def _parse_level(line: str) -> str | None:
    """Return the level token from a HA log line, or None if not parseable.

    Only returns a value when the line matches the standard HA log-header
    format; continuation lines (stack traces, indented multi-line messages)
    do NOT match and return None.
    """
    m = _HA_LOG_LEVEL_RE.match(line)
    if m is None:
        return None
    token = m.group(1)
    # Validate the token is a known level name; discard spurious matches.
    if token not in _LEVEL_SEVERITY:
        return None
    return token


def _severity(level: str) -> int:
    """Return the numeric severity for a level name (default 0 if unknown)."""
    return _LEVEL_SEVERITY.get(level, 0)


def filter_lines_by_level(lines: list[str], min_level: str) -> list[str]:
    """Filter *lines* to those at or above *min_level*, keeping continuation lines.

    Algorithm:
    - Parse each line's level token using the HA log-header regex.
    - A line that matches a known level becomes the *current level*.
    - A line that does NOT match (continuation / stack-trace line) inherits
      the current level so it is kept or dropped along with its parent entry.
    - If a line doesn't match and there is no current level yet (e.g. file
      starts with an unparseable line), we keep it — "safe default" since we
      cannot determine its severity.

    Args:
        lines: Raw log lines (newlines already stripped).
        min_level: Minimum level name (e.g. "WARNING").  Must be in
            _LEVEL_SEVERITY; if it is not, all lines are kept.

    Returns:
        Filtered list preserving relative order.
    """
    threshold = _LEVEL_SEVERITY.get(min_level, 0)
    result: list[str] = []
    # None means we have not seen a parseable header yet.
    current_severity: int | None = None

    for line in lines:
        level_token = _parse_level(line)
        if level_token is not None:
            # Parsed header line — update current severity.
            current_severity = _severity(level_token)
            if current_severity >= threshold:
                result.append(line)
        else:
            # Continuation / unparseable line.
            if current_severity is None:
                # No preceding header — keep (cannot determine severity).
                result.append(line)
            elif current_severity >= threshold:
                result.append(line)
            # else: drop — it belongs to a filtered-out entry.

    return result


class LogCollector:
    """Tail-style log collector for the HA log file.

    Maintains the byte offset of the last-read position so each collection
    cycle returns only new lines.  If the file is truncated or rotated
    (detected via inode or shrinking size) the offset resets to 0 so we
    don't miss new content after rotation.

    Log-level filtering:
        Lines are filtered by *min_log_level* before being returned.  Only
        lines whose severity is >= the configured minimum are included.
        Continuation lines (stack traces / multi-line messages that have no
        level token) inherit the severity of the preceding parsed header line
        and are kept or dropped accordingly.  See ``filter_lines_by_level``
        for the full algorithm.
    """

    def __init__(self, hass: HomeAssistant, min_log_level: str = "WARNING") -> None:
        self._hass = hass
        self._min_log_level = min_log_level
        self._offset: int = 0
        self._last_inode: int | None = None
        self._log_path: Path | None = None

    def _resolve_log_path(self) -> Path:
        """Return the absolute path to home-assistant.log.

        Resolved once per instance; cached for subsequent calls.
        Uses hass.config.config_dir which is always available after HA starts.
        """
        if self._log_path is None:
            config_dir = getattr(self._hass.config, "config_dir", None) or ""
            self._log_path = Path(config_dir) / _HA_LOG_FILENAME
        return self._log_path

    def _read_new_lines(self) -> list[str]:
        """Read new log lines from the HA log file (blocking — run via executor).

        Returns up to MAX_LINES_PER_BATCH new lines since the last call.
        Resets the offset if the file has been rotated or truncated.
        """
        log_path = self._resolve_log_path()

        try:
            stat = os.stat(log_path)
        except OSError:
            _LOGGER.debug(
                "ha-monitor: log file not found at %s — skipping collection",
                log_path,
            )
            return []

        current_inode = stat.st_ino

        # Detect rotation (inode change) or truncation (file shrank).
        if current_inode != self._last_inode or stat.st_size < self._offset:
            _LOGGER.debug(
                "ha-monitor: log file rotated or truncated (inode %s→%s, "
                "size %s vs offset %s) — resetting offset",
                self._last_inode,
                current_inode,
                stat.st_size,
                self._offset,
            )
            self._offset = 0
            self._last_inode = current_inode

        if stat.st_size == self._offset:
            # No new data.
            return []

        lines: list[str] = []
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                fh.seek(self._offset)
                # Use readline() instead of the file iterator so fh.tell() is
                # always valid — Python's file iterator uses a read-ahead
                # buffer that disables tell() mid-iteration.
                while len(lines) < MAX_LINES_PER_BATCH:
                    line = fh.readline()
                    if not line:
                        break
                    lines.append(line.rstrip("\n"))
                self._offset = fh.tell()
        except OSError as exc:
            _LOGGER.debug(
                "ha-monitor: could not read log file %s: %s",
                log_path,
                exc,
            )
            return []

        return filter_lines_by_level(lines, self._min_log_level)

    async def async_collect(self) -> list[str]:
        """Return new log lines since the last call (async, executor-safe).

        All file I/O is dispatched via hass.async_add_executor_job so this
        coroutine is safe to await from the HA event loop.
        """
        lines: list[str] = await self._hass.async_add_executor_job(
            self._read_new_lines
        )
        return lines
