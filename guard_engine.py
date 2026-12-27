"""Core state machine and auto-failover engine for Antigravity Net Guard."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from enum import Enum
from pathlib import Path
import threading
import time
from typing import Any, Callable

from health_probe import ProbeResult, probe_health
from log_watcher import LogWatcher
from mihomo_client import MihomoClient


class GuardState(Enum):
    RUNNING_OK = "RUNNING_OK"
    SWITCHING = "SWITCHING"
    ALL_DOWN_SLEEPING = "ALL_DOWN_SLEEPING"
    CONTROLLER_OFFLINE = "CONTROLLER_OFFLINE"
    PAUSED = "PAUSED"


def setup_logging(base_dir: str | Path) -> logging.Logger:
    """Configure rotating file logger at <base_dir>/logs/guard.log (2MB x 3)."""
    root_logger = logging.getLogger("antigravity_net_guard")
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        log_dir = Path(base_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "guard.log"
        handler = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(fmt)
        root_logger.addHandler(handler)
    return root_logger


class GuardEngine:
    """Thread-safe network guard engine with geo/timeout cooldown and all-down sleep backoff."""

    def __init__(
        self,
        config: dict[str, Any],
        client: MihomoClient | None = None,
        probe_fn: Callable[[str, list[str], float], ProbeResult] = probe_health,
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
        on_notify: Callable[[str, str], None] | None = None,
        base_dir: str | Path | None = None,
        enable_log_watcher: bool = True,
    ) -> None:
        self.config = config
        self.base_dir = Path(base_dir) if base_dir else Path(__file__).resolve().parent
        self.logger = setup_logging(self.base_dir)

        self.client = client or MihomoClient(
            controller_url=str(config.get("controller_url", "")),
            secret=str(config.get("controller_secret", "")),
        )
        self.probe_fn = probe_fn
        self.on_state_change = on_state_change
        self.on_notify = on_notify

        self._lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        self._state: GuardState = GuardState.RUNNING_OK
        self._paused: bool = False
        self._current_node: str = ""
        self._last_probe: ProbeResult | None = None
        self._consecutive_failures: int = 0
        self._last_switch_ts: float = 0.0
        self._last_bad_node: str = ""
        self._next_retry_at: float = 0.0
        self._last_reason: str = "初始化"
        # node_name -> (expire_timestamp, kind)
        self._blacklist: dict[str, tuple[float, str]] = {}
        # LRU list of recently verified good nodes for 2-second fast-path switching
        self._known_good_nodes: list[str] = []
        self._verify_lock = threading.Lock()

        self._monitor_thread: threading.Thread | None = None
        self._log_watcher: LogWatcher | None = None
        if enable_log_watcher:
            self._log_watcher = LogWatcher(
                log_dirs=list(config.get("log_dirs", [])),
                on_error=self.on_log_error,
                error_patterns=config.get("log_error_patterns"),
                ignore_substrings=config.get("log_ignore_substrings"),
            )

    @property
    def state(self) -> GuardState:
        with self._lock:
            return self._state

    @property
    def next_retry_at(self) -> float:
        with self._lock:
            return self._next_retry_at

    def start(self) -> None:
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        if self._log_watcher:
            self._log_watcher.start()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="AntigravityGuardMonitor",
            daemon=True,
        )
        self._monitor_thread.start()
        self.logger.info("GuardEngine started (target_group=%s)", self.config.get("target_group"))

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._log_watcher:
            self._log_watcher.stop(timeout=1.5)
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=timeout)
        self.logger.info("GuardEngine stopped")

    def _set_state(self, new_state: GuardState, reason: str = "") -> None:
        changed = False
        with self._lock:
            if self._state != new_state:
                self.logger.info(
                    "State transition: %s -> %s (%s)",
                    self._state.value,
                    new_state.value,
                    reason,
                )
                self._state = new_state
                changed = True
            if reason:
                self._last_reason = reason
            snapshot = self.get_status_snapshot()

        if changed or reason:
            self._emit_state_change(snapshot)

    def _emit_state_change(self, snapshot: dict[str, Any] | None = None) -> None:
        if not self.on_state_change:
            return
        try:
            self.on_state_change(snapshot or self.get_status_snapshot())
        except Exception as exc:
            self.logger.debug("on_state_change callback error: %s", exc)

    def _notify(self, title: str, message: str) -> None:
        if not self.config.get("notify_on_switch", True):
            return
        if not self.on_notify:
            return
        try:
            self.on_notify(title, message)
        except Exception as exc:
            self.logger.debug("on_notify callback error: %s", exc)

    def mark_node_bad(self, node: str, kind: str) -> None:
        if not node:
            return
        if kind == "geo_blocked":
            ttl = float(self.config.get("cooldown_geo_block_sec", 1800))
        else:
            ttl = float(self.config.get("cooldown_timeout_sec", 600))
        expire = time.time() + ttl
        with self._lock:
            self._blacklist[node] = (expire, kind)
        self.logger.info("Blacklisted node '%s' for %.0fs (kind=%s)", node, ttl, kind)

    def clear_blacklist(self, kinds: set[str] | None = None) -> int:
        """Clear all blacklisted nodes, or only those matching `kinds`."""
        with self._lock:
            if kinds is None:
                count = len(self._blacklist)
                self._blacklist.clear()
                self.logger.info("Cleared all %d blacklisted nodes", count)
                return count
            to_remove = [n for n, (_exp, k) in self._blacklist.items() if k in kinds]
            for n in to_remove:
                del self._blacklist[n]
            if to_remove:
                self.logger.info(
                    "Cleared %d blacklisted nodes for kinds=%s", len(to_remove), sorted(kinds)
                )
            return len(to_remove)

    def is_node_blacklisted(self, node: str, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        with self._lock:
            entry = self._blacklist.get(node)
            if not entry:
                return False
            expire, _kind = entry
            if ts >= expire:
                del self._blacklist[node]
                return False
            return True

    def get_blacklist_snapshot(self) -> dict[str, tuple[float, str]]:
        now = time.time()
        with self._lock:
            expired = [n for n, (exp, _k) in self._blacklist.items() if now >= exp]
            for n in expired:
                del self._blacklist[n]
            return dict(self._blacklist)

    def _sort_candidates(self, delays: dict[str, int]) -> list[str]:
        preferred = [str(r).lower() for r in self.config.get("preferred_regions", []) if r]

        def rank_key(item: tuple[str, int]) -> tuple[int, int]:
            name, delay = item
            lower = name.lower()
            region_rank = len(preferred)
            for idx, region in enumerate(preferred):
                if region in lower:
                    region_rank = idx
                    break
            return (region_rank, delay)

        return [name for name, _delay in sorted(delays.items(), key=rank_key)]

    def _try_candidates_list(
        self,
        target_group: str,
        ordered_nodes: list[str],
        proxy_url: str,
        blocked_countries: list[str],
        probe_timeout: float,
        settle_sec: float,
    ) -> bool:
        for node in ordered_nodes:
            if self._stop_event.is_set():
                return False

            if not self.client.select_node(target_group, node):
                self.mark_node_bad(node, "timeout")
                continue

            self.client.close_all_connections()
            if settle_sec > 0:
                if self._stop_event.wait(settle_sec):
                    return False

            res = self.probe_fn(proxy_url, blocked_countries, probe_timeout)
            if res.ok:
                with self._lock:
                    self._current_node = node
                    self._last_probe = res
                    self._consecutive_failures = 0
                    self._last_switch_ts = time.time()
                    self._next_retry_at = 0.0
                    if node in self._known_good_nodes:
                        self._known_good_nodes.remove(node)
                    self._known_good_nodes.insert(0, node)
                    del self._known_good_nodes[10:]
                    is_paused = self._paused
                if is_paused:
                    self._set_state(GuardState.PAUSED, f"已暂停 (节点: {node})")
                else:
                    self._set_state(GuardState.RUNNING_OK, f"已切换到 {node}")
                self._notify(
                    "Antigravity Net Guard - 换网成功",
                    f"节点: {node}\n出口: {res.country or '?'} ({res.latency_ms}ms)",
                )
                self.logger.info(
                    "Switch succeeded -> %s (country=%s, ip=%s, %dms)",
                    node,
                    res.country,
                    res.ip,
                    res.latency_ms,
                )
                return True

            self.logger.warning(
                "Candidate '%s' failed health probe: kind=%s detail=%s",
                node,
                res.kind,
                res.detail,
            )
            self.mark_node_bad(node, res.kind)

        return False

    def _get_target_group(self) -> str:
        configured = str(self.config.get("target_group", "") or "")
        if hasattr(self.client, "resolve_target_group"):
            resolved = self.client.resolve_target_group(configured)
            if resolved and resolved != configured:
                self.logger.info("Auto-resolved target group '%s' -> '%s'", configured, resolved)
                self.config["target_group"] = resolved
                return resolved
        return configured

    def refresh_active_node_now(self) -> str:
        """Query local Mihomo API for the latest active node (fast, <2ms) and sync UI state."""
        if self._switch_lock.locked():
            with self._lock:
                return self._current_node
        try:
            target_group = self._get_target_group()
            if not target_group:
                return ""
            group_state = self.client.get_group_state(target_group, timeout=1.0)
            active_node = str(group_state.get("now", ""))
        except Exception:
            with self._lock:
                return self._current_node

        changed = False
        with self._lock:
            if active_node and active_node != self._current_node:
                self.logger.info(
                    "Detected active node change: '%s' -> '%s'",
                    self._current_node,
                    active_node,
                )
                self._current_node = active_node
                self._consecutive_failures = 0
                changed = True
            snap = self.get_status_snapshot()
        if changed:
            self._emit_state_change(snap)
        return active_node

    def switch_until_healthy(
        self,
        reason: str,
        bad_node: str | None = None,
        bad_kind: str = "timeout",
    ) -> bool:
        """Find and switch to a verified healthy node, or enter ALL_DOWN_SLEEPING."""
        if not self._switch_lock.acquire(blocking=False):
            self.logger.info("Switch already in progress; ignoring trigger (%s)", reason)
            return False

        try:
            if bad_node:
                self.mark_node_bad(bad_node, bad_kind)

            self._set_state(GuardState.SWITCHING, f"换网中: {reason}")
            self.logger.info("Starting switch_until_healthy (reason=%s, bad_node=%s)", reason, bad_node)

            if not self.client.is_reachable():
                self._set_state(GuardState.CONTROLLER_OFFLINE, "FlClash 外部控制器不可达")
                return False

            target_group = self._get_target_group()
            exclude_keywords = list(self.config.get("exclude_name_keywords", []))
            proxy_url = str(self.config.get("proxy_url", ""))
            blocked_countries = list(self.config.get("blocked_countries", []))
            probe_timeout = float(self.config.get("probe_timeout_sec", 6.0))
            delay_url = str(self.config.get("delay_test_url", "https://www.gstatic.com/generate_204"))
            delay_timeout_ms = int(self.config.get("delay_test_timeout_ms", 2000))
            delay_workers = int(self.config.get("delay_test_workers", 32))
            settle_sec = float(self.config.get("post_switch_settle_sec", 0.8))

            try:
                all_candidates = self.client.list_candidate_nodes(target_group, exclude_keywords)
            except Exception as exc:
                self.logger.error("Failed to list candidates for '%s': %s", target_group, exc)
                self._set_state(GuardState.CONTROLLER_OFFLINE, f"获取节点列表失败: {exc}")
                return False

            now = time.time()
            # Round 0 fast-path: test recently verified golden nodes first (~1.5s switch)
            with self._lock:
                golden_snapshot = list(self._known_good_nodes)
            candidate_set = set(all_candidates)
            golden_pool = [
                n for n in golden_snapshot
                if n in candidate_set and n != bad_node and not self.is_node_blacklisted(n, now)
            ]
            tested_nodes: set[str] = set()
            if golden_pool:
                tested_nodes.update(golden_pool)
                g_delays = self.client.batch_test_delays(
                    golden_pool,
                    url=delay_url,
                    max_workers=min(delay_workers, len(golden_pool)),
                    timeout_ms=delay_timeout_ms,
                )
                g_ordered = self._sort_candidates(g_delays)
                if g_ordered:
                    self.logger.info(
                        "Fast-path golden pool: %d/%d alive", len(g_ordered), len(golden_pool)
                    )
                    if self._try_candidates_list(
                        target_group,
                        g_ordered,
                        proxy_url,
                        blocked_countries,
                        probe_timeout,
                        settle_sec,
                    ):
                        return True

            # Round 1: high-concurrency test of remaining non-blacklisted candidates
            round1_pool = [
                n for n in all_candidates
                if n != bad_node and n not in tested_nodes and not self.is_node_blacklisted(n, now)
            ]
            tested_nodes.update(round1_pool)

            if round1_pool:
                delays = self.client.batch_test_delays(
                    round1_pool,
                    url=delay_url,
                    max_workers=delay_workers,
                    timeout_ms=delay_timeout_ms,
                )
                ordered = self._sort_candidates(delays)
                self.logger.info(
                    "Round 1 delay screen: %d/%d alive", len(ordered), len(round1_pool)
                )
                if ordered and self._try_candidates_list(
                    target_group,
                    ordered,
                    proxy_url,
                    blocked_countries,
                    probe_timeout,
                    settle_sec,
                ):
                    return True

            # Round 2 fallback: release ONLY timeout-kind blacklisted nodes (never geo_blocked)
            bl_snapshot = self.get_blacklist_snapshot()
            timeout_fallback_pool = [
                n for n in all_candidates
                if n not in tested_nodes
                and n in bl_snapshot
                and bl_snapshot[n][1] != "geo_blocked"
            ]
            if timeout_fallback_pool:
                self.logger.info(
                    "Round 2 fallback: retrying %d timeout-cooled nodes", len(timeout_fallback_pool)
                )
                delays2 = self.client.batch_test_delays(
                    timeout_fallback_pool,
                    url=delay_url,
                    max_workers=delay_workers,
                    timeout_ms=delay_timeout_ms,
                )
                ordered2 = self._sort_candidates(delays2)
                if ordered2 and self._try_candidates_list(
                    target_group,
                    ordered2,
                    proxy_url,
                    blocked_countries,
                    probe_timeout,
                    settle_sec,
                ):
                    return True

            # All nodes failed -> enter ALL_DOWN_SLEEPING
            retry_sec = float(self.config.get("all_down_retry_sec", 180))
            with self._lock:
                self._next_retry_at = time.time() + retry_sec
            self._set_state(
                GuardState.ALL_DOWN_SLEEPING,
                f"全部节点不可用，休眠 {int(retry_sec)} 秒后重试",
            )
            self._notify(
                "Antigravity Net Guard - 节点全灭",
                f"所有候选节点均不可用，已休眠等待 {int(retry_sec)} 秒后自动重试。\n可随时点击托盘菜单“立即重试”。",
            )
            return False
        finally:
            self._switch_lock.release()

    def _monitor_loop(self) -> None:
        check_interval = float(self.config.get("check_interval_sec", 20))
        sync_interval = max(0.2, min(check_interval, float(self.config.get("node_sync_interval_sec", 2))))
        controller_retry = float(self.config.get("controller_retry_sec", 10))
        fail_threshold = max(1, int(self.config.get("fail_threshold_probe", 2)))
        proxy_url = str(self.config.get("proxy_url", ""))
        blocked_countries = list(self.config.get("blocked_countries", []))
        probe_timeout = float(self.config.get("probe_timeout_sec", 6.0))

        while not self._stop_event.is_set():
            with self._lock:
                paused = self._paused
                cur_state = self._state

            if paused:
                self._set_state(GuardState.PAUSED, "已暂停自动换网")
                self._wake_event.wait(timeout=1.0)
                self._wake_event.clear()
                continue

            if self._switch_lock.locked() or cur_state == GuardState.SWITCHING:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            if not self.client.is_reachable():
                if self.config.get("auto_discover_flclash_config", True) and hasattr(
                    self.client, "refresh_from_flclash_yaml"
                ):
                    flclash_path = self.config.get("flclash_config_path") or ""
                    if flclash_path and self.client.refresh_from_flclash_yaml(flclash_path):
                        self.logger.info(
                            "Reloaded FlClash controller settings from %s -> %s",
                            flclash_path,
                            getattr(self.client, "controller_url", ""),
                        )
                        if self.client.is_reachable():
                            continue
                self._set_state(GuardState.CONTROLLER_OFFLINE, "等待 FlClash 外部控制器 (9090)")
                self._wake_event.wait(timeout=controller_retry)
                self._wake_event.clear()
                continue

            if cur_state == GuardState.ALL_DOWN_SLEEPING:
                remaining = max(0.0, self.next_retry_at - time.time())
                if remaining > 0:
                    self._wake_event.wait(timeout=remaining)
                self._wake_event.clear()
                if self._stop_event.is_set():
                    break
                with self._lock:
                    if self._paused:
                        continue
                # Wake up from sleep: clear short-term timeout blacklist, keep geo_blocked
                self.clear_blacklist(kinds={"timeout", "google_unreachable", "proxy_error"})
                self.switch_until_healthy(reason="all_down_retry")
                continue

            # Normal health check
            target_group = self._get_target_group()
            try:
                group_state = self.client.get_group_state(target_group)
                active_node = str(group_state.get("now", ""))
                with self._lock:
                    if active_node != self._current_node:
                        self._current_node = active_node
                        self._consecutive_failures = 0
            except Exception as exc:
                self.logger.warning("Failed to query group '%s': %s", target_group, exc)
                self._set_state(GuardState.CONTROLLER_OFFLINE, f"策略组读取失败: {exc}")
                self._wake_event.wait(timeout=controller_retry)
                self._wake_event.clear()
                continue

            res = self.probe_fn(proxy_url, blocked_countries, probe_timeout)

            # Guard against racing with a log/manual switch that started while probe_fn ran
            if self._switch_lock.locked():
                continue
            with self._lock:
                if self._state == GuardState.SWITCHING or self._paused:
                    continue
                if self._current_node and self._current_node != active_node:
                    continue
                self._last_probe = res

            if res.ok:
                with self._lock:
                    self._consecutive_failures = 0
                    if active_node:
                        if active_node in self._known_good_nodes:
                            self._known_good_nodes.remove(active_node)
                        self._known_good_nodes.insert(0, active_node)
                        del self._known_good_nodes[10:]
                self._set_state(
                    GuardState.RUNNING_OK,
                    f"{active_node} | {res.country or '?'} {res.latency_ms}ms",
                )
            elif res.kind == "geo_blocked":
                self.logger.warning(
                    "Active node '%s' geo-blocked (%s); switching immediately",
                    active_node,
                    res.detail,
                )
                self.switch_until_healthy(
                    reason=f"geo_blocked:{res.country}",
                    bad_node=active_node,
                    bad_kind="geo_blocked",
                )
            else:
                with self._lock:
                    self._consecutive_failures += 1
                    fails = self._consecutive_failures
                self.logger.warning(
                    "Active node '%s' probe failed (%d/%d): %s",
                    active_node,
                    fails,
                    fail_threshold,
                    res.detail,
                )
                if fails >= fail_threshold:
                    self.switch_until_healthy(
                        reason=f"probe_{res.kind}",
                        bad_node=active_node,
                        bad_kind=res.kind,
                    )
                else:
                    self._emit_state_change()

            # Between probes, poll local 9090 every sync_interval so manual FlClash clicks reflect immediately
            wait_deadline = time.monotonic() + check_interval
            while not self._stop_event.is_set():
                rem = wait_deadline - time.monotonic()
                if rem <= 0:
                    break
                woke = self._wake_event.wait(timeout=min(sync_interval, rem))
                if woke:
                    self._wake_event.clear()
                    break
                if self._switch_lock.locked():
                    continue
                with self._lock:
                    if self._paused or self._state != GuardState.RUNNING_OK:
                        break
                    prev_node = self._current_node
                latest_node = self.refresh_active_node_now()
                if latest_node and prev_node and latest_node != prev_node:
                    # User manually switched node in FlClash -> probe the new node right away
                    break

    def _verify_then_switch_on_soft_timeout(self, bad_node: str, line: str) -> None:
        """Verify active node before switching on a single soft EOF so idle HTTP/2 resets don't kill good nodes."""
        if not self._verify_lock.acquire(blocking=False):
            return
        try:
            proxy_url = str(self.config.get("proxy_url", ""))
            blocked_countries = list(self.config.get("blocked_countries", []))
            probe_timeout = min(4.0, float(self.config.get("probe_timeout_sec", 6.0)))
            res = self.probe_fn(proxy_url, blocked_countries, probe_timeout)
            if res.ok:
                self.logger.info(
                    "Soft log timeout on '%s' ignored because live probe is healthy (%s %dms): %s",
                    bad_node,
                    res.country or "?",
                    res.latency_ms,
                    line[:100],
                )
                return
            self.logger.warning(
                "Soft log timeout confirmed unhealthy on '%s' (kind=%s); switching now",
                bad_node,
                res.kind,
            )
            self.switch_until_healthy(
                reason=f"log_verified:{res.kind}",
                bad_node=bad_node,
                bad_kind=res.kind,
            )
        finally:
            self._verify_lock.release()

    def on_log_error(self, kind: str, line: str, file_path: str) -> None:
        """Callback invoked by LogWatcher when an Antigravity error pattern is detected."""
        cooldown = float(self.config.get("switch_cooldown_sec", 8))
        now = time.time()
        with self._lock:
            if self._paused or self._state in (
                GuardState.SWITCHING,
                GuardState.ALL_DOWN_SLEEPING,
                GuardState.CONTROLLER_OFFLINE,
            ):
                return
            bad_node = self._current_node
            elapsed = now - self._last_switch_ts
            # Never swallow a confirmed geo_blocked error from a brand-new node!
            if elapsed < cooldown:
                if kind == "geo_blocked" and bad_node and bad_node != self._last_bad_node and elapsed >= 1.5:
                    self.logger.info(
                        "Bypassing %.0fs debounce for immediate geo_blocked on new node '%s'",
                        cooldown,
                        bad_node,
                    )
                else:
                    self.logger.info("Log error debounced within %.0fs cooldown", cooldown)
                    return
            self._last_switch_ts = now
            self._last_bad_node = bad_node

        if kind == "timeout":
            threading.Thread(
                target=self._verify_then_switch_on_soft_timeout,
                kwargs={"bad_node": bad_node, "line": line},
                name="AntigravitySoftTimeoutVerify",
                daemon=True,
            ).start()
            return

        switch_bad_kind = "geo_blocked" if kind == "geo_blocked" else "timeout"
        self.logger.warning("Log error [%s] triggering switch (node=%s): %s", kind, bad_node, line[:160])
        threading.Thread(
            target=self.switch_until_healthy,
            kwargs={"reason": f"log:{kind}", "bad_node": bad_node, "bad_kind": switch_bad_kind},
            name="AntigravityLogSwitchWorker",
            daemon=True,
        ).start()

    def trigger_manual_switch(self, reason: str = "manual") -> None:
        """Immediately trigger a node switch in a background thread (wakes from sleep too)."""
        with self._lock:
            bad_node = self._current_node
            was_sleeping = self._state == GuardState.ALL_DOWN_SLEEPING
            if was_sleeping:
                self._next_retry_at = 0.0

        if was_sleeping:
            self.clear_blacklist(kinds={"timeout", "google_unreachable", "proxy_error"})
            self._wake_event.set()
            return

        threading.Thread(
            target=self.switch_until_healthy,
            kwargs={"reason": reason, "bad_node": bad_node or None, "bad_kind": "timeout"},
            name="AntigravityManualSwitch",
            daemon=True,
        ).start()

    def wake_up(self) -> None:
        """Immediately wake from ALL_DOWN_SLEEPING or trigger an immediate health re-check."""
        with self._lock:
            self._next_retry_at = 0.0
        self._wake_event.set()

    def toggle_pause(self) -> bool:
        """Toggle paused state and return the new paused value."""
        with self._lock:
            self._paused = not self._paused
            paused = self._paused
            if paused:
                self._state = GuardState.PAUSED
                self._last_reason = "已暂停自动换网"
            else:
                self._state = GuardState.RUNNING_OK
                self._last_reason = "已恢复自动换网"
            snap = self.get_status_snapshot()
        self._wake_event.set()
        self._emit_state_change(snap)
        return paused

    def get_status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            remaining = (
                max(0, int(self._next_retry_at - time.time()))
                if self._state == GuardState.ALL_DOWN_SLEEPING and self._next_retry_at > 0
                else 0
            )
            return {
                "state": self._state,
                "paused": self._paused,
                "current_node": self._current_node,
                "last_probe": self._last_probe,
                "remaining_sleep_sec": remaining,
                "blacklist_count": len(self._blacklist),
                "reason": self._last_reason,
            }
