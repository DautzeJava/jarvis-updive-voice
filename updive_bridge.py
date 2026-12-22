"""Bridge to UpDive Desktop Engine & Visual Overlay (with built-in standalone fallback).

When UpDive (https://github.com/DrCarmine/UpDive-Skydive-Antigravity) is present locally
(default: %USERPROFILE%\\UpDive or UPDIVE_PATH), this bridge imports UpDive's DPI-aware
DesktopEngine directly and forwards cursor/annotation events to UpDive's live overlay daemon.

If UpDive is not installed on the machine, it falls back to a self-contained pure-Python
Windows desktop engine so all PC control tools remain functional out of the box.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import mss
import psutil
import pyautogui
import pyperclip
from PIL import Image as PILImage

from file_navigator import FastFileNavigator

IPC_HOST = "127.0.0.1"
IPC_PORT = 47621


def _find_updive_dir() -> Path | None:
    """Locate an existing local UpDive installation if available."""
    candidates: list[Path] = []
    env_path = os.environ.get("UPDIVE_PATH")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(Path.home() / "UpDive")
    candidates.append(Path.home() / "Desktop" / "UpDive")

    for candidate in candidates:
        if (candidate / "desktop_engine.py").is_file():
            return candidate
    return None


class UpDiveOverlayClient:
    """Lightweight TCP IPC client for UpDive's PySide6 visual overlay daemon."""

    def __init__(self, updive_dir: Path | None) -> None:
        self.updive_dir = updive_dir
        self._overlay_script = (updive_dir / "overlay_daemon.py") if updive_dir else None
        self._updive_python = (
            (updive_dir / ".venv" / "Scripts" / "python.exe") if updive_dir else None
        )

    def _send_raw(self, payload: dict[str, Any], timeout: float = 0.4) -> bool:
        try:
            with socket.create_connection((IPC_HOST, IPC_PORT), timeout=timeout) as sock:
                sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                sock.recv(256)
            return True
        except OSError:
            return False

    def ensure_running(self) -> bool:
        if self._send_raw({"cmd": "ping"}, timeout=0.2):
            return True
        if not self._overlay_script or not self._overlay_script.is_file():
            return False
        exe = (
            str(self._updive_python)
            if (self._updive_python and self._updive_python.is_file())
            else sys.executable
        )
        try:
            subprocess.Popen(
                [exe, str(self._overlay_script)],
                cwd=str(self.updive_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except Exception:
            return False

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._send_raw({"cmd": "ping"}, timeout=0.3):
                return True
            time.sleep(0.2)
        return False

    def send(self, payload: dict[str, Any], auto_launch: bool = False) -> bool:
        if self._send_raw(payload):
            return True
        if auto_launch and self.ensure_running():
            return self._send_raw(payload)
        return False


class FallbackDesktopEngine:
    """Self-contained Windows desktop controller when UpDive is not installed."""

    def __init__(self, on_cursor_event: Callable[[int, int, str], None] | None = None) -> None:
        self.stop_event = threading.Event()
        self._on_cursor_event = on_cursor_event
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.03
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass

    def request_stop(self) -> None:
        self.stop_event.set()

    def clear_stop(self) -> None:
        self.stop_event.clear()

    def get_screen_info(self) -> dict[str, Any]:
        with mss.mss() as sct:
            monitors = [dict(m) for m in sct.monitors]
        x, y = pyautogui.position()
        return {"monitors": monitors, "cursor": {"x": x, "y": y}}

    def capture_screen_jpeg(
        self, monitor: int = 1, max_width: int = 1024, quality: int = 60
    ) -> tuple[bytes, dict[str, Any]]:
        with mss.mss() as sct:
            idx = monitor if 0 <= monitor < len(sct.monitors) else 1
            mon = sct.monitors[idx]
            shot = sct.grab(mon)
            img = PILImage.frombytes("RGB", shot.size, shot.rgb)
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))), PILImage.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), {"monitor": mon, "width": img.width, "height": img.height}

    def list_windows(self, include_minimized: bool = False) -> dict[str, Any]:
        user32 = ctypes.windll.user32
        windows: list[dict[str, Any]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            if not include_minimized and user32.IsIconic(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name = ""
            try:
                proc_name = psutil.Process(pid.value).name()
            except Exception:
                pass
            windows.append({"hwnd": int(hwnd), "title": title, "process": proc_name})
            return True

        user32.EnumWindows(WNDENUMPROC(_enum), 0)
        return {"windows": windows[:40]}

    def focus_window(
        self,
        title_substring: str | None = None,
        hwnd: int | None = None,
        action: str = "focus",
    ) -> dict[str, Any]:
        user32 = ctypes.windll.user32
        target_hwnd = hwnd
        if target_hwnd is None and title_substring:
            needle = title_substring.lower()
            for w in self.list_windows(include_minimized=True)["windows"]:
                if needle in w["title"].lower() or needle in w["process"].lower():
                    target_hwnd = w["hwnd"]
                    break
        if not target_hwnd:
            return {"ok": False, "error": f"Window not found: {title_substring}"}
        if action == "minimize":
            user32.ShowWindow(target_hwnd, 6)
        elif action == "maximize":
            user32.ShowWindow(target_hwnd, 3)
        elif action == "restore":
            user32.ShowWindow(target_hwnd, 9)
        elif action == "close":
            user32.PostMessageW(target_hwnd, 0x0010, 0, 0)
        else:
            user32.ShowWindow(target_hwnd, 9)
            user32.SetForegroundWindow(target_hwnd)
        return {"ok": True, "hwnd": target_hwnd, "action": action}

    def launch_app(
        self, command: str, args: list[str] | None = None, wait_seconds: float = 1.0
    ) -> dict[str, Any]:
        try:
            if command.startswith(("http://", "https://")):
                os.startfile(command)  # type: ignore[attr-defined]
            elif args:
                subprocess.Popen([command, *args])
            else:
                try:
                    os.startfile(command)  # type: ignore[attr-defined]
                except OSError:
                    subprocess.Popen(command, shell=True)
            if wait_seconds > 0:
                time.sleep(min(wait_seconds, 5.0))
            return {"ok": True, "launched": command}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def inspect_ui_tree(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "error": "UI Automation tree requires UpDive DesktopEngine."}

    def mouse_action(
        self,
        action: str = "click",
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
        clicks: int = 1,
        amount: int = 0,
        to_x: int | None = None,
        to_y: int | None = None,
        duration: float = 0.15,
    ) -> dict[str, Any]:
        if self.stop_event.is_set():
            return {"ok": False, "error": "Stopped by user"}
        if x is not None and y is not None:
            pyautogui.moveTo(int(x), int(y), duration=max(0.0, duration))
        if action == "move":
            pass
        elif action == "click":
            pyautogui.click(button=button, clicks=clicks)
        elif action == "double_click":
            pyautogui.doubleClick(button=button)
        elif action == "right_click":
            pyautogui.rightClick()
        elif action == "scroll":
            pyautogui.scroll(int(amount))
        elif action == "drag" and to_x is not None and to_y is not None:
            pyautogui.dragTo(int(to_x), int(to_y), duration=max(0.1, duration), button=button)
        return {"ok": True, "action": action, "x": x, "y": y}

    def keyboard_action(
        self,
        action: str = "type_text",
        text: str | None = None,
        key: str | None = None,
        keys: list[str] | None = None,
        use_clipboard: bool = True,
    ) -> dict[str, Any]:
        if self.stop_event.is_set():
            return {"ok": False, "error": "Stopped by user"}
        if action == "type_text" and text is not None:
            if use_clipboard:
                pyperclip.copy(text)
                pyautogui.hotkey("ctrl", "v")
            else:
                pyautogui.write(text, interval=0.01)
        elif action == "press_key" and key:
            pyautogui.press(key)
        elif action == "hotkey" and keys:
            pyautogui.hotkey(*keys)
        return {"ok": True, "action": action}

    def wait(self, seconds: float = 1.0) -> dict[str, Any]:
        time.sleep(max(0.1, min(float(seconds), 10.0)))
        return {"ok": True, "waited": seconds}


class UpDiveDesktopBridge:
    """Unified wrapper exposing UpDive DesktopEngine + visual overlay annotations."""

    def __init__(self, enable_overlay: bool = True) -> None:
        self.updive_dir = _find_updive_dir()
        self.overlay = UpDiveOverlayClient(self.updive_dir) if enable_overlay else None
        self.using_updive = False
        self.navigator = FastFileNavigator()

        def _on_cursor(x: int, y: int, kind: str) -> None:
            if self.overlay:
                self.overlay.send({"cmd": "cursor", "x": x, "y": y, "kind": kind}, auto_launch=True)

        if self.updive_dir is not None:
            updive_str = str(self.updive_dir)
            if updive_str not in sys.path:
                sys.path.insert(0, updive_str)
            try:
                from desktop_engine import DesktopEngine  # type: ignore[import-not-found]

                self.engine: Any = DesktopEngine(on_cursor_event=_on_cursor)
                self.using_updive = True
            except Exception as exc:
                print(f"[UpDive] Could not load UpDive DesktopEngine ({exc}); using fallback engine.")
                self.engine = FallbackDesktopEngine(on_cursor_event=_on_cursor)
        else:
            self.engine = FallbackDesktopEngine(on_cursor_event=_on_cursor)

    def start_overlay(self) -> bool:
        if not self.overlay:
            return False
        ok = self.overlay.ensure_running()
        if ok:
            self.overlay.send({"cmd": "set_overlay", "visible": True, "status": "Jarvis • Actif"})
        return ok

    def set_overlay_status(self, status: str, visible: bool = True) -> None:
        if self.overlay:
            self.overlay.send({"cmd": "set_overlay", "visible": visible, "status": status})

    def draw_annotation(self, **kwargs: Any) -> dict[str, Any]:
        if not self.overlay:
            return {"ok": False, "error": "Overlay disabled"}
        ok = self.overlay.send({"cmd": "annotate", **kwargs}, auto_launch=True)
        return {"ok": ok, "annotation": kwargs}

    def clear_annotations(self) -> dict[str, Any]:
        if self.overlay:
            self.overlay.send({"cmd": "clear_annotations"})
        return {"ok": True}

    def request_stop(self) -> None:
        self.engine.request_stop()
        self.clear_annotations()

    def clear_stop(self) -> None:
        self.engine.clear_stop()

    def capture_screen_jpeg(
        self, monitor: int = 1, max_width: int = 1024, quality: int = 55
    ) -> tuple[bytes, dict[str, Any]]:
        return self.engine.capture_screen_jpeg(monitor, max_width, quality)

    def execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a Gemini function call to the underlying desktop engine."""
        try:
            self.clear_stop()
            if name == "search_files":
                return self.navigator.search_files(**args)
            if name == "open_file_or_folder":
                return self.navigator.open_file_or_folder(**args)
            if name == "list_directory":
                return self.navigator.list_directory(**args)
            if name == "get_recent_files":
                return self.navigator.get_recent_files(**args)
            if name == "find_and_launch_app":
                return self.navigator.find_and_launch_app(**args)
            if name == "web_search":
                return self.navigator.web_search(**args)
            if name == "refresh_file_index":
                return self.navigator.rebuild_index()
            if name == "get_screen_info":
                return self.engine.get_screen_info()
            if name == "list_windows":
                return self.engine.list_windows(**args)
            if name == "focus_window":
                return self.engine.focus_window(**args)
            if name == "launch_app":
                return self.engine.launch_app(**args)
            if name == "inspect_ui_tree":
                return self.engine.inspect_ui_tree(**args)
            if name == "mouse_action":
                return self.engine.mouse_action(**args)
            if name == "keyboard_action":
                return self.engine.keyboard_action(**args)
            if name == "wait":
                return self.engine.wait(**args)
            if name == "draw_annotation":
                return self.draw_annotation(**args)
            if name == "clear_annotations":
                return self.clear_annotations()
            return {"ok": False, "error": f"Unknown tool: {name}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
