"""Modular Live Scientific Display Server (PySide6 + QWebEngineView + KaTeX + Mermaid + qframelesswindow).

Architecture v5.0:
- Built on proven open-source foundations:
  * `zhiyiYo/PyQt-Frameless-Window` (`WindowsWindowEffect` for native Win11 Acrylic/DWM chrome)
  * `KaTeX/KaTeX` v0.16.11 (offline local bundle — textbook-grade LaTeX math in <3 ms, 0 extra tokens)
  * `mermaid-js/mermaid` v11.4.1 (offline local bundle — scientific diagrams, flowcharts, mindmaps)
  * `PySide6.QtWebEngineWidgets.QWebEngineView` with true per-pixel `Qt.transparent` glass compositing
- Pre-warmed window pool: first & subsequent independent modular windows pop onto screen in <25 ms!
- Every window is independently draggable, resizable (`QSizeGrip`), translucent by default (60% glass
  so you see right through to PDFs/IDEs while text & LaTeX stay 100% opaque bright white!), with live
  A-/A+ zoom, opacity cycler, Win11 Acrylic toggle, Pin, Copy, 1-click "Ouvrir dans Paint", and Close.
- Zero keyboard focus theft (`WindowDoesNotAcceptFocus` + `WA_ShowWithoutActivating` + `WS_EX_NOACTIVATE`).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import numpy as np
import psutil
import pyperclip

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu-vsync --no-sandbox")

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizeGrip,
    QVBoxLayout,
    QWidget,
)

try:
    from qframelesswindow.windows import WindowsWindowEffect
except Exception:  # pragma: no cover
    WindowsWindowEffect = None  # type: ignore[assignment]

from tools.win32_input import resolve_monitor

# Win32 constants for zero-focus-theft & capture exclusion
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
WDA_EXCLUDEFROMCAPTURE = 0x00000011

CARD_HTML_PATH = (ROOT / "assets" / "hud" / "card.html").resolve()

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

_STDOUT_LOCK = threading.Lock()


def emit_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False)
    with _STDOUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _harden_win32_hwnd(
    hwnd: int,
    *,
    click_through: bool = False,
    exclude_capture: bool = False,
    rounded: bool = True,
) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        u32 = ctypes.windll.user32
        ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        flags = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if click_through:
            flags |= WS_EX_TRANSPARENT
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex | flags) & ~WS_EX_APPWINDOW)
        if rounded:
            dwm = ctypes.windll.dwmapi
            val = ctypes.c_int(DWMWCP_ROUND)
            dwm.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(val), 4)
        if exclude_capture:
            u32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def _resolve_monitor_work_qt(monitor_spec: str | None) -> tuple[QRect, float]:
    mon = resolve_monitor(monitor_spec or "primary")
    screens = QApplication.screens()
    if mon is not None and screens:
        cx_phys = mon["left"] + mon["width"] / 2.0
        cy_phys = mon["top"] + mon["height"] / 2.0
        best_screen = QApplication.primaryScreen()
        best_dist = 1e18
        for sc in screens:
            dpr = sc.devicePixelRatio() or 1.0
            g = sc.geometry()
            for scale in (dpr, 1.0):
                scx = g.x() * scale + (g.width() * scale) / 2.0
                scy = g.y() * scale + (g.height() * scale) / 2.0
                dist = abs(scx - cx_phys) + abs(scy - cy_phys)
                if dist < best_dist:
                    best_dist = dist
                    best_screen = sc
        if best_screen is not None:
            return best_screen.availableGeometry(), float(best_screen.devicePixelRatio() or 1.0)
    sc = QApplication.primaryScreen()
    if sc is not None:
        return sc.availableGeometry(), float(sc.devicePixelRatio() or 1.0)
    return QRect(0, 0, 1920, 1040), 1.0


def _toolbar_btn_style(hover_bg: str = "rgba(56, 189, 248, 0.28)", color: str = "#CBD5E1") -> str:
    return (
        f"QPushButton {{ background: rgba(30, 41, 59, 155); color: {color}; "
        f"border: 1px solid rgba(148, 163, 184, 75); border-radius: 7px; "
        f"font-family: 'Segoe UI'; font-size: 11px; font-weight: 600; padding: 2px 6px; }}"
        f"QPushButton:hover {{ background: {hover_bg}; color: #FFFFFF; border-color: rgba(56, 189, 248, 210); }}"
        f"QPushButton:pressed {{ background: rgba(56, 189, 248, 0.55); color: #FFFFFF; border-color: #38BDF8; }}"
    )


def _eval_plot_curves(payload: dict[str, Any]) -> list[dict[str, Any]]:
    funcs = payload.get("functions") or []
    if not funcs:
        return []
    xr = payload.get("x_range") or [-6.0, 6.0]
    x_min = float(xr[0]) if len(xr) >= 2 else -6.0
    x_max = float(xr[1]) if len(xr) >= 2 else 6.0
    if x_max <= x_min:
        x_min, x_max = -6.0, 6.0
    xs = np.linspace(x_min, x_max, 360)
    palette = ["#38BDF8", "#10B981", "#F59E0B", "#EC4899", "#A78BFA"]
    curves: list[dict[str, Any]] = []
    for idx, fn in enumerate(funcs[:5]):
        expr = str(fn.get("expr") or "sin(x)").replace("^", "**")
        col = str(fn.get("color") or palette[idx % len(palette)])
        lbl = str(fn.get("label") or expr)
        try:
            ys = eval(expr, {"__builtins__": {}}, {**_SAFE_MATH_FUNCS, "x": xs})
            ys_arr = np.broadcast_to(np.asarray(ys, dtype=np.float64), xs.shape)
            pts: list[list[float | None]] = []
            for xv, yv in zip(xs, ys_arr):
                if np.isfinite(yv) and abs(yv) <= 1e5:
                    pts.append([round(float(xv), 4), round(float(yv), 4)])
                else:
                    pts.append([round(float(xv), 4), None])
            curves.append({"label": lbl, "color": col, "points": pts})
        except Exception:
            continue
    return curves


# =============================================================================
# 1. Modular Draggable & Resizable Translucent Glass Window Base
# =============================================================================


class ModularGlassWindow(QWidget):
    """Frameless, always-on-top, draggable, resizable, per-pixel translucent glass window (zero focus theft)."""

    def __init__(
        self,
        *,
        bg_opacity: float = 0.60,
        acrylic: bool = False,
        exclude_capture: bool = False,
        border_color: str = "#38BDF8",
        radius: int = 15,
    ) -> None:
        super().__init__(None)
        self._bg_opacity = max(0.22, min(0.98, float(bg_opacity)))
        self._acrylic = bool(acrylic)
        self._exclude_capture = bool(exclude_capture)
        self._border_color = QColor(border_color)
        self._radius = int(radius)
        self._drag_offset: QPoint | None = None
        self._win_effect = WindowsWindowEffect(self) if WindowsWindowEffect is not None else None
        self._hw_applied = False
        self._acrylic_applied = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def apply_window_effects(self) -> None:
        hwnd = int(self.winId())
        _harden_win32_hwnd(
            hwnd,
            click_through=False,
            exclude_capture=self._exclude_capture,
            rounded=True,
        )
        # Only touch WindowsWindowEffect when Acrylic is enabled or being explicitly turned off!
        # Calling removeBackgroundEffect() unconditionally breaks Chromium's transparent compositor surface.
        if self._win_effect is not None and os.name == "nt":
            try:
                if self._acrylic:
                    alpha_hex = f"{max(36, min(215, int(round(self._bg_opacity * 215)))):02X}"
                    self._win_effect.setAcrylicEffect(hwnd, f"0B1220{alpha_hex}", enableShadow=True)
                    self._acrylic_applied = True
                elif self._acrylic_applied:
                    self._win_effect.removeBackgroundEffect(hwnd)
                    self._acrylic_applied = False
            except Exception:
                pass
        self._hw_applied = True
        self.update()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if not self._hw_applied:
            self.apply_window_effects()

    def nativeEvent(self, eventType: Any, message: Any) -> tuple[bool, int]:
        # Win32 WM_MOUSEACTIVATE (0x0021) -> MA_NOACTIVATE (3): guarantees mouse clicks ALWAYS
        # reach Qt buttons & Chromium HTML controls immediately while stealing 0 keyboard focus.
        if os.name == "nt":
            try:
                if bytes(eventType) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message == 0x0021:
                        return True, 3
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def set_glass_style(self, *, opacity: float | None = None, acrylic: bool | None = None) -> None:
        if opacity is not None:
            self._bg_opacity = max(0.22, min(0.98, float(opacity)))
        if acrylic is not None:
            self._acrylic = bool(acrylic)
        if self.isVisible():
            self.apply_window_effects()
        else:
            self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)

        alpha = int(round((self._bg_opacity * 0.25 if self._acrylic else self._bg_opacity) * 255))
        p.fillPath(path, QColor(11, 18, 32, max(18, min(246, alpha))))

        border = QColor(self._border_color)
        border.setAlpha(128)
        p.setPen(QPen(border, 1.35))
        p.drawPath(path)

    def _begin_drag(self, global_pos: QPoint) -> None:
        self._drag_offset = global_pos - self.frameGeometry().topLeft()

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if pos.y() <= 48 or (event.modifiers() & Qt.KeyboardModifier.AltModifier):
                self._begin_drag(event.globalPosition().toPoint())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._drag_offset is not None:
            self._drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


# =============================================================================
# 2. Pre-Warmed Modular WebEngine Scientific Window (KaTeX + Mermaid + Images)
# =============================================================================


class _BridgeWebPage(QWebEnginePage):
    """Intercepts `__JARVIS_UI__:{...}` console messages from card.html for <1 ms HTML->Jarvis events."""

    def __init__(self, parent: Any, on_ui_payload: Any) -> None:
        super().__init__(parent)
        self._on_ui_payload = on_ui_payload

    def javaScriptConsoleMessage(self, _level: Any, message: str, _lineNumber: int, _sourceID: str) -> None:
        if isinstance(message, str) and message.startswith("__JARVIS_UI__:"):
            raw = message[len("__JARVIS_UI__:"):]
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and self._on_ui_payload:
                    self._on_ui_payload(data)
            except Exception:
                pass


class ModularCardWindow(ModularGlassWindow):
    """Independent, draggable, resizable translucent scientific display powered by Chromium + KaTeX + Mermaid."""

    def __init__(
        self,
        *,
        on_close_cb: Any,
        bg_opacity: float = 0.60,
        font_scale: float = 1.15,
        acrylic: bool = False,
    ) -> None:
        super().__init__(bg_opacity=bg_opacity, acrylic=acrylic, exclude_capture=False, border_color="#38BDF8", radius=15)
        self.window_id = ""
        self.payload: dict[str, Any] = {}
        self.font_scale = max(0.65, min(2.60, float(font_scale)))
        self.pinned = False
        self._on_close_cb = on_close_cb
        self._page_ready = False
        self._pending_render: dict[str, Any] | None = None

        self._ttl_timer = QTimer(self)
        self._ttl_timer.setSingleShot(True)
        self._ttl_timer.timeout.connect(self._auto_close)

        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(14, 10, 14, 10)
        self._root_layout.setSpacing(6)

        # --- Native Qt Draggable Header Bar (zero focus theft!) ---
        hdr = QHBoxLayout()
        hdr.setSpacing(5)
        self._title_lbl = QLabel("Jarvis")
        self._title_lbl.setStyleSheet("color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 15pt; font-weight: 700;")
        hdr.addWidget(self._title_lbl, 1)

        self._btn_zoom_out = self._mk_btn("A−", "Réduire texte & formules", lambda: self.adjust_font(-0.20))
        self._btn_zoom_in = self._mk_btn("A+", "Agrandir texte & formules", lambda: self.adjust_font(+0.20))
        self._btn_snap = self._mk_btn("◫", "Ancrer (Droite / Gauche / Centre)", self._cycle_snap)
        self._btn_alpha = self._mk_btn("◐", "Changer la translucidité", self._cycle_opacity)
        self._btn_acrylic = self._mk_btn("✦", "Flou Acrylic Windows 11", self._toggle_acrylic)
        self._btn_pin = self._mk_btn("📌", "Épingler cette fenêtre", self._toggle_pin)
        self._btn_copy = self._mk_btn("📋", "Copier le contenu / LaTeX", self._copy_content)
        self._btn_paint = self._mk_btn("🎨", "Ouvrir dans Paint (PNG 2×)", self._open_in_paint)
        self._btn_close = self._mk_btn("✕", "Fermer cette fenêtre", self.close_window, hover_bg="rgba(239, 68, 68, 0.55)", color="#FCA5A5")
        self._snap_idx = 0
        for b in (
            self._btn_zoom_out,
            self._btn_zoom_in,
            self._btn_snap,
            self._btn_alpha,
            self._btn_acrylic,
            self._btn_pin,
            self._btn_copy,
            self._btn_paint,
            self._btn_close,
        ):
            hdr.addWidget(b)
        self._root_layout.addLayout(hdr)

        # --- Transparent QWebEngineView (KaTeX + Mermaid + SVG Plots + Web Images + Live JS->Jarvis Bridge) ---
        self._web = QWebEngineView(self)
        self._web.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._web.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._web.setStyleSheet("background: transparent;")
        self._web.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        page = _BridgeWebPage(self._web, on_ui_payload=self._on_web_ui_event)
        self._web.setPage(page)
        page.setBackgroundColor(Qt.GlobalColor.transparent)
        settings = page.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.ShowScrollBars, True)
        self._web.loadFinished.connect(self._on_page_loaded)
        self._web.load(QUrl.fromLocalFile(str(CARD_HTML_PATH)))
        self._root_layout.addWidget(self._web, 1)

        # --- Footer Hint + Native Resize Grip ---
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self._hint_lbl = QLabel("Glisser la barre pour déplacer • Coin ↘ redimensionner • A−/A+ zoom • ◐ transparence")
        self._hint_lbl.setStyleSheet("color: rgba(148, 163, 184, 185); font-size: 9.5pt; background: transparent;")
        foot.addWidget(self._hint_lbl, 1)
        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)
        self._grip.setStyleSheet("background: transparent;")
        foot.addWidget(self._grip, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self._root_layout.addLayout(foot)

        self.resize(580, 260)

    def _mk_btn(
        self,
        text: str,
        tip: str,
        slot: Any,
        *,
        hover_bg: str = "rgba(56, 189, 248, 0.30)",
        color: str = "#E2E8F0",
    ) -> QPushButton:
        b = QPushButton(text)
        b.setToolTip(tip)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet(_toolbar_btn_style(hover_bg=hover_bg, color=color))
        b.clicked.connect(slot)
        return b

    def _on_web_ui_event(self, data: dict[str, Any]) -> None:
        ev = str(data.get("event") or "").strip()
        if not ev:
            return
        payload = dict(data)
        payload.setdefault("window_id", self.window_id)
        emit_json({"event": ev, "data": payload})

    def _on_page_loaded(self, ok: bool) -> None:
        self._page_ready = bool(ok)
        if self._page_ready and self._pending_render is not None:
            data = self._pending_render
            self._pending_render = None
            self._push_to_js(data, auto_resize=True)

    def _estimate_initial_box(self) -> tuple[int, int]:
        p = self.payload
        sc = self.font_scale
        has_visual = bool(p.get("image_path") or p.get("mermaid") or p.get("functions") or p.get("bars") or p.get("shapes"))
        has_text = bool(p.get("body") or p.get("formulas") or p.get("latex") or p.get("bullets") or p.get("choices"))
        req_layout = str(p.get("layout") or "auto").lower()
        is_split = (req_layout == "split") or (req_layout == "auto" and has_visual and has_text)
        is_bento = bool(p.get("blocks")) or req_layout == "bento"
        is_quiz = bool(p.get("questions") or p.get("choices") or p.get("_mode") == "quiz")

        work, _dpr = _resolve_monitor_work_qt(p.get("monitor"))
        if is_bento or is_split:
            w = int(min(work.width() * 0.76, max(780, 880 * min(1.18, sc))))
            h = int(min(work.height() * 0.80, max(380, 520 * min(1.15, sc))))
            return w, h
        if is_quiz:
            w = int(min(work.width() * 0.52, max(580, 620 * min(1.20, sc))))
            h = int(min(work.height() * 0.72, max(340, 390 * min(1.15, sc))))
            return w, h

        est_h = 170
        est_h += len(p.get("formulas") or []) * int(90 * sc)
        if p.get("latex"):
            est_h += int(90 * sc)
        if p.get("body"):
            est_h += max(48, int((len(str(p["body"])) // 42 + 2) * 26 * sc))
        if p.get("image_path"):
            est_h += 390
        if p.get("mermaid"):
            est_h += 240
        if p.get("functions") or p.get("bars") or p.get("shapes"):
            est_h += int(p.get("height") or 340) + 30
        if p.get("bullets"):
            est_h += len(p["bullets"]) * int(30 * sc)
        if p.get("items"):
            est_h += len(p["items"]) * int(34 * sc)
        if p.get("code"):
            est_h += (str(p["code"]).count("\n") + 3) * int(22 * sc)
        w = int(min(work.width() * 0.56, max(560, 620 * min(1.20, sc))))
        h = int(min(work.height() * 0.82, max(220, est_h)))
        return w, h

    def configure(
        self,
        window_id: str,
        payload: dict[str, Any],
        *,
        opacity: float,
        font_scale: float,
        acrylic: bool,
    ) -> None:
        self.window_id = window_id
        self.payload = dict(payload)
        self.font_scale = max(0.65, min(2.60, float(font_scale)))
        self.pinned = bool(payload.get("pinned", False))
        self.set_glass_style(opacity=opacity, acrylic=acrylic)
        init_w, init_h = self._estimate_initial_box()
        self.resize(init_w, init_h)

        self._apply_title_and_render(auto_resize=True)
        self._sync_btn_states()
        self._reset_ttl()

    def update_from_payload(self, updates: dict[str, Any]) -> None:
        for k in (
            "title",
            "subtitle",
            "badge",
            "body",
            "choices",
            "questions",
            "correct_index",
            "explanation",
            "layout",
            "blocks",
            "bullets",
            "code",
            "formulas",
            "latex",
            "mermaid",
            "kind",
            "shapes",
            "functions",
            "x_range",
            "bars",
            "items",
            "image_path",
            "image_caption",
            "image_is_photo",
            "ttl_seconds",
        ):
            if k in updates and updates[k] is not None:
                self.payload[k] = updates[k]
        if updates.get("pinned") is not None:
            self.pinned = bool(updates["pinned"])
        if updates.get("font_scale") is not None:
            self.font_scale = max(0.65, min(2.60, float(updates["font_scale"])))
        elif updates.get("font_size") is not None:
            self.font_scale = max(0.65, min(2.60, float(updates["font_size"]) / 16.0))
        elif updates.get("font_delta"):
            fd = str(updates["font_delta"]).strip().lower()
            if fd in ("bigger", "larger", "plus", "up", "+"):
                self.font_scale = min(2.60, round(self.font_scale + 0.35, 2))
            elif fd in ("smaller", "minus", "down", "-"):
                self.font_scale = max(0.65, round(self.font_scale - 0.30, 2))
        if updates.get("opacity") is not None or updates.get("acrylic") is not None:
            self.set_glass_style(opacity=updates.get("opacity"), acrylic=updates.get("acrylic"))
        init_w, init_h = self._estimate_initial_box()
        self.resize(init_w, init_h)

        self._apply_title_and_render(auto_resize=True)
        self._sync_btn_states()
        self._reset_ttl()

    def _sync_btn_states(self) -> None:
        self._btn_pin.setStyleSheet(
            _toolbar_btn_style(hover_bg="rgba(16,185,129,0.45)", color="#34D399")
            if self.pinned
            else _toolbar_btn_style()
        )
        self._btn_acrylic.setStyleSheet(
            _toolbar_btn_style(hover_bg="rgba(129,140,248,0.45)", color="#A5B4FC")
            if self._acrylic
            else _toolbar_btn_style()
        )

    def _reset_ttl(self) -> None:
        self._ttl_timer.stop()
        ttl = float(self.payload.get("ttl_seconds") or 0.0)
        if not self.pinned and ttl > 0.0:
            self._ttl_timer.start(int(ttl * 1000))

    def _auto_close(self) -> None:
        if not self.pinned:
            self.close_window()

    def close_window(self) -> None:
        self._ttl_timer.stop()
        self.hide()
        if self.window_id:
            self._on_close_cb(self.window_id)
        self.deleteLater()

    def _toggle_pin(self) -> None:
        self.pinned = not self.pinned
        self._sync_btn_states()
        self._reset_ttl()

    def _cycle_opacity(self) -> None:
        stops = [0.35, 0.56, 0.74, 0.90]
        cur = self._bg_opacity
        nxt = next((s for s in stops if s > cur + 0.05), stops[0])
        self.set_glass_style(opacity=nxt)

    def _toggle_acrylic(self) -> None:
        self.set_glass_style(acrylic=not self._acrylic)
        self._sync_btn_states()

    def _cycle_snap(self) -> None:
        """Quick 1-click spatial snap: Right Dock -> Left Dock -> Center Focus -> Bottom Right."""
        work, _dpr = _resolve_monitor_work_qt(self.payload.get("monitor"))
        self._snap_idx = (self._snap_idx + 1) % 4
        m = 16
        w, h = self.width(), self.height()
        if self._snap_idx == 1:
            self.move(work.right() - w - m, work.top() + 74)
        elif self._snap_idx == 2:
            self.move(work.left() + m, work.top() + 74)
        elif self._snap_idx == 3:
            self.move(work.left() + (work.width() - w) // 2, work.top() + max(74, (work.height() - h) // 2))
        else:
            self.move(work.right() - w - m, work.bottom() - h - m)

    def adjust_font(self, delta: float) -> None:
        self.font_scale = max(0.65, min(2.60, round(self.font_scale + delta, 2)))
        init_w, init_h = self._estimate_initial_box()
        self.resize(init_w, init_h)
        self._apply_title_and_render(auto_resize=True)

    def _build_js_data(self) -> dict[str, Any]:
        p = self.payload
        js_data: dict[str, Any] = {
            "_window_id": self.window_id,
            "_mode": p.get("_mode") or "card",
            "title": p.get("title") or "",
            "font_scale": self.font_scale,
            "subtitle": p.get("subtitle") or "",
            "badge": p.get("badge") or "",
            "layout": p.get("layout") or "auto",
            "blocks": list(p.get("blocks") or []),
            "body": p.get("body") or "",
            "choices": list(p.get("choices") or []),
            "questions": list(p.get("questions") or []),
            "correct_index": p.get("correct_index"),
            "explanation": p.get("explanation") or "",
            "latex": p.get("latex") or "",
            "formulas": list(p.get("formulas") or []),
            "bullets": list(p.get("bullets") or []),
            "code": p.get("code") or "",
            "mermaid": p.get("mermaid") or "",
            "bars": list(p.get("bars") or []),
            "shapes": list(p.get("shapes") or []),
            "items": list(p.get("items") or []),
            "width": int(p.get("width") or 560),
            "height": int(p.get("height") or 340),
            "x_range": list(p.get("x_range") or [-6.0, 6.0]),
        }
        if p.get("functions"):
            js_data["plot_curves"] = _eval_plot_curves(p)
        img_path = str(p.get("image_path") or "").strip()
        if img_path and Path(img_path).is_file():
            js_data["image_file_url"] = QUrl.fromLocalFile(str(Path(img_path).resolve())).toString()
            js_data["image_caption"] = str(p.get("image_caption") or "")
            js_data["image_is_photo"] = bool(p.get("image_is_photo", False))
        return js_data

    def _apply_title_and_render(self, *, auto_resize: bool = True) -> None:
        title_pt = max(12, int(round(15.0 * min(1.85, self.font_scale))))
        self._title_lbl.setText(str(self.payload.get("title") or "Jarvis"))
        self._title_lbl.setStyleSheet(
            f"color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; "
            f"font-size: {title_pt}pt; font-weight: 700;"
        )
        js_data = self._build_js_data()
        if self._page_ready:
            self._push_to_js(js_data, auto_resize=auto_resize)
        else:
            self._pending_render = js_data

    def _push_to_js(self, js_data: dict[str, Any], *, auto_resize: bool = True) -> None:
        encoded = json.dumps(js_data, ensure_ascii=False)
        script = f"JSON.stringify(window.renderCard({encoded}))"

        def _after_js(raw: Any) -> None:
            if not auto_resize or not raw:
                return
            try:
                dims = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                return
            if not isinstance(dims, dict):
                return
            work, _dpr = _resolve_monitor_work_qt(self.payload.get("monitor"))
            cw = int(dims.get("contentWidth") or 600)
            ch = int(dims.get("contentHeight") or 240)
            min_hdr_w = max(560, self.sizeHint().width() + 12)
            target_w = int(min(work.width() * 0.78, max(min_hdr_w, cw + 34)))
            target_h = int(min(work.height() * 0.84, max(220, ch + 94)))
            self.resize(target_w, target_h)
            nx = max(work.left() + 12, min(work.right() - target_w - 14, self.x()))
            ny = max(work.top() + 12, min(work.bottom() - target_h - 14, self.y()))
            if nx != self.x() or ny != self.y():
                self.move(nx, ny)

        # PySide6 6.12: pass worldId=0 explicitly so resultCallback is ALWAYS invoked!
        self._web.page().runJavaScript(script, 0, _after_js)
        for delay_ms in (220, 550):
            QTimer.singleShot(
                delay_ms,
                lambda: self._web.page().runJavaScript("JSON.stringify(window.measureCard())", 0, _after_js),
            )

    def _copy_content(self) -> None:
        parts = [str(self.payload.get("title") or "")]
        if self.payload.get("latex"):
            parts.append(str(self.payload["latex"]))
        for f in self.payload.get("formulas") or []:
            parts.append(str(f))
        if self.payload.get("body"):
            parts.append(str(self.payload["body"]))
        for b in self.payload.get("bullets") or []:
            parts.append(f"• {b}")
        if self.payload.get("code"):
            parts.append(str(self.payload["code"]))
        if self.payload.get("mermaid"):
            parts.append(str(self.payload["mermaid"]))
        try:
            pyperclip.copy("\n".join(p for p in parts if p))
            self._hint_lbl.setText("✓ Copié dans le presse-papiers !")
        except Exception:
            pass

    def _open_in_paint(self) -> None:
        try:
            out_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Jarvis" / "exports"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / f"jarvis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            pix = self.grab()
            bg = QPixmap(pix.size())
            bg.fill(QColor(11, 18, 32, 255))
            painter = QPainter(bg)
            painter.drawPixmap(0, 0, pix)
            painter.end()
            bg.save(str(out_path), "PNG")
            subprocess.Popen(["mspaint.exe", str(out_path)])
            self._hint_lbl.setText(f"🎨 Ouvert dans Paint ({out_path.name})")
        except Exception as exc:
            self._hint_lbl.setText(f"Erreur Paint : {exc}")


# =============================================================================
# 3. Persistent Draggable Corner HUD Control Pill + Dynamic Modular Hub Drawer
# =============================================================================


class ModularHubDrawer(ModularGlassWindow):
    """Dynamic Island-style pop-out real-time modular command drawer (Widgeto / OpenCluely / A2UI inspired).

    Provides 1-click widgets (Quiz, Briefing, Pomodoro, Analyze, Live Telemetry, Scratchpad),
    live spatial tiling presets, real-time token/CPU/RAM/Vision Eco telemetry, and a live
    active-windows manager — all with zero keyboard focus theft.
    """

    def __init__(
        self,
        *,
        on_quick_action: Any,
        on_arrange: Any,
        on_open_telemetry: Any,
        on_open_memo: Any,
        on_focus_window: Any,
        on_close_window: Any,
        on_close_all: Any,
        on_hidden: Any = None,
        bg_opacity: float = 0.86,
    ) -> None:
        super().__init__(bg_opacity=bg_opacity, acrylic=False, exclude_capture=True, border_color="#38BDF8", radius=16)
        self._on_quick_action = on_quick_action
        self._on_arrange = on_arrange
        self._on_open_telemetry = on_open_telemetry
        self._on_open_memo = on_open_memo
        self._on_focus_window = on_focus_window
        self._on_close_window = on_close_window
        self._on_close_all = on_close_all
        self._on_hidden = on_hidden
        self._telemetry: dict[str, Any] = {
            "tokens_total": 0,
            "vision_sent": 0,
            "vision_saved": 0,
            "vision_mode": "speech_gated",
            "active_topic": "",
        }
        self._win_rows: list[QWidget] = []

        self.setFixedWidth(374)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(9)

        # Header
        hdr = QHBoxLayout()
        title = QLabel("✦ Hub Modulaire Temps Réel")
        title.setStyleSheet("color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 11pt; font-weight: 700;")
        hdr.addWidget(title, 1)
        self._topic_badge = QLabel("Prêt")
        self._topic_badge.setStyleSheet(
            "color: #38BDF8; background: rgba(56, 189, 248, 35); border: 1px solid rgba(56, 189, 248, 90); "
            "border-radius: 8px; padding: 1px 7px; font-family: 'Segoe UI'; font-size: 8.5pt; font-weight: 600;"
        )
        hdr.addWidget(self._topic_badge)
        btn_x = QPushButton("✕")
        btn_x.setFixedSize(24, 24)
        btn_x.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_x.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_x.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(239, 68, 68, 0.45)", color="#FCA5A5"))
        btn_x.clicked.connect(self.hide)
        hdr.addWidget(btn_x)
        root.addLayout(hdr)

        # Live Telemetry Strip (odrasile/ai-usage-widget inspired)
        self._tele_lbl = QLabel("CPU --% • RAM --% • 0 tok • Éco Vision: 0 tok")
        self._tele_lbl.setWordWrap(True)
        self._tele_lbl.setStyleSheet(
            "color: #CBD5E1; background: rgba(15, 23, 42, 165); border: 1px solid rgba(148, 163, 184, 55); "
            "border-radius: 9px; padding: 6px 9px; font-family: 'Segoe UI'; font-size: 9pt;"
        )
        root.addWidget(self._tele_lbl)

        # Section 1: 1-Click AI & Butler Widgets
        root.addWidget(self._mk_section_label("WIDGETS & ACTIONS INSTANTANÉES"))
        wgrid = QGridLayout()
        wgrid.setSpacing(6)
        quick_defs = [
            ("⚡ Quiz IA", "Lancer un quiz interactif sur le sujet en cours", lambda: self._fire_quick("quick_quiz")),
            ("📋 Briefing", "Afficher le briefing du jour (0 token)", lambda: self._fire_quick("quick_briefing")),
            ("⏱ Pomodoro", "Démarrer / voir le minuteur Pomodoro (0 token)", lambda: self._fire_quick("quick_pomodoro")),
            ("📸 Analyser", "Demander à Jarvis d'analyser l'écran actuel", lambda: self._fire_quick("quick_analyze")),
            ("📊 Télémétrie", "Ouvrir le widget flottant CPU / RAM / Tokens", self._trigger_telemetry_widget),
            ("📝 Mémo", "Ouvrir une carte pense-bête transparente", self._trigger_memo_widget),
        ]
        for idx, (label, tip, fn) in enumerate(quick_defs):
            b = QPushButton(label)
            b.setFixedHeight(31)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(56, 189, 248, 0.34)", color="#F1F5F9"))
            b.clicked.connect(fn)
            wgrid.addWidget(b, idx // 3, idx % 3)
        root.addLayout(wgrid)

        # Section 2: Real-Time Spatial Tiling Presets (FancyZones / DuoZone)
        root.addWidget(self._mk_section_label("DISPOSITION MODULAIRE EN DIRECT"))
        lgrid = QGridLayout()
        lgrid.setSpacing(5)
        layout_defs = [
            ("✨ Auto", "auto"),
            ("◫ Étude", "study_split"),
            ("▥ Côte", "side_by_side"),
            ("↦ Droite", "dock_right"),
            ("⊞ Grille", "grid_2x2"),
            ("◎ Centre", "focus_center"),
        ]
        for idx, (label, mode) in enumerate(layout_defs):
            b = QPushButton(label)
            b.setFixedHeight(28)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(16, 185, 129, 0.34)", color="#E2E8F0"))
            b.clicked.connect(lambda _checked=False, m=mode: self._trigger_arrange(m))
            lgrid.addWidget(b, idx // 3, idx % 3)
        root.addLayout(lgrid)

        # Section 3: Live Open Modular Windows List
        win_hdr = QHBoxLayout()
        self._wins_title = self._mk_section_label("FENÊTRES OUVERTES (0)")
        win_hdr.addWidget(self._wins_title, 1)
        self._btn_close_all = QPushButton("Tout fermer")
        self._btn_close_all.setFixedHeight(22)
        self._btn_close_all.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_close_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close_all.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(239, 68, 68, 0.45)", color="#FCA5A5"))
        self._btn_close_all.clicked.connect(self._on_close_all)
        self._btn_close_all.setVisible(False)
        win_hdr.addWidget(self._btn_close_all)
        root.addLayout(win_hdr)

        self._wins_box = QVBoxLayout()
        self._wins_box.setSpacing(4)
        self._empty_lbl = QLabel("Aucune carte active — cliquez un widget ou parlez à Jarvis.")
        self._empty_lbl.setStyleSheet("color: #94A3B8; background: transparent; font-family: 'Segoe UI'; font-size: 8.5pt; font-style: italic;")
        self._wins_box.addWidget(self._empty_lbl)
        root.addLayout(self._wins_box)

        self._feedback_lbl = QLabel("")
        self._feedback_lbl.setStyleSheet("color: #34D399; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 8.5pt;")
        self._feedback_lbl.setVisible(False)
        root.addWidget(self._feedback_lbl)

        self._tele_timer = QTimer(self)
        self._tele_timer.timeout.connect(self._refresh_telemetry_ui)
        self._tele_timer.start(2500)
        self._refresh_telemetry_ui()

    def _mk_section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            "color: #94A3B8; background: transparent; font-family: 'Segoe UI Semibold'; "
            "font-size: 8pt; letter-spacing: 0.6px; margin-top: 2px;"
        )
        return lbl

    def _flash_feedback(self, msg: str) -> None:
        self._feedback_lbl.setText(msg)
        self._feedback_lbl.setVisible(True)
        QTimer.singleShot(2600, lambda: self._feedback_lbl.setVisible(False))

    def _fire_quick(self, ev: str) -> None:
        self._flash_feedback(f"✓ Action envoyée : {ev.replace('quick_', '')}")
        self._on_quick_action(ev)

    def _trigger_telemetry_widget(self) -> None:
        self._on_open_telemetry(self._telemetry)
        self._flash_feedback("✓ Widget Télémétrie ouvert !")

    def _trigger_memo_widget(self) -> None:
        self._on_open_memo()
        self._flash_feedback("✓ Carte Mémo ouverte !")

    def _trigger_arrange(self, mode: str) -> None:
        res = self._on_arrange(mode)
        if res.get("arranged", 0) == 0:
            self._flash_feedback("ℹ Ouvrez au moins une carte pour organiser.")
        else:
            self._flash_feedback(f"✓ Disposition : {res.get('workspace_layout', mode)}")

    def update_telemetry(self, data: dict[str, Any]) -> None:
        for k in ("tokens_total", "vision_sent", "vision_saved", "vision_mode", "active_topic"):
            if k in data and data[k] is not None:
                self._telemetry[k] = data[k]
        self._refresh_telemetry_ui()

    def _refresh_telemetry_ui(self) -> None:
        if not self.isVisible() and self._telemetry.get("tokens_total", 0) == 0:
            return
        try:
            cpu = int(round(psutil.cpu_percent(interval=None)))
            ram = int(round(psutil.virtual_memory().percent))
            bat = psutil.sensors_battery()
            bat_str = f" • 🔋{int(round(bat.percent))}%" if bat is not None else ""
        except Exception:
            cpu, ram, bat_str = 0, 0, ""
        toks = int(self._telemetry.get("tokens_total") or 0)
        vsaved = int(self._telemetry.get("vision_saved") or 0)
        vmode = str(self._telemetry.get("vision_mode") or "speech_gated")
        self._tele_lbl.setText(
            f"CPU {cpu}% • RAM {ram}%{bat_str}\n"
            f"Tokens: {toks:,} • Éco Vision ({vmode}): -{vsaved:,} tok"
        )
        topic = str(self._telemetry.get("active_topic") or "").strip()
        self._topic_badge.setText((topic[:22] + "…") if len(topic) > 23 else (topic or "Prêt"))

    def refresh_windows(self, windows_info: list[dict[str, Any]]) -> None:
        for row in self._win_rows:
            self._wins_box.removeWidget(row)
            row.deleteLater()
        self._win_rows.clear()

        count = len(windows_info)
        self._wins_title.setText(f"FENÊTRES OUVERTES ({count})")
        self._empty_lbl.setVisible(count == 0)
        self._btn_close_all.setVisible(count > 0)

        for info in windows_info[:6]:
            wid = str(info.get("window_id") or "")
            title = str(info.get("title") or wid)
            row = QFrame(self)
            row.setStyleSheet(
                "QFrame { background: rgba(30, 41, 59, 145); border: 1px solid rgba(148, 163, 184, 55); border-radius: 7px; }"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 6, 4)
            rl.setSpacing(5)
            lbl = QLabel(title[:30] + ("…" if len(title) > 30 else ""))
            lbl.setStyleSheet("color: #F1F5F9; background: transparent; border: none; font-family: 'Segoe UI'; font-size: 9pt;")
            rl.addWidget(lbl, 1)

            b_foc = QPushButton("◎")
            b_foc.setFixedSize(24, 22)
            b_foc.setToolTip("Centrer / Mettre au premier plan")
            b_foc.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b_foc.setCursor(Qt.CursorShape.PointingHandCursor)
            b_foc.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(56, 189, 248, 0.40)", color="#38BDF8"))
            b_foc.clicked.connect(lambda _c=False, w=wid: self._on_focus_window(w))
            rl.addWidget(b_foc)

            b_cls = QPushButton("✕")
            b_cls.setFixedSize(24, 22)
            b_cls.setToolTip("Fermer cette fenêtre")
            b_cls.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b_cls.setCursor(Qt.CursorShape.PointingHandCursor)
            b_cls.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(239, 68, 68, 0.50)", color="#FCA5A5"))
            b_cls.clicked.connect(lambda _c=False, w=wid: self._on_close_window(w))
            rl.addWidget(b_cls)

            self._wins_box.addWidget(row)
            self._win_rows.append(row)

        self.adjustSize()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        if self._on_hidden:
            self._on_hidden()

    def dock_to_pill(self, pill: QWidget, monitor_spec: str | None) -> None:
        self.adjustSize()
        work, _dpr = _resolve_monitor_work_qt(monitor_spec)
        dw = self.width()
        dh = max(280, self.sizeHint().height())
        self.resize(dw, dh)
        px, py, pw, ph = pill.x(), pill.y(), pill.width(), pill.height()
        x = max(work.left() + 10, min(work.right() - dw - 10, px + pw - dw))
        if py + ph + 10 + dh <= work.bottom() - 8:
            y = py + ph + 8
        else:
            y = max(work.top() + 10, py - dh - 8)
        self.move(int(x), int(y))


class HudPillWindow(ModularGlassWindow):
    """Sleek draggable corner HUD pill with tactile feedback, drawer toggle, and compact orb collapse."""

    def __init__(
        self,
        *,
        bg_opacity: float = 0.78,
        on_event: Any,
        on_toggle_drawer: Any,
        on_clear_all: Any,
        on_moved: Any = None,
    ) -> None:
        super().__init__(bg_opacity=bg_opacity, acrylic=False, exclude_capture=True, border_color="#38BDF8", radius=22)
        self._on_event = on_event
        self._on_toggle_drawer = on_toggle_drawer
        self._on_clear_all = on_clear_all
        self._on_moved = on_moved
        self._state = "standby"
        self._status_text = STATE_COLORS["standby"][1]
        self._flash_text: str | None = None
        self._audio_level = 0.0
        self._vision_active = False
        self._window_count = 0
        self._drawer_open = False
        self._collapsed = False
        self._pulse = 0.0
        self._press_global: QPoint | None = None
        self._dragged = False

        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._clear_flash)

        self.setFixedHeight(48)
        self.setMinimumWidth(468)
        self.resize(476, 48)

        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(74, 6, 10, 6)
        self._lay.setSpacing(6)

        self._lbl = QLabel(self._status_text)
        self._lbl.setStyleSheet("color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 10pt;")
        self._lbl.setMaximumWidth(215)
        self._lay.addWidget(self._lbl, 1)

        self._btn_mic = self._mk_icon("🎙", "Réveiller / Mettre en veille Jarvis", self._click_mic)
        self._btn_eye = self._mk_icon("👁", "Activer / Couper la vision Éco", self._click_eye)
        self._btn_hub = self._mk_icon("⊞", "Ouvrir le Hub Modulaire (Widgets & Dispositions)", self._click_hub)
        self._btn_clr = self._mk_icon("−", "Réduire le Hub en orbe compact", self._click_clear_or_collapse)
        self._btn_cfg = self._mk_icon("⚙", "Paramètres Jarvis.exe", self._click_cfg)
        self._controls = (self._lbl, self._btn_mic, self._btn_eye, self._btn_hub, self._btn_clr, self._btn_cfg)
        for b in (self._btn_mic, self._btn_eye, self._btn_hub, self._btn_clr, self._btn_cfg):
            self._lay.addWidget(b)

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._tick)
        self._anim_timer.start(40)

    def _mk_icon(self, text: str, tip: str, slot: Any) -> QPushButton:
        b = QPushButton(text)
        b.setFixedSize(31, 30)
        b.setToolTip(tip)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet(_toolbar_btn_style())
        b.clicked.connect(slot)
        return b

    def flash_status(self, message: str, duration_ms: int = 2200) -> None:
        self._flash_text = message[:48]
        self._lbl.setText(self._flash_text)
        self._lbl.setStyleSheet("color: #38BDF8; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 9.8pt;")
        self._flash_timer.start(duration_ms)

    def _clear_flash(self) -> None:
        self._flash_text = None
        self._lbl.setText(self._status_text)
        self._lbl.setStyleSheet("color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 10pt;")

    def _click_mic(self) -> None:
        self.flash_status("🎙 Bascule micro / veille...")
        self._on_event("toggle_live")

    def _click_eye(self) -> None:
        # Optimistic immediate visual toggle so the user sees instant response!
        self.set_vision_active(not self._vision_active)
        self.flash_status("👁 Vision Éco : ACTIVÉE" if self._vision_active else "👁 Vision Éco : COUPÉE")
        self._on_event("toggle_vision")

    def _click_hub(self) -> None:
        is_open = bool(self._on_toggle_drawer())
        self.set_drawer_open(is_open)
        self.flash_status("⊞ Hub Modulaire ouvert" if is_open else "⊞ Hub Modulaire fermé", 1400)

    def _click_clear_or_collapse(self) -> None:
        if self._window_count > 0:
            n = self._window_count
            self._on_clear_all()
            self.flash_status(f"✕ {n} fenêtre(s) fermée(s)")
        else:
            self.set_collapsed(not self._collapsed)

    def _click_cfg(self) -> None:
        self.flash_status("⚙ Ouverture des paramètres...")
        self._on_event("open_settings")

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        for w in self._controls:
            w.setVisible(not self._collapsed)
        if self._collapsed:
            self._lay.setContentsMargins(0, 0, 0, 0)
            self.setMinimumWidth(50)
            self.setFixedWidth(50)
            self.setToolTip("Cliquer pour déployer le Hub Jarvis")
        else:
            self._lay.setContentsMargins(74, 6, 10, 6)
            self.setMinimumWidth(468)
            self.setMaximumWidth(560)
            self.resize(476, 48)
            self.setToolTip("")
        if self._on_moved:
            self._on_moved()
        self.update()

    def set_drawer_open(self, is_open: bool) -> None:
        self._drawer_open = bool(is_open)
        self._refresh_hub_btn()

    def set_window_count(self, count: int) -> None:
        self._window_count = max(0, int(count))
        self._refresh_hub_btn()
        if self._window_count > 0:
            self._btn_clr.setText("✕")
            self._btn_clr.setToolTip(f"Fermer les {self._window_count} fenêtre(s) affichée(s)")
            self._btn_clr.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(239, 68, 68, 0.50)", color="#FCA5A5"))
        else:
            self._btn_clr.setText("−")
            self._btn_clr.setToolTip("Réduire le Hub en orbe compact")
            self._btn_clr.setStyleSheet(_toolbar_btn_style())

    def _refresh_hub_btn(self) -> None:
        if self._window_count > 0:
            self._btn_hub.setText(f"⊞ {self._window_count}")
            self._btn_hub.setFixedWidth(44)
        else:
            self._btn_hub.setText("⊞")
            self._btn_hub.setFixedWidth(31)
        if self._drawer_open:
            self._btn_hub.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(56, 189, 248, 0.45)", color="#38BDF8"))
        else:
            self._btn_hub.setStyleSheet(_toolbar_btn_style())

    def set_state(self, state: str, status: str | None = None) -> None:
        st = (state or "standby").strip().lower()
        self._state = st if st in STATE_COLORS else "standby"
        self._status_text = (status or STATE_COLORS[self._state][1])[:52]
        if self._flash_text is None:
            self._lbl.setText(self._status_text)
        mic_col = "#34D399" if self._state in ("listening", "always_live", "speaking") else "#CBD5E1"
        self._btn_mic.setStyleSheet(_toolbar_btn_style(color=mic_col))
        self.update()

    def set_vision_active(self, active: bool) -> None:
        self._vision_active = bool(active)
        col = "#38BDF8" if self._vision_active else "#64748B"
        self._btn_eye.setStyleSheet(_toolbar_btn_style(color=col))

    def set_audio_level(self, level: float) -> None:
        self._audio_level = max(0.0, min(1.0, float(level)))

    def _tick(self) -> None:
        self._pulse = (self._pulse + 0.16) % (2 * math.pi)
        if self._state != "standby" or self._audio_level > 0.02:
            self.update()

    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col_hex, _ = STATE_COLORS.get(self._state, STATE_COLORS["standby"])
        col = QColor(col_hex)
        cy = self.height() / 2.0

        ox = self.width() / 2.0 if self._collapsed else 22.0
        pr = 8.5 + 2.2 * math.sin(self._pulse)
        p.setPen(QPen(col, 1.8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(ox, cy), pr, pr)
        p.setBrush(col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(ox, cy), 5.5, 5.5)

        if not self._collapsed:
            wx0 = 40.0
            for i in range(5):
                phase = 0.55 + 0.45 * math.sin(self._pulse * 2.1 + i * 1.1)
                bh = 3.0 + (11.0 * self._audio_level * phase if self._state != "standby" else 2.0 * phase)
                p.drawRoundedRect(QRectF(wx0 + i * 5.5, cy - bh, 2.8, bh * 2.0), 1.4, 1.4)

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            gp = event.globalPosition().toPoint()
            self._press_global = gp
            self._dragged = False
            self._begin_drag(gp)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            gp = event.globalPosition().toPoint()
            if self._press_global is not None and (gp - self._press_global).manhattanLength() > 5:
                self._dragged = True
            self.move(gp - self._drag_offset)
            if self._on_moved:
                self._on_moved()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        was_dragged = self._dragged
        self._press_global = None
        self._dragged = False
        if self._drag_offset is not None:
            self._drag_offset = None
            if self._collapsed and not was_dragged:
                self.set_collapsed(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)


# =============================================================================
# 4. Click-Through Screen Annotation Overlay
# =============================================================================


class AnnotationWindow(QWidget):
    """Click-through transparent annotation highlight (box/circle/arrow/label)."""

    def __init__(self) -> None:
        super().__init__(None)
        self._data: dict[str, Any] = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    def show_annotation(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._data = dict(payload)
        x = int(payload.get("x") or 100)
        y = int(payload.get("y") or 100)
        w = max(32, int(payload.get("width") or 220))
        h = max(32, int(payload.get("height") or 120))
        pad = 28
        self.setGeometry(x - pad, y - pad, w + pad * 2, h + pad * 2)
        self.show()
        _harden_win32_hwnd(int(self.winId()), click_through=True, exclude_capture=True, rounded=False)
        self.update()
        ttl = max(0.5, min(30.0, float(payload.get("ttl_seconds") or 4.0)))
        self._timer.start(int(ttl * 1000))
        return {"ok": True, "verified": True, "action": "annotate"}

    def paintEvent(self, _event: Any) -> None:
        if not self._data:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = QColor(str(self._data.get("color") or "#38BDF8"))
        kind = str(self._data.get("kind") or "box").lower()
        pad = 28.0
        rw = max(24.0, self.width() - pad * 2)
        rh = max(24.0, self.height() - pad * 2)
        p.setPen(QPen(col, 3.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "circle":
            p.drawEllipse(QRectF(pad, pad, rw, rh))
        elif kind == "arrow":
            p.drawLine(QPointF(pad, pad), QPointF(pad + rw, pad + rh))
        else:
            p.drawRoundedRect(QRectF(pad, pad, rw, rh), 8.0, 8.0)
        lbl = str(self._data.get("label") or "").strip()
        if lbl:
            p.setFont(QFont("Segoe UI Semibold", 11))
            p.setBrush(QColor(11, 18, 32, 210))
            p.setPen(QPen(col, 1.2))
            p.drawRoundedRect(QRectF(pad, 2, min(rw + 40, len(lbl) * 9 + 18), 22), 6.0, 6.0)
            p.setPen(QColor("#F8FAFC"))
            p.drawText(QRectF(pad + 8, 2, rw + 30, 22), Qt.AlignmentFlag.AlignVCenter, lbl)


# =============================================================================
# 5. Modular HUD Controller + Pre-Warmed WebEngine Pool
# =============================================================================


class CommandBridge(QObject):
    command_received = Signal(dict)


class ModularHudController:
    """Manages persistent HUD pill + pre-warmed independent translucent KaTeX/Mermaid/Image windows."""

    def __init__(self, init_cfg: dict[str, Any]) -> None:
        self.monitor = str(init_cfg.get("monitor") or "primary").strip().lower()
        self.corner = str(init_cfg.get("corner") or "top_right").strip().lower()
        self.hud_opacity = max(0.35, min(1.0, float(init_cfg.get("opacity", 0.80))))
        self.card_opacity = max(0.25, min(0.96, float(init_cfg.get("card_opacity", 0.60))))
        self.default_font_scale = max(0.75, min(2.40, float(init_cfg.get("font_scale", 1.15))))
        self.default_acrylic = bool(init_cfg.get("acrylic", False))

        self.windows: dict[str, ModularCardWindow] = {}
        self._window_order: list[str] = []
        self._pool: list[ModularCardWindow] = []
        self._counter = 0
        self._layout_cycle_idx = 0

        self.drawer = ModularHubDrawer(
            on_quick_action=self._emit_ui_event,
            on_arrange=self.arrange_windows,
            on_open_telemetry=self.open_telemetry_widget,
            on_open_memo=self.open_memo_widget,
            on_focus_window=self.focus_window_by_id,
            on_close_window=lambda wid: self.hide_display("card", wid),
            on_close_all=lambda: self.hide_display("all"),
            on_hidden=lambda: self.pill.set_drawer_open(False) if hasattr(self, "pill") else None,
            bg_opacity=max(0.78, self.hud_opacity),
        )
        self.pill = HudPillWindow(
            bg_opacity=self.hud_opacity,
            on_event=self._emit_ui_event,
            on_toggle_drawer=self.toggle_drawer,
            on_clear_all=lambda: self.hide_display("all"),
            on_moved=self._reposition_drawer_if_open,
        )
        self.annot = AnnotationWindow()
        self._place_pill()
        self.pill.show()

    def _emit_ui_event(self, event_name: str) -> None:
        emit_json({"event": event_name})

    def _reposition_drawer_if_open(self) -> None:
        if self.drawer.isVisible():
            self.drawer.dock_to_pill(self.pill, self.monitor)

    def toggle_drawer(self, force_open: bool | None = None) -> bool:
        want_open = (not self.drawer.isVisible()) if force_open is None else bool(force_open)
        if want_open:
            if self.pill._collapsed:
                self.pill.set_collapsed(False)
            self.drawer.refresh_windows(self.list_windows().get("windows") or [])
            self.drawer._refresh_telemetry_ui()
            self.drawer.dock_to_pill(self.pill, self.monitor)
            self.drawer.show()
            self.drawer.raise_()
        else:
            self.drawer.hide()
        self.pill.set_drawer_open(want_open)
        return want_open

    def open_telemetry_widget(self, tele: dict[str, Any] | None = None) -> dict[str, Any]:
        t = tele or self.drawer._telemetry
        try:
            cpu = int(round(psutil.cpu_percent(interval=None)))
            ram_obj = psutil.virtual_memory()
            ram_pct = int(round(ram_obj.percent))
            ram_gb = f"{ram_obj.used / (1024**3):.1f} / {ram_obj.total / (1024**3):.0f} Go"
            bat = psutil.sensors_battery()
            bat_txt = f"{int(round(bat.percent))}% ({'Secteur' if bat.power_plugged else 'Batterie'})" if bat else "Secteur"
        except Exception:
            cpu, ram_pct, ram_gb, bat_txt = 0, 0, "N/A", "N/A"
        toks = int(t.get("tokens_total") or 0)
        vsent = int(t.get("vision_sent") or 0)
        vsaved = int(t.get("vision_saved") or 0)
        vmode = str(t.get("vision_mode") or "speech_gated")
        topic = str(t.get("active_topic") or "Aucun sujet actif")
        return self.open_or_update_window(
            "card",
            {
                "window_id": "jarvis_telemetry_live",
                "title": "📊 Télémétrie Live — Jarvis",
                "subtitle": f"Sujet : {topic}",
                "badge": "TEMPS RÉEL",
                "layout": "bento",
                "blocks": [
                    {"title": "Système PC", "bullets": [f"CPU : {cpu}%", f"RAM : {ram_pct}% ({ram_gb})", f"Alimentation : {bat_txt}"]},
                    {"title": "Budget IA & Vision Éco", "bullets": [f"Tokens session : {toks:,}", f"Mode Vision : {vmode}", f"Frames envoyées : {vsent}", f"Économie Vision : ~{vsaved:,} tok"]},
                ],
                "ttl_seconds": 60.0,
            },
        )

    def open_memo_widget(self) -> dict[str, Any]:
        return self.open_or_update_window(
            "card",
            {
                "window_id": "jarvis_quick_memo",
                "title": "📝 Pense-bête Modulaire",
                "subtitle": datetime.now().strftime("%d/%m/%Y • %H:%M"),
                "badge": "MÉMO",
                "body": "Dites à Jarvis « ajoute une tâche ... » ou « note ça sur le pense-bête » pour remplir cette carte en direct !",
                "bullets": [
                    "Glissez la barre du haut pour placer où vous voulez",
                    "Bouton ◫ pour ancrer à gauche, droite ou centre",
                    "Bouton 📌 pour épingler sans fermeture auto",
                ],
                "pinned": True,
                "ttl_seconds": 0,
            },
        )

    def focus_window_by_id(self, wid: str) -> None:
        w = self.windows.get(wid)
        if w is not None:
            w.show()
            w.raise_()
            work, _dpr = _resolve_monitor_work_qt(self.monitor)
            cx = work.left() + max(12, (work.width() - w.width()) // 2)
            cy = work.top() + max(self.pill.height() + 24, (work.height() - w.height()) // 3)
            w.move(cx, cy)

    def _sync_window_indicators(self) -> None:
        self.pill.set_window_count(len(self.windows))
        if self.drawer.isVisible():
            self.drawer.refresh_windows(self.list_windows().get("windows") or [])
            self.drawer.dock_to_pill(self.pill, self.monitor)

    def _place_pill(self) -> None:
        work, _dpr = _resolve_monitor_work_qt(self.monitor)
        m = 14
        pw, ph = self.pill.width(), self.pill.height()
        if self.corner == "top_left":
            x, y = work.left() + m, work.top() + m
        elif self.corner == "bottom_left":
            x, y = work.left() + m, work.bottom() - ph - m
        elif self.corner == "bottom_right":
            x, y = work.right() - pw - m, work.bottom() - ph - m
        else:
            x, y = work.right() - pw - m, work.top() + m
        self.pill.move(int(x), int(y))

    def _compute_card_pos(self, card: ModularCardWindow, monitor: str | None, position: str, cascade_idx: int) -> tuple[int, int]:
        work, _dpr = _resolve_monitor_work_qt(monitor or self.monitor)
        cw = max(card.width(), card.sizeHint().width())
        ch = max(card.height(), card.sizeHint().height())
        offset = (cascade_idx % 5) * 38
        if position == "center":
            x = work.left() + (work.width() - cw) // 2 + offset
            y = work.top() + (work.height() - ch) // 2 + offset
        else:
            m = 18
            if self.corner in ("top_left", "bottom_left"):
                x = work.left() + m + offset
            else:
                x = work.right() - cw - m - offset
            if self.corner in ("bottom_left", "bottom_right"):
                y = work.bottom() - ch - self.pill.height() - 32 - offset
            else:
                y = work.top() + self.pill.height() + 30 + offset
        x = max(work.left() + 12, min(work.right() - cw - 14, x))
        y = max(work.top() + 12, min(work.bottom() - ch - 14, y))
        return int(x), int(y)

    def _on_window_closed(self, wid: str) -> None:
        self.windows.pop(wid, None)
        if wid in self._window_order:
            self._window_order.remove(wid)
        self._sync_window_indicators()

    def _resolve_target_window(self, wid: str | None) -> ModularCardWindow | None:
        if wid and wid in self.windows:
            return self.windows[wid]
        if wid:
            wl = wid.strip().lower()
            for k, w in reversed(list(self.windows.items())):
                if wl in k.lower() or wl in str(w.payload.get("title") or "").lower():
                    return w
        for k in reversed(self._window_order):
            if k in self.windows:
                return self.windows[k]
        return None

    def open_or_update_window(self, mode: str, payload: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        p = dict(payload)
        p["_mode"] = mode

        req_id = str(p.get("window_id") or "").strip()
        if not req_id and mode == "quiz":
            req_id = "jarvis_quiz"
        existing = self.windows.get(req_id) if req_id else None
        if existing is not None:
            existing.update_from_payload(p)
            existing.show()
            existing.raise_()
            return {
                "ok": True,
                "verified": True,
                "window_id": existing.window_id,
                "font_scale": existing.font_scale,
                "opacity": existing._bg_opacity,
                "render_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        if len(self.windows) >= 6:
            victim = next((self.windows[k] for k in self._window_order if k in self.windows and not self.windows[k].pinned), None)
            if victim is not None:
                victim.close_window()

        self._counter += 1
        wid = req_id or f"win_{self._counter}"
        opacity = float(p["opacity"]) if p.get("opacity") is not None else self.card_opacity
        acrylic = bool(p["acrylic"]) if p.get("acrylic") is not None else self.default_acrylic
        if p.get("font_scale") is not None:
            fscale = float(p["font_scale"])
        elif p.get("font_size") is not None:
            fscale = float(p["font_size"]) / 16.0
        else:
            fscale = self.default_font_scale

        card = ModularCardWindow(
            on_close_cb=self._on_window_closed,
            bg_opacity=opacity,
            font_scale=fscale,
            acrylic=acrylic,
        )
        card.configure(wid, p, opacity=opacity, font_scale=fscale, acrylic=acrylic)
        pos_mode = str(p.get("position") or ("center" if mode == "quiz" else "near_hud"))
        x, y = self._compute_card_pos(card, p.get("monitor"), pos_mode, len(self.windows))
        card.move(x, y)
        card.show()
        self.windows[wid] = card
        self._window_order.append(wid)
        self._sync_window_indicators()

        # Context-aware auto-tiling when 2+ modular windows are open (DuoZone / Bento workspace!)
        ws_layout = str(p.get("workspace_layout") or "").strip().lower()
        if ws_layout:
            self.arrange_windows(workspace_layout=ws_layout)
        elif len(self.windows) >= 2 and not p.get("position"):
            self.arrange_windows(workspace_layout="auto")

        return {
            "ok": True,
            "verified": True,
            "window_id": wid,
            "open_windows": len(self.windows),
            "font_scale": card.font_scale,
            "opacity": card._bg_opacity,
            "acrylic": card._acrylic,
            "render_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    def style_window(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("font_scale") is not None:
            self.default_font_scale = max(0.65, min(2.60, float(payload["font_scale"])))
        elif payload.get("font_size") is not None:
            self.default_font_scale = max(0.65, min(2.60, float(payload["font_size"]) / 16.0))
        elif payload.get("font_delta"):
            fd = str(payload["font_delta"]).strip().lower()
            if fd in ("bigger", "larger", "plus", "up", "+"):
                self.default_font_scale = min(2.60, round(self.default_font_scale + 0.35, 2))
            elif fd in ("smaller", "minus", "down", "-"):
                self.default_font_scale = max(0.65, round(self.default_font_scale - 0.30, 2))

        if payload.get("opacity") is not None:
            self.card_opacity = max(0.25, min(0.96, float(payload["opacity"])))
        if payload.get("acrylic") is not None:
            self.default_acrylic = bool(payload["acrylic"])

        win = self._resolve_target_window(payload.get("window_id"))
        if win is None:
            return {
                "ok": True,
                "verified": True,
                "message": "Préférences visuelles mises à jour pour les prochaines fenêtres.",
                "font_scale": self.default_font_scale,
                "opacity": self.card_opacity,
                "acrylic": self.default_acrylic,
            }
        win.update_from_payload(payload)
        return {
            "ok": True,
            "verified": True,
            "window_id": win.window_id,
            "title": win.payload.get("title"),
            "font_scale": win.font_scale,
            "opacity": win._bg_opacity,
            "acrylic": win._acrylic,
        }

    def move_window(self, payload: dict[str, Any]) -> dict[str, Any]:
        wid = payload.get("window_id")
        if wid:
            win = self._resolve_target_window(str(wid))
            if win is None:
                return {"ok": False, "verified": False, "error": f"Fenêtre '{wid}' introuvable."}
            if payload.get("x") is not None and payload.get("y") is not None:
                win.move(int(payload["x"]), int(payload["y"]))
            else:
                x, y = self._compute_card_pos(win, payload.get("monitor"), str(payload.get("position") or "center"), 0)
                win.move(x, y)
            return {"ok": True, "verified": True, "window_id": win.window_id, "x": win.x(), "y": win.y()}

        if payload.get("monitor"):
            self.monitor = str(payload["monitor"]).strip().lower()
        if payload.get("corner") in ("top_left", "top_right", "bottom_left", "bottom_right"):
            self.corner = str(payload["corner"])
        if payload.get("opacity") is not None:
            self.hud_opacity = max(0.35, min(1.0, float(payload["opacity"])))
            self.pill.set_glass_style(opacity=self.hud_opacity)
        if payload.get("x") is not None and payload.get("y") is not None:
            self.pill.move(int(payload["x"]), int(payload["y"]))
        else:
            self._place_pill()
        return {"ok": True, "verified": True, "monitor": self.monitor, "corner": self.corner, "opacity": self.hud_opacity}

    def _cycle_workspace_layout(self) -> None:
        presets = ["auto", "side_by_side", "dock_right", "grid_2x2", "focus_center", "dock_left"]
        self._layout_cycle_idx = (self._layout_cycle_idx + 1) % len(presets)
        self.arrange_windows(workspace_layout=presets[self._layout_cycle_idx])

    def arrange_windows(self, workspace_layout: str = "auto") -> dict[str, Any]:
        """Context-aware spatial tiling (DuoZone / FancyZones / Bento): zero-overlap multi-window layouts."""
        active_wins = [self.windows[wid] for wid in self._window_order if wid in self.windows]
        n = len(active_wins)
        if n == 0:
            return {"ok": True, "verified": True, "arranged": 0, "workspace_layout": workspace_layout}

        work, _dpr = _resolve_monitor_work_qt(self.monitor)
        top_y = work.top() + self.pill.height() + 26
        avail_h = max(320, work.bottom() - top_y - 16)
        avail_w = max(560, work.width() - 32)
        left_x = work.left() + 16
        gap = 16

        mode = (workspace_layout or "auto").strip().lower()
        if mode == "auto":
            if n == 1:
                is_q = bool(active_wins[0].payload.get("choices") or active_wins[0].payload.get("_mode") == "quiz")
                mode = "focus_center" if is_q else "dock_right"
            elif n == 2:
                has_q = any(bool(w.payload.get("choices") or w.payload.get("_mode") == "quiz") for w in active_wins)
                mode = "study_split" if has_q else "side_by_side"
            else:
                mode = "grid_2x2"

        if mode == "focus_center":
            primary = active_wins[-1]
            pw = min(int(avail_w * 0.60), max(560, primary.width()))
            ph = min(avail_h, max(260, primary.height()))
            primary.resize(pw, ph)
            primary.move(left_x + (avail_w - pw) // 2, top_y + max(0, (avail_h - ph) // 3))
            primary.raise_()
            # Dock any secondary reference windows neatly along the right column
            sec = active_wins[:-1]
            if sec:
                sw = min(460, max(360, int(avail_w * 0.28)))
                sh = max(200, (avail_h - gap * (len(sec) - 1)) // len(sec))
                for i, w in enumerate(sec):
                    w.resize(sw, min(sh, max(220, w.height())))
                    w.move(work.right() - sw - 16, top_y + i * (sh + gap))
        elif mode in ("dock_right", "dock_left"):
            col_w = min(660, max(520, int(avail_w * 0.42)))
            slot_h = max(220, (avail_h - gap * (n - 1)) // n)
            x = (work.right() - col_w - 16) if mode == "dock_right" else left_x
            for i, w in enumerate(active_wins):
                target_h = min(slot_h, max(240, w.height())) if n > 1 else min(avail_h, max(240, w.height()))
                w.resize(min(col_w, max(540, w.width())) if n == 1 else col_w, target_h)
                w.move(x if mode == "dock_left" else (work.right() - w.width() - 16), top_y + i * (slot_h + gap))
                w.raise_()
        elif mode == "study_split" and n >= 2:
            # Orientation-aware study_split: horizontal on landscape monitors, vertical top/bottom on portrait monitors!
            quiz_w = next((w for w in reversed(active_wins) if w.payload.get("choices") or w.payload.get("_mode") == "quiz"), active_wins[-1])
            others = [w for w in active_wins if w is not quiz_w]
            if avail_h > avail_w or avail_w < 1180:
                qh = int((avail_h - gap) * 0.46)
                quiz_w.resize(min(avail_w, max(540, quiz_w.width())), min(qh, max(320, quiz_w.height())))
                quiz_w.move(left_x + max(0, (avail_w - quiz_w.width()) // 2), top_y)
                quiz_w.raise_()
                rem_y = top_y + quiz_w.height() + gap
                rem_h = max(240, work.bottom() - rem_y - 16)
                oh = max(220, (rem_h - gap * (len(others) - 1)) // len(others))
                for i, ow in enumerate(others):
                    ow.resize(min(avail_w, max(540, ow.width())), min(oh, max(240, ow.height())))
                    ow.move(left_x + max(0, (avail_w - ow.width()) // 2), rem_y + i * (oh + gap))
                    ow.raise_()
            else:
                qw = int((avail_w - gap) * 0.53)
                rw = avail_w - gap - qw
                quiz_w.resize(qw, min(avail_h, max(360, quiz_w.height())))
                quiz_w.move(left_x, top_y)
                quiz_w.raise_()
                rh = max(220, (avail_h - gap * (len(others) - 1)) // len(others))
                for i, ow in enumerate(others):
                    ow.resize(rw, min(rh, max(260, ow.height())) if len(others) > 1 else min(avail_h, max(320, ow.height())))
                    ow.move(left_x + qw + gap, top_y + i * (rh + gap))
                    ow.raise_()
        elif mode == "side_by_side":
            if avail_h > avail_w or avail_w < 1180:
                ch = max(240, (avail_h - gap * (n - 1)) // n)
                for i, w in enumerate(active_wins):
                    w.resize(min(avail_w, max(540, w.width())), min(ch, max(240, w.height())))
                    w.move(left_x + max(0, (avail_w - w.width()) // 2), top_y + i * (ch + gap))
                    w.raise_()
            else:
                cols = min(n, 3)
                cw = max(420, (avail_w - gap * (cols - 1)) // cols)
                for i, w in enumerate(active_wins):
                    col = i % cols
                    row = i // cols
                    ch = min(avail_h if n <= cols else (avail_h - gap) // 2, max(260, w.height()))
                    w.resize(cw, ch)
                    w.move(left_x + col * (cw + gap), top_y + row * (ch + gap))
                    w.raise_()
        else:  # grid_2x2 (Bento grid across monitor!)
            cols = 2 if n <= 4 else 3
            rows = (n + cols - 1) // cols
            cw = max(420, (avail_w - gap * (cols - 1)) // cols)
            ch = max(240, (avail_h - gap * (rows - 1)) // rows)
            for i, w in enumerate(active_wins):
                col = i % cols
                row = i // cols
                w.resize(cw, ch)
                w.move(left_x + col * (cw + gap), top_y + row * (ch + gap))
                w.raise_()

        return {"ok": True, "verified": True, "arranged": n, "workspace_layout": mode}

    def list_windows(self) -> dict[str, Any]:
        out = []
        for wid in self._window_order:
            w = self.windows.get(wid)
            if w is not None:
                out.append(
                    {
                        "window_id": wid,
                        "title": str(w.payload.get("title") or ""),
                        "x": w.x(),
                        "y": w.y(),
                        "width": w.width(),
                        "height": w.height(),
                        "font_scale": w.font_scale,
                        "opacity": w._bg_opacity,
                        "pinned": w.pinned,
                    }
                )
        return {"ok": True, "verified": True, "count": len(out), "windows": out}

    def hide_display(self, target: str = "all", window_id: str | None = None) -> dict[str, Any]:
        if window_id:
            w = self._resolve_target_window(window_id)
            if w is not None:
                w.close_window()
                return {"ok": True, "verified": True, "closed": w.window_id}
            return {"ok": False, "verified": False, "error": f"Fenêtre '{window_id}' introuvable."}
        tgt = (target or "all").strip().lower()
        if tgt in ("all", "card"):
            for w in list(self.windows.values()):
                w.close_window()
        if tgt in ("all", "annotate", "annotation"):
            self.annot.hide()
        return {"ok": True, "verified": True, "action": "hide", "target": tgt}

    def handle_command(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        cmd = str(msg.get("cmd") or "")
        payload = msg.get("payload") or {}
        res: dict[str, Any] = {"ok": True, "verified": True}
        try:
            if cmd == "quit":
                self.hide_display("all")
                for sp in self._pool:
                    sp.deleteLater()
                self._pool.clear()
                self.drawer.close()
                self.pill.close()
                QApplication.quit()
                return
            elif cmd == "set_state":
                self.pill.set_state(str(payload.get("state") or "standby"), payload.get("status"))
            elif cmd == "set_audio_level":
                self.pill.set_audio_level(float(payload.get("level") or 0.0))
            elif cmd == "set_vision_active":
                self.pill.set_vision_active(bool(payload.get("active", False)))
            elif cmd == "set_telemetry":
                self.drawer.update_telemetry(payload)
            elif cmd == "toggle_drawer":
                want = payload.get("open")
                is_open = self.toggle_drawer(bool(want) if want is not None else None)
                res = {"ok": True, "verified": True, "drawer_open": is_open}
            elif cmd == "show_card":
                res = self.open_or_update_window("card", payload)
            elif cmd == "show_quiz":
                res = self.open_or_update_window("quiz", payload)
            elif cmd == "show_diagram":
                res = self.open_or_update_window(str(payload.get("kind") or "diagram"), payload)
            elif cmd == "show_image":
                res = self.open_or_update_window("image", payload)
            elif cmd == "show_annotation":
                res = self.annot.show_annotation(payload)
            elif cmd == "style_window":
                res = self.style_window(payload)
            elif cmd in ("reconfigure", "move_window"):
                res = self.move_window(payload)
            elif cmd == "list_windows":
                res = self.list_windows()
            elif cmd == "arrange_windows":
                res = self.arrange_windows(str(payload.get("workspace_layout") or "auto"))
            elif cmd == "hide":
                res = self.hide_display(str(payload.get("target") or "all"), payload.get("window_id"))
            else:
                res = {"ok": False, "verified": False, "error": f"Commande HUD inconnue : {cmd}"}
        except Exception as exc:
            res = {"ok": False, "verified": False, "error": f"{type(exc).__name__}: {exc}"}

        if req_id is not None:
            emit_json({"id": req_id, "result": res})


def main() -> None:
    init_cfg: dict[str, Any] = {}
    if len(sys.argv) > 1:
        try:
            init_cfg = json.loads(sys.argv[1])
        except Exception:
            pass

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    controller = ModularHudController(init_cfg)
    bridge = CommandBridge()
    bridge.command_received.connect(controller.handle_command, Qt.ConnectionType.QueuedConnection)

    def _stdin_reader() -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                bridge.command_received.emit(msg)
            except Exception:
                continue
        bridge.command_received.emit({"cmd": "quit"})

    threading.Thread(target=_stdin_reader, name="HudStdinReader", daemon=True).start()
    emit_json({"ready": True})
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
