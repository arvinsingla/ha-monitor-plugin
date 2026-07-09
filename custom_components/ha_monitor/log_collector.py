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


class LogCollector:
    """Tail-style log collector for the HA log file.

    Maintains the byte offset of the last-read position so each collection
    cycle returns only new lines.  If the file is truncated or rotated
    (detected via inode or shrinking size) the offset resets to 0 so we
    don't miss new content after rotation.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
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

        return lines

    async def async_collect(self) -> list[str]:
        """Return new log lines since the last call (async, executor-safe).

        All file I/O is dispatched via hass.async_add_executor_job so this
        coroutine is safe to await from the HA event loop.
        """
        lines: list[str] = await self._hass.async_add_executor_job(
            self._read_new_lines
        )
        return lines
