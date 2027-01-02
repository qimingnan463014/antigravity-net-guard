"""Mihomo (FlClash) REST API client and config loader."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
import yaml

logger = logging.getLogger("antigravity_net_guard.mihomo")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_CONTROLLER_PORT = 9090
DEFAULT_CONTROLLER_URL = f"http://{DEFAULT_HOST}:{DEFAULT_CONTROLLER_PORT}"

DEFAULT_CONFIG: dict[str, Any] = {
    "controller_url": DEFAULT_CONTROLLER_URL,
    "controller_secret": "",
    "proxy_url": f"http://{DEFAULT_HOST}:7890",
    "flclash_config_path": r"%APPDATA%\com.follow\clash\config.yaml",
    "auto_discover_flclash_config": True,
    "target_group": "",
    "check_interval_sec": 20,
    "node_sync_interval_sec": 2,
    "all_down_retry_sec": 180,
    "fail_threshold_probe": 2,
    "switch_cooldown_sec": 8,
    "cooldown_geo_block_sec": 1800,
    "cooldown_timeout_sec": 600,
    "controller_retry_sec": 10,
    "probe_timeout_sec": 6.0,
    "delay_test_url": "https://www.gstatic.com/generate_204",
    "delay_test_timeout_ms": 2000,
    "delay_test_workers": 32,
    "post_switch_settle_sec": 0.8,
    "blocked_countries": ["CN", "HK", "MO", "RU", "IR", "KP", "SY", "BY", "CU"],
    "preferred_regions": ["美国", "日本", "台湾", "新加坡", "韩国", "US", "JP", "TW", "SG", "KR"],
    "exclude_name_keywords": [
        "剩余流量",
        "套餐到期",
        "到期",
        "官网",
        "最新修改",
        "墙高",
        "公告",
        "通知",
        "客服",
        "续费",
        "过期",
        "重置",
        "自动选择",
        "故障转移",
        "DIRECT",
        "REJECT",
        "直连",
        "拒绝",
        "电报群",
        "防失联",
        "http",
    ],
    "log_dirs": [
        r"%APPDATA%\Antigravity\logs",
        r"%APPDATA%\Antigravity IDE\logs",
    ],
    "log_error_patterns": {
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
    },
    "log_ignore_substrings": [
        "play.googleapis.com/log",
        "recordTrajectoryAnalytics",
        "listExperiments",
        "pollSignalingMessages",
        "mesh_routing.go",
    ],
    "hotkey": "Ctrl+Alt+Shift+N",
    "notify_on_switch": True,
}

NON_NODE_TYPES = {
    "selector",
    "urltest",
    "fallback",
    "loadbalance",
    "direct",
    "reject",
    "rejectdrop",
    "compatible",
    "pass",
    "relay",
}


def _normalize_controller_url(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value.rstrip("/")
    if value.startswith(":"):
        return f"http://{DEFAULT_HOST}{value}"
    if value.startswith("0.0.0.0:"):
        return f"http://{DEFAULT_HOST}:{value.split(':', 1)[1]}"
    return f"http://{value}".rstrip("/")


def load_config(config_path: str | Path) -> dict[str, Any]:
    """Load config.json (auto-creating defaults if missing), overlay config.local.json, and sync from FlClash."""
    path = Path(config_path)
    cfg: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.is_file():
        with path.open("r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        if isinstance(user_cfg, dict):
            cfg.update(user_cfg)
    else:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            logger.debug("Failed to write default config.json (%s): %s", path, exc)

    # Optional local-only override file (gitignored) for private secret/target_group
    local_override_path = path.with_name(f"{path.stem}.local{path.suffix}")
    local_cfg: dict[str, Any] = {}
    if local_override_path.is_file():
        try:
            with local_override_path.open("r", encoding="utf-8") as f:
                parsed = json.load(f)
            if isinstance(parsed, dict):
                local_cfg = parsed
                cfg.update(local_cfg)
        except Exception as exc:
            logger.warning("Failed to read local override config (%s): %s", local_override_path, exc)

    if cfg.get("auto_discover_flclash_config", True):
        candidate_paths = [
            cfg.get("flclash_config_path"),
            r"%APPDATA%\com.follow\clash\config.yaml",
            r"%APPDATA%\com.follow.clash\config.yaml",
        ]
        for flclash_path in candidate_paths:
            if not flclash_path:
                continue
            resolved = Path(os.path.expandvars(str(flclash_path)))
            if resolved.is_file():
                _sync_from_flclash_yaml(cfg, resolved)
                # Keep explicit local overrides taking precedence over auto-discovered YAML
                for key in ("controller_url", "controller_secret", "proxy_url"):
                    if key in local_cfg and local_cfg[key]:
                        cfg[key] = local_cfg[key]
                break

    return cfg


def _sync_from_flclash_yaml(cfg: dict[str, Any], yaml_path: str | Path) -> None:
    path = Path(os.path.expandvars(str(yaml_path)))
    if not path.is_file():
        return
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as exc:
        logger.debug("Failed to read FlClash config.yaml (%s): %s", path, exc)
        return

    if not isinstance(data, dict):
        return

    ext_ctrl = data.get("external-controller")
    if isinstance(ext_ctrl, str) and ext_ctrl.strip():
        normalized = _normalize_controller_url(ext_ctrl)
        if normalized:
            cfg["controller_url"] = normalized

    secret = data.get("secret")
    if isinstance(secret, str) and secret.strip():
        cfg["controller_secret"] = secret.strip()

    mixed_port = data.get("mixed-port") or data.get("port")
    if isinstance(mixed_port, int) and 1 <= mixed_port <= 65535:
        cfg["proxy_url"] = f"http://{DEFAULT_HOST}:{mixed_port}"


class MihomoClient:
    """Thin, thread-safe REST client for Mihomo / FlClash external controller."""

    def __init__(
        self,
        controller_url: str = DEFAULT_CONTROLLER_URL,
        secret: str = "",
        default_timeout: float = 4.0,
    ) -> None:
        self.controller_url = _normalize_controller_url(controller_url) or DEFAULT_CONTROLLER_URL
        self.secret = secret or ""
        self.default_timeout = default_timeout
        self._session = requests.Session()
        # Critical: never route local controller requests through system/env proxy.
        self._session.trust_env = False

    def refresh_from_flclash_yaml(self, yaml_path: str | Path) -> bool:
        """Reload controller_url and secret from FlClash config.yaml if present."""
        tmp: dict[str, Any] = {}
        _sync_from_flclash_yaml(tmp, yaml_path)
        changed = False
        new_url = tmp.get("controller_url")
        if isinstance(new_url, str) and new_url and new_url != self.controller_url:
            self.controller_url = new_url
            changed = True
        new_secret = tmp.get("controller_secret")
        if isinstance(new_secret, str) and new_secret != self.secret:
            self.secret = new_secret
            changed = True
        return changed

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        return headers

    def _url(self, path: str) -> str:
        return f"{self.controller_url}/{path.lstrip('/')}"

    def is_reachable(self, timeout: float = 2.5) -> bool:
        """Check whether the Mihomo external controller API responds."""
        try:
            resp = self._session.get(
                self._url("/version"),
                headers=self._headers(),
                timeout=timeout,
            )
            return resp.status_code == 200
        except requests.RequestException:
            return False

    def get_all_proxies(self, timeout: float | None = None) -> dict[str, Any]:
        """Fetch the full /proxies map."""
        resp = self._session.get(
            self._url("/proxies"),
            headers=self._headers(),
            timeout=timeout or self.default_timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        proxies = payload.get("proxies", {})
        return proxies if isinstance(proxies, dict) else {}

    def resolve_target_group(self, preferred_group: str) -> str:
        """Return preferred_group if present, otherwise auto-pick the first user Selector group."""
        try:
            proxies = self.get_all_proxies()
        except Exception:
            return preferred_group
        if preferred_group and preferred_group in proxies:
            return preferred_group
        for name, meta in proxies.items():
            if name.upper() == "GLOBAL" or not isinstance(meta, dict):
                continue
            if str(meta.get("type", "")).lower() == "selector" and meta.get("all"):
                return name
        return preferred_group

    def get_group_state(self, group: str, timeout: float | None = None) -> dict[str, Any]:
        """Return state dictionary for a proxy group (includes 'now' and 'all')."""
        encoded = quote(group, safe="")
        resp = self._session.get(
            self._url(f"/proxies/{encoded}"),
            headers=self._headers(),
            timeout=timeout or self.default_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def list_candidate_nodes(
        self,
        group: str,
        exclude_keywords: list[str] | None = None,
    ) -> list[str]:
        """List real proxy nodes inside `group`, excluding proxy groups and info/fake nodes."""
        proxies = self.get_all_proxies()
        group_info = proxies.get(group)
        if not isinstance(group_info, dict):
            return []

        members = group_info.get("all", [])
        if not isinstance(members, list):
            return []

        lowered_keywords = [kw.lower() for kw in (exclude_keywords or []) if kw]
        candidates: list[str] = []
        seen: set[str] = set()

        for name in members:
            if not isinstance(name, str) or not name or name in seen:
                continue
            seen.add(name)

            meta = proxies.get(name)
            if isinstance(meta, dict):
                node_type = str(meta.get("type", "")).strip().lower()
                if node_type in NON_NODE_TYPES:
                    continue

            name_lower = name.lower()
            if any(kw in name_lower for kw in lowered_keywords):
                continue

            candidates.append(name)

        return candidates

    def test_node_delay(
        self,
        name: str,
        url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 3500,
    ) -> int | None:
        """Test single node latency via Mihomo /proxies/{name}/delay. Returns ms or None."""
        encoded = quote(name, safe="")
        http_timeout = max(2.0, (timeout_ms / 1000.0) + 1.5)
        try:
            resp = self._session.get(
                self._url(f"/proxies/{encoded}/delay"),
                params={"url": url, "timeout": int(timeout_ms)},
                headers=self._headers(),
                timeout=http_timeout,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            delay = data.get("delay")
            if isinstance(delay, (int, float)) and delay > 0:
                return int(delay)
            return None
        except (requests.RequestException, ValueError):
            return None

    def batch_test_delays(
        self,
        names: list[str],
        url: str = "https://www.gstatic.com/generate_204",
        max_workers: int = 8,
        timeout_ms: int = 3500,
    ) -> dict[str, int]:
        """Concurrently test node delays and return {node_name: delay_ms} for live nodes."""
        if not names:
            return {}

        results: dict[str, int] = {}
        workers = max(1, min(int(max_workers), len(names)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {
                executor.submit(self.test_node_delay, name, url, timeout_ms): name
                for name in names
            }
            for future in concurrent.futures.as_completed(future_map):
                name = future_map[future]
                try:
                    delay = future.result()
                    if delay is not None and delay > 0:
                        results[name] = delay
                except Exception:
                    continue
        return results

    def select_node(self, group: str, name: str, timeout: float | None = None) -> bool:
        """Switch the active node in `group` to `name`."""
        encoded = quote(group, safe="")
        try:
            resp = self._session.put(
                self._url(f"/proxies/{encoded}"),
                json={"name": name},
                headers=self._headers(),
                timeout=timeout or self.default_timeout,
            )
            return resp.status_code in (200, 204)
        except requests.RequestException as exc:
            logger.warning("select_node(%s -> %s) failed: %s", group, name, exc)
            return False

    def close_all_connections(self, timeout: float | None = None) -> bool:
        """Force-close all active connections in Mihomo so stale sockets drop immediately."""
        try:
            resp = self._session.delete(
                self._url("/connections"),
                headers=self._headers(),
                timeout=timeout or self.default_timeout,
            )
            return resp.status_code in (200, 204)
        except requests.RequestException as exc:
            logger.warning("close_all_connections() failed: %s", exc)
            return False
