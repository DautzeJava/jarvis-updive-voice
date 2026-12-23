"""Native Windows productivity utilities: clipboard, background timers/alarms, and OS quick actions."""

from __future__ import annotations

import ctypes
from datetime import datetime
import os
from pathlib import Path
import threading
import time
from typing import Any

import mss
from PIL import Image as PILImage
import pyperclip

from tools.win32_input import VK_CONTROL, send_chord

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

_TIMERS_LOCK = threading.Lock()
_ACTIVE_TIMERS: dict[str, dict[str, Any]] = {}


def clipboard_action(action: str = "get", text: str | None = None) -> dict[str, Any]:
    """Read, set, copy selection (Ctrl+C), or paste (Ctrl+V) via Windows clipboard."""
    act = (action or "get").strip().lower()
    try:
        if act == "get":
            val = pyperclip.paste() or ""
            return {"ok": True, "verified": True, "text": val[:2000], "length": len(val)}
        if act == "set":
            if text is None:
                return {"ok": False, "verified": False, "error": "Paramètre 'text' requis pour set."}
            pyperclip.copy(text)
            readback = pyperclip.paste() or ""
            return {
                "ok": True,
                "verified": readback == text,
                "length": len(text),
            }
        if act == "copy_selection":
            send_chord([VK_CONTROL, ord("C")])
            time.sleep(0.10)
            val = pyperclip.paste() or ""
            return {"ok": True, "verified": bool(val), "copied_text": val[:1000], "length": len(val)}
        if act == "paste":
            send_chord([VK_CONTROL, ord("V")])
            return {"ok": True, "verified": True, "action": "paste"}
        return {"ok": False, "verified": False, "error": f"Action presse-papiers inconnue : '{act}'"}
    except Exception as exc:
        return {"ok": False, "verified": False, "error": str(exc)}


def _timer_ring(label: str) -> None:
    print(f"\n[MINUTEUR TERMINÉ] {label} !", flush=True)
    if winsound is not None:
        try:
            for _ in range(3):
                winsound.Beep(880, 180)
                time.sleep(0.08)
                winsound.Beep(1175, 220)
                time.sleep(0.25)
        except Exception:
            pass
    with _TIMERS_LOCK:
        _ACTIVE_TIMERS.pop(label.lower(), None)


def timer_alarm(
    action: str = "set",
    seconds: int | None = None,
    minutes: float | None = None,
    label: str = "Minuteur Jarvis",
) -> dict[str, Any]:
    """Non-blocking background Windows timer (set, list, cancel)."""
    act = (action or "set").strip().lower()
    key = (label or "Minuteur Jarvis").strip().lower()

    if act == "list":
        now = time.monotonic()
        with _TIMERS_LOCK:
            items = [
                {
                    "label": info["label"],
                    "remaining_seconds": max(0, int(info["ends_at"] - now)),
                }
                for info in _ACTIVE_TIMERS.values()
            ]
        return {"ok": True, "verified": True, "timers": items, "count": len(items)}

    if act == "cancel":
        with _TIMERS_LOCK:
            if key in _ACTIVE_TIMERS:
                _ACTIVE_TIMERS[key]["timer"].cancel()
                removed = _ACTIVE_TIMERS.pop(key)
                return {"ok": True, "verified": True, "cancelled": removed["label"]}
            if len(_ACTIVE_TIMERS) == 1:
                only_k = next(iter(_ACTIVE_TIMERS))
                _ACTIVE_TIMERS[only_k]["timer"].cancel()
                removed = _ACTIVE_TIMERS.pop(only_k)
                return {"ok": True, "verified": True, "cancelled": removed["label"]}
        return {"ok": False, "verified": False, "error": f"Aucun minuteur actif trouvé pour '{label}'."}

    if act == "set":
        total_sec = 0.0
        if seconds is not None:
            total_sec += float(seconds)
        if minutes is not None:
            total_sec += float(minutes) * 60.0
        if total_sec <= 0 or total_sec > 86400:
            return {"ok": False, "verified": False, "error": "Durée invalide (indique seconds ou minutes > 0)."}
        with _TIMERS_LOCK:
            if key in _ACTIVE_TIMERS:
                _ACTIVE_TIMERS[key]["timer"].cancel()
            t = threading.Timer(total_sec, _timer_ring, args=(label,))
            t.daemon = True
            t.start()
            _ACTIVE_TIMERS[key] = {
                "label": label,
                "timer": t,
                "ends_at": time.monotonic() + total_sec,
            }
        return {
            "ok": True,
            "verified": True,
            "label": label,
            "duration_seconds": int(total_sec),
        }

    return {"ok": False, "verified": False, "error": f"Action minuteur inconnue : '{act}'"}


def quick_pc_action(action: str, region: str = "full") -> dict[str, Any]:
    """Instant native Windows quick actions (lock_screen, show_desktop, task_view, screenshot_to_desktop with region!)."""
    act = (action or "").strip().lower()
    if act == "lock_screen":
        if os.name != "nt":
            return {"ok": False, "verified": False, "error": "Windows uniquement."}
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return {"ok": ok, "verified": ok, "action": "lock_screen"}

    if act == "show_desktop":
        from tools.win32_input import send_chord

        send_chord([0x5B, ord("D")])
        return {"ok": True, "verified": True, "action": "show_desktop"}

    if act == "task_view":
        from tools.win32_input import send_chord

        send_chord([0x5B, 0x09])
        return {"ok": True, "verified": True, "action": "task_view"}

    if act == "screenshot_to_desktop":
        try:
            from tools.win32_input import RECT, _user32, get_foreground_window_info

            reg = (region or "full").strip().lower()
            desktop = Path.home() / "Desktop"
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = desktop / f"Capture_Jarvis_{reg}_{ts}.png"
            with mss.mss() as sct:
                idx = 1 if len(sct.monitors) > 1 else 0
                mon = dict(sct.monitors[idx])
                box = dict(mon)
                if reg == "active_window":
                    fg = get_foreground_window_info()
                    hwnd = int(fg.get("hwnd") or 0)
                    if hwnd:
                        r = RECT()
                        if _user32().GetWindowRect(hwnd, ctypes.byref(r)):
                            w, h = r.right - r.left, r.bottom - r.top
                            if w > 40 and h > 40:
                                box = {"left": r.left, "top": r.top, "width": w, "height": h}
                elif reg == "left_sidebar":
                    box["width"] = max(200, int(mon["width"] * 0.25))
                elif reg == "right_sidebar":
                    w = max(200, int(mon["width"] * 0.25))
                    box["left"] = mon["left"] + mon["width"] - w
                    box["width"] = w
                elif reg == "left_half":
                    box["width"] = mon["width"] // 2
                elif reg == "right_half":
                    w = mon["width"] // 2
                    box["left"] = mon["left"] + w
                    box["width"] = mon["width"] - w
                elif reg == "top_half":
                    box["height"] = mon["height"] // 2
                elif reg == "bottom_half":
                    h = mon["height"] // 2
                    box["top"] = mon["top"] + h
                    box["height"] = mon["height"] - h

                shot = sct.grab(box)
                img = PILImage.frombytes("RGB", shot.size, shot.rgb)
                img.save(str(out_path), format="PNG")
            return {
                "ok": True,
                "verified": out_path.is_file(),
                "region": reg,
                "size": f"{box['width']}x{box['height']}",
                "path": str(out_path),
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

    return {"ok": False, "verified": False, "error": f"Action rapide inconnue : '{act}'"}
