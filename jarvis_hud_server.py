"""Modular Translucent PySide6 HUD Server (powered by zhiyiYo/PyQt-Frameless-Window + ziamath).

Runs Qt6 on its own process's main thread (zero GIL contention, zero Qt thread crashes) and communicates
with Jarvis over low-latency (<2 ms) JSON-lines stdin/stdout IPC.

Features:
- Multiple independent, freely draggable & resizable translucent glass windows across all monitors
  (including mixed-DPI negative-coordinate monitors like (-1080, -1080)).
- True per-pixel translucency (WA_TranslucentBackground): background glass is see-through (default 60%)
  while text & vector LaTeX formulas remain 100% opaque, bright, and razor-sharp!
- Optional native Windows 11 frosted Acrylic blur toggle via `qframelesswindow.windows.WindowsWindowEffect`.
- Built-in live controls on every modular window: A-/A+ zoom, opacity cycler, Acrylic toggle, Pin, Copy,
  "Ouvrir dans Paint" (2x PNG export -> mspaint.exe), and Close — with ZERO keyboard focus theft!
- Pure-Python crisp vector LaTeX rendering (ziamath + QSvgWidget) for physics/math formulas.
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
import pyperclip

# Ensure parent voice-mode directory is on sys.path
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QByteArray, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QObject, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

try:
    from qframelesswindow.windows import WindowsWindowEffect
except Exception:  # pragma: no cover
    WindowsWindowEffect = None  # type: ignore[assignment]

from tools.latex_renderer import (
    is_pure_latex_line,
    latex_to_unicode_fallback,
    render_latex_svg,
    split_text_and_latex,
    warm_up_latex,
)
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
    """Enforce zero-focus-theft (WS_EX_NOACTIVATE), rounded Win11 corners, and optional capture exclusion."""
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
    """Return logical Qt QRect for the target monitor's work area and its DPR."""
    mon = resolve_monitor(monitor_spec or "primary")
    screens = QApplication.screens()
    if mon is not None and screens:
        # Match physical monitor origin/center against Qt screens
        cx_phys = mon["left"] + mon["width"] / 2.0
        cy_phys = mon["top"] + mon["height"] / 2.0
        best_screen = QApplication.primaryScreen()
        best_dist = 1e18
        for sc in screens:
            dpr = sc.devicePixelRatio() or 1.0
            g = sc.geometry()
            scx = g.x() * dpr + (g.width() * dpr) / 2.0
            scy = g.y() * dpr + (g.height() * dpr) / 2.0
            dist = abs(scx - cx_phys) + abs(scy - cy_phys)
            if dist < best_dist:
                best_dist = dist
                best_screen = sc
            # Also check direct unscaled coords (Qt Per-Monitor V2)
            scx2 = g.x() + g.width() / 2.0
            scy2 = g.y() + g.height() / 2.0
            dist2 = abs(scx2 - cx_phys) + abs(scy2 - cy_phys)
            if dist2 < best_dist:
                best_dist = dist2
                best_screen = sc
        if best_screen is not None:
            return best_screen.availableGeometry(), float(best_screen.devicePixelRatio() or 1.0)
    sc = QApplication.primaryScreen()
    if sc is not None:
        return sc.availableGeometry(), float(sc.devicePixelRatio() or 1.0)
    return QRect(0, 0, 1920, 1040), 1.0


def _toolbar_btn_style(hover_bg: str = "rgba(56, 189, 248, 0.25)", color: str = "#CBD5E1") -> str:
    return (
        f"QPushButton {{ background: rgba(30, 41, 59, 130); color: {color}; "
        f"border: 1px solid rgba(148, 163, 184, 55); border-radius: 6px; "
        f"font-family: 'Segoe UI'; font-size: 11px; font-weight: 600; padding: 2px 6px; }}"
        f"QPushButton:hover {{ background: {hover_bg}; color: #FFFFFF; border-color: rgba(56, 189, 248, 160); }}"
    )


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
        radius: int = 14,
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
        if self._win_effect is not None and os.name == "nt":
            try:
                if self._acrylic:
                    alpha_hex = f"{max(36, min(220, int(round(self._bg_opacity * 220)))):02X}"
                    self._win_effect.setAcrylicEffect(hwnd, f"0B1220{alpha_hex}", enableShadow=True)
                else:
                    self._win_effect.removeBackgroundEffect(hwnd)
            except Exception:
                pass
        self._hw_applied = True
        self.update()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if not self._hw_applied:
            self.apply_window_effects()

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

        # When Acrylic DWM backdrop is active, keep Qt paint very light so DWM blur shines through!
        alpha = int(round((self._bg_opacity * 0.28 if self._acrylic else self._bg_opacity) * 255))
        p.fillPath(path, QColor(11, 18, 32, max(20, min(248, alpha))))

        # Crisp subtle glass rim border
        border = QColor(self._border_color)
        border.setAlpha(115)
        p.setPen(QPen(border, 1.25))
        p.drawPath(path)

    def _begin_drag(self, global_pos: QPoint) -> None:
        self._drag_offset = global_pos - self.frameGeometry().topLeft()

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            # Allow drag from top header zone (y <= 46) or Alt+LeftClick anywhere
            pos = event.position().toPoint()
            if pos.y() <= 46 or (event.modifiers() & Qt.KeyboardModifier.AltModifier):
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
# 2. Vector Plot / Diagram / BarChart Canvas Widget (GPU-smooth QPainter)
# =============================================================================


class VectorGraphicWidget(QWidget):
    """Crisp antialiased QPainter canvas for mathematical plots, diagrams, and bar charts."""

    def __init__(self, payload: dict[str, Any], font_scale: float = 1.15) -> None:
        super().__init__()
        self._payload = dict(payload)
        self._font_scale = font_scale
        self.setMinimumSize(int(payload.get("width") or 520), int(payload.get("height") or 320))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def set_font_scale(self, scale: float) -> None:
        self._font_scale = scale
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        kind = str(self._payload.get("kind") or "diagram").lower()
        fs = max(10, int(round(12 * self._font_scale)))

        if kind == "plot":
            self._paint_plot(p, w, h, fs)
        elif kind == "bar_chart":
            self._paint_bars(p, w, h, fs)
        else:
            self._paint_diagram(p, w, h, fs)

    def _paint_plot(self, p: QPainter, w: float, h: float, fs: int) -> None:
        pad_l, pad_r, pad_t, pad_b = 54.0, 22.0, 26.0, 42.0
        pw, ph = max(80.0, w - pad_l - pad_r), max(80.0, h - pad_t - pad_b)
        xr = self._payload.get("x_range") or [-6.0, 6.0]
        x_min = float(xr[0]) if len(xr) >= 2 else -6.0
        x_max = float(xr[1]) if len(xr) >= 2 else 6.0
        if x_max <= x_min:
            x_min, x_max = -6.0, 6.0

        xs = np.linspace(x_min, x_max, 500)
        funcs = self._payload.get("functions") or [{"expr": "sin(x)", "label": "sin(x)", "color": "#38BDF8"}]
        palette = ["#38BDF8", "#10B981", "#F59E0B", "#EC4899", "#A78BFA"]
        curves: list[tuple[np.ndarray, str, str]] = []
        y_vals: list[np.ndarray] = []

        for idx, fn in enumerate(funcs[:5]):
            expr = str(fn.get("expr") or "sin(x)").replace("^", "**")
            col = str(fn.get("color") or palette[idx % len(palette)])
            lbl = str(fn.get("label") or expr)
            try:
                ys = eval(expr, {"__builtins__": {}}, {**_SAFE_MATH_FUNCS, "x": xs})
                ys_arr = np.broadcast_to(np.asarray(ys, dtype=np.float64), xs.shape).copy()
                finite = ys_arr[np.isfinite(ys_arr)]
                if finite.size > 0:
                    curves.append((ys_arr, col, lbl))
                    y_vals.append(finite)
            except Exception:
                continue

        if y_vals:
            all_y = np.concatenate(y_vals)
            y_min, y_max = float(np.percentile(all_y, 1)), float(np.percentile(all_y, 99))
            if abs(y_max - y_min) < 1e-6:
                y_min -= 1.0
                y_max += 1.0
            span = (y_max - y_min) * 0.12
            y_min -= span
            y_max += span
        else:
            y_min, y_max = -2.0, 2.0

        def _tx(xv: float) -> float:
            return pad_l + ((xv - x_min) / (x_max - x_min)) * pw

        def _ty(yv: float) -> float:
            return pad_t + ph - ((yv - y_min) / (y_max - y_min)) * ph

        # Plot area glass box + subtle grid
        p.setBrush(QColor(15, 23, 42, 110))
        p.setPen(QPen(QColor(71, 85, 105, 130), 1.0))
        p.drawRoundedRect(QRectF(pad_l, pad_t, pw, ph), 8.0, 8.0)

        p.setFont(QFont("Segoe UI", max(9, fs - 2)))
        grid_pen = QPen(QColor(148, 163, 184, 42), 1.0, Qt.PenStyle.DashLine)
        for i in range(1, 5):
            gx = pad_l + (pw * i / 5.0)
            gy = pad_t + (ph * i / 5.0)
            p.setPen(grid_pen)
            p.drawLine(QPointF(gx, pad_t), QPointF(gx, pad_t + ph))
            p.drawLine(QPointF(pad_l, gy), QPointF(pad_l + pw, gy))
            p.setPen(QColor("#94A3B8"))
            xv = x_min + (x_max - x_min) * i / 5.0
            yv = y_max - (y_max - y_min) * i / 5.0
            p.drawText(QRectF(gx - 28, pad_t + ph + 4, 56, 20), Qt.AlignmentFlag.AlignCenter, f"{xv:.1f}")
            p.drawText(QRectF(2, gy - 10, pad_l - 8, 20), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{yv:.1f}")

        # Axes x=0, y=0
        axis_pen = QPen(QColor(226, 232, 240, 150), 1.4)
        p.setPen(axis_pen)
        if x_min <= 0.0 <= x_max:
            x0 = _tx(0.0)
            p.drawLine(QPointF(x0, pad_t), QPointF(x0, pad_t + ph))
        if y_min <= 0.0 <= y_max:
            y0 = _ty(0.0)
            p.drawLine(QPointF(pad_l, y0), QPointF(pad_l + pw, y0))

        # Curves
        p.save()
        p.setClipRect(QRectF(pad_l, pad_t, pw, ph))
        for ys_arr, col, _lbl in curves:
            path = QPainterPath()
            started = False
            for xv, yv in zip(xs, ys_arr):
                if not np.isfinite(yv) or abs(yv) > 1e6:
                    started = False
                    continue
                pt = QPointF(_tx(float(xv)), _ty(float(yv)))
                if not started:
                    path.moveTo(pt)
                    started = True
                else:
                    path.lineTo(pt)
            p.setPen(QPen(QColor(col), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)
        p.restore()

        # Legend
        lx = pad_l + 10.0
        p.setFont(QFont("Segoe UI Semibold", max(10, fs - 1)))
        for _ys, col, lbl in curves:
            p.setBrush(QColor(col))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(lx, 6.0, 14.0, 6.0), 3.0, 3.0)
            p.setPen(QColor("#F8FAFC"))
            p.drawText(QPointF(lx + 20.0, 14.0), lbl[:24])
            lx += 28.0 + len(lbl[:24]) * (fs * 0.62)

    def _paint_bars(self, p: QPainter, w: float, h: float, fs: int) -> None:
        bars = self._payload.get("bars") or []
        if not bars:
            return
        pad_l, pad_r, pad_t, pad_b = 24.0, 24.0, 28.0, 44.0
        pw, ph = max(80.0, w - pad_l - pad_r), max(80.0, h - pad_t - pad_b)
        max_v = max([abs(float(b.get("value", 0))) for b in bars] or [1.0]) or 1.0
        palette = ["#38BDF8", "#10B981", "#818CF8", "#F59E0B", "#EC4899"]
        n = len(bars)
        slot = pw / max(1, n)
        bw = min(64.0, slot * 0.62)

        p.setFont(QFont("Segoe UI Semibold", max(10, fs - 1)))
        for i, b in enumerate(bars):
            val = float(b.get("value", 0))
            bh = max(4.0, (abs(val) / max_v) * (ph - 24.0))
            bx = pad_l + i * slot + (slot - bw) / 2.0
            by = pad_t + ph - bh
            col = QColor(str(b.get("color") or palette[i % len(palette)]))
            p.setBrush(col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(bx, by, bw, bh), 6.0, 6.0)
            p.setPen(QColor("#F8FAFC"))
            p.drawText(QRectF(bx - 12, by - 24, bw + 24, 22), Qt.AlignmentFlag.AlignCenter, f"{val:g}")
            p.setPen(QColor("#CBD5E1"))
            p.drawText(QRectF(pad_l + i * slot, pad_t + ph + 6, slot, 28), Qt.AlignmentFlag.AlignCenter, str(b.get("label", ""))[:14])

    def _paint_diagram(self, p: QPainter, w: float, h: float, fs: int) -> None:
        shapes = self._payload.get("shapes") or []
        src_w = float(self._payload.get("width") or 560)
        src_h = float(self._payload.get("height") or 360)
        sx, sy = w / max(1.0, src_w), h / max(1.0, src_h)
        p.setFont(QFont("Segoe UI Semibold", fs))
        for sh in shapes:
            stype = str(sh.get("type") or "rect").lower()
            col = QColor(str(sh.get("color") or "#38BDF8"))
            x = float(sh.get("x", 40)) * sx
            y = float(sh.get("y", 40)) * sy
            sw = float(sh.get("w", sh.get("width", 140))) * sx
            sh_h = float(sh.get("h", sh.get("height", 60))) * sy
            txt = str(sh.get("text") or sh.get("label") or "")

            if stype in ("rect", "box"):
                fill = QColor(col)
                fill.setAlpha(48)
                p.setBrush(fill)
                p.setPen(QPen(col, 2.0))
                p.drawRoundedRect(QRectF(x, y, sw, sh_h), 10.0, 10.0)
                if txt:
                    p.setPen(QColor("#F8FAFC"))
                    p.drawText(QRectF(x + 6, y + 4, sw - 12, sh_h - 8), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, txt)
            elif stype in ("oval", "circle"):
                fill = QColor(col)
                fill.setAlpha(48)
                p.setBrush(fill)
                p.setPen(QPen(col, 2.0))
                p.drawEllipse(QRectF(x, y, sw, sh_h))
                if txt:
                    p.setPen(QColor("#F8FAFC"))
                    p.drawText(QRectF(x + 6, y + 4, sw - 12, sh_h - 8), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, txt)
            elif stype in ("line", "arrow"):
                x2 = float(sh.get("x2", sh.get("to_x", x + sw))) * sx
                y2 = float(sh.get("y2", sh.get("to_y", y + sh_h))) * sy
                p.setPen(QPen(col, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(x, y), QPointF(x2, y2))
                if stype == "arrow":
                    ang = math.atan2(y2 - y, x2 - x)
                    alen = 12.0
                    a1 = QPointF(x2 - alen * math.cos(ang - 0.45), y2 - alen * math.sin(ang - 0.45))
                    a2 = QPointF(x2 - alen * math.cos(ang + 0.45), y2 - alen * math.sin(ang + 0.45))
                    p.setBrush(col)
                    p.drawPolygon([QPointF(x2, y2), a1, a2])
                if txt:
                    p.setPen(QColor("#E2E8F0"))
                    p.drawText(QPointF((x + x2) / 2.0 + 6, (y + y2) / 2.0 - 6), txt)
            elif stype == "text":
                p.setPen(QColor(col if sh.get("color") else "#F8FAFC"))
                p.drawText(QPointF(x, y), txt)


# =============================================================================
# 3. Independent Modular Content Window (Cards, LaTeX, Plots, Diagrams, Images)
# =============================================================================


class ModularCardWindow(ModularGlassWindow):
    """Independent, draggable, resizable translucent window with live A-/A+ zoom, LaTeX SVG, and Paint export."""

    def __init__(
        self,
        window_id: str,
        payload: dict[str, Any],
        *,
        on_close_cb: Any,
        bg_opacity: float = 0.60,
        font_scale: float = 1.15,
        acrylic: bool = False,
    ) -> None:
        super().__init__(bg_opacity=bg_opacity, acrylic=acrylic, exclude_capture=False, border_color="#38BDF8", radius=14)
        self.window_id = window_id
        self.payload = dict(payload)
        self.font_scale = max(0.65, min(2.60, float(font_scale)))
        self.pinned = bool(payload.get("pinned", False))
        self._on_close_cb = on_close_cb

        self._ttl_timer = QTimer(self)
        self._ttl_timer.setSingleShot(True)
        self._ttl_timer.timeout.connect(self._auto_close)

        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(14, 10, 14, 12)
        self._root_layout.setSpacing(8)

        # --- Draggable Titlebar with Modular Controls ---
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._title_lbl = QLabel(str(payload.get("title") or "Jarvis"))
        self._title_lbl.setStyleSheet("color: #F8FAFC; background: transparent; font-weight: 700;")
        self._title_lbl.setWordWrap(False)
        hdr.addWidget(self._title_lbl, 1)

        self._btn_zoom_out = self._mk_btn("A−", "Réduire la taille du texte", lambda: self.adjust_font(-0.20))
        self._btn_zoom_in = self._mk_btn("A+", "Agrandir la taille du texte", lambda: self.adjust_font(+0.20))
        self._btn_alpha = self._mk_btn("◐", "Changer la translucidité", self._cycle_opacity)
        self._btn_acrylic = self._mk_btn("✦", "Activer/couper le flou Acrylic Windows 11", self._toggle_acrylic)
        self._btn_pin = self._mk_btn("📌", "Épingler cette fenêtre", self._toggle_pin)
        self._btn_copy = self._mk_btn("📋", "Copier le contenu", self._copy_content)
        self._btn_paint = self._mk_btn("🎨", "Ouvrir dans Paint (PNG haute qualité)", self._open_in_paint)
        self._btn_close = self._mk_btn("✕", "Fermer cette fenêtre", self.close_window, hover_bg="rgba(239, 68, 68, 0.55)", color="#FCA5A5")

        for b in (
            self._btn_zoom_out,
            self._btn_zoom_in,
            self._btn_alpha,
            self._btn_acrylic,
            self._btn_pin,
            self._btn_copy,
            self._btn_paint,
            self._btn_close,
        ):
            hdr.addWidget(b)
        self._root_layout.addLayout(hdr)

        # Subtitle (optional)
        self._sub_lbl = QLabel("")
        self._sub_lbl.setStyleSheet("color: #7DD3FC; background: transparent;")
        self._sub_lbl.setWordWrap(True)
        self._sub_lbl.hide()
        self._root_layout.addWidget(self._sub_lbl)

        # Scrollable translucent body area
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
            "QScrollBar:vertical { background: transparent; width: 6px; }"
            "QScrollBar::handle:vertical { background: rgba(148,163,184,110); border-radius: 3px; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
        )
        self._body_container = QWidget()
        self._body_container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._body_layout = QVBoxLayout(self._body_container)
        self._body_layout.setContentsMargins(2, 4, 6, 4)
        self._body_layout.setSpacing(10)
        self._scroll.setWidget(self._body_container)
        self._root_layout.addWidget(self._scroll, 1)

        # Bottom status & native resize grip
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self._hint_lbl = QLabel("Glisser la barre pour déplacer • Alt+glisser • Coin ↘ redimensionner")
        self._hint_lbl.setStyleSheet("color: rgba(148, 163, 184, 175); font-size: 10px; background: transparent;")
        foot.addWidget(self._hint_lbl, 1)
        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)
        self._grip.setStyleSheet("background: transparent;")
        foot.addWidget(self._grip, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self._root_layout.addLayout(foot)

        self._rebuild_content(auto_resize=True)
        self._sync_pin_visual()
        self._reset_ttl()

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

    def _sync_pin_visual(self) -> None:
        if self.pinned:
            self._btn_pin.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(16,185,129,0.45)", color="#34D399"))
        else:
            self._btn_pin.setStyleSheet(_toolbar_btn_style())
        if self._acrylic:
            self._btn_acrylic.setStyleSheet(_toolbar_btn_style(hover_bg="rgba(129,140,248,0.45)", color="#A5B4FC"))
        else:
            self._btn_acrylic.setStyleSheet(_toolbar_btn_style())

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
        self._on_close_cb(self.window_id)
        self.deleteLater()

    def _toggle_pin(self) -> None:
        self.pinned = not self.pinned
        self._sync_pin_visual()
        self._reset_ttl()

    def _cycle_opacity(self) -> None:
        stops = [0.38, 0.56, 0.74, 0.90]
        cur = self._bg_opacity
        nxt = next((s for s in stops if s > cur + 0.05), stops[0])
        self.set_glass_style(opacity=nxt)

    def _toggle_acrylic(self) -> None:
        self.set_glass_style(acrylic=not self._acrylic)
        self._sync_pin_visual()

    def adjust_font(self, delta: float) -> None:
        self.font_scale = max(0.65, min(2.60, round(self.font_scale + delta, 2)))
        self._rebuild_content(auto_resize=True)

    def update_from_payload(self, updates: dict[str, Any]) -> None:
        for k in ("title", "subtitle", "body", "bullets", "code", "formulas", "latex", "kind", "shapes", "functions", "x_range", "bars", "items", "image_path", "ttl_seconds"):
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
        self._rebuild_content(auto_resize=True)
        self._sync_pin_visual()
        self._reset_ttl()

    def _copy_content(self) -> None:
        parts = [str(self.payload.get("title") or "")]
        if self.payload.get("body"):
            parts.append(str(self.payload["body"]))
        for f in self._collect_explicit_formulas():
            parts.append(f)
        for b in self.payload.get("bullets") or []:
            parts.append(f"• {b}")
        if self.payload.get("code"):
            parts.append(str(self.payload["code"]))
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
            # Render onto a dark opaque backing so Paint shows crystal-clear contrast
            pix = QPixmap(self.size() * 2)
            pix.setDevicePixelRatio(2.0)
            pix.fill(QColor(11, 18, 32, 255))
            self.render(pix)
            pix.save(str(out_path), "PNG")
            subprocess.Popen(["mspaint.exe", str(out_path)])
            self._hint_lbl.setText(f"🎨 Ouvert dans Paint ({out_path.name})")
        except Exception as exc:
            self._hint_lbl.setText(f"Erreur Paint : {exc}")

    def _collect_explicit_formulas(self) -> list[str]:
        out: list[str] = []
        if self.payload.get("latex"):
            out.append(str(self.payload["latex"]))
        for item in self.payload.get("formulas") or []:
            if item:
                out.append(str(item))
        return out

    def _clear_body(self) -> None:
        while self._body_layout.count():
            it = self._body_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

    def _add_latex_widget(self, expr: str, math_px: float) -> tuple[float, float]:
        svg_bytes, sw, sh = render_latex_svg(expr, size=math_px, color="#F8FAFC", inline=False)
        if svg_bytes is not None:
            box = QFrame()
            box.setStyleSheet(
                "QFrame { background: rgba(15, 23, 42, 105); border: 1px solid rgba(56, 189, 248, 85); "
                "border-radius: 10px; }"
            )
            bl = QHBoxLayout(box)
            bl.setContentsMargins(14, 10, 14, 10)
            svg_w = QSvgWidget()
            svg_w.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            svg_w.load(QByteArray(svg_bytes))
            # Respect natural vector aspect ratio
            disp_w = max(48, int(round(sw * 1.05)))
            disp_h = max(32, int(round(sh * 1.05)))
            svg_w.setFixedSize(disp_w, disp_h)
            bl.addStretch(1)
            bl.addWidget(svg_w)
            bl.addStretch(1)
            self._body_layout.addWidget(box)
            return float(disp_w + 48), float(disp_h + 26)
        # Fallback to clean Unicode math
        lbl = QLabel(latex_to_unicode_fallback(expr))
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet(
            f"color: #F8FAFC; background: rgba(15,23,42,105); border: 1px solid rgba(56,189,248,85); "
            f"border-radius: 10px; padding: 10px 14px; font-family: 'Cambria Math', 'Segoe UI'; "
            f"font-size: {int(round(math_px))}px;"
        )
        self._body_layout.addWidget(lbl)
        return 420.0, math_px * 2.1

    def _add_text_label(self, text: str, pt: int, color: str = "#F1F5F9") -> None:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        lbl.setStyleSheet(
            f"color: {color}; background: transparent; font-family: 'Segoe UI'; "
            f"font-size: {pt}pt; line-height: 1.35;"
        )
        self._body_layout.addWidget(lbl)

    def _rebuild_content(self, *, auto_resize: bool = False) -> None:
        self._clear_body()
        sc = self.font_scale
        title_pt = max(12, int(round(16 * sc)))
        sub_pt = max(10, int(round(11.5 * sc)))
        body_pt = max(11, int(round(14.5 * sc)))
        code_pt = max(10, int(round(12.5 * sc)))
        math_px = max(18.0, round(27.0 * sc, 1))

        self._title_lbl.setText(str(self.payload.get("title") or "Jarvis"))
        self._title_lbl.setStyleSheet(
            f"color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; "
            f"font-size: {title_pt}pt; font-weight: 700;"
        )

        sub = str(self.payload.get("subtitle") or "").strip()
        if sub:
            self._sub_lbl.setText(sub)
            self._sub_lbl.setStyleSheet(f"color: #7DD3FC; background: transparent; font-family: 'Segoe UI'; font-size: {sub_pt}pt;")
            self._sub_lbl.show()
        else:
            self._sub_lbl.hide()

        mode = str(self.payload.get("_mode") or self.payload.get("kind") or "card").lower()
        max_needed_w = max(440.0, 480.0 * min(1.85, sc))
        est_h = 115.0 + (26.0 if sub else 0.0)

        if mode in ("plot", "diagram", "bar_chart"):
            vg = VectorGraphicWidget(self.payload, font_scale=sc)
            self._body_layout.addWidget(vg)
            max_needed_w = max(max_needed_w, float(self.payload.get("width") or 560) + 32)
            est_h += float(self.payload.get("height") or 360) + 16
        elif mode == "checklist":
            items = self.payload.get("items") or []
            for it in items:
                txt = it.get("text", str(it)) if isinstance(it, dict) else str(it)
                done = bool(it.get("done", False)) if isinstance(it, dict) else False
                cb = QCheckBox(txt)
                cb.setChecked(done)
                cb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                cb.setStyleSheet(
                    f"QCheckBox {{ color: #F1F5F9; background: transparent; font-family: 'Segoe UI'; font-size: {body_pt}pt; spacing: 8px; }}"
                    "QCheckBox::indicator { width: 18px; height: 18px; border-radius: 4px; border: 1.5px solid #38BDF8; background: rgba(15,23,42,140); }"
                    "QCheckBox::indicator:checked { background: #10B981; border-color: #10B981; }"
                )
                self._body_layout.addWidget(cb)
                est_h += body_pt * 2.4 + 8
        elif mode == "image":
            img_path = str(self.payload.get("image_path") or "")
            pix = QPixmap(img_path)
            if not pix.isNull():
                scaled = pix.scaled(QSize(780, 520), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                ilbl = QLabel()
                ilbl.setPixmap(scaled)
                ilbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                ilbl.setStyleSheet("background: transparent;")
                self._body_layout.addWidget(ilbl)
                max_needed_w = max(max_needed_w, float(scaled.width() + 44))
                est_h += float(scaled.height() + 24)
            else:
                self._add_text_label(f"Image introuvable : {img_path}", body_pt, "#FCA5A5")
                est_h += 50
        else:
            # Rich Card: mixed prose + auto-detected LaTeX + explicit formulas + bullets + code!
            explicit_formulas = self._collect_explicit_formulas()
            for fexpr in explicit_formulas:
                fw, fh = self._add_latex_widget(fexpr, math_px)
                max_needed_w = max(max_needed_w, fw + 40)
                est_h += fh + 10

            body = str(self.payload.get("body") or "").strip()
            if body:
                if is_pure_latex_line(body) and "$" not in body and r"\[" not in body and r"\(" not in body:
                    fw, fh = self._add_latex_widget(body, math_px)
                    max_needed_w = max(max_needed_w, fw + 40)
                    est_h += fh + 10
                else:
                    for seg_kind, seg_val in split_text_and_latex(body):
                        if seg_kind == "latex":
                            fw, fh = self._add_latex_widget(seg_val, math_px)
                            max_needed_w = max(max_needed_w, fw + 40)
                            est_h += fh + 10
                        else:
                            self._add_text_label(seg_val, body_pt)
                            lines = max(1, len(seg_val) // max(26, int(52 / sc)) + seg_val.count("\n") + 1)
                            est_h += lines * (body_pt * 1.9) + 14

            for b in self.payload.get("bullets") or []:
                bstr = str(b).strip()
                if not bstr:
                    continue
                if is_pure_latex_line(bstr) and "$" not in bstr and r"\[" not in bstr and r"\(" not in bstr:
                    fw, fh = self._add_latex_widget(bstr, math_px * 0.92)
                    max_needed_w = max(max_needed_w, fw + 40)
                    est_h += fh + 8
                else:
                    segs = split_text_and_latex(bstr)
                    if len(segs) == 1 and segs[0][0] == "text":
                        self._add_text_label(f"•  {bstr}", body_pt, "#E2E8F0")
                        lines = max(1, len(bstr) // max(24, int(48 / sc)) + 1)
                        est_h += lines * (body_pt * 1.9) + 10
                    else:
                        for idx_s, (sk, sv) in enumerate(segs):
                            if sk == "latex":
                                fw, fh = self._add_latex_widget(sv, math_px * 0.90)
                                max_needed_w = max(max_needed_w, fw + 40)
                                est_h += fh + 8
                            else:
                                prefix = "•  " if idx_s == 0 else ""
                                self._add_text_label(f"{prefix}{sv}", body_pt, "#E2E8F0")
                                est_h += body_pt * 2.2 + 8

            code = str(self.payload.get("code") or "").strip()
            if code:
                clbl = QLabel(code)
                clbl.setWordWrap(True)
                clbl.setStyleSheet(
                    f"color: #A5F3FC; background: rgba(15, 23, 42, 135); "
                    f"border: 1px solid rgba(56, 189, 248, 70); border-radius: 8px; "
                    f"padding: 10px 12px; font-family: 'Consolas', monospace; font-size: {code_pt}pt;"
                )
                self._body_layout.addWidget(clbl)
                est_h += (code.count("\n") + 2) * (code_pt * 1.75) + 28

        self._body_layout.addStretch(1)

        if auto_resize:
            work, _dpr = _resolve_monitor_work_qt(self.payload.get("monitor"))
            target_w = int(min(work.width() * 0.80, max(440.0, max_needed_w)))
            target_h = int(min(work.height() * 0.78, max(180.0, est_h + 20)))
            self.resize(target_w, target_h)


# =============================================================================
# 4. Persistent Draggable Corner HUD Control Pill
# =============================================================================


class HudPillWindow(ModularGlassWindow):
    """Sleek draggable corner HUD pill (excluded from screen capture, never steals focus)."""

    def __init__(
        self,
        *,
        bg_opacity: float = 0.78,
        on_event: Any,
        on_arrange: Any,
        on_clear_all: Any,
    ) -> None:
        super().__init__(bg_opacity=bg_opacity, acrylic=False, exclude_capture=True, border_color="#38BDF8", radius=22)
        self._on_event = on_event
        self._on_arrange = on_arrange
        self._on_clear_all = on_clear_all
        self._state = "standby"
        self._status_text = STATE_COLORS["standby"][1]
        self._audio_level = 0.0
        self._vision_active = False
        self._pulse = 0.0
        self._custom_moved = False

        self.setFixedHeight(48)
        self.setMinimumWidth(420)
        self.resize(440, 48)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(74, 6, 10, 6)
        lay.setSpacing(6)

        self._lbl = QLabel(self._status_text)
        self._lbl.setStyleSheet("color: #F8FAFC; background: transparent; font-family: 'Segoe UI Semibold'; font-size: 10.5pt;")
        self._lbl.setMaximumWidth(210)
        lay.addWidget(self._lbl, 1)

        self._btn_mic = self._mk_icon("🎙", "Réveiller / Mettre en veille Jarvis", lambda: self._on_event("toggle_live"))
        self._btn_eye = self._mk_icon("👁", "Activer/Couper la vision en direct", lambda: self._on_event("toggle_vision"))
        self._btn_arr = self._mk_icon("⊞", "Réorganiser les fenêtres modulaires", self._on_arrange)
        self._btn_clr = self._mk_icon("✕", "Fermer toutes les fenêtres affichées", self._on_clear_all)
        self._btn_cfg = self._mk_icon("⚙", "Paramètres Jarvis.exe", lambda: self._on_event("open_settings"))
        for b in (self._btn_mic, self._btn_eye, self._btn_arr, self._btn_clr, self._btn_cfg):
            lay.addWidget(b)

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._tick)
        self._anim_timer.start(40)

    def _mk_icon(self, text: str, tip: str, slot: Any) -> QPushButton:
        b = QPushButton(text)
        b.setFixedSize(28, 28)
        b.setToolTip(tip)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet(_toolbar_btn_style())
        b.clicked.connect(slot)
        return b

    def set_state(self, state: str, status: str | None = None) -> None:
        st = (state or "standby").strip().lower()
        self._state = st if st in STATE_COLORS else "standby"
        self._status_text = (status or STATE_COLORS[self._state][1])[:52]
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

        # Pulsing orb
        ox = 22.0
        pr = 8.5 + 2.2 * math.sin(self._pulse)
        p.setPen(QPen(col, 1.8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(ox, cy), pr, pr)
        p.setBrush(col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(ox, cy), 5.5, 5.5)

        # 5-bar waveform
        wx0 = 40.0
        for i in range(5):
            phase = 0.55 + 0.45 * math.sin(self._pulse * 2.1 + i * 1.1)
            bh = 3.0 + (11.0 * self._audio_level * phase if self._state != "standby" else 2.0 * phase)
            p.drawRoundedRect(QRectF(wx0 + i * 5.5, cy - bh, 2.8, bh * 2.0), 1.4, 1.4)

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._begin_drag(event.globalPosition().toPoint())
            self._custom_moved = True
            event.accept()
            return
        super().mousePressEvent(event)


# =============================================================================
# 5. Click-Through Screen Annotation Overlay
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
# 6. Modular HUD Manager + Stdin Signal Dispatcher
# =============================================================================


class CommandBridge(QObject):
    command_received = Signal(dict)


class ModularHudController:
    """Manages the persistent HUD pill + unlimited independent draggable/resizable modular windows."""

    def __init__(self, init_cfg: dict[str, Any]) -> None:
        self.monitor = str(init_cfg.get("monitor") or "primary").strip().lower()
        self.corner = str(init_cfg.get("corner") or "top_right").strip().lower()
        self.hud_opacity = max(0.35, min(1.0, float(init_cfg.get("opacity", 0.80))))
        self.card_opacity = max(0.25, min(0.96, float(init_cfg.get("card_opacity", 0.60))))
        self.default_font_scale = max(0.75, min(2.40, float(init_cfg.get("font_scale", 1.15))))
        self.default_acrylic = bool(init_cfg.get("acrylic", False))

        self.windows: dict[str, ModularCardWindow] = {}
        self._window_order: list[str] = []
        self._counter = 0

        self.pill = HudPillWindow(
            bg_opacity=self.hud_opacity,
            on_event=self._emit_ui_event,
            on_arrange=self.arrange_windows,
            on_clear_all=lambda: self.hide_display("all"),
        )
        self.annot = AnnotationWindow()
        self._place_pill()
        self.pill.show()

        # Background warm-up of ziamath STIXTwoMath font (~80ms)
        threading.Thread(target=warm_up_latex, daemon=True).start()

    def _emit_ui_event(self, event_name: str) -> None:
        emit_json({"event": event_name})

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
        cw, ch = card.width(), card.height()
        offset = (cascade_idx % 5) * 34
        if position == "center":
            x = work.left() + (work.width() - cw) // 2 + offset
            y = work.top() + (work.height() - ch) // 2 + offset
        else:
            m = 16
            if self.corner in ("top_left", "bottom_left"):
                x = work.left() + m + offset
            else:
                x = work.right() - cw - m - offset
            if self.corner in ("bottom_left", "bottom_right"):
                y = work.bottom() - ch - self.pill.height() - 28 - offset
            else:
                y = work.top() + self.pill.height() + 28 + offset
        x = max(work.left() + 8, min(work.right() - cw - 8, x))
        y = max(work.top() + 8, min(work.bottom() - ch - 8, y))
        return int(x), int(y)

    def _on_window_closed(self, wid: str) -> None:
        self.windows.pop(wid, None)
        if wid in self._window_order:
            self._window_order.remove(wid)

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

        # Cap max simultaneous modular windows at 6 (close oldest unpinned if exceeded)
        req_id = str(p.get("window_id") or "").strip()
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
            wid,
            p,
            on_close_cb=self._on_window_closed,
            bg_opacity=opacity,
            font_scale=fscale,
            acrylic=acrylic,
        )
        x, y = self._compute_card_pos(card, p.get("monitor"), str(p.get("position") or "near_hud"), len(self.windows))
        card.move(x, y)
        card.show()
        self.windows[wid] = card
        self._window_order.append(wid)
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
        # Allow updating default font_scale / card_opacity globally if requested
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

        # Move persistent HUD pill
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

    def arrange_windows(self) -> dict[str, Any]:
        for idx, wid in enumerate(list(self._window_order)):
            w = self.windows.get(wid)
            if w is not None:
                x, y = self._compute_card_pos(w, self.monitor, "near_hud", idx)
                w.move(x, y)
                w.raise_()
        return {"ok": True, "verified": True, "arranged": len(self.windows)}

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
                self.pill.close()
                QApplication.quit()
                return
            elif cmd == "set_state":
                self.pill.set_state(str(payload.get("state") or "standby"), payload.get("status"))
            elif cmd == "set_audio_level":
                self.pill.set_audio_level(float(payload.get("level") or 0.0))
            elif cmd == "set_vision_active":
                self.pill.set_vision_active(bool(payload.get("active", False)))
            elif cmd == "show_card":
                res = self.open_or_update_window("card", payload)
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
                res = self.arrange_windows()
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
        # Parent closed stdin -> exit cleanly!
        bridge.command_received.emit({"cmd": "quit"})

    threading.Thread(target=_stdin_reader, name="HudStdinReader", daemon=True).start()
    emit_json({"ready": True})
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
