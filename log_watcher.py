"""Background Antigravity language_server log watcher."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger("antigravity_net_guard.log_watcher")

DEFAULT_ERROR_PATTERNS: dict[str, list[str]] = {
    "geo_blocked": [
        "User location is not supported",
        "Your location is not eligible",
        "Detected location: IR",
        "Detected location: CN",
        "Detected location: HK",
        "Detected location: RU",
        "location is not supported",
        "region is not supported",
    ],
    "fatal_error": [
        "Agent terminated due to error",
        "agent executor error:",
    ],
    "timeout": [
        "unexpected EOF",
        "context deadline exceeded",
        "connection reset by peer",
        "connection reset",
        "i/o timeout",
        "TLS handshake timeout",
    ],
}

DEFAULT_IGNORE_SUBSTRINGS: list[str] = [
    "play.googleapis.com/log",
    "recordTrajectoryAnalytics",
    "listExperiments",
    "pollSignalingMessages",
    "mesh_routing.go",
]


def find_latest_log_file(log_dirs: list[str | Path]) -> Path | None:
    """Recursively find the most recently modified *language_server*.log across `log_dirs`."""
    latest_path: Path | None = None
    latest_mtime = -1.0

    for raw_dir in log_dirs:
        if not raw_dir:
            continue
        root = Path(os.path.expandvars(str(raw_dir)))
        if not root.is_dir():
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for fname in filenames:
                    lower = fname.lower()
                    if "language_server" in lower and lower.endswith(".log"):
                        full = Path(dirpath) / fname
                        try:
                            mtime = full.stat().st_mtime
                        except OSError:
                            continue
                        if mtime > latest_mtime:
                            latest_mtime = mtime
                            latest_path = full
        except OSError as exc:
            logger.debug("Error scanning log dir %s: %s", root, exc)

    return latest_path


class LogWatcher:
    """Tail the latest Antigravity language_server log and invoke callback on network/geo errors."""

    def __init__(
        self,
        log_dirs: list[str | Path],
        on_error: Callable[[str, str, str], None],
        error_patterns: dict[str, list[str]] | None = None,
        ignore_substrings: list[str] | None = None,
        rescan_interval_sec: float = 10.0,
        poll_interval_sec: float = 0.5,
    ) -> None:
        self.log_dirs = list(log_dirs)
        self.on_error = on_error
        self.rescan_interval_sec = max(0.2, float(rescan_interval_sec))
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))

        raw_patterns = error_patterns or DEFAULT_ERROR_PATTERNS
        self._geo_patterns = [p.lower() for p in raw_patterns.get("geo_blocked", []) if p]
        self._fatal_patterns = [p.lower() for p in raw_patterns.get("fatal_error", []) if p]
        self._timeout_patterns = [p.lower() for p in raw_patterns.get("timeout", []) if p]
        raw_ignores = ignore_substrings if ignore_substrings is not None else DEFAULT_IGNORE_SUBSTRINGS
        self._ignore_substrings = [s.lower() for s in raw_ignores if s]

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._current_file: Path | None = None
        self._offset: int = 0
        self._initialized_first_file = False

    @property
    def current_file(self) -> Path | None:
        return self._current_file

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="AntigravityLogWatcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _classify_line(self, line: str) -> str | None:
        lower = line.lower()
        if any(ign in lower for ign in self._ignore_substrings):
            return None
        if any(pat in lower for pat in self._geo_patterns):
            return "geo_blocked"
        if any(pat in lower for pat in self._fatal_patterns):
            return "fatal_error"
        if any(pat in lower for pat in self._timeout_patterns):
            return "timeout"
        return None

    def _attach_file(self, path: Path, seek_end: bool) -> None:
        self._current_file = path
        if seek_end:
            try:
                self._offset = path.stat().st_size
            except OSError:
                self._offset = 0
        else:
            self._offset = 0
        logger.info("LogWatcher attached to %s (offset=%d)", path, self._offset)

    def _read_new_lines(self) -> None:
        if not self._current_file:
            return
        try:
            size = self._current_file.stat().st_size
        except OSError:
            return

        if size < self._offset:
            # File truncated / rotated
            self._offset = 0

        if size == self._offset:
            return

        try:
            with self._current_file.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(self._offset)
                chunk = f.read()
                self._offset = f.tell()
        except OSError as exc:
            logger.debug("LogWatcher read error on %s: %s", self._current_file, exc)
            return

        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            kind = self._classify_line(line)
            if kind:
                logger.info("LogWatcher matched [%s]: %s", kind, line[:200])
                try:
                    self.on_error(kind, line, str(self._current_file))
                except Exception as exc:
                    logger.exception("LogWatcher callback error: %s", exc)

    def _run_loop(self) -> None:
        last_scan = 0.0
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - last_scan >= self.rescan_interval_sec or self._current_file is None:
                last_scan = now
                latest = find_latest_log_file(self.log_dirs)
                if latest and latest != self._current_file:
                    # On initial attach, always seek to EOF so historical errors don't fire.
                    # On later rotation to a newly created log file, read from offset 0.
                    seek_end = not self._initialized_first_file
                    self._attach_file(latest, seek_end=seek_end)
                    self._initialized_first_file = True
                elif not self._initialized_first_file:
                    # Even if no log existed at startup, any future log created after startup is new.
                    self._initialized_first_file = True

            self._read_new_lines()
            self._stop_event.wait(self.poll_interval_sec)
