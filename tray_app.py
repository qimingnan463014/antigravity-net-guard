"""Windows system tray application for Antigravity Net Guard (pure ctypes + PIL)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from typing import Any
import winreg

from PIL import Image, ImageDraw

from guard_engine import GuardEngine, GuardState, setup_logging
from health_probe import probe_health
from mihomo_client import MihomoClient, load_config

APP_NAME = "Antigravity Net Guard"
MUTEX_NAME = "Local\\AntigravityNetGuard_SingleInstance"

# Win32 constants
ERROR_ALREADY_EXISTS = 183
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_HOTKEY = 0x0312
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_REFRESH_UI = WM_USER + 21
WM_SHOW_BALLOON = WM_USER + 22

WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_LEFTALIGN = 0x0000

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "AntigravityNetGuard"

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

HOTKEY_ID = 1001
TIMER_ID = 2001

IDM_STATUS = 3000
IDM_SWITCH_NOW = 3001
IDM_WAKE_RETRY = 3002
IDM_TOGGLE_PAUSE = 3003
IDM_CLEAR_BLACKLIST = 3004
IDM_OPEN_LOG = 3005
IDM_OPEN_CONFIG = 3006
IDM_TOGGLE_AUTOSTART = 3008
IDM_EXIT = 3007

# Win32 64-bit safe types
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _setup_win32_apis() -> tuple[Any, Any, Any]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.LPVOID,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL

    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    return kernel32, user32, shell32


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse hotkey string like 'Ctrl+Alt+Shift+N' into (modifiers, virtual_key)."""
    mods = MOD_NOREPEAT
    vk = 0
    for part in (spec or "Ctrl+Alt+Shift+N").split("+"):
        token = part.strip().upper()
        if not token:
            continue
        if token in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif token == "ALT":
            mods |= MOD_ALT
        elif token == "SHIFT":
            mods |= MOD_SHIFT
        elif token in ("WIN", "SUPER", "META"):
            mods |= MOD_WIN
        elif len(token) == 1 and ("A" <= token <= "Z" or "0" <= token <= "9"):
            vk = ord(token)
        elif token.startswith("F") and token[1:].isdigit():
            num = int(token[1:])
            if 1 <= num <= 12:
                vk = 0x70 + (num - 1)
    if vk == 0:
        mods = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT
        vk = ord("N")
    return mods, vk


def ensure_tray_icons(assets_dir: Path) -> dict[str, Path]:
    """Generate crisp 4-color status .ico files using Pillow if missing."""
    assets_dir.mkdir(parents=True, exist_ok=True)
    specs = {
        "green": ((34, 197, 94, 255), (21, 128, 61, 255), (255, 255, 255, 255)),
        "yellow": ((245, 158, 11, 255), (180, 83, 9, 255), (255, 255, 255, 255)),
        "red": ((239, 68, 68, 255), (153, 27, 27, 255), (255, 255, 255, 255)),
        "gray": ((148, 163, 184, 255), (71, 85, 105, 255), (255, 255, 255, 255)),
    }
    paths: dict[str, Path] = {}
    for color_key, (fill, border, inner) in specs.items():
        ico_path = assets_dir / f"icon_{color_key}.ico"
        paths[color_key] = ico_path
        if ico_path.is_file():
            continue

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Outer colored circle with dark border
        draw.ellipse((4, 4, 60, 60), fill=fill, outline=border, width=4)
        # Inner stylized 'A' / shield chevron
        draw.polygon([(32, 16), (47, 46), (40, 46), (32, 29), (24, 46), (17, 46)], fill=inner)
        draw.rectangle((25, 36, 39, 41), fill=inner)
        img.save(ico_path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
    return paths


def get_runtime_base_dir() -> Path:
    """Return persistent directory next to .exe when frozen, or next to tray_app.py otherwise."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _startup_lnk_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "AntigravityNetGuard.lnk"


def is_autostart_enabled() -> bool:
    """Check whether Windows autostart is enabled via HKCU Run key or Startup shortcut."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
            if isinstance(val, str) and val.strip():
                return True
    except OSError:
        pass
    try:
        return _startup_lnk_path().is_file()
    except OSError:
        return False


def set_autostart_enabled(enable: bool, base_dir: Path) -> bool:
    """Toggle Windows current-user autostart via HKCU Run key (no UAC needed)."""
    lnk = _startup_lnk_path()
    if enable:
        if getattr(sys, "frozen", False):
            cmd = f'"{Path(sys.executable).resolve()}"'
        else:
            vbs = base_dir / "start_guard.vbs"
            if vbs.is_file():
                cmd = f'wscript.exe "{vbs.resolve()}"'
            else:
                cmd = f'"{Path(sys.executable).resolve()}" "{(base_dir / "tray_app.py").resolve()}"'
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH) as key:
                winreg.SetValueEx(key, RUN_REG_NAME, 0, winreg.REG_SZ, cmd)
            # Clean up legacy Startup shortcut to avoid duplicate launch
            if lnk.is_file():
                try:
                    lnk.unlink()
                except OSError:
                    pass
            return True
        except OSError:
            return False
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                try:
                    winreg.DeleteValue(key, RUN_REG_NAME)
                except FileNotFoundError:
                    pass
        except OSError:
            pass
        if lnk.is_file():
            try:
                lnk.unlink()
            except OSError:
                pass
        return True


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


class TrayApplication:
    """Win32 system tray host wrapping GuardEngine."""

    def __init__(self, base_dir: Path, config_path: Path) -> None:
        self.base_dir = base_dir
        self.config_path = config_path
        self.logger = setup_logging(base_dir)
        self.config = load_config(config_path)

        self.kernel32, self.user32, self.shell32 = _setup_win32_apis()
        self._mutex_handle: Any = None
        self._hwnd: Any = None
        self._icons: dict[str, Any] = {}
        self._taskbar_created_msg: int = 0
        self._hotkey_registered = False
        self._balloon_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._wndproc_cb = WNDPROC(self._wnd_proc)

        self.engine = GuardEngine(
            config=self.config,
            on_state_change=self._on_engine_state_change,
            on_notify=self._on_engine_notify,
            base_dir=base_dir,
            enable_log_watcher=True,
        )

    def acquire_single_instance(self) -> bool:
        handle = self.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self.kernel32.CloseHandle(handle)
            return False
        self._mutex_handle = handle
        return True

    def _load_icons(self) -> None:
        icon_paths = ensure_tray_icons(self.base_dir / "assets")
        for key, path in icon_paths.items():
            hicon = self.user32.LoadImageW(
                None,
                str(path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if hicon:
                self._icons[key] = hicon

    def _destroy_icons(self) -> None:
        for hicon in self._icons.values():
            try:
                self.user32.DestroyIcon(hicon)
            except Exception:
                pass
        self._icons.clear()

    def _icon_for_state(self, state: GuardState) -> Any:
        if state == GuardState.RUNNING_OK:
            return self._icons.get("green")
        if state == GuardState.SWITCHING:
            return self._icons.get("yellow")
        if state == GuardState.ALL_DOWN_SLEEPING:
            return self._icons.get("red")
        return self._icons.get("gray")

    def _format_tooltip(self, snap: dict[str, Any]) -> str:
        state: GuardState = snap["state"]
        node = snap.get("current_node") or "未知"
        probe = snap.get("last_probe")

        if state == GuardState.RUNNING_OK:
            if probe and probe.ok:
                tip = f"{APP_NAME} [正常]\n{node}\n{probe.country or '?'} {probe.latency_ms}ms"
            else:
                tip = f"{APP_NAME} [正常]\n{node}"
        elif state == GuardState.SWITCHING:
            tip = f"{APP_NAME} [换网中]\n正在筛选并验证可用节点..."
        elif state == GuardState.ALL_DOWN_SLEEPING:
            rem = snap.get("remaining_sleep_sec", 0)
            tip = f"{APP_NAME} [全灭休眠]\n约 {rem} 秒后自动重试 (右键可立即重试)"
        elif state == GuardState.CONTROLLER_OFFLINE:
            tip = f"{APP_NAME} [未连接9090]\n等待 FlClash 开启外部控制器..."
        else:
            tip = f"{APP_NAME} [已暂停]\n当前节点: {node}"

        return _truncate(tip, 120)

    def _build_nid(self, snap: dict[str, Any]) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._icon_for_state(snap["state"])
        nid.szTip = self._format_tooltip(snap)
        return nid

    def _add_tray_icon(self) -> None:
        if not self._hwnd:
            return
        nid = self._build_nid(self.engine.get_status_snapshot())
        self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def _update_tray_icon(self) -> None:
        if not self._hwnd:
            return
        nid = self._build_nid(self.engine.get_status_snapshot())
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_tray_icon(self) -> None:
        if not self._hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def _show_balloon(self, title: str, message: str) -> None:
        if not self._hwnd:
            return
        snap = self.engine.get_status_snapshot()
        nid = self._build_nid(snap)
        nid.uFlags |= NIF_INFO
        nid.szInfoTitle = _truncate(title, 60)
        nid.szInfo = _truncate(message, 250)
        nid.dwInfoFlags = NIIF_INFO
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _on_engine_state_change(self, _snap: dict[str, Any]) -> None:
        if self._hwnd:
            self.user32.PostMessageW(self._hwnd, WM_REFRESH_UI, 0, 0)

    def _on_engine_notify(self, title: str, message: str) -> None:
        self._balloon_queue.put((title, message))
        if self._hwnd:
            self.user32.PostMessageW(self._hwnd, WM_SHOW_BALLOON, 0, 0)

    def _show_context_menu(self) -> None:
        # Sync latest active node from local 9090 (<2ms) so manual FlClash clicks show up immediately
        self.engine.refresh_active_node_now()
        snap = self.engine.get_status_snapshot()
        state: GuardState = snap["state"]
        node = snap.get("current_node") or "未检测"
        paused = bool(snap.get("paused"))
        bl_count = int(snap.get("blacklist_count", 0))
        hotkey_label = str(self.config.get("hotkey", "Ctrl+Alt+Shift+N"))
        autostart_on = is_autostart_enabled()

        state_zh = {
            GuardState.RUNNING_OK: "正常",
            GuardState.SWITCHING: "换网中",
            GuardState.ALL_DOWN_SLEEPING: f"全灭休眠({snap.get('remaining_sleep_sec', 0)}s)",
            GuardState.CONTROLLER_OFFLINE: "未连9090",
            GuardState.PAUSED: "已暂停",
        }.get(state, state.value)

        status_text = _truncate(f"状态: {state_zh} | 节点: {node}", 80)
        pause_text = "恢复自动换网" if paused else "暂停自动换网"
        bl_text = f"清空节点黑名单 ({bl_count})"
        autostart_flags = MF_STRING | (MF_CHECKED if autostart_on else 0)

        menu = self.user32.CreatePopupMenu()
        try:
            self.user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, IDM_STATUS, status_text)
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(
                menu, MF_STRING, IDM_SWITCH_NOW, f"立即换网 ({hotkey_label})"
            )
            self.user32.AppendMenuW(menu, MF_STRING, IDM_WAKE_RETRY, "立即重新检测 / 唤醒重试")
            self.user32.AppendMenuW(menu, MF_STRING, IDM_TOGGLE_PAUSE, pause_text)
            self.user32.AppendMenuW(menu, MF_STRING, IDM_CLEAR_BLACKLIST, bl_text)
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, autostart_flags, IDM_TOGGLE_AUTOSTART, "开机自动启动")
            self.user32.AppendMenuW(menu, MF_STRING, IDM_OPEN_LOG, "打开运行日志")
            self.user32.AppendMenuW(menu, MF_STRING, IDM_OPEN_CONFIG, "打开配置文件")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, IDM_EXIT, "退出")

            pt = wintypes.POINT()
            self.user32.GetCursorPos(ctypes.byref(pt))
            self.user32.SetForegroundWindow(self._hwnd)
            self.user32.TrackPopupMenu(
                menu,
                TPM_LEFTALIGN | TPM_RIGHTBUTTON,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            self.user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
        finally:
            self.user32.DestroyMenu(menu)

    def _open_file_in_shell(self, path: Path) -> None:
        try:
            if path.exists():
                os.startfile(str(path))
            else:
                subprocess.Popen(["notepad.exe", str(path)])
        except Exception as exc:
            self.logger.warning("Failed to open %s: %s", path, exc)

    def _handle_command(self, cmd_id: int) -> None:
        if cmd_id == IDM_SWITCH_NOW:
            self.engine.trigger_manual_switch(reason="tray_menu")
        elif cmd_id == IDM_WAKE_RETRY:
            self.engine.wake_up()
        elif cmd_id == IDM_TOGGLE_PAUSE:
            self.engine.toggle_pause()
        elif cmd_id == IDM_CLEAR_BLACKLIST:
            cleared = self.engine.clear_blacklist()
            self._show_balloon(APP_NAME, f"已清空 {cleared} 个黑名单节点")
        elif cmd_id == IDM_TOGGLE_AUTOSTART:
            new_state = not is_autostart_enabled()
            if set_autostart_enabled(new_state, self.base_dir):
                self._show_balloon(APP_NAME, "已开启开机自动启动" if new_state else "已关闭开机自动启动")
        elif cmd_id == IDM_OPEN_LOG:
            self._open_file_in_shell(self.base_dir / "logs" / "guard.log")
        elif cmd_id == IDM_OPEN_CONFIG:
            self._open_file_in_shell(self.config_path)
        elif cmd_id == IDM_EXIT:
            self.user32.DestroyWindow(self._hwnd)

    def _wnd_proc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        if msg == self._taskbar_created_msg and self._taskbar_created_msg != 0:
            self.logger.info("Explorer restarted (TaskbarCreated); restoring tray icon")
            self._add_tray_icon()
            return 0

        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu()
            elif event == WM_LBUTTONDBLCLK:
                self.engine.wake_up()
            return 0

        if msg == WM_COMMAND:
            self._handle_command(wparam & 0xFFFF)
            return 0

        if msg == WM_HOTKEY and wparam == HOTKEY_ID:
            self.logger.info("Global hotkey triggered")
            self.engine.trigger_manual_switch(reason="hotkey")
            return 0

        if msg == WM_REFRESH_UI:
            self._update_tray_icon()
            return 0

        if msg == WM_SHOW_BALLOON:
            while not self._balloon_queue.empty():
                try:
                    title, text = self._balloon_queue.get_nowait()
                    self._show_balloon(title, text)
                except queue.Empty:
                    break
            return 0

        if msg == WM_TIMER and wparam == TIMER_ID:
            if self.engine.state == GuardState.ALL_DOWN_SLEEPING:
                self._update_tray_icon()
            return 0

        if msg == WM_CLOSE:
            self.user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            self.user32.KillTimer(hwnd, TIMER_ID)
            if self._hotkey_registered:
                self.user32.UnregisterHotKey(hwnd, HOTKEY_ID)
                self._hotkey_registered = False
            self._remove_tray_icon()
            self.user32.PostQuitMessage(0)
            return 0

        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> int:
        if not self.acquire_single_instance():
            self.logger.info("Another instance is already running; exiting.")
            return 0

        try:
            self._load_icons()
            hinst = self.kernel32.GetModuleHandleW(None)
            class_name = "AntigravityNetGuardTrayWindow"

            wc = WNDCLASSW()
            wc.lpfnWndProc = self._wndproc_cb
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            self.user32.RegisterClassW(ctypes.byref(wc))

            self._taskbar_created_msg = self.user32.RegisterWindowMessageW("TaskbarCreated")
            self._hwnd = self.user32.CreateWindowExW(
                0,
                class_name,
                APP_NAME,
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                hinst,
                None,
            )
            if not self._hwnd:
                self.logger.error("Failed to create hidden Win32 window")
                return 1

            self._add_tray_icon()

            mods, vk = parse_hotkey(str(self.config.get("hotkey", "Ctrl+Alt+Shift+N")))
            if self.user32.RegisterHotKey(self._hwnd, HOTKEY_ID, mods, vk):
                self._hotkey_registered = True
                self.logger.info("Registered global hotkey: %s", self.config.get("hotkey"))
            else:
                self.logger.warning(
                    "Could not register global hotkey '%s' (err=%d)",
                    self.config.get("hotkey"),
                    ctypes.get_last_error(),
                )

            self.user32.SetTimer(self._hwnd, TIMER_ID, 1000, None)
            self.engine.start()
            self._show_balloon(
                APP_NAME,
                f"已启动守护（快捷键 {self.config.get('hotkey', 'Ctrl+Alt+Shift+N')} 一键换网）\n右键托盘绿色 A 图标可操作",
            )

            msg = wintypes.MSG()
            while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                self.user32.TranslateMessage(ctypes.byref(msg))
                self.user32.DispatchMessageW(ctypes.byref(msg))
            return 0
        finally:
            self.engine.stop()
            self._destroy_icons()
            if self._mutex_handle:
                self.kernel32.CloseHandle(self._mutex_handle)
                self._mutex_handle = None


def run_check_only(config_path: Path) -> int:
    """Single-shot CLI diagnostic mode (no tray, no mutex)."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    cfg = load_config(config_path)
    controller_url = str(cfg.get("controller_url", ""))
    secret = str(cfg.get("controller_secret", ""))
    proxy_url = str(cfg.get("proxy_url", ""))
    target_group = str(cfg.get("target_group", "") or "")
    exclude_keywords = list(cfg.get("exclude_name_keywords", []))
    blocked_countries = list(cfg.get("blocked_countries", []))
    probe_timeout = float(cfg.get("probe_timeout_sec", 6.0))

    client = MihomoClient(controller_url=controller_url, secret=secret)
    reachable = client.is_reachable()
    if reachable:
        target_group = client.resolve_target_group(target_group)

    print("=== Antigravity Net Guard --check-only ===")
    print(f"Config         : {config_path}")
    print(f"Controller URL : {controller_url} ({'REACHABLE' if reachable else 'OFFLINE'})")
    print(f"Proxy URL      : {proxy_url}")
    print(f"Target Group   : {target_group or '(auto)'}")

    if reachable:
        try:
            group_state = client.get_group_state(target_group)
            candidates = client.list_candidate_nodes(target_group, exclude_keywords)
            print(f"Current Node   : {group_state.get('now', '(unknown)')}")
            print(f"Candidates     : {len(candidates)} real nodes")
        except Exception as exc:
            print(f"Group Query Err: {exc}")
    else:
        print("Hint           : 请在 FlClash 中开启【外部控制器 (External Controller)】监听 127.0.0.1:9090。")

    probe = probe_health(proxy_url, blocked_countries, timeout_sec=probe_timeout)
    print(
        f"Health Probe   : ok={probe.ok} | kind={probe.kind} | "
        f"country={probe.country or '?'} | ip={probe.ip or '?'} | "
        f"latency={probe.latency_ms}ms | detail={probe.detail}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity Net Guard")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Run a single diagnostic check and print controller & probe status without starting tray.",
    )
    parser.add_argument(
        "--config",
        default="",
        help="Path to config.json (defaults to config.json next to tray_app.py).",
    )
    args = parser.parse_args(argv)

    base_dir = get_runtime_base_dir()
    config_path = Path(args.config) if args.config else base_dir / "config.json"

    if args.check_only:
        return run_check_only(config_path)

    app = TrayApplication(base_dir=base_dir, config_path=config_path)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
