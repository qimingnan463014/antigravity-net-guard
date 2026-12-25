"""Unit tests for Antigravity Net Guard."""

from __future__ import annotations

from pathlib import Path
import logging
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from guard_engine import GuardEngine, GuardState
from health_probe import ProbeResult, parse_google_country_from_html
from log_watcher import LogWatcher
from mihomo_client import MihomoClient
from tray_app import ensure_tray_icons, parse_hotkey


def _base_test_config() -> dict:
    return {
        "controller_url": "http://" + "127.0.0.1:9090",
        "controller_secret": "",
        "proxy_url": "http://" + "127.0.0.1:7890",
        "target_group": "示例代理组",
        "check_interval_sec": 0.2,
        "node_sync_interval_sec": 0.05,
        "all_down_retry_sec": 180,
        "fail_threshold_probe": 2,
        "switch_cooldown_sec": 8,
        "cooldown_geo_block_sec": 1800,
        "cooldown_timeout_sec": 600,
        "controller_retry_sec": 0.2,
        "probe_timeout_sec": 1.0,
        "delay_test_timeout_ms": 1000,
        "delay_test_workers": 4,
        "post_switch_settle_sec": 0.0,
        "blocked_countries": ["CN", "HK", "MO", "RU", "IR", "KP", "SY", "BY", "CU"],
        "preferred_regions": ["美国", "日本", "台湾", "新加坡", "韩国"],
        "exclude_name_keywords": [
            "剩余流量",
            "套餐到期",
            "最新修改",
            "墙高",
            "自动选择",
            "故障转移",
            "DIRECT",
            "REJECT",
        ],
        "notify_on_switch": False,
    }


class FakeMihomoClient:
    """In-memory mock MihomoClient for deterministic state-machine testing."""

    def __init__(
        self,
        nodes: list[str],
        active_node: str,
        delays: dict[str, int] | None = None,
        reachable: bool = True,
    ) -> None:
        self.nodes = list(nodes)
        self.active_node = active_node
        self.delays: dict[str, int] = dict(delays or {})
        self.reachable = reachable
        self.selected_history: list[tuple[str, str]] = []
        self.close_connections_calls: int = 0
        self._lock = threading.Lock()

    def is_reachable(self, timeout: float = 2.5) -> bool:
        with self._lock:
            return self.reachable

    def get_group_state(self, group: str, timeout: float | None = None) -> dict:
        with self._lock:
            return {"name": group, "now": self.active_node, "all": list(self.nodes)}

    def list_candidate_nodes(self, group: str, exclude_keywords: list[str] | None = None) -> list[str]:
        with self._lock:
            return list(self.nodes)

    def batch_test_delays(
        self,
        names: list[str],
        url: str = "",
        max_workers: int = 8,
        timeout_ms: int = 3500,
    ) -> dict[str, int]:
        with self._lock:
            return {n: self.delays[n] for n in names if n in self.delays and self.delays[n] > 0}

    def select_node(self, group: str, name: str, timeout: float | None = None) -> bool:
        with self._lock:
            self.active_node = name
            self.selected_history.append((group, name))
            return True

    def close_all_connections(self, timeout: float | None = None) -> bool:
        with self._lock:
            self.close_connections_calls += 1
            return True


def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _close_guard_log_handlers() -> None:
    logger = logging.getLogger("antigravity_net_guard")
    for h in list(logger.handlers):
        try:
            h.close()
        finally:
            logger.removeHandler(h)


class TestAntigravityNetGuard(unittest.TestCase):
    def tearDown(self) -> None:
        _close_guard_log_handlers()
    def test_1_candidate_filtering_excludes_groups_and_fake_nodes(self) -> None:
        """Fake info nodes and non-proxy groups must be filtered out; Chinese URLs encoded."""
        client = MihomoClient()
        mock_proxies = {
            "示例代理组": {
                "type": "Selector",
                "now": "美国01",
                "all": [
                    "自动选择",
                    "故障转移",
                    "DIRECT",
                    "REJECT",
                    "剩余流量：288.5 GB",
                    "套餐到期：2026-12-31",
                    "台湾2家宽，目前节点最新修改日期2026-01-01",
                    "台湾3家宽，目前墙高请慎用",
                    "美国01 | Hysteria2",
                    "日本02 | Hysteria2",
                    "新加坡01 | Hysteria2",
                ],
            },
            "自动选择": {"type": "URLTest"},
            "故障转移": {"type": "Fallback"},
            "DIRECT": {"type": "Direct"},
            "REJECT": {"type": "Reject"},
            "剩余流量：288.5 GB": {"type": "Hysteria2"},
            "套餐到期：2026-12-31": {"type": "Hysteria2"},
            "台湾2家宽，目前节点最新修改日期2026-01-01": {"type": "Hysteria2"},
            "台湾3家宽，目前墙高请慎用": {"type": "Hysteria2"},
            "美国01 | Hysteria2": {"type": "Hysteria2"},
            "日本02 | Hysteria2": {"type": "Hysteria2"},
            "新加坡01 | Hysteria2": {"type": "Hysteria2"},
        }
        client.get_all_proxies = MagicMock(return_value=mock_proxies)

        cfg = _base_test_config()
        candidates = client.list_candidate_nodes("示例代理组", cfg["exclude_name_keywords"])
        self.assertEqual(
            candidates,
            ["美国01 | Hysteria2", "日本02 | Hysteria2", "新加坡01 | Hysteria2"],
        )

        # Verify select_node properly percent-encodes Chinese group name
        mock_resp = MagicMock(status_code=204)
        client._session.put = MagicMock(return_value=mock_resp)
        ok = client.select_node("示例代理组", "美国01 | Hysteria2")
        self.assertTrue(ok)
        called_url = client._session.put.call_args[0][0]
        self.assertIn("%E7%A4%BA%E4%BE%8B%E4%BB%A3%E7%90%86%E7%BB%84", called_url)

    def test_2_geo_blocked_switches_immediately_blacklists_and_closes_connections(self) -> None:
        """geo_blocked triggers immediate switch, 30-min blacklist, DELETE /connections, and selects healthy node."""
        cfg = _base_test_config()
        fake_client = FakeMihomoClient(
            nodes=["伊朗节点", "德国01", "美国01", "日本01"],
            active_node="伊朗节点",
            delays={"伊朗节点": 80, "德国01": 100, "美国01": 160, "日本01": 120},
        )

        def fake_probe(_proxy: str, _blocked: list[str], _timeout: float) -> ProbeResult:
            node = fake_client.active_node
            if node == "伊朗节点":
                return ProbeResult(ok=False, kind="geo_blocked", country="IR", detail="Blocked IR")
            if node == "美国01":
                return ProbeResult(ok=True, kind="ok", country="US", ip="1.2.3.4", latency_ms=150)
            return ProbeResult(ok=True, kind="ok", country="JP", ip="5.6.7.8", latency_ms=120)

        with tempfile.TemporaryDirectory() as tmpdir:
            engine = GuardEngine(
                config=cfg,
                client=fake_client,
                probe_fn=fake_probe,
                base_dir=tmpdir,
                enable_log_watcher=False,
            )
            engine.start()
            try:
                switched = _wait_until(
                    lambda: fake_client.active_node == "美国01"
                    and engine.state == GuardState.RUNNING_OK,
                    timeout=3.0,
                )
                self.assertTrue(switched, f"Expected switch to 美国01, got {fake_client.active_node}")
                self.assertGreaterEqual(fake_client.close_connections_calls, 1)

                bl = engine.get_blacklist_snapshot()
                self.assertIn("伊朗节点", bl)
                expire_ts, kind = bl["伊朗节点"]
                self.assertEqual(kind, "geo_blocked")
                remaining = expire_ts - time.time()
                self.assertGreater(remaining, 1700)
                self.assertLessEqual(remaining, 1805)
            finally:
                engine.stop()
                _close_guard_log_handlers()

    def test_3_all_down_enters_sleeping_and_wake_up_recovers(self) -> None:
        """All-down enters ALL_DOWN_SLEEPING with 180s backoff; wake_up() immediately wakes & recovers."""
        cfg = _base_test_config()
        cfg["all_down_retry_sec"] = 180
        cfg["fail_threshold_probe"] = 1

        fake_client = FakeMihomoClient(
            nodes=["美国01", "日本01"],
            active_node="美国01",
            delays={},  # All nodes fail delay test initially
        )
        network_up = threading.Event()

        def fake_probe(_proxy: str, _blocked: list[str], _timeout: float) -> ProbeResult:
            if not network_up.is_set():
                return ProbeResult(ok=False, kind="timeout", detail="all down")
            return ProbeResult(ok=True, kind="ok", country="JP", ip="8.8.8.8", latency_ms=95)

        with tempfile.TemporaryDirectory() as tmpdir:
            engine = GuardEngine(
                config=cfg,
                client=fake_client,
                probe_fn=fake_probe,
                base_dir=tmpdir,
                enable_log_watcher=False,
            )
            engine.start()
            try:
                entered_sleep = _wait_until(
                    lambda: engine.state == GuardState.ALL_DOWN_SLEEPING, timeout=3.0
                )
                self.assertTrue(entered_sleep, f"Expected ALL_DOWN_SLEEPING, got {engine.state}")
                snap = engine.get_status_snapshot()
                self.assertGreater(snap["remaining_sleep_sec"], 150)

                # Simulate network coming back and user clicking "立即重试" (wake_up)
                fake_client.delays = {"日本01": 90}
                network_up.set()
                t0 = time.monotonic()
                engine.wake_up()

                recovered = _wait_until(
                    lambda: engine.state == GuardState.RUNNING_OK
                    and fake_client.active_node == "日本01",
                    timeout=3.0,
                )
                elapsed = time.monotonic() - t0
                self.assertTrue(recovered, f"Expected recovery to RUNNING_OK, got {engine.state}")
                self.assertLess(elapsed, 2.5, "wake_up() should interrupt 180s sleep immediately")
            finally:
                engine.stop()
                _close_guard_log_handlers()

    def test_4_log_watcher_ignores_history_and_captures_new_errors(self) -> None:
        """LogWatcher must ignore historical errors at startup and capture newly appended lines."""
        events: list[tuple[str, str]] = []

        def on_err(kind: str, line: str, _path: str) -> None:
            events.append((kind, line))

        with tempfile.TemporaryDirectory() as tmpdir:
            session_dir = Path(tmpdir) / "20261225" / "exthost"
            session_dir.mkdir(parents=True, exist_ok=True)
            log_file = session_dir / "antigravity_language_server.log"
            # Historical lines that MUST NOT trigger
            log_file.write_text(
                "2026-12-25 01:00:00 ERROR User location is not supported (old)\n"
                "2026-12-25 01:00:01 ERROR unexpected EOF (old)\n",
                encoding="utf-8",
            )

            watcher = LogWatcher(
                log_dirs=[tmpdir],
                on_error=on_err,
                rescan_interval_sec=0.2,
                poll_interval_sec=0.05,
            )
            watcher.start()
            try:
                attached = _wait_until(lambda: watcher.current_file == log_file, timeout=2.0)
                self.assertTrue(attached)
                time.sleep(0.2)
                self.assertEqual(events, [], "Historical lines should not trigger callbacks")

                # Append new error lines
                with log_file.open("a", encoding="utf-8") as f:
                    f.write("2026-12-25 05:00:00 ERROR HTTP 400: User location is not supported\n")
                    f.write("2026-12-25 05:00:01 ERROR stream failed: unexpected EOF\n")
                    f.flush()

                got_both = _wait_until(lambda: len(events) == 2, timeout=2.0)
                self.assertTrue(got_both, f"Expected 2 events, got {events}")
                self.assertEqual(events[0][0], "geo_blocked")
                self.assertEqual(events[1][0], "timeout")
            finally:
                watcher.stop()

    def test_5_controller_offline_and_auto_recovery(self) -> None:
        """Engine enters CONTROLLER_OFFLINE when 9090 is down and auto-recovers once reachable."""
        cfg = _base_test_config()
        fake_client = FakeMihomoClient(
            nodes=["美国01"],
            active_node="美国01",
            delays={"美国01": 100},
            reachable=False,
        )

        def fake_probe(_proxy: str, _blocked: list[str], _timeout: float) -> ProbeResult:
            return ProbeResult(ok=True, kind="ok", country="US", ip="1.1.1.1", latency_ms=100)

        with tempfile.TemporaryDirectory() as tmpdir:
            engine = GuardEngine(
                config=cfg,
                client=fake_client,
                probe_fn=fake_probe,
                base_dir=tmpdir,
                enable_log_watcher=False,
            )
            engine.start()
            try:
                went_offline = _wait_until(
                    lambda: engine.state == GuardState.CONTROLLER_OFFLINE, timeout=2.0
                )
                self.assertTrue(went_offline)

                # User enables external-controller in FlClash
                fake_client.reachable = True
                engine.wake_up()

                recovered = _wait_until(
                    lambda: engine.state == GuardState.RUNNING_OK, timeout=2.5
                )
                self.assertTrue(recovered, f"Expected auto-recovery to RUNNING_OK, got {engine.state}")
            finally:
                engine.stop()
                _close_guard_log_handlers()

    def test_6_tray_helpers_icons_and_hotkey(self) -> None:
        """Verify PIL 4-color .ico generation and hotkey string parsing."""
        mods, vk = parse_hotkey("Ctrl+Alt+Shift+N")
        self.assertEqual(vk, ord("N"))
        self.assertTrue(mods & 0x0002)  # MOD_CONTROL
        self.assertTrue(mods & 0x0001)  # MOD_ALT
        self.assertTrue(mods & 0x0004)  # MOD_SHIFT

        with tempfile.TemporaryDirectory() as tmpdir:
            icons = ensure_tray_icons(Path(tmpdir))
            self.assertEqual(set(icons.keys()), {"green", "yellow", "red", "gray"})
            for path in icons.values():
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 100)

    def test_7_google_wiz_alpha3_geo_parser(self) -> None:
        """Google native GeoIP alpha-3 parser must catch IRN/CHN/HKG and accept USA/JPN."""
        self.assertEqual(
            parse_google_country_from_html('...["tok","",2,1,200,"IRN",null]...'),
            ("IR", "IRN"),
        )
        self.assertEqual(
            parse_google_country_from_html('...["tok","",2,1,200,"USA",null]...'),
            ("US", "USA"),
        )
        self.assertEqual(parse_google_country_from_html("no marker"), ("", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
