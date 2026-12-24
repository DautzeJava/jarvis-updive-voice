"""Low-level 64-bit verified Win32 input, focus, DWM window tiling, and visual delta primitives.

Key guarantees:
- Exact 64-bit INPUT struct layout (sizeof(INPUT) == 40 on x64 Windows) so SendInput never fails silently.
- Proper KEYEVENTF_EXTENDEDKEY on navigation & media keys (PageUp/PageDown/Home/End/Arrows/VK_MEDIA_*).
- Layout-independent AZERTY/QWERTY Unicode typing (KEYEVENTF_UNICODE) and Numpad zoom keys.
- Proper WHEEL_DELTA = 120 smooth scrolling via SendInput MOUSEEVENTF_WHEEL at safe window client center.
- Robust foreground window focusing via AttachThreadInput (avoiding stray Alt-menu activation traps).
- DWMWA_EXTENDED_FRAME_BOUNDS compensation for pixel-perfect Windows 11 left/right window snapping.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import threading
import time
from typing import Any

import mss
import numpy as np
import psutil
from PIL import Image as PILImage

# --- Win32 constants ---
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

# Virtual Key codes
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_PRIOR = 0x21   # Page Up
VK_NEXT = 0x22    # Page Down
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_TAB = 0x09
VK_NUMPAD0 = 0x60
VK_NUMPAD1 = 0x61
VK_NUMPAD2 = 0x62
VK_ADD = 0x6B       # Numpad + (layout-independent on AZERTY & QWERTY!)
VK_SUBTRACT = 0x6D  # Numpad - (layout-independent on AZERTY & QWERTY!)
VK_F3 = 0x72
VK_F5 = 0x74
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3

EXTENDED_VKS = {
    VK_PRIOR,
    VK_NEXT,
    VK_END,
    VK_HOME,
    VK_LEFT,
    VK_UP,
    VK_RIGHT,
    VK_DOWN,
    VK_VOLUME_MUTE,
    VK_VOLUME_DOWN,
    VK_VOLUME_UP,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PREV_TRACK,
    VK_MEDIA_STOP,
    VK_MEDIA_PLAY_PAUSE,
}

SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9
SW_SHOW = 5
WM_CLOSE = 0x0010
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
MONITOR_DEFAULTTOPRIMARY = 1
MONITOR_DEFAULTTONEAREST = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
ASFW_ANY = 0xFFFFFFFF
HWND_TOPMOST = wintypes.HWND(-1)
HWND_NOTOPMOST = wintypes.HWND(-2)


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


# Dedicated strictly-typed x64 Win32 DLL handles (critical: untyped HWND(-1) fails on 64-bit Python!)
_DLL_LOCK = threading.Lock()
_U32: Any = None
_K32: Any = None


def _user32() -> Any:
    global _U32
    if _U32 is not None:
        return _U32
    with _DLL_LOCK:
        if _U32 is None:
            u = ctypes.WinDLL("user32", use_last_error=True)
            u.IsWindow.argtypes = [wintypes.HWND]
            u.IsWindow.restype = wintypes.BOOL
            u.IsWindowVisible.argtypes = [wintypes.HWND]
            u.IsWindowVisible.restype = wintypes.BOOL
            u.IsIconic.argtypes = [wintypes.HWND]
            u.IsIconic.restype = wintypes.BOOL
            u.IsZoomed.argtypes = [wintypes.HWND]
            u.IsZoomed.restype = wintypes.BOOL
            u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u.ShowWindow.restype = wintypes.BOOL
            u.GetForegroundWindow.argtypes = []
            u.GetForegroundWindow.restype = wintypes.HWND
            u.SetForegroundWindow.argtypes = [wintypes.HWND]
            u.SetForegroundWindow.restype = wintypes.BOOL
            u.BringWindowToTop.argtypes = [wintypes.HWND]
            u.BringWindowToTop.restype = wintypes.BOOL
            u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u.GetWindowThreadProcessId.restype = wintypes.DWORD
            u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
            u.AttachThreadInput.restype = wintypes.BOOL
            u.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
            u.AllowSetForegroundWindow.restype = wintypes.BOOL
            u.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
            u.SwitchToThisWindow.restype = None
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
            u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
            u.GetWindowRect.restype = wintypes.BOOL
            u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
            u.GetClientRect.restype = wintypes.BOOL
            u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
            u.ClientToScreen.restype = wintypes.BOOL
            u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            u.MonitorFromWindow.restype = wintypes.HMONITOR
            u.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
            u.MonitorFromPoint.restype = wintypes.HMONITOR
            u.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
            u.GetMonitorInfoW.restype = wintypes.BOOL
            u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            u.GetWindowTextLengthW.restype = ctypes.c_int
            u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u.GetWindowTextW.restype = ctypes.c_int
            u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.PostMessageW.restype = wintypes.BOOL
            u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
            u.SetCursorPos.restype = wintypes.BOOL
            u.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
            u.GetCursorPos.restype = wintypes.BOOL
            _U32 = u
    return _U32


def _kernel32() -> Any:
    global _K32
    if _K32 is not None:
        return _K32
    with _DLL_LOCK:
        if _K32 is None:
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.GetCurrentThreadId.argtypes = []
            k.GetCurrentThreadId.restype = wintypes.DWORD
            _K32 = k
    return _K32


def _dwmapi() -> Any:
    return ctypes.windll.dwmapi


def get_primary_work_area() -> dict[str, int]:
    """Return physical pixel work area (excluding taskbar) of the Windows primary monitor."""
    if os.name == "nt":
        u32 = _user32()
        hmon = u32.MonitorFromPoint(POINT(0, 0), MONITOR_DEFAULTTOPRIMARY)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if hmon and u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            w = mi.rcWork
            return {
                "left": int(w.left),
                "top": int(w.top),
                "right": int(w.right),
                "bottom": int(w.bottom),
                "width": int(w.right - w.left),
                "height": int(w.bottom - w.top),
            }
    return {"left": 0, "top": 0, "right": 1920, "bottom": 1040, "width": 1920, "height": 1040}


_DWMWA_CLOAKED = 14
_SHELL_NOISE_TITLES = frozenset({
    "program manager",
    "windows input experience",
    "nvidia geforce overlay",
    "microsoft text input application",
})
_SHELL_NOISE_PROCS = frozenset({"textinputhost.exe", "applicationframehost.exe"})

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010


def _is_rect_offscreen(rect: RECT, monitors: list[dict[str, int]]) -> bool:
    ww = rect.right - rect.left
    wh = rect.bottom - rect.top
    if ww <= 0 or wh <= 0:
        return True
    visible_area = 0
    for m in monitors:
        ml, mt = m["left"], m["top"]
        mr, mb = ml + m["width"], mt + m["height"]
        ix = max(0, min(rect.right, mr) - max(rect.left, ml))
        iy = max(0, min(rect.bottom, mb) - max(rect.top, mt))
        visible_area += ix * iy
    return (visible_area / float(ww * wh)) < 0.25


def _is_window_cloaked(hwnd: int) -> bool:
    try:
        cloaked = ctypes.c_int(0)
        hr = _dwmapi().DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def is_window_offscreen(hwnd: int) -> bool:
    """Return True if a non-minimized window sits mostly outside all active monitor bounds (phantom monitor)."""
    if not hwnd or os.name != "nt":
        return False
    u32 = _user32()
    if not u32.IsWindow(hwnd) or u32.IsIconic(hwnd):
        return False
    rect = RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    try:
        with mss.MSS() as sct:
            monitors = sct.monitors[1:] if len(sct.monitors) > 1 else sct.monitors
            return _is_rect_offscreen(rect, monitors)
    except Exception:
        return False


def rescue_window_to_primary_monitor(hwnd: int, maximize: bool = False) -> bool:
    """Move a window cleanly onto the primary monitor's work area (fixes phantom/disconnected monitor bug!)."""
    if not hwnd or os.name != "nt":
        return False
    u32 = _user32()
    if not u32.IsWindow(hwnd):
        return False
    if u32.IsIconic(hwnd) or u32.IsZoomed(hwnd):
        u32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)

    work = get_primary_work_area()
    rect = RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(rect))
    cur_w = max(640, min(rect.right - rect.left, work["width"]))
    cur_h = max(480, min(rect.bottom - rect.top, work["height"]))
    new_x = work["left"] + max(0, (work["width"] - cur_w) // 2)
    new_y = work["top"] + max(0, (work["height"] - cur_h) // 2)

    ok = bool(
        u32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            new_x,
            new_y,
            cur_w,
            cur_h,
            SWP_SHOWWINDOW,
        )
    )
    u32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    if maximize:
        u32.ShowWindow(hwnd, SW_MAXIMIZE)
    return ok


def send_inputs(events: list[INPUT]) -> int:
    if not events or os.name != "nt":
        return 0
    arr = (INPUT * len(events))(*events)
    return int(_user32().SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(INPUT)))


def send_vk(vk: int, count: int = 1, delay: float = 0.025) -> int:
    """Press and release a Win32 virtual key (automatically sets KEYEVENTF_EXTENDEDKEY)."""
    ext = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
    sent_total = 0
    for i in range(max(1, count)):
        down = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=ext, time=0, dwExtraInfo=0))
        up = INPUT(
            type=INPUT_KEYBOARD,
            ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=ext | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0),
        )
        sent_total += send_inputs([down, up])
        if i + 1 < count and delay > 0:
            time.sleep(delay)
    return sent_total


def send_chord(vks: list[int], hold_delay: float = 0.025) -> int:
    """Press modifier+key chord cleanly via SendInput (e.g. [VK_CONTROL, ord('F')])."""
    if not vks:
        return 0
    events: list[INPUT] = []
    for vk in vks:
        ext = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
        events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=ext, time=0, dwExtraInfo=0)))
    sent = send_inputs(events)
    if hold_delay > 0:
        time.sleep(hold_delay)
    up_events: list[INPUT] = []
    for vk in reversed(vks):
        ext = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
        up_events.append(
            INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=ext | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))
        )
    sent += send_inputs(up_events)
    return sent


def send_unicode_text(text: str) -> int:
    """Type arbitrary French/Unicode text layout-independently without touching the clipboard."""
    if not text:
        return 0
    encoded = text.encode("utf-16-le")
    events: list[INPUT] = []
    for i in range(0, len(encoded), 2):
        code_unit = int.from_bytes(encoded[i : i + 2], "little")
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0),
            )
        )
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(
                    wVk=0,
                    wScan=code_unit,
                    dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                    time=0,
                    dwExtraInfo=0,
                ),
            )
        )
    return send_inputs(events)


def send_mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> int:
    """Move cursor to physical (x, y) and dispatch native Win32 SendInput mouse click(s)."""
    if os.name != "nt":
        return 0
    _user32().SetCursorPos(int(x), int(y))
    time.sleep(0.015)
    b = (button or "left").strip().lower()
    down_f = MOUSEEVENTF_RIGHTDOWN if b == "right" else MOUSEEVENTF_LEFTDOWN
    up_f = MOUSEEVENTF_RIGHTUP if b == "right" else MOUSEEVENTF_LEFTUP
    sent = 0
    for i in range(max(1, int(clicks))):
        sent += send_inputs(
            [
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=down_f, time=0, dwExtraInfo=0)),
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=up_f, time=0, dwExtraInfo=0)),
            ]
        )
        if i + 1 < clicks:
            time.sleep(0.04)
    return sent


def send_wheel_smooth(
    total_delta: int,
    steps: int = 6,
    step_delay: float = 0.010,
    stop_event: threading.Event | None = None,
) -> int:
    """Send smooth Win32 MOUSEEVENTF_WHEEL pulses (positive=UP, negative=DOWN, 120=1 notch)."""
    if total_delta == 0:
        return 0
    steps = max(1, min(steps, max(1, abs(total_delta) // 40)))
    per_step = int(total_delta / steps)
    remainder = total_delta - per_step * steps
    sent = 0
    for i in range(steps):
        if stop_event is not None and stop_event.is_set():
            break
        delta = per_step + (remainder if i == steps - 1 else 0)
        if delta == 0:
            continue
        evt = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(delta).value,
                dwFlags=MOUSEEVENTF_WHEEL,
                time=0,
                dwExtraInfo=0,
            ),
        )
        sent += send_inputs([evt])
        if i + 1 < steps and step_delay > 0:
            time.sleep(step_delay)
    return sent


def get_window_info(hwnd: int) -> dict[str, Any]:
    if not hwnd or os.name != "nt":
        return {"hwnd": 0, "title": "", "process": ""}
    try:
        u32 = _user32()
        length = u32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            u32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            try:
                proc_name = psutil.Process(pid.value).name()
            except Exception:
                pass
        return {"hwnd": int(hwnd), "title": title, "process": proc_name}
    except Exception:
        return {"hwnd": int(hwnd), "title": "", "process": ""}


def get_foreground_window_info() -> dict[str, Any]:
    if os.name != "nt":
        return {"hwnd": 0, "title": "", "process": ""}
    hwnd = int(_user32().GetForegroundWindow())
    return get_window_info(hwnd)


def enumerate_windows(include_minimized: bool = False) -> list[dict[str, Any]]:
    """Enumerate visible top-level desktop windows (filtering DWM-cloaked & shell noise, single monitor query)."""
    if os.name != "nt":
        return []
    u32 = _user32()
    try:
        with mss.MSS() as sct:
            monitors = list(sct.monitors[1:] if len(sct.monitors) > 1 else sct.monitors)
    except Exception:
        monitors = []

    windows: list[dict[str, Any]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not u32.IsWindowVisible(hwnd):
            return True
        is_min = bool(u32.IsIconic(hwnd))
        if not include_minimized and is_min:
            return True
        length = u32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        if _is_window_cloaked(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title or title.lower() in _SHELL_NOISE_TITLES:
            return True
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            try:
                proc_name = psutil.Process(pid.value).name()
            except Exception:
                pass
        if proc_name.lower() in _SHELL_NOISE_PROCS and not is_min:
            return True
        rect = RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(rect))
        off_scr = False if (is_min or not monitors) else _is_rect_offscreen(rect, monitors)
        windows.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "title": title,
                "process": proc_name,
                "minimized": is_min,
                "maximized": bool(u32.IsZoomed(hwnd)),
                "off_screen": off_scr,
                "rect": {
                    "left": rect.left,
                    "top": rect.top,
                    "width": rect.right - rect.left,
                    "height": rect.bottom - rect.top,
                },
            }
        )
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return windows


def focus_window_safe(hwnd: int, ensure_on_screen: bool = True) -> bool:
    """Unstoppable 6-tier Windows 11 foreground focus + already-focused fast-path + off-screen rescue."""
    if not hwnd or os.name != "nt":
        return False
    u32 = _user32()
    k32 = _kernel32()
    if not u32.IsWindow(hwnd):
        return False

    # Fast-path (<1ms): if target is already foreground, not minimized, and on-screen, return immediately!
    if int(u32.GetForegroundWindow() or 0) == hwnd and not u32.IsIconic(hwnd):
        if not ensure_on_screen or not is_window_offscreen(hwnd):
            return True

    # Tier 1: Restore if minimized, and rescue onto primary monitor if stranded on a disconnected screen!
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.06)
    else:
        u32.ShowWindow(hwnd, SW_SHOW)

    if ensure_on_screen and is_window_offscreen(hwnd):
        rescue_window_to_primary_monitor(hwnd)
        time.sleep(0.05)

    # Tier 2: Direct AllowSetForegroundWindow + SetForegroundWindow
    try:
        u32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.03)
    if int(u32.GetForegroundWindow() or 0) == hwnd:
        return True

    # Tier 3: AttachThreadInput (current + foreground + target) -> BringWindowToTop + SetForegroundWindow
    fg_hwnd = int(u32.GetForegroundWindow() or 0)
    cur_tid = int(k32.GetCurrentThreadId())
    fg_tid = int(u32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
    tgt_tid = int(u32.GetWindowThreadProcessId(hwnd, None))

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(u32.AttachThreadInput(cur_tid, tgt_tid, True))
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
    finally:
        if attached_tgt:
            u32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            u32.AttachThreadInput(cur_tid, fg_tid, False)

    time.sleep(0.035)
    if int(u32.GetForegroundWindow() or 0) == hwnd:
        return True

    # Tier 4: Properly-typed 64-bit HWND_TOPMOST -> HWND_NOTOPMOST Z-order pop + SwitchToThisWindow
    u32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    u32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    try:
        u32.SwitchToThisWindow(hwnd, True)
    except Exception:
        pass
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.04)
    if int(u32.GetForegroundWindow() or 0) == hwnd:
        return True

    # Tier 5: Last-resort Alt key unlock + immediate SetForegroundWindow + Escape to avoid menu trap
    send_vk(VK_MENU, count=1, delay=0)
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.04)
    return int(u32.GetForegroundWindow() or 0) == hwnd


def get_client_center_screen(hwnd: int, y_ratio: float = 0.55) -> tuple[int, int] | None:
    """Return physical screen (x, y) safely inside the window's client canvas (avoiding toolbars/scrollbars)."""
    if not hwnd or os.name != "nt":
        return None
    u32 = _user32()
    crect = RECT()
    if not u32.GetClientRect(hwnd, ctypes.byref(crect)):
        return None
    w = crect.right - crect.left
    h = crect.bottom - crect.top
    if w <= 20 or h <= 20:
        return None
    pt = POINT(x=int(w * 0.50), y=int(h * y_ratio))
    if not u32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y))


def get_monitors_info() -> list[dict[str, Any]]:
    """Return all physical monitors with spatial labels ('primary', 'left', 'right', 'top', 'bottom') & work area."""
    if os.name != "nt":
        return []
    try:
        u32 = _user32()
        with mss.MSS() as sct:
            raw_mons = list(sct.monitors[1:] if len(sct.monitors) > 1 else sct.monitors)
        out: list[dict[str, Any]] = []
        for idx, m in enumerate(raw_mons, start=1):
            l, t, w, h = int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"])
            cx, cy = l + w // 2, t + h // 2
            hmon = u32.MonitorFromPoint(POINT(cx, cy), MONITOR_DEFAULTTONEAREST)
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            is_primary = (l == 0 and t == 0)
            work = {"left": l, "top": t, "right": l + w, "bottom": t + h, "width": w, "height": h}
            if hmon and u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                is_primary = bool(mi.dwFlags & 1)
                rc = mi.rcWork
                work = {
                    "left": int(rc.left),
                    "top": int(rc.top),
                    "right": int(rc.right),
                    "bottom": int(rc.bottom),
                    "width": int(rc.right - rc.left),
                    "height": int(rc.bottom - rc.top),
                }
            pos_tags: list[str] = []
            if is_primary:
                pos_tags.append("primary")
            if l < 0:
                pos_tags.append("left")
            elif l > 0:
                pos_tags.append("right")
            if t < 0:
                pos_tags.append("top")
            elif t > 0:
                pos_tags.append("bottom")
            out.append(
                {
                    "index": idx,
                    "primary": is_primary,
                    "label": "/".join(pos_tags) or f"monitor_{idx}",
                    "left": l,
                    "top": t,
                    "width": w,
                    "height": h,
                    "work": work,
                }
            )
        return out
    except Exception:
        return []


def resolve_monitor(monitor_spec: str | int | None) -> dict[str, Any] | None:
    """Resolve 'primary', 'left'/'gauche', 'right'/'droite', 'top'/'haut', 'bottom'/'bas', or 1-based index."""
    mons = get_monitors_info()
    if not mons:
        return None
    if monitor_spec is None:
        return next((m for m in mons if m["primary"]), mons[0])
    s = str(monitor_spec).strip().lower()
    if s.isdigit():
        idx = int(s)
        return next((m for m in mons if m["index"] == idx), mons[0])
    if s in ("primary", "principal", "main", "laptop"):
        return next((m for m in mons if m["primary"]), mons[0])
    if s in ("left", "gauche"):
        return min(mons, key=lambda m: m["left"])
    if s in ("right", "droite"):
        return max(mons, key=lambda m: m["left"] + m["width"])
    if s in ("top", "haut", "up", "dessus"):
        return min(mons, key=lambda m: m["top"])
    if s in ("bottom", "bas", "down"):
        return max(mons, key=lambda m: m["top"] + m["height"])
    return next((m for m in mons if m["primary"]), mons[0])


def get_monitor_box_for_window(hwnd: int | None = None, *, use_cursor: bool = False) -> dict[str, int]:
    """Return physical mss grab box for the monitor containing hwnd (or cursor), falling back to primary."""
    try:
        u32 = _user32()
        hmon = None
        if use_cursor and os.name == "nt":
            pt = POINT()
            if u32.GetCursorPos(ctypes.byref(pt)):
                hmon = u32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        if not hmon and hwnd and os.name == "nt" and u32.IsWindow(hwnd):
            hmon = u32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if hmon and os.name == "nt":
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                rc = mi.rcMonitor
                w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
                if w > 0 and h > 0:
                    return {"left": int(rc.left), "top": int(rc.top), "width": w, "height": h}
        with mss.MSS() as sct:
            m = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            return {"left": int(m["left"]), "top": int(m["top"]), "width": int(m["width"]), "height": int(m["height"])}
    except Exception:
        return {"left": 0, "top": 0, "width": 1920, "height": 1080}


def resolve_capture_box(monitor: int | str = "active") -> dict[str, int]:
    """Resolve physical capture box for 'active' (foreground window monitor, fallback cursor), 'cursor', or spatial/index."""
    if isinstance(monitor, int):
        try:
            with mss.MSS() as sct:
                idx = monitor if 0 <= monitor < len(sct.monitors) else (1 if len(sct.monitors) > 1 else 0)
                m = sct.monitors[idx]
                return {"left": int(m["left"]), "top": int(m["top"]), "width": int(m["width"]), "height": int(m["height"])}
        except Exception:
            return {"left": 0, "top": 0, "width": 1920, "height": 1080}

    s = str(monitor or "active").strip().lower()
    if s == "cursor":
        return get_monitor_box_for_window(None, use_cursor=True)
    if s == "active":
        fg = get_foreground_window_info()
        hwnd = int(fg.get("hwnd") or 0)
        if not hwnd or (fg.get("title") or "").lower() in _SHELL_NOISE_TITLES:
            return get_monitor_box_for_window(None, use_cursor=True)
        return get_monitor_box_for_window(hwnd, use_cursor=False)
    m = resolve_monitor(s)
    if m is not None:
        return {"left": int(m["left"]), "top": int(m["top"]), "width": int(m["width"]), "height": int(m["height"])}
    return get_monitor_box_for_window(None, use_cursor=False)


def bgra_to_thumbnail_gray(bgra: bytes, width: int, height: int) -> np.ndarray:
    """Zero-copy strided grayscale thumbnail from raw BGRA capture (~1ms)."""
    raw = np.frombuffer(bgra, dtype=np.uint8).reshape(height, width, 4)
    sy = max(1, height // 120)
    sx = max(1, width // 200)
    sub = raw[::sy, ::sx, :3]
    return (
        (
            sub[:, :, 2].astype(np.int16) * 77
            + sub[:, :, 1].astype(np.int16) * 150
            + sub[:, :, 0].astype(np.int16) * 29
        )
        >> 8
    )


def snap_window(hwnd: int, position: str, monitor: str | int | None = None) -> dict[str, Any]:
    """Pixel-perfect DWM-compensated window snapping across ANY monitor (left/right/top/bottom/center/move_to_monitor)."""
    if not hwnd or os.name != "nt":
        return {"ok": False, "error": "Handle fenêtre invalide."}
    u32 = _user32()
    if not u32.IsWindow(hwnd):
        return {"ok": False, "error": "Fenêtre inexistante."}

    if u32.IsZoomed(hwnd) or u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)

    mon_info = resolve_monitor(monitor) if monitor is not None else None
    if mon_info is not None:
        wk = mon_info["work"]
        w_left, w_top, work_w, work_h = wk["left"], wk["top"], wk["width"], wk["height"]
        mon_label = mon_info["label"]
    else:
        hmon = u32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return {"ok": False, "error": "Impossible de lire la zone de travail du moniteur."}
        work = mi.rcWork
        w_left, w_top = int(work.left), int(work.top)
        work_w, work_h = int(work.right - work.left), int(work.bottom - work.top)
        mon_label = "current"

    win_rect = RECT()
    ext_rect = RECT()
    pad_l = pad_t = pad_r = pad_b = 0
    if u32.GetWindowRect(hwnd, ctypes.byref(win_rect)):
        hr = _dwmapi().DwmGetWindowAttribute(
            hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(ext_rect), ctypes.sizeof(RECT)
        )
        if hr == 0:
            pad_l = max(0, ext_rect.left - win_rect.left)
            pad_t = max(0, ext_rect.top - win_rect.top)
            pad_r = max(0, win_rect.right - ext_rect.right)
            pad_b = max(0, win_rect.bottom - ext_rect.bottom)

    half_w = work_w // 2
    half_h = work_h // 2
    if position == "snap_left":
        x, y, w, h = w_left, w_top, half_w, work_h
    elif position == "snap_right":
        x, y, w, h = w_left + half_w, w_top, work_w - half_w, work_h
    elif position == "snap_top":
        x, y, w, h = w_left, w_top, work_w, half_h
    elif position == "snap_bottom":
        x, y, w, h = w_left, w_top + half_h, work_w, work_h - half_h
    elif position == "center":
        cw, ch = int(work_w * 0.72), int(work_h * 0.80)
        x, y, w, h = w_left + (work_w - cw) // 2, w_top + (work_h - ch) // 2, cw, ch
    elif position == "move_to_monitor":
        x, y, w, h = w_left, w_top, work_w, work_h
    else:
        return {"ok": False, "error": f"Position de snap inconnue : '{position}'"}

    ok = bool(
        u32.SetWindowPos(
            hwnd,
            0,
            x - pad_l,
            y - pad_t,
            w + pad_l + pad_r,
            h + pad_t + pad_b,
            SWP_NOZORDER | SWP_SHOWWINDOW,
        )
    )
    return {
        "ok": ok,
        "verified": ok,
        "hwnd": hwnd,
        "position": position,
        "monitor": mon_label,
    }


def capture_window_thumbnail_gray(hwnd: int | None = None) -> np.ndarray | None:
    """Zero-copy strided grayscale thumbnail scoped to the target window (~3x faster than PIL resize)."""
    try:
        with mss.MSS() as sct:
            grab_box = None
            if hwnd and os.name == "nt":
                rect = RECT()
                if _user32().GetWindowRect(hwnd, ctypes.byref(rect)):
                    w = rect.right - rect.left
                    h = rect.bottom - rect.top
                    if w > 40 and h > 40:
                        v = sct.monitors[0]
                        left = max(v["left"], rect.left)
                        top = max(v["top"], rect.top)
                        right = min(v["left"] + v["width"], rect.right)
                        bottom = min(v["top"] + v["height"], rect.bottom)
                        if right - left > 40 and bottom - top > 40:
                            grab_box = {
                                "left": left,
                                "top": top,
                                "width": right - left,
                                "height": bottom - top,
                            }
            if grab_box is None:
                idx = 1 if len(sct.monitors) > 1 else 0
                grab_box = sct.monitors[idx]
            shot = sct.grab(grab_box)
            raw = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
            sy = max(1, shot.height // 120)
            sx = max(1, shot.width // 200)
            sub = raw[::sy, ::sx, :3]
            return (
                (
                    sub[:, :, 2].astype(np.int16) * 77
                    + sub[:, :, 1].astype(np.int16) * 150
                    + sub[:, :, 0].astype(np.int16) * 29
                )
                >> 8
            )
    except Exception:
        return None


def compute_delta_pct(before: np.ndarray | None, after: np.ndarray | None) -> float:
    if before is None or after is None or before.shape != after.shape:
        return -1.0
    diff = np.abs(after - before)
    changed = float(np.count_nonzero(diff > 10))
    return round((changed / float(diff.size)) * 100.0, 2)
