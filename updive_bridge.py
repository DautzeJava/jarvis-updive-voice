"""Hardened Bridge to UpDive Desktop Engine, Visual Overlay & Ground-Truth Action Verification.

Key reliability guarantees:
1. Adapts tool kwargs cleanly between UpDive's real DesktopEngine (e.g. scroll_amount, keys=[key])
   and the built-in pure-Python fallback engine — eliminating silent TypeError failures.
2. Fixes UpDive overlay IPC commands ('clear' instead of 'clear_annotations', plus speaking_start/
   speaking_done notifications and updive_stop.flag polling).
3. Performs Ground-Truth Post-Action Verification on every mutating tool:
   - Active foreground window comparison (before vs after)
   - Screen pixel-delta % verification on GUI actions (mouse/keyboard/focus)
   - Never returns fake ok=True for missing args or failed launches.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import mss
import numpy as np
import psutil
import pyautogui
import pyperclip
from PIL import Image as PILImage

from file_navigator import FastFileNavigator

IPC_HOST = "127.0.0.1"
IPC_PORT = 47621


def _find_updive_dir() -> Path | None:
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


def _get_foreground_window_info() -> dict[str, Any]:
    """Return the current Win32 foreground window's hwnd, title, and process name."""
    if os.name != "nt":
        return {"hwnd": 0, "title": "", "process": ""}
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return {"hwnd": 0, "title": "", "process": ""}
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            try:
                proc_name = psutil.Process(pid.value).name()
            except Exception:
                pass
        return {"hwnd": hwnd, "title": title, "process": proc_name}
    except Exception:
        return {"hwnd": 0, "title": "", "process": ""}


def _capture_thumbnail_gray() -> np.ndarray | None:
    """Fast low-res grayscale thumbnail (~160x90) for before/after visual delta checks."""
    try:
        with mss.mss() as sct:
            idx = 1 if len(sct.monitors) > 1 else 0
            shot = sct.grab(sct.monitors[idx])
            img = PILImage.frombytes("RGB", shot.size, shot.rgb).resize((160, 90)).convert("L")
            return np.asarray(img, dtype=np.int16)
    except Exception:
        return None


def _compute_screen_delta_pct(before: np.ndarray | None, after: np.ndarray | None) -> float:
    if before is None or after is None or before.shape != after.shape:
        return -1.0
    diff = np.abs(after - before)
    changed_pixels = float(np.count_nonzero(diff > 12))
    return round((changed_pixels / float(diff.size)) * 100.0, 2)


class UpDiveOverlayClient:
    """Non-blocking TCP IPC client for UpDive's PySide6 visual overlay daemon."""

    def __init__(self, updive_dir: Path | None) -> None:
        self.updive_dir = updive_dir
        self._overlay_script = (updive_dir / "overlay_daemon.py") if updive_dir else None
        self._updive_python = (
            (updive_dir / ".venv" / "Scripts" / "python.exe") if updive_dir else None
        )
        self._launch_failed_until: float = 0.0

    def _send_raw(self, payload: dict[str, Any], timeout: float = 0.25) -> bool:
        try:
            with socket.create_connection((IPC_HOST, IPC_PORT), timeout=timeout) as sock:
                sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                sock.recv(256)
            return True
        except OSError:
            return False

    def ensure_running(self) -> bool:
        if self._send_raw({"cmd": "ping"}, timeout=0.15):
            return True
        if time.monotonic() < self._launch_failed_until:
            return False
        if not self._overlay_script or not self._overlay_script.is_file():
            self._launch_failed_until = time.monotonic() + 30.0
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
            self._launch_failed_until = time.monotonic() + 30.0
            return False

        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            if self._send_raw({"cmd": "ping"}, timeout=0.25):
                return True
            time.sleep(0.15)
        self._launch_failed_until = time.monotonic() + 20.0
        return False

    def send(self, payload: dict[str, Any], auto_launch: bool = False) -> bool:
        if self._send_raw(payload):
            return True
        if auto_launch and self.ensure_running():
            return self._send_raw(payload)
        return False


class FallbackDesktopEngine:
    """Hardened self-contained Windows desktop controller when UpDive is not installed."""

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
        return {
            "ok": True,
            "monitors": monitors,
            "active_window": _get_foreground_window_info(),
            "cursor": {"x": x, "y": y},
        }

    def capture_screen_jpeg(
        self, monitor: int = 1, max_width: int = 1024, quality: int = 60
    ) -> tuple[bytes, dict[str, Any]]:
        with mss.mss() as sct:
            if 0 <= monitor < len(sct.monitors):
                idx = monitor
            else:
                idx = 1 if len(sct.monitors) > 1 else 0
            mon = sct.monitors[idx]
            shot = sct.grab(mon)
            img = PILImage.frombytes("RGB", shot.size, shot.rgb)
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))), PILImage.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), {"monitor": mon, "width": img.width, "height": img.height}

    def _enumerate_all_windows(self, include_minimized: bool = False) -> list[dict[str, Any]]:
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
        return windows

    def list_windows(self, include_minimized: bool = False) -> dict[str, Any]:
        all_wins = self._enumerate_all_windows(include_minimized=include_minimized)
        return {"ok": True, "count": len(all_wins), "windows": all_wins[:50]}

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
            for w in self._enumerate_all_windows(include_minimized=True):
                if needle in w["title"].lower() or needle in w["process"].lower():
                    target_hwnd = w["hwnd"]
                    break
        if not target_hwnd:
            return {"ok": False, "error": f"Fenêtre introuvable : {title_substring}"}

        if action == "minimize":
            user32.ShowWindow(target_hwnd, 6)
            return {"ok": True, "hwnd": target_hwnd, "action": action}
        if action == "maximize":
            user32.ShowWindow(target_hwnd, 3)
            return {"ok": True, "hwnd": target_hwnd, "action": action}
        if action == "restore":
            user32.ShowWindow(target_hwnd, 9)
            return {"ok": True, "hwnd": target_hwnd, "action": action}
        if action == "close":
            user32.PostMessageW(target_hwnd, 0x0010, 0, 0)
            return {"ok": True, "hwnd": target_hwnd, "action": action}
        if action == "focus":
            user32.ShowWindow(target_hwnd, 9)
            # Alt-key nudge bypasses Windows foreground focus lock reliably
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 0x0002, 0)
            fg_ok = bool(user32.SetForegroundWindow(target_hwnd))
            time.sleep(0.1)
            actual = _get_foreground_window_info()
            focused = fg_ok or actual.get("hwnd") == target_hwnd
            return {
                "ok": focused,
                "hwnd": target_hwnd,
                "action": action,
                "active_window": actual,
                "error": None if focused else "Windows a refusé le passage au premier plan.",
            }
        return {"ok": False, "error": f"Action de fenêtre inconnue : '{action}'"}

    def launch_app(
        self, command: str, args: list[str] | None = None, wait_seconds: float = 1.0
    ) -> dict[str, Any]:
        if not command or not command.strip():
            return {"ok": False, "error": "Commande vide."}
        try:
            if command.startswith(("http://", "https://")) or command.endswith(":"):
                os.startfile(command)  # type: ignore[attr-defined]
            elif args:
                exe = shutil.which(command) or command
                subprocess.Popen([exe, *args])
            else:
                exe = shutil.which(command) or shutil.which(f"{command}.exe")
                if exe:
                    subprocess.Popen([exe])
                else:
                    os.startfile(command)  # type: ignore[attr-defined]
            if wait_seconds > 0:
                time.sleep(min(float(wait_seconds), 4.0))
            return {"ok": True, "launched": command}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def inspect_ui_tree(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "error": "UI Automation tree nécessite UpDive DesktopEngine."}

    def mouse_action(
        self,
        action: str = "click",
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
        clicks: int = 1,
        amount: int = 0,
        scroll_amount: int | None = None,
        to_x: int | None = None,
        to_y: int | None = None,
        duration: float = 0.15,
    ) -> dict[str, Any]:
        if self.stop_event.is_set():
            return {"ok": False, "error": "Interrompu par l'utilisateur."}
        scroll_val = scroll_amount if scroll_amount is not None else amount
        if x is not None and y is not None:
            pyautogui.moveTo(int(x), int(y), duration=max(0.0, duration))
        if action == "move":
            if x is None or y is None:
                return {"ok": False, "error": "move exige x et y."}
        elif action == "click":
            pyautogui.click(button=button, clicks=clicks)
        elif action == "double_click":
            pyautogui.doubleClick(button=button)
        elif action == "right_click":
            pyautogui.rightClick()
        elif action == "scroll":
            if scroll_val == 0:
                return {"ok": False, "error": "scroll exige un amount non nul (positif haut, négatif bas)."}
            pyautogui.scroll(int(scroll_val))
        elif action == "drag":
            if to_x is None or to_y is None:
                return {"ok": False, "error": "drag exige to_x et to_y."}
            pyautogui.dragTo(int(to_x), int(to_y), duration=max(0.1, duration), button=button)
        else:
            return {"ok": False, "error": f"Action souris inconnue : '{action}'"}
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
            return {"ok": False, "error": "Interrompu par l'utilisateur."}
        if action == "type_text":
            if not text:
                return {"ok": False, "error": "type_text exige 'text'."}
            if use_clipboard:
                prev_clip: str | None = None
                try:
                    prev_clip = pyperclip.paste()
                except Exception:
                    pass
                pyperclip.copy(text)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.08)
                if prev_clip is not None:
                    try:
                        pyperclip.copy(prev_clip)
                    except Exception:
                        pass
            else:
                pyautogui.write(text, interval=0.01)
            return {"ok": True, "action": action, "chars": len(text)}
        if action == "press_key":
            target_key = key or (keys[0] if keys else None)
            if not target_key:
                return {"ok": False, "error": "press_key exige 'key'."}
            pyautogui.press(target_key)
            return {"ok": True, "action": action, "key": target_key}
        if action == "hotkey":
            if not keys:
                return {"ok": False, "error": "hotkey exige une liste 'keys'."}
            pyautogui.hotkey(*keys)
            return {"ok": True, "action": action, "keys": keys}
        return {"ok": False, "error": f"Action clavier inconnue : '{action}'"}

    def wait(self, seconds: float = 1.0) -> dict[str, Any]:
        time.sleep(max(0.1, min(float(seconds), 10.0)))
        return {"ok": True, "waited": seconds}


class UpDiveDesktopBridge:
    """Unified hardened bridge exposing FastFileNavigator + UpDive DesktopEngine + Verification."""

    def __init__(self, enable_overlay: bool = True) -> None:
        self.updive_dir = _find_updive_dir()
        self._stop_flag_path = (self.updive_dir / "updive_stop.flag") if self.updive_dir else None
        self.overlay = UpDiveOverlayClient(self.updive_dir) if enable_overlay else None
        self.using_updive = False
        self.navigator = FastFileNavigator()

        def _on_cursor(x: int, y: int, kind: str) -> None:
            # Never auto_launch inside cursor callback (would stall mouse actions up to 5s!)
            if self.overlay:
                self.overlay.send({"cmd": "cursor", "x": x, "y": y, "kind": kind}, auto_launch=False)

        if self.updive_dir is not None:
            updive_str = str(self.updive_dir)
            if updive_str not in sys.path:
                sys.path.insert(0, updive_str)
            try:
                from desktop_engine import DesktopEngine  # type: ignore[import-not-found]

                self.engine: Any = DesktopEngine(on_cursor_event=_on_cursor)
                self.using_updive = True
            except Exception as exc:
                print(f"[UpDive] Impossible de charger DesktopEngine ({exc}) — moteur intégré actif.")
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

    def notify_speaking(self, speaking: bool) -> None:
        """Inform UpDive overlay daemon so its microphone won't capture Jarvis's voice."""
        if self.overlay:
            self.overlay.send({"cmd": "speaking_start" if speaking else "speaking_done"})

    def draw_annotation(self, **kwargs: Any) -> dict[str, Any]:
        if not self.overlay:
            return {"ok": False, "error": "Overlay désactivé."}
        ok = self.overlay.send({"cmd": "annotate", **kwargs}, auto_launch=True)
        return {"ok": ok, "annotation": kwargs}

    def clear_annotations(self) -> dict[str, Any]:
        if not self.overlay:
            return {"ok": False, "error": "Overlay désactivé."}
        # UpDive overlay_daemon.py expects cmd == "clear" (NOT "clear_annotations")
        ok = self.overlay.send({"cmd": "clear"})
        return {"ok": ok}

    def check_user_stop(self) -> str | None:
        """Check both in-process stop_event and UpDive's floating STOP button flag file."""
        if getattr(self.engine, "stop_event", None) and self.engine.stop_event.is_set():
            return "Arrêt demandé par l'utilisateur (Esc)."
        if self._stop_flag_path and self._stop_flag_path.exists():
            try:
                raw = self._stop_flag_path.read_text(encoding="utf-8").strip()
                parts = raw.split("|", 1)
                ts = float(parts[0])
                reason = parts[1] if len(parts) > 1 else "Bouton STOP UpDive pressé"
                if time.time() - ts <= 8.0:
                    return reason
                self._stop_flag_path.unlink(missing_ok=True)
            except Exception:
                pass
        return None

    def request_stop(self) -> None:
        self.engine.request_stop()
        self.clear_annotations()

    def clear_stop(self) -> None:
        self.engine.clear_stop()
        if self._stop_flag_path and self._stop_flag_path.exists():
            try:
                self._stop_flag_path.unlink(missing_ok=True)
            except OSError:
                pass

    def capture_screen_jpeg(
        self, monitor: int = 1, max_width: int = 1024, quality: int = 55
    ) -> tuple[bytes, dict[str, Any]]:
        return self.engine.capture_screen_jpeg(monitor, max_width, quality)

    @staticmethod
    def _clean_kwargs(args: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
        return {k: v for k, v in args.items() if k in allowed and v is not None}

    def _verify_launch_or_open(
        self, before_fg: dict[str, Any], raw_result: dict[str, Any], wait_max: float = 1.2
    ) -> dict[str, Any]:
        """Poll briefly after launching an app/file to verify real foreground/window transition."""
        result = dict(raw_result)
        if not result.get("ok"):
            result["verified"] = False
            result["active_window"] = _get_foreground_window_info()
            return result

        deadline = time.monotonic() + wait_max
        after_fg = _get_foreground_window_info()
        window_changed = False
        while time.monotonic() < deadline:
            after_fg = _get_foreground_window_info()
            if (
                after_fg.get("hwnd") != before_fg.get("hwnd")
                or after_fg.get("title") != before_fg.get("title")
            ):
                window_changed = True
                break
            time.sleep(0.12)

        result["window_changed"] = window_changed
        result["active_window"] = after_fg
        result["verified"] = True if window_changed else False
        if not window_changed:
            result["verification_note"] = (
                "La commande OS a été envoyée sans erreur, mais la fenêtre au premier plan "
                "n'a pas encore changé (l'app met peut-être plus de temps à s'ouvrir ou s'est ouverte en arrière-plan)."
            )
        return result

    def _verify_gui_action(
        self,
        before_fg: dict[str, Any],
        before_thumb: np.ndarray | None,
        raw_result: dict[str, Any],
    ) -> dict[str, Any]:
        """Check both foreground window and screen visual pixel delta after click/type/focus."""
        result = dict(raw_result)
        if not result.get("ok"):
            result["verified"] = False
            result["active_window"] = _get_foreground_window_info()
            return result

        time.sleep(0.18)
        after_fg = _get_foreground_window_info()
        after_thumb = _capture_thumbnail_gray()
        delta_pct = _compute_screen_delta_pct(before_thumb, after_thumb)
        win_changed = (
            after_fg.get("hwnd") != before_fg.get("hwnd")
            or after_fg.get("title") != before_fg.get("title")
        )
        visual_changed = delta_pct >= 0.15

        result["active_window"] = after_fg
        result["window_changed"] = win_changed
        result["screen_delta_pct"] = delta_pct
        result["screen_changed"] = visual_changed
        result["verified"] = bool(win_changed or visual_changed)
        if not result["verified"]:
            result["verification_note"] = (
                "AUCUN changement visuel ou de fenêtre détecté après cette action ! "
                "Ne prétends PAS qu'elle a réussi ; vérifie la fenêtre active ou utilise inspect_ui_tree."
            )
        return result

    def execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a tool call with strict kwarg normalization, STOP checks, and post-action verification."""
        stop_reason = self.check_user_stop()
        if stop_reason:
            return {"ok": False, "verified": False, "stopped": True, "error": stop_reason}

        try:
            # --- Read-only navigation & info tools ---
            if name == "search_files":
                kw = self._clean_kwargs(args, {"query", "file_type", "folder", "limit"})
                return self.navigator.search_files(**kw)
            if name == "list_directory":
                kw = self._clean_kwargs(args, {"path_or_shortcut", "limit"})
                return self.navigator.list_directory(**kw)
            if name == "get_recent_files":
                kw = self._clean_kwargs(args, {"limit", "file_type"})
                return self.navigator.get_recent_files(**kw)
            if name == "refresh_file_index":
                return self.navigator.rebuild_index()
            if name == "get_screen_info":
                res = self.engine.get_screen_info()
                if isinstance(res, dict):
                    res.setdefault("ok", True)
                return res
            if name == "list_windows":
                kw = self._clean_kwargs(args, {"include_minimized"})
                res = self.engine.list_windows(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", True)
                return res
            if name == "inspect_ui_tree":
                kw = self._clean_kwargs(args, {"hwnd", "max_depth", "max_elements"})
                res = self.engine.inspect_ui_tree(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", "error" not in res)
                return res
            if name == "wait":
                kw = self._clean_kwargs(args, {"seconds"})
                return self.engine.wait(**kw)
            if name == "draw_annotation":
                kw = self._clean_kwargs(
                    args, {"kind", "x", "y", "width", "height", "to_x", "to_y", "label", "color", "duration"}
                )
                return self.draw_annotation(**kw)
            if name == "clear_annotations":
                return self.clear_annotations()

            # --- Verified Launch / Open tools ---
            if name == "open_file_or_folder":
                before_fg = _get_foreground_window_info()
                kw = self._clean_kwargs(args, {"query_or_path", "file_type", "folder", "reveal_in_explorer"})
                res = self.navigator.open_file_or_folder(**kw)
                return self._verify_launch_or_open(before_fg, res)

            if name == "find_and_launch_app":
                before_fg = _get_foreground_window_info()
                kw = self._clean_kwargs(args, {"app_name"})
                res = self.navigator.find_and_launch_app(**kw)
                return self._verify_launch_or_open(before_fg, res)

            if name == "launch_app":
                before_fg = _get_foreground_window_info()
                kw = self._clean_kwargs(args, {"command", "args", "wait_seconds"})
                res = self.engine.launch_app(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", "error" not in res)
                return self._verify_launch_or_open(before_fg, res)

            if name == "web_search":
                before_fg = _get_foreground_window_info()
                kw = self._clean_kwargs(args, {"query", "site"})
                res = self.navigator.web_search(**kw)
                return self._verify_launch_or_open(before_fg, res, wait_max=1.0)

            # --- Verified GUI Interaction tools (with UpDive signature adaptation!) ---
            if name == "focus_window":
                before_fg = _get_foreground_window_info()
                before_thumb = _capture_thumbnail_gray()
                kw = self._clean_kwargs(args, {"title_substring", "hwnd", "action"})
                res = self.engine.focus_window(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", "error" not in res)
                return self._verify_gui_action(before_fg, before_thumb, res)

            if name == "mouse_action":
                before_fg = _get_foreground_window_info()
                before_thumb = _capture_thumbnail_gray()
                kw = self._clean_kwargs(
                    args, {"action", "x", "y", "button", "clicks", "amount", "scroll_amount", "to_x", "to_y", "duration"}
                )
                # Critical signature fix: UpDive DesktopEngine expects 'scroll_amount', NOT 'amount'!
                if self.using_updive and "amount" in kw:
                    kw["scroll_amount"] = kw.pop("amount")
                res = self.engine.mouse_action(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", "error" not in res)
                return self._verify_gui_action(before_fg, before_thumb, res)

            if name == "keyboard_action":
                before_fg = _get_foreground_window_info()
                before_thumb = _capture_thumbnail_gray()
                kw = self._clean_kwargs(args, {"action", "text", "key", "keys", "use_clipboard"})
                # Critical signature fix: UpDive DesktopEngine expects 'keys=[key]' for press_key, NOT 'key'!
                if self.using_updive and "key" in kw:
                    single_key = kw.pop("key")
                    if "keys" not in kw:
                        kw["keys"] = [single_key]
                res = self.engine.keyboard_action(**kw)
                if isinstance(res, dict):
                    res.setdefault("ok", "error" not in res)
                return self._verify_gui_action(before_fg, before_thumb, res)

            return {"ok": False, "verified": False, "error": f"Outil inconnu : {name}"}
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"{type(exc).__name__}: {exc}"}
