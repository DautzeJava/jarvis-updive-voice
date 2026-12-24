"""Always-On-Top Multi-Monitor Jarvis HUD Overlay + Sub-Second Instant Display Canvas (<15 ms).

Features:
- Persistent sleek dark glassmorphic corner HUD pill (WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
  that NEVER steals keyboard/mouse focus, excluded from screen capture (WDA_EXCLUDEFROMCAPTURE) so its
  live audio waveform animation never triggers false screen-delta frames or pollutes OCR.
- Works seamlessly on mixed-DPI triple-monitor Windows 11 setups including negative coordinates (-1080, -1080)
  via Win32 GetAncestor(GA_ROOT) + SetWindowPos(..., SWP_NOACTIVATE) + Per-Monitor DPI scaling.
- Pre-warmed sub-second display canvas (`_card_win`): renders rich cards, code/formulas, safe NumPy math plots
  (~4 ms!), vector diagrams, bar charts, checklists, and local images — with 1-click Copy, Pin, Save PNG,
  and "Ouvrir dans Paint" (2x high-DPI PIL export -> mspaint.exe).
- Pre-warmed click-through screen annotation window (`_annot_win`) for glowing highlights anywhere on screen.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Callable

import numpy as np
import pyperclip

from tools.win32_input import POINT, get_monitors_info, resolve_monitor

GWL_EXSTYLE = -20
GA_ROOT = 2

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = wintypes.HWND(-1)
MONITOR_DEFAULTTONEAREST = 2

LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002

DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
DWMWA_BORDER_COLOR = 34
WDA_EXCLUDEFROMCAPTURE = 0x00000011

STATE_COLORS: dict[str, tuple[str, str]] = {
    "standby": ("#38BDF8", "Veille • « Ok Jarvis »"),
    "listening": ("#10B981", "Écoute active"),
    "speaking": ("#38BDF8", "Jarvis parle"),
    "thinking": ("#F59E0B", "Réflexion / Action"),
    "always_live": ("#818CF8", "Live permanent"),
    "stopped": ("#EF4444", "Interrompu"),
}

_SAFE_MATH_FUNCS: dict[str, Any] = {
    "np": np,
    "sin": np.sin,
    "cos": np.cos,
    "tan": np.tan,
    "arcsin": np.arcsin,
    "arccos": np.arccos,
    "arctan": np.arctan,
    "sinh": np.sinh,
    "cosh": np.cosh,
    "tanh": np.tanh,
    "exp": np.exp,
    "log": np.log,
    "log10": np.log10,
    "sqrt": np.sqrt,
    "abs": np.abs,
    "floor": np.floor,
    "ceil": np.ceil,
    "pi": math.pi,
    "e": math.e,
}


def _hud_user32() -> Any:
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.GetForegroundWindow.argtypes = []
    u.GetForegroundWindow.restype = wintypes.HWND
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    u.SetForegroundWindow.restype = wintypes.BOOL
    u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetAncestor.restype = wintypes.HWND
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.ShowWindow.restype = wintypes.BOOL
    u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u.GetWindowLongW.restype = ctypes.c_long
    u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    u.SetWindowLongW.restype = ctypes.c_long
    u.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
    u.SetLayeredWindowAttributes.restype = wintypes.BOOL
    u.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    u.SetWindowPos.restype = wintypes.BOOL
    u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    u.SetWindowDisplayAffinity.restype = wintypes.BOOL
    u.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
    u.MonitorFromPoint.restype = wintypes.HMONITOR
    return u


def _get_monitor_dpi_scale(mon: dict[str, Any]) -> float:
    if os.name != "nt":
        return 1.0
    try:
        u = _hud_user32()
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        pt = POINT(int(mon["left"] + mon["width"] // 2), int(mon["top"] + mon["height"] // 2))
        hmon = u.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        dx, dy = wintypes.UINT(96), wintypes.UINT(96)
        if hmon and shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
            return max(1.0, min(2.5, float(dx.value) / 96.0))
    except Exception:
        pass
    return 1.0


def _signal_launcher_settings() -> None:
    """Open live Jarvis.exe dashboard (<5ms via Win32 Named Event) or fallback to launching Jarvis.exe."""
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            evt = k32.OpenEventW(0x0002, False, "Local\\JarvisVoiceMode_Ping_v1")
            if evt:
                k32.SetEvent(evt)
                k32.CloseHandle(evt)
                return
        except Exception:
            pass
        exe = Path.home() / "Desktop" / "Jarvis.exe"
        if exe.is_file():
            try:
                subprocess.Popen([str(exe), "--settings"])
                return
            except Exception:
                pass


class JarvisHUD:
    """Thread-safe always-on-top corner HUD + sub-second visual display canvas (zero focus theft)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        monitor: str = "primary",
        corner: str = "top_right",
        opacity: float = 0.92,
        on_toggle_live: Callable[[], None] | None = None,
        on_toggle_vision: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.monitor = str(monitor or "primary").strip().lower()
        self.corner = str(corner or "top_right").strip().lower()
        self.opacity = max(0.50, min(1.0, float(opacity or 0.92)))

        self._on_toggle_live = on_toggle_live
        self._on_toggle_vision = on_toggle_vision
        self._on_open_settings = on_open_settings or _signal_launcher_settings

        self._cmd_q: queue.Queue[tuple[str, dict[str, Any], queue.Queue[dict[str, Any]] | None]] = queue.Queue(maxsize=256)
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._ok = False

        # Lock-free live animation values read at 30 Hz on Tk thread
        self._audio_level: float = 0.0
        self._state: str = "standby"
        self._status_text: str = STATE_COLORS["standby"][1]
        self._vision_active: bool = False
        self._card_visible: bool = False
        self._last_export_payload: dict[str, Any] | None = None

    def start(self) -> bool:
        if not self.enabled or os.name != "nt":
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._ok
        self._stopped.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._tk_main, name="JarvisHUD", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._ok

    def stop(self) -> None:
        self._stopped.set()
        self._enqueue("quit", {})
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _enqueue(self, cmd: str, payload: dict[str, Any], *, wait: bool = False, timeout: float = 2.0) -> dict[str, Any]:
        if not self.enabled or not self._ok or self._stopped.is_set():
            return {"ok": False, "verified": False, "error": "HUD désactivé ou non démarré."}
        reply_q: queue.Queue[dict[str, Any]] | None = queue.Queue(maxsize=1) if wait else None
        try:
            self._cmd_q.put_nowait((cmd, payload, reply_q))
        except queue.Full:
            return {"ok": False, "verified": False, "error": "File HUD saturée."}
        if reply_q is not None:
            try:
                return reply_q.get(timeout=timeout)
            except queue.Empty:
                return {"ok": False, "verified": False, "error": "Timeout HUD."}
        return {"ok": True, "verified": True}

    # --- Real-time HUD Pill Updates (<1ms, non-blocking) ---

    def set_audio_level(self, level: float) -> None:
        self._audio_level = max(0.0, min(1.0, float(level)))

    def set_state(self, state: str, status: str | None = None) -> None:
        st = (state or "standby").strip().lower()
        self._state = st if st in STATE_COLORS else "standby"
        self._status_text = (status or STATE_COLORS[self._state][1])[:72]
        self._enqueue("hud_refresh", {})

    def set_transcript(self, speaker: str, text: str) -> None:
        clean = " ".join((text or "").split())
        if clean:
            self._status_text = f"{speaker}: {clean}"[:72]
            self._enqueue("hud_refresh", {})

    def set_vision_active(self, active: bool) -> None:
        self._vision_active = bool(active)
        self._enqueue("hud_refresh", {})

    def reconfigure(
        self,
        *,
        monitor: str | None = None,
        corner: str | None = None,
        opacity: float | None = None,
    ) -> dict[str, Any]:
        if monitor:
            self.monitor = str(monitor).strip().lower()
        if corner in ("top_left", "top_right", "bottom_left", "bottom_right"):
            self.corner = corner
        if opacity is not None:
            self.opacity = max(0.50, min(1.0, float(opacity)))
        return self._enqueue(
            "reconfigure",
            {"monitor": self.monitor, "corner": self.corner, "opacity": self.opacity},
            wait=True,
        )

    # --- Sub-Second Visual Display Canvas (<30ms!) ---

    def show_card(
        self,
        *,
        title: str,
        body: str = "",
        bullets: list[str] | None = None,
        code: str | None = None,
        subtitle: str | None = None,
        monitor: str | None = None,
        position: str = "near_hud",
        ttl_seconds: float = 25.0,
        pinned: bool = False,
    ) -> dict[str, Any]:
        return self._enqueue(
            "show_card",
            {
                "title": (title or "Jarvis")[:80],
                "body": body or "",
                "bullets": list(bullets or [])[:12],
                "code": code or "",
                "subtitle": subtitle or "",
                "monitor": monitor or self.monitor,
                "position": position,
                "ttl_seconds": float(ttl_seconds or 25.0),
                "pinned": bool(pinned),
            },
            wait=True,
        )

    def show_diagram(
        self,
        *,
        title: str,
        kind: str = "diagram",
        shapes: list[dict[str, Any]] | None = None,
        functions: list[dict[str, Any]] | None = None,
        x_range: list[float] | None = None,
        bars: list[dict[str, Any]] | None = None,
        items: list[Any] | None = None,
        width: int = 560,
        height: int = 380,
        monitor: str | None = None,
        position: str = "near_hud",
        ttl_seconds: float = 45.0,
        pinned: bool = False,
    ) -> dict[str, Any]:
        return self._enqueue(
            "show_diagram",
            {
                "title": (title or "Visuel Jarvis")[:80],
                "kind": (kind or "diagram").strip().lower(),
                "shapes": list(shapes or []),
                "functions": list(functions or []),
                "x_range": list(x_range or [-6.0, 6.0]),
                "bars": list(bars or []),
                "items": list(items or []),
                "width": max(340, min(int(width or 560), 900)),
                "height": max(220, min(int(height or 380), 680)),
                "monitor": monitor or self.monitor,
                "position": position,
                "ttl_seconds": float(ttl_seconds or 45.0),
                "pinned": bool(pinned),
            },
            wait=True,
        )

    def show_image(
        self,
        *,
        image_path: str,
        title: str | None = None,
        monitor: str | None = None,
        position: str = "near_hud",
        ttl_seconds: float = 35.0,
        pinned: bool = False,
    ) -> dict[str, Any]:
        p = Path(os.path.expandvars(image_path or "")).expanduser()
        if not p.is_file():
            return {"ok": False, "verified": False, "error": f"Image introuvable : {image_path}"}
        return self._enqueue(
            "show_image",
            {
                "image_path": str(p.resolve()),
                "title": (title or p.name)[:80],
                "monitor": monitor or self.monitor,
                "position": position,
                "ttl_seconds": float(ttl_seconds or 35.0),
                "pinned": bool(pinned),
            },
            wait=True,
        )

    def show_annotation(
        self,
        *,
        kind: str = "box",
        x: int = 100,
        y: int = 100,
        width: int = 220,
        height: int = 120,
        to_x: int | None = None,
        to_y: int | None = None,
        label: str | None = None,
        color: str = "#38BDF8",
        ttl_seconds: float = 4.0,
    ) -> dict[str, Any]:
        return self._enqueue(
            "show_annotation",
            {
                "kind": (kind or "box").strip().lower(),
                "x": int(x),
                "y": int(y),
                "width": max(24, int(width or 220)),
                "height": max(24, int(height or 120)),
                "to_x": int(to_x) if to_x is not None else None,
                "to_y": int(to_y) if to_y is not None else None,
                "label": str(label or "")[:60],
                "color": str(color or "#38BDF8"),
                "ttl_seconds": max(0.5, min(float(ttl_seconds or 4.0), 30.0)),
            },
            wait=True,
        )

    def hide_display(self, target: str = "all") -> dict[str, Any]:
        return self._enqueue("hide", {"target": (target or "all").strip().lower()}, wait=True)

    def get_status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "verified": True,
            "running": self._ok and not self._stopped.is_set(),
            "monitor": self.monitor,
            "corner": self.corner,
            "opacity": self.opacity,
            "state": self._state,
            "card_visible": self._card_visible,
        }

    # --- Dedicated Tkinter UI Thread ---

    def _tk_main(self) -> None:
        try:
            self._tk_main_body()
        finally:
            self._ok = False
            import gc

            try:
                import tkinter as tk

                tk._default_root = None
            except Exception:
                pass
            gc.collect()

    def _tk_main_body(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            self._ok = False
            self._ready.set()
            return

        u32 = _hud_user32()
        dwm = ctypes.windll.dwmapi

        # Per-Monitor V2 DPI Awareness (idempotent)
        try:
            u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass

        # Prevent first Tk root creation from stealing keyboard focus!
        prev_fg = int(u32.GetForegroundWindow() or 0)
        try:
            tk.NoDefaultRoot()
            root = tk.Tk()
        except Exception:
            self._ok = False
            self._ready.set()
            return

        root.withdraw()
        try:
            root.attributes("-disabled", True)
        except Exception:
            pass
        root.update_idletasks()
        rhwnd = int(u32.GetAncestor(root.winfo_id(), GA_ROOT) or root.winfo_id())
        u32.ShowWindow(wintypes.HWND(rhwnd), SW_HIDE)
        if prev_fg and int(u32.GetForegroundWindow() or 0) == rhwnd:
            u32.SetForegroundWindow(wintypes.HWND(prev_fg))

        def _setup_toplevel(
            *,
            bg: str,
            opacity: float,
            click_through: bool = False,
            colorkey_bgr: int | None = None,
            rounded: bool = True,
            border_bgr: int = 0x004A3223,
            exclude_capture: bool = False,
        ) -> tuple[tk.Toplevel, int]:
            win = tk.Toplevel(root)
            win.withdraw()
            win.overrideredirect(True)
            win.configure(bg=bg)
            win.update_idletasks()
            hwnd = int(u32.GetAncestor(win.winfo_id(), GA_ROOT) or win.winfo_id())
            ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            flags = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED
            if click_through:
                flags |= WS_EX_TRANSPARENT
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex | flags) & ~WS_EX_APPWINDOW)

            alpha_byte = max(64, min(255, int(round(opacity * 255))))
            if colorkey_bgr is not None:
                u32.SetLayeredWindowAttributes(hwnd, colorkey_bgr, alpha_byte, LWA_COLORKEY | LWA_ALPHA)
            else:
                u32.SetLayeredWindowAttributes(hwnd, 0, alpha_byte, LWA_ALPHA)

            if rounded:
                try:
                    val = ctypes.c_int(DWMWCP_ROUND)
                    dwm.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(val), 4)
                    bcol = ctypes.c_int(border_bgr)
                    dwm.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(bcol), 4)
                except Exception:
                    pass
            if exclude_capture:
                try:
                    u32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
                except Exception:
                    pass
            return win, hwnd

        def _place_noactivate(win: tk.Toplevel, hwnd: int, x: int, y: int, w: int, h: int, show: bool = True) -> None:
            # Literal '+' required in Tk geometry for negative coordinates (e.g. "390x44+-1060+-1060")
            win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")
            flags = SWP_NOACTIVATE | SWP_FRAMECHANGED | (SWP_SHOWWINDOW if show else 0)
            u32.SetWindowPos(hwnd, HWND_TOPMOST, int(x), int(y), int(w), int(h), flags)

        # 1. Persistent Corner HUD Pill (excluded from mss/OCR capture!)
        hud_win, hud_hwnd = _setup_toplevel(
            bg="#0F172A",
            opacity=self.opacity,
            rounded=True,
            border_bgr=0x004A3223,
            exclude_capture=True,
        )
        hud_canvas = tk.Canvas(hud_win, bg="#0F172A", highlightthickness=0, bd=0, takefocus=0)
        hud_canvas.pack(fill=tk.BOTH, expand=True)

        # 2. Pre-warmed Sub-Second Instant Display Card/Canvas (visible to verify_screen_visual!)
        card_win, card_hwnd = _setup_toplevel(
            bg="#0B1220",
            opacity=0.95,
            rounded=True,
            border_bgr=0x00664D33,
            exclude_capture=False,
        )
        card_canvas = tk.Canvas(card_win, bg="#0B1220", highlightthickness=0, bd=0, takefocus=0)
        card_canvas.pack(fill=tk.BOTH, expand=True)

        # 3. Pre-warmed Click-Through Screen Annotation Window
        annot_win, annot_hwnd = _setup_toplevel(
            bg="#010203",
            opacity=0.96,
            click_through=True,
            colorkey_bgr=0x00030201,
            rounded=False,
            exclude_capture=True,
        )
        annot_canvas = tk.Canvas(annot_win, bg="#010203", highlightthickness=0, bd=0, takefocus=0)
        annot_canvas.pack(fill=tk.BOTH, expand=True)

        # Runtime layout & animation state
        st: dict[str, Any] = {
            "hud_w": 390,
            "hud_h": 44,
            "hud_x": 0,
            "hud_y": 0,
            "scale": 1.0,
            "pulse": 0.0,
            "card_photo": None,
            "card_hide_after": None,
            "card_pinned": False,
            "card_copy_text": "",
            "card_export_data": None,
            "card_image_path": "",
            "annot_hide_after": None,
            "hud_btn_boxes": {},
            "card_btn_boxes": {},
            "checklist_items": [],
        }

        def _compute_hud_geom() -> tuple[int, int, int, int, float, dict[str, Any]]:
            mon = resolve_monitor(self.monitor) or {
                "left": 0,
                "top": 0,
                "width": 1920,
                "height": 1080,
                "work": {"left": 0, "top": 0, "right": 1920, "bottom": 1040, "width": 1920, "height": 1040},
            }
            sc = _get_monitor_dpi_scale(mon)
            wk = mon["work"]
            wl, wt, wr, wb = int(wk["left"]), int(wk["top"]), int(wk["right"]), int(wk["bottom"])
            m = round(14 * sc)
            hw = min(round(396 * sc), max(280, (wr - wl) - 2 * m))
            hh = round(44 * sc)
            if self.corner == "top_left":
                hx, hy = wl + m, wt + m
            elif self.corner == "bottom_left":
                hx, hy = wl + m, wb - hh - m
            elif self.corner == "bottom_right":
                hx, hy = wr - hw - m, wb - hh - m
            else:
                hx, hy = wr - hw - m, wt + m
            return hx, hy, hw, hh, sc, mon

        def _place_hud() -> None:
            hx, hy, hw, hh, sc, _mon = _compute_hud_geom()
            st["hud_x"], st["hud_y"], st["hud_w"], st["hud_h"], st["scale"] = hx, hy, hw, hh, sc
            _place_noactivate(hud_win, hud_hwnd, hx, hy, hw, hh, show=True)
            _redraw_hud()

        def _redraw_hud() -> None:
            hw, hh, sc = st["hud_w"], st["hud_h"], st["scale"]
            hud_canvas.delete("all")
            color, _default_lbl = STATE_COLORS.get(self._state, STATE_COLORS["standby"])
            cy = hh // 2

            # Glowing pulsing orb
            pulse_r = round((8 + 2.2 * math.sin(st["pulse"])) * sc)
            core_r = round(5.5 * sc)
            ox = round(20 * sc)
            hud_canvas.create_oval(ox - pulse_r, cy - pulse_r, ox + pulse_r, cy + pulse_r, fill="", outline=color, width=max(1, round(1.5 * sc)))
            hud_canvas.create_oval(ox - core_r, cy - core_r, ox + core_r, cy + core_r, fill=color, outline="")

            # Mini 5-bar live audio waveform
            lvl = self._audio_level
            wx0 = round(36 * sc)
            bar_w = max(2, round(2.5 * sc))
            bar_gap = round(5 * sc)
            for i in range(5):
                phase = 0.55 + 0.45 * math.sin(st["pulse"] * 2.1 + i * 1.1)
                bh = round((3 + (11 * lvl * phase if self._state != "standby" else 2 * phase)) * sc)
                bx = wx0 + i * bar_gap
                hud_canvas.create_rectangle(bx, cy - bh, bx + bar_w, cy + bh, fill=color, outline="")

            # Right quick-action icon buttons (Mic, Vision, Clear Card, Settings)
            btn_size = round(26 * sc)
            btn_gap = round(5 * sc)
            btns = [
                ("settings", "⚙", "#94A3B8"),
                ("clear", "✕", "#F87171" if self._card_visible else "#334155"),
                ("vision", "👁", "#38BDF8" if self._vision_active else "#64748B"),
                ("mic", "🎙", "#10B981" if self._state in ("listening", "always_live", "speaking") else "#94A3B8"),
            ]
            bx_right = hw - round(10 * sc)
            btn_boxes: dict[str, tuple[int, int, int, int]] = {}
            for bid, glyph, fg_col in btns:
                x2 = bx_right
                x1 = x2 - btn_size
                y1 = cy - btn_size // 2
                y2 = y1 + btn_size
                hud_canvas.create_rectangle(x1, y1, x2, y2, fill="#162238", outline="#25354F", width=1)
                hud_canvas.create_text((x1 + x2) // 2, cy, text=glyph, fill=fg_col, font=("Segoe UI Symbol", -round(12 * sc)))
                btn_boxes[bid] = (x1, y1, x2, y2)
                bx_right = x1 - btn_gap
            st["hud_btn_boxes"] = btn_boxes

            # Status / live transcript line
            tx = round(68 * sc)
            max_tw = max(40, bx_right - tx - round(6 * sc))
            txt = self._status_text or STATE_COLORS[self._state][1]
            # Approximate char fit so it never overlaps buttons
            max_chars = max(12, int(max_tw / max(5.5, 6.4 * sc)))
            if len(txt) > max_chars:
                txt = txt[: max_chars - 1] + "…"
            hud_canvas.create_text(
                tx,
                cy,
                text=txt,
                anchor="w",
                fill="#F8FAFC" if self._state != "standby" else "#CBD5E1",
                font=("Segoe UI Semibold", -round(11.5 * sc)),
            )

        def _on_hud_click(event: Any) -> None:
            x, y = int(event.x), int(event.y)
            for bid, (x1, y1, x2, y2) in st["hud_btn_boxes"].items():
                if x1 <= x <= x2 and y1 <= y <= y2:
                    if bid == "mic" and self._on_toggle_live:
                        threading.Thread(target=self._on_toggle_live, daemon=True).start()
                    elif bid == "vision" and self._on_toggle_vision:
                        threading.Thread(target=self._on_toggle_vision, daemon=True).start()
                    elif bid == "clear":
                        _hide_card()
                    elif bid == "settings" and self._on_open_settings:
                        threading.Thread(target=self._on_open_settings, daemon=True).start()
                    return

        hud_canvas.bind("<Button-1>", _on_hud_click)

        # --- Sub-Second Card / Diagram / Image Renderer ---

        def _hide_card() -> None:
            if st["card_hide_after"] is not None:
                try:
                    root.after_cancel(st["card_hide_after"])
                except Exception:
                    pass
                st["card_hide_after"] = None
            u32.ShowWindow(wintypes.HWND(card_hwnd), SW_HIDE)
            self._card_visible = False
            _redraw_hud()

        def _schedule_card_hide(ttl_seconds: float, pinned: bool) -> None:
            st["card_pinned"] = pinned
            if st["card_hide_after"] is not None:
                try:
                    root.after_cancel(st["card_hide_after"])
                except Exception:
                    pass
                st["card_hide_after"] = None
            if not pinned and ttl_seconds > 0:
                st["card_hide_after"] = root.after(int(ttl_seconds * 1000), _hide_card)

        def _anchor_card(cw: int, ch: int, target_mon: str, position: str) -> tuple[int, int, float]:
            mon = resolve_monitor(target_mon) or resolve_monitor(self.monitor)
            if mon is None:
                return 80, 80, 1.0
            sc = _get_monitor_dpi_scale(mon)
            wk = mon["work"]
            wl, wt, wr, wb = int(wk["left"]), int(wk["top"]), int(wk["right"]), int(wk["bottom"])
            m = round(14 * sc)
            gap = round(10 * sc)
            cw = min(cw, max(280, (wr - wl) - 2 * m))
            ch = min(ch, max(180, (wb - wt) - 2 * m))

            if position == "center":
                cx = wl + (wr - wl - cw) // 2
                cy = wt + (wb - wt - ch) // 2
            else:
                hh = st["hud_h"]
                if self.corner == "top_left":
                    cx, cy = wl + m, wt + m + hh + gap
                elif self.corner == "bottom_left":
                    cx, cy = wl + m, wb - hh - m - gap - ch
                elif self.corner == "bottom_right":
                    cx, cy = wr - cw - m, wb - hh - m - gap - ch
                else:
                    cx, cy = wr - cw - m, wt + m + hh + gap

            cx = max(wl + m, min(cx, wr - cw - m))
            cy = max(wt + m, min(cy, wb - ch - m))
            return cx, cy, sc

        def _export_to_png(open_paint: bool) -> None:
            data = st.get("card_export_data")
            if not data:
                return

            def _worker() -> None:
                try:
                    from PIL import Image as PILImage, ImageDraw, ImageFont

                    out_dir = Path.home() / "Pictures" / "Jarvis"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out_path = out_dir / f"jarvis_{ts}.png"

                    # High-DPI 2x dark render of diagram/card
                    iw, ih = 1120, 760
                    img = PILImage.new("RGB", (iw, ih), (11, 18, 32))
                    draw = ImageDraw.Draw(img)
                    try:
                        f_title = ImageFont.truetype("segoeui.ttf", 34)
                        f_body = ImageFont.truetype("segoeui.ttf", 24)
                    except Exception:
                        f_title = ImageFont.load_default()
                        f_body = ImageFont.load_default()

                    draw.rectangle([0, 0, iw, 74], fill=(19, 29, 49))
                    draw.text((28, 18), str(data.get("title") or "Jarvis"), fill=(248, 250, 252), font=f_title)

                    kind = data.get("kind", "card")
                    if kind == "plot":
                        pad_l, pad_t, pad_r, pad_b = 90, 110, 60, 70
                        pw, ph = iw - pad_l - pad_r, ih - pad_t - pad_b
                        draw.rectangle([pad_l, pad_t, pad_l + pw, pad_t + ph], outline=(51, 65, 85), width=2)
                        xr = data.get("x_range") or [-6.0, 6.0]
                        xmin, xmax = float(xr[0]), float(xr[1])
                        xs = np.linspace(xmin, xmax, 400)
                        curves: list[tuple[np.ndarray, str]] = []
                        ymin, ymax = float("inf"), float("-inf")
                        palette = ["#38BDF8", "#10B981", "#F59E0B", "#A78BFA"]
                        for idx_f, fn in enumerate(data.get("functions") or []):
                            expr = str(fn.get("expr") or "")
                            if not expr:
                                continue
                            try:
                                ys = np.asarray(eval(expr, {"__builtins__": {}}, {**_SAFE_MATH_FUNCS, "x": xs}), dtype=float)
                                if ys.ndim == 0:
                                    ys = np.full_like(xs, float(ys))
                                valid = ys[np.isfinite(ys)]
                                if valid.size:
                                    ymin = min(ymin, float(np.percentile(valid, 2)))
                                    ymax = max(ymax, float(np.percentile(valid, 98)))
                                    curves.append((ys, str(fn.get("color") or palette[idx_f % len(palette)])))
                            except Exception:
                                continue
                        if not math.isfinite(ymin) or ymin == ymax:
                            ymin, ymax = -2.0, 2.0
                        ymarg = (ymax - ymin) * 0.12
                        ymin -= ymarg
                        ymax += ymarg
                        for ys, col in curves:
                            pts = []
                            for x_val, y_val in zip(xs, ys):
                                if math.isfinite(y_val) and ymin - 10 <= y_val <= ymax + 10:
                                    px = pad_l + (x_val - xmin) / max(1e-9, xmax - xmin) * pw
                                    py = pad_t + (ymax - y_val) / max(1e-9, ymax - ymin) * ph
                                    pts.append((px, py))
                                else:
                                    if len(pts) >= 2:
                                        draw.line(pts, fill=col, width=4)
                                    pts = []
                            if len(pts) >= 2:
                                draw.line(pts, fill=col, width=4)
                    else:
                        y_cur = 100
                        for ln in str(data.get("body") or "").splitlines()[:16]:
                            draw.text((32, y_cur), ln[:85], fill=(226, 232, 240), font=f_body)
                            y_cur += 34
                        for b in (data.get("bullets") or [])[:12]:
                            draw.text((36, y_cur), f"• {str(b)[:82]}", fill=(125, 211, 252), font=f_body)
                            y_cur += 34
                        for sh in (data.get("shapes") or [])[:25]:
                            sk = str(sh.get("type") or "box").lower()
                            sx = int(float(sh.get("x", 100)) * iw / 1000.0)
                            sy = int(90 + float(sh.get("y", 100)) * (ih - 120) / 1000.0)
                            sw = int(float(sh.get("w", 180)) * iw / 1000.0)
                            shh = int(float(sh.get("h", 90)) * (ih - 120) / 1000.0)
                            col = str(sh.get("color") or "#38BDF8")
                            if sk == "box":
                                draw.rectangle([sx, sy, sx + sw, sy + shh], outline=col, width=3, fill=(22, 34, 56))
                                if sh.get("label"):
                                    draw.text((sx + 12, sy + shh // 3), str(sh["label"])[:36], fill=(248, 250, 252), font=f_body)
                            elif sk == "circle":
                                draw.ellipse([sx, sy, sx + sw, sy + shh], outline=col, width=3)
                            elif sk in ("arrow", "line"):
                                tx = int(float(sh.get("to_x", sx + 150)) * iw / 1000.0)
                                ty = int(90 + float(sh.get("to_y", sy)) * (ih - 120) / 1000.0)
                                draw.line([sx, sy, tx, ty], fill=col, width=4)

                    img.save(str(out_path), "PNG")
                    if open_paint:
                        subprocess.Popen(["mspaint.exe", str(out_path)])
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()

        def _draw_card_chrome(cw: int, ch: int, sc: float, title: str, badge: str, footer_btns: list[tuple[str, str]]) -> tuple[int, int]:
            card_canvas.delete("all")
            hdr_h = round(36 * sc)
            ftr_h = round(34 * sc)
            # Header bar
            card_canvas.create_rectangle(0, 0, cw, hdr_h, fill="#131D31", outline="")
            card_canvas.create_line(0, hdr_h, cw, hdr_h, fill="#1E293B")
            # Badge
            bx = round(12 * sc)
            bw = round((len(badge) * 7.2 + 16) * sc)
            card_canvas.create_rectangle(bx, round(9 * sc), bx + bw, hdr_h - round(9 * sc), fill="#0EA5E9", outline="")
            card_canvas.create_text(bx + bw // 2, hdr_h // 2, text=badge, fill="#082F49", font=("Segoe UI Bold", -round(9.5 * sc)))
            # Title
            card_canvas.create_text(
                bx + bw + round(10 * sc),
                hdr_h // 2,
                text=title[:48],
                anchor="w",
                fill="#F8FAFC",
                font=("Segoe UI Semibold", -round(12 * sc)),
            )
            # Header action buttons (Pin & Close)
            cboxes: dict[str, tuple[int, int, int, int]] = {}
            close_x2 = cw - round(10 * sc)
            close_x1 = close_x2 - round(24 * sc)
            pin_x2 = close_x1 - round(6 * sc)
            pin_x1 = pin_x2 - round(24 * sc)
            card_canvas.create_rectangle(pin_x1, round(6 * sc), pin_x2, hdr_h - round(6 * sc), fill="#1E293B", outline="#334155")
            card_canvas.create_text((pin_x1 + pin_x2) // 2, hdr_h // 2, text="📌", fill="#38BDF8" if st["card_pinned"] else "#94A3B8", font=("Segoe UI Symbol", -round(10.5 * sc)))
            cboxes["pin"] = (pin_x1, round(6 * sc), pin_x2, hdr_h - round(6 * sc))
            card_canvas.create_rectangle(close_x1, round(6 * sc), close_x2, hdr_h - round(6 * sc), fill="#1E293B", outline="#334155")
            card_canvas.create_text((close_x1 + close_x2) // 2, hdr_h // 2, text="✕", fill="#F87171", font=("Segoe UI Semibold", -round(11 * sc)))
            cboxes["close"] = (close_x1, round(6 * sc), close_x2, hdr_h - round(6 * sc))

            # Footer bar
            fy = ch - ftr_h
            card_canvas.create_rectangle(0, fy, cw, ch, fill="#0F172A", outline="")
            card_canvas.create_line(0, fy, cw, fy, fill="#1E293B")
            fx = round(12 * sc)
            for bid, lbl in footer_btns:
                fw = round((len(lbl) * 6.8 + 20) * sc)
                card_canvas.create_rectangle(fx, fy + round(5 * sc), fx + fw, ch - round(5 * sc), fill="#1E293B", outline="#334155")
                card_canvas.create_text(fx + fw // 2, fy + ftr_h // 2, text=lbl, fill="#E2E8F0", font=("Segoe UI", -round(10 * sc)))
                cboxes[bid] = (fx, fy + round(5 * sc), fx + fw, ch - round(5 * sc))
                fx += fw + round(8 * sc)
            st["card_btn_boxes"] = cboxes
            return hdr_h, fy

        def _render_card(p: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            mon = resolve_monitor(p["monitor"]) or resolve_monitor(self.monitor)
            sc = _get_monitor_dpi_scale(mon) if mon else 1.0

            body = p.get("body") or ""
            bullets = p.get("bullets") or []
            code = p.get("code") or ""
            subtitle = p.get("subtitle") or ""

            cw = round(480 * sc)
            # Estimate height cleanly
            body_lines = sum(max(1, math.ceil(len(ln) / 56)) for ln in body.splitlines()) if body else 0
            bullet_lines = sum(max(1, math.ceil(len(str(b)) / 52)) for b in bullets)
            code_lines = len(code.splitlines()) if code else 0
            content_h = round(
                (22 if subtitle else 0)
                + body_lines * 19
                + bullet_lines * 21
                + (code_lines * 16 + 24 if code else 0)
                + 32
            )
            ch = max(round(160 * sc), min(round((84 + content_h) * sc), round(560 * sc)))
            cx, cy, sc = _anchor_card(cw, ch, p["monitor"], p["position"])

            st["card_pinned"] = bool(p.get("pinned", False))
            hdr_h, fy = _draw_card_chrome(
                cw, ch, sc, p["title"], "CARTE", [("copy", "📋 Copier"), ("paint", "🎨 Paint")]
            )

            pad = round(14 * sc)
            y = hdr_h + round(10 * sc)
            max_w = cw - 2 * pad

            if subtitle:
                card_canvas.create_text(pad, y, text=subtitle[:90], anchor="nw", fill="#94A3B8", width=max_w, font=("Segoe UI", -round(10 * sc)))
                y += round(20 * sc)

            if body:
                tid = card_canvas.create_text(pad, y, text=body[:1200], anchor="nw", fill="#E2E8F0", width=max_w, font=("Segoe UI", -round(11.5 * sc)))
                bb = card_canvas.bbox(tid)
                y = (bb[3] + round(8 * sc)) if bb else (y + round(24 * sc))

            for b in bullets:
                if y >= fy - round(16 * sc):
                    break
                tid = card_canvas.create_text(pad + round(6 * sc), y, text=f"• {b}", anchor="nw", fill="#7DD3FC", width=max_w - round(6 * sc), font=("Segoe UI", -round(11 * sc)))
                bb = card_canvas.bbox(tid)
                y = (bb[3] + round(5 * sc)) if bb else (y + round(20 * sc))

            if code and y < fy - round(28 * sc):
                box_h = min(fy - y - round(8 * sc), round((len(code.splitlines()) * 16 + 16) * sc))
                card_canvas.create_rectangle(pad, y, cw - pad, y + box_h, fill="#070C16", outline="#1E293B")
                card_canvas.create_text(
                    pad + round(8 * sc),
                    y + round(7 * sc),
                    text=code[:700],
                    anchor="nw",
                    fill="#34D399",
                    width=max_w - round(16 * sc),
                    font=("Consolas", -round(10.5 * sc)),
                )

            copy_parts = [p["title"]]
            if body:
                copy_parts.append(body)
            if bullets:
                copy_parts.extend(f"- {b}" for b in bullets)
            if code:
                copy_parts.append(code)
            st["card_copy_text"] = "\n".join(copy_parts)
            st["card_export_data"] = {"kind": "card", **p}
            st["card_image_path"] = ""

            _place_noactivate(card_win, card_hwnd, cx, cy, cw, ch, show=True)
            self._card_visible = True
            _schedule_card_hide(p["ttl_seconds"], st["card_pinned"])
            _redraw_hud()
            return {"ok": True, "verified": True, "action": "card", "render_ms": round((time.perf_counter() - t0) * 1000, 1)}

        def _render_diagram(p: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            mon = resolve_monitor(p["monitor"]) or resolve_monitor(self.monitor)
            sc = _get_monitor_dpi_scale(mon) if mon else 1.0
            cw = round(p["width"] * sc)
            ch = round((p["height"] + 74) * sc)
            cx, cy, sc = _anchor_card(cw, ch, p["monitor"], p["position"])

            kind = p["kind"]
            badge_map = {"plot": "GRAPHE", "diagram": "SCHÉMA", "bar_chart": "BARRES", "checklist": "LISTE"}
            st["card_pinned"] = bool(p.get("pinned", False))
            hdr_h, fy = _draw_card_chrome(
                cw,
                ch,
                sc,
                p["title"],
                badge_map.get(kind, "VISUEL"),
                [("save_png", "💾 PNG"), ("paint", "🎨 Ouvrir dans Paint")],
            )

            pad = round(14 * sc)
            area_x1, area_y1 = pad, hdr_h + round(10 * sc)
            area_x2, area_y2 = cw - pad, fy - round(10 * sc)
            aw, ah = max(100, area_x2 - area_x1), max(80, area_y2 - area_y1)
            palette = ["#38BDF8", "#10B981", "#F59E0B", "#A78BFA", "#F472B6"]

            if kind == "plot":
                pl, pt, pr, pb = area_x1 + round(34 * sc), area_y1 + round(10 * sc), area_x2 - round(10 * sc), area_y2 - round(24 * sc)
                pw, ph = max(60, pr - pl), max(50, pb - pt)
                card_canvas.create_rectangle(pl, pt, pr, pb, fill="#070C16", outline="#1E293B")
                xr = p.get("x_range") or [-6.0, 6.0]
                xmin, xmax = float(xr[0]), float(xr[1]) if len(xr) >= 2 else (float(xr[0]) + 10.0)
                if xmax <= xmin:
                    xmax = xmin + 10.0
                xs = np.linspace(xmin, xmax, 220)
                curves: list[tuple[np.ndarray, str, str]] = []
                ymin, ymax = float("inf"), float("-inf")
                for idx_f, fn in enumerate(p.get("functions") or []):
                    expr = str(fn.get("expr") or fn.get("expression") or "").strip()
                    if not expr:
                        continue
                    try:
                        ys = np.asarray(eval(expr, {"__builtins__": {}}, {**_SAFE_MATH_FUNCS, "x": xs}), dtype=float)
                        if ys.ndim == 0:
                            ys = np.full_like(xs, float(ys))
                        valid = ys[np.isfinite(ys)]
                        if valid.size:
                            ymin = min(ymin, float(np.percentile(valid, 2)))
                            ymax = max(ymax, float(np.percentile(valid, 98)))
                            col = str(fn.get("color") or palette[idx_f % len(palette)])
                            curves.append((ys, col, str(fn.get("label") or expr)))
                    except Exception:
                        continue
                if not math.isfinite(ymin) or abs(ymax - ymin) < 1e-6:
                    ymin, ymax = -2.0, 2.0
                ymarg = (ymax - ymin) * 0.12
                ymin -= ymarg
                ymax += ymarg
                # Axes (x=0, y=0)
                if xmin <= 0.0 <= xmax:
                    zx = pl + (0.0 - xmin) / (xmax - xmin) * pw
                    card_canvas.create_line(zx, pt, zx, pb, fill="#334155", dash=(3, 3))
                if ymin <= 0.0 <= ymax:
                    zy = pt + (ymax - 0.0) / (ymax - ymin) * ph
                    card_canvas.create_line(pl, zy, pr, zy, fill="#334155", dash=(3, 3))
                # Axis ticks
                card_canvas.create_text(pl, pb + round(10 * sc), text=f"{xmin:g}", fill="#64748B", font=("Segoe UI", -round(9 * sc)))
                card_canvas.create_text(pr, pb + round(10 * sc), text=f"{xmax:g}", fill="#64748B", font=("Segoe UI", -round(9 * sc)))
                card_canvas.create_text(pl - round(4 * sc), pt + round(6 * sc), text=f"{ymax:.1f}", anchor="e", fill="#64748B", font=("Segoe UI", -round(9 * sc)))
                card_canvas.create_text(pl - round(4 * sc), pb - round(4 * sc), text=f"{ymin:.1f}", anchor="e", fill="#64748B", font=("Segoe UI", -round(9 * sc)))
                # Curves + legend
                lx = pl + round(8 * sc)
                for ys, col, lbl in curves:
                    seg: list[float] = []
                    yspan = ymax - ymin
                    prev_y: float | None = None
                    for xv, yv in zip(xs, ys):
                        if math.isfinite(yv) and (prev_y is None or abs(yv - prev_y) < 5.0 * yspan):
                            px = pl + (xv - xmin) / (xmax - xmin) * pw
                            py = pt + (ymax - yv) / yspan * ph
                            if pt - 4 <= py <= pb + 4:
                                seg.extend([px, max(pt, min(pb, py))])
                                prev_y = yv
                                continue
                        if len(seg) >= 4:
                            card_canvas.create_line(*seg, fill=col, width=max(2, round(2 * sc)))
                        seg = []
                        prev_y = None
                    if len(seg) >= 4:
                        card_canvas.create_line(*seg, fill=col, width=max(2, round(2 * sc)))
                    card_canvas.create_text(lx, pt + round(10 * sc), text=lbl[:22], anchor="w", fill=col, font=("Consolas", -round(9.5 * sc)))
                    lx += round(115 * sc)

            elif kind == "bar_chart":
                bars = p.get("bars") or []
                if bars:
                    vmax = max(abs(float(b.get("value", 0))) for b in bars) or 1.0
                    slot_w = aw / max(1, len(bars))
                    bw = max(round(18 * sc), int(slot_w * 0.56))
                    base_y = area_y2 - round(24 * sc)
                    usable_h = max(40, ah - round(44 * sc))
                    card_canvas.create_line(area_x1, base_y, area_x2, base_y, fill="#334155")
                    for idx_b, b in enumerate(bars[:12]):
                        val = float(b.get("value", 0))
                        bh = max(4, int((abs(val) / vmax) * usable_h))
                        bx = int(area_x1 + idx_b * slot_w + (slot_w - bw) / 2)
                        col = str(b.get("color") or palette[idx_b % len(palette)])
                        card_canvas.create_rectangle(bx, base_y - bh, bx + bw, base_y, fill=col, outline="")
                        card_canvas.create_text(bx + bw // 2, base_y - bh - round(8 * sc), text=f"{val:g}", fill="#F8FAFC", font=("Segoe UI Semibold", -round(9.5 * sc)))
                        card_canvas.create_text(bx + bw // 2, base_y + round(11 * sc), text=str(b.get("label", ""))[:12], fill="#94A3B8", font=("Segoe UI", -round(9 * sc)))

            elif kind == "checklist":
                items = p.get("items") or []
                y = area_y1 + round(6 * sc)
                for idx_i, it in enumerate(items[:14]):
                    if isinstance(it, dict):
                        txt = str(it.get("text") or it.get("label") or "")
                        done = bool(it.get("done", False))
                    else:
                        txt = str(it)
                        done = False
                    mark = "☑" if done else "☐"
                    col = "#10B981" if done else "#E2E8F0"
                    card_canvas.create_text(area_x1 + round(6 * sc), y, text=f"{mark}  {txt[:62]}", anchor="nw", fill=col, font=("Segoe UI", -round(11.5 * sc)))
                    y += round(24 * sc)

            else:
                # Vector diagram (boxes, circles, arrows, lines, text in normalized 0..1000 coords)
                card_canvas.create_rectangle(area_x1, area_y1, area_x2, area_y2, fill="#070C16", outline="#1E293B")
                for idx_s, sh in enumerate(p.get("shapes") or []):
                    sk = str(sh.get("type") or "box").lower()
                    sx = area_x1 + float(sh.get("x", 100)) * aw / 1000.0
                    sy = area_y1 + float(sh.get("y", 100)) * ah / 1000.0
                    sw = float(sh.get("w", 200)) * aw / 1000.0
                    shh = float(sh.get("h", 100)) * ah / 1000.0
                    col = str(sh.get("color") or palette[idx_s % len(palette)])
                    lbl = str(sh.get("label") or "")
                    if sk == "box":
                        card_canvas.create_rectangle(sx, sy, sx + sw, sy + shh, fill="#162238", outline=col, width=2)
                        if lbl:
                            card_canvas.create_text(sx + sw / 2, sy + shh / 2, text=lbl[:32], fill="#F8FAFC", width=max(40, sw - 8), font=("Segoe UI Semibold", -round(10.5 * sc)))
                    elif sk == "circle":
                        card_canvas.create_oval(sx, sy, sx + sw, sy + shh, fill="#162238", outline=col, width=2)
                        if lbl:
                            card_canvas.create_text(sx + sw / 2, sy + shh / 2, text=lbl[:24], fill="#F8FAFC", font=("Segoe UI Semibold", -round(10 * sc)))
                    elif sk in ("arrow", "line"):
                        tx = area_x1 + float(sh.get("to_x", 500)) * aw / 1000.0
                        ty = area_y1 + float(sh.get("to_y", 500)) * ah / 1000.0
                        card_canvas.create_line(sx, sy, tx, ty, fill=col, width=2, arrow=tk.LAST if sk == "arrow" else None)
                        if lbl:
                            card_canvas.create_text((sx + tx) / 2, (sy + ty) / 2 - round(9 * sc), text=lbl[:24], fill=col, font=("Segoe UI", -round(9.5 * sc)))
                    elif sk == "text" and lbl:
                        card_canvas.create_text(sx, sy, text=lbl[:60], anchor="nw", fill=col, font=("Segoe UI Semibold", -round(11 * sc)))

            st["card_export_data"] = p
            st["card_copy_text"] = p["title"]
            st["card_image_path"] = ""

            _place_noactivate(card_win, card_hwnd, cx, cy, cw, ch, show=True)
            self._card_visible = True
            _schedule_card_hide(p["ttl_seconds"], st["card_pinned"])
            _redraw_hud()
            return {"ok": True, "verified": True, "action": kind, "render_ms": round((time.perf_counter() - t0) * 1000, 1)}

        def _render_image(p: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            from PIL import Image as PILImage, ImageTk

            mon = resolve_monitor(p["monitor"]) or resolve_monitor(self.monitor)
            sc = _get_monitor_dpi_scale(mon) if mon else 1.0
            max_w, max_h = round(560 * sc), round(400 * sc)
            img = PILImage.open(p["image_path"])
            img.thumbnail((max_w, max_h), PILImage.BILINEAR)
            iw, ih = img.size
            cw = max(round(320 * sc), iw + round(24 * sc))
            ch = ih + round(92 * sc)
            cx, cy, sc = _anchor_card(cw, ch, p["monitor"], p["position"])

            st["card_pinned"] = bool(p.get("pinned", False))
            hdr_h, _fy = _draw_card_chrome(cw, ch, sc, p["title"], "IMAGE", [("open_img", "🖼 Ouvrir"), ("copy", "📋 Chemin")])
            photo = ImageTk.PhotoImage(img)
            st["card_photo"] = photo  # prevent GC!
            card_canvas.create_image(cw // 2, hdr_h + round(10 * sc) + ih // 2, image=photo)
            st["card_copy_text"] = p["image_path"]
            st["card_image_path"] = p["image_path"]
            st["card_export_data"] = None

            _place_noactivate(card_win, card_hwnd, cx, cy, cw, ch, show=True)
            self._card_visible = True
            _schedule_card_hide(p["ttl_seconds"], st["card_pinned"])
            _redraw_hud()
            return {"ok": True, "verified": True, "action": "image", "render_ms": round((time.perf_counter() - t0) * 1000, 1)}

        def _render_annotation(p: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            if st["annot_hide_after"] is not None:
                try:
                    root.after_cancel(st["annot_hide_after"])
                except Exception:
                    pass
                st["annot_hide_after"] = None

            pad = 24
            kind = p["kind"]
            x, y, w, h = p["x"], p["y"], p["width"], p["height"]
            to_x, to_y = p.get("to_x"), p.get("to_y")
            col = p["color"]
            lbl = p.get("label") or ""

            if kind == "arrow" and to_x is not None and to_y is not None:
                min_x, max_x = min(x, to_x) - pad, max(x, to_x) + pad
                min_y, max_y = min(y, to_y) - pad, max(y, to_y) + pad
                aw, ah = max(60, max_x - min_x), max(60, max_y - min_y)
                annot_canvas.delete("all")
                annot_canvas.create_line(x - min_x, y - min_y, to_x - min_x, to_y - min_y, fill=col, width=4, arrow=tk.LAST)
                if lbl:
                    annot_canvas.create_text(aw // 2, 14, text=lbl, fill=col, font=("Segoe UI Bold", -14))
                _place_noactivate(annot_win, annot_hwnd, min_x, min_y, aw, ah, show=True)
            else:
                aw, ah = w + 2 * pad, h + 2 * pad + (24 if lbl else 0)
                ax, ay = x - pad, y - pad - (24 if lbl else 0)
                top_off = 24 if lbl else 0
                annot_canvas.delete("all")
                if kind == "circle":
                    annot_canvas.create_oval(pad, pad + top_off, pad + w, pad + top_off + h, outline=col, width=4)
                elif kind == "label":
                    annot_canvas.create_rectangle(pad, pad, pad + max(w, len(lbl) * 9 + 20), pad + 32, fill="#0F172A", outline=col, width=2)
                    annot_canvas.create_text(pad + 10, pad + 16, text=lbl or "Jarvis", anchor="w", fill="#F8FAFC", font=("Segoe UI Semibold", -13))
                else:
                    annot_canvas.create_rectangle(pad, pad + top_off, pad + w, pad + top_off + h, outline=col, width=4)
                if lbl and kind != "label":
                    annot_canvas.create_text(pad, pad + 10, text=lbl, anchor="w", fill=col, font=("Segoe UI Bold", -13))
                _place_noactivate(annot_win, annot_hwnd, ax, ay, aw, ah, show=True)

            st["annot_hide_after"] = root.after(
                int(p["ttl_seconds"] * 1000), lambda: u32.ShowWindow(wintypes.HWND(annot_hwnd), SW_HIDE)
            )
            return {"ok": True, "verified": True, "action": "annotate", "render_ms": round((time.perf_counter() - t0) * 1000, 1)}

        def _on_card_click(event: Any) -> None:
            x, y = int(event.x), int(event.y)
            for bid, (x1, y1, x2, y2) in st["card_btn_boxes"].items():
                if x1 <= x <= x2 and y1 <= y <= y2:
                    if bid == "close":
                        _hide_card()
                    elif bid == "pin":
                        st["card_pinned"] = not st["card_pinned"]
                        if st["card_pinned"] and st["card_hide_after"] is not None:
                            try:
                                root.after_cancel(st["card_hide_after"])
                            except Exception:
                                pass
                            st["card_hide_after"] = None
                    elif bid == "copy" and st["card_copy_text"]:
                        try:
                            pyperclip.copy(st["card_copy_text"])
                        except Exception:
                            pass
                    elif bid == "save_png":
                        _export_to_png(open_paint=False)
                    elif bid == "paint":
                        _export_to_png(open_paint=True)
                    elif bid == "open_img" and st["card_image_path"]:
                        try:
                            os.startfile(st["card_image_path"])  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    return

        card_canvas.bind("<Button-1>", _on_card_click)

        # Drain thread-safe queue every 8 ms for ultra-snappy sub-second display
        def _shutdown_tk() -> None:
            for k in ("card_hide_after", "annot_hide_after"):
                aid = st.get(k)
                if aid is not None:
                    try:
                        root.after_cancel(aid)
                    except Exception:
                        pass
                    st[k] = None
            st["card_photo"] = None
            try:
                root.quit()
            except Exception:
                pass

        def _drain_queue() -> None:
            if self._stopped.is_set():
                _shutdown_tk()
                return
            dirty_hud = False
            for _ in range(32):
                try:
                    cmd, payload, reply_q = self._cmd_q.get_nowait()
                except queue.Empty:
                    break
                res: dict[str, Any] = {"ok": True, "verified": True}
                try:
                    if cmd == "quit":
                        _shutdown_tk()
                        return
                    elif cmd == "hud_refresh":
                        dirty_hud = True
                    elif cmd == "reconfigure":
                        alpha_b = max(64, min(255, int(round(self.opacity * 255))))
                        u32.SetLayeredWindowAttributes(hud_hwnd, 0, alpha_b, LWA_ALPHA)
                        _place_hud()
                        res = {"ok": True, "verified": True, "monitor": self.monitor, "corner": self.corner}
                    elif cmd == "show_card":
                        res = _render_card(payload)
                    elif cmd == "show_diagram":
                        res = _render_diagram(payload)
                    elif cmd == "show_image":
                        res = _render_image(payload)
                    elif cmd == "show_annotation":
                        res = _render_annotation(payload)
                    elif cmd == "hide":
                        tgt = payload.get("target", "all")
                        if tgt in ("all", "card"):
                            _hide_card()
                        if tgt in ("all", "annotate", "annotation"):
                            u32.ShowWindow(wintypes.HWND(annot_hwnd), SW_HIDE)
                        res = {"ok": True, "verified": True, "action": "hide"}
                except Exception as exc:
                    res = {"ok": False, "verified": False, "error": str(exc)}
                if reply_q is not None:
                    try:
                        reply_q.put_nowait(res)
                    except queue.Full:
                        pass
            if dirty_hud:
                _redraw_hud()
            root.after(8, _drain_queue)

        def _animate_tick() -> None:
            if self._stopped.is_set():
                return
            st["pulse"] = (st["pulse"] + 0.16) % (2 * math.pi)
            if self._state != "standby" or self._audio_level > 0.02:
                _redraw_hud()
            root.after(40, _animate_tick)

        _place_hud()
        self._ok = True
        self._ready.set()
        root.after(8, _drain_queue)
        root.after(40, _animate_tick)
        try:
            root.mainloop()
        finally:
            self._ok = False
            st["card_photo"] = None
            for w in (hud_canvas, card_canvas, annot_canvas, hud_win, card_win, annot_win):
                try:
                    w.destroy()
                except Exception:
                    pass
            try:
                root.destroy()
            except Exception:
                pass
