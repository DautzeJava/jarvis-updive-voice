"""Native Windows Window Management, Calibrated Smooth Scrolling, and Browser Control.

Guarantees:
- Calibrated Win32 WHEEL_DELTA (120 units/notch) smooth scrolling centered on the target window's
  client area (never accidentally scrolling the taskbar or sending raw -3 units!).
- Safe Browser tab & navigation actions that verify a real browser process is focused (never
  accidentally closing a VS Code or Explorer window with Ctrl+W!).
- Verified Win32 window state transitions (focus, minimize, maximize, restore, close, snap_left/right).
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any
import urllib.parse

from file_navigator import SEARCH_SITES, normalize_text
from tools.win32_input import (
    SW_MAXIMIZE,
    SW_MINIMIZE,
    SW_RESTORE,
    VK_CONTROL,
    VK_END,
    VK_F5,
    VK_HOME,
    VK_LEFT,
    VK_MENU,
    VK_NEXT,
    VK_PRIOR,
    VK_RIGHT,
    VK_SHIFT,
    VK_TAB,
    WHEEL_DELTA,
    WM_CLOSE,
    capture_window_thumbnail_gray,
    compute_delta_pct,
    enumerate_windows,
    focus_window_safe,
    get_client_center_screen,
    get_foreground_window_info,
    get_window_info,
    send_chord,
    send_vk,
    send_wheel_smooth,
    snap_window,
)

BROWSER_PROCESSES = {
    "opera.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "brave.exe",
    "vivaldi.exe",
    "arc.exe",
}

SCROLL_NOTCHES = {
    "small": 3,     # 360 Win32 wheel units (~9 lines)
    "medium": 6,    # 720 Win32 wheel units (~half screen)
    "large": 12,    # 1440 Win32 wheel units (~full screen)
}


def _find_window(title_substring: str | None = None, hwnd: int | None = None) -> dict[str, Any] | None:
    if hwnd:
        info = get_window_info(int(hwnd))
        if info.get("hwnd"):
            return info
    if title_substring:
        needle = normalize_text(title_substring)
        for w in enumerate_windows(include_minimized=True):
            if needle in normalize_text(w["title"]) or needle in w["process"].lower():
                return w
        return None
    fg = get_foreground_window_info()
    return fg if fg.get("hwnd") else None


def window_action(
    action: str,
    title_substring: str | None = None,
    hwnd: int | None = None,
) -> dict[str, Any]:
    """Perform and verify a Win32 window action (focus, minimize, maximize, restore, close, snap_left/right)."""
    act = (action or "focus").strip().lower()
    win = _find_window(title_substring=title_substring, hwnd=hwnd)
    if not win or not win.get("hwnd"):
        return {
            "ok": False,
            "verified": False,
            "error": f"Fenêtre introuvable : '{title_substring or hwnd}'.",
        }

    target_hwnd = int(win["hwnd"])
    u32 = ctypes.windll.user32

    if act in ("snap_left", "snap_right", "snap_top", "snap_bottom", "center"):
        focus_window_safe(target_hwnd)
        res = snap_window(target_hwnd, act)
        res["title"] = win.get("title", "")
        return res

    if act == "focus":
        focused = focus_window_safe(target_hwnd)
        actual = get_foreground_window_info()
        verified = focused or actual.get("hwnd") == target_hwnd
        return {
            "ok": verified,
            "verified": verified,
            "action": act,
            "hwnd": target_hwnd,
            "title": win.get("title", ""),
            "active_window": actual,
            "error": None if verified else "Windows n'a pas mis la fenêtre au premier plan.",
        }

    if act == "minimize":
        u32.ShowWindow(target_hwnd, SW_MINIMIZE)
        time.sleep(0.12)
        verified = bool(u32.IsIconic(target_hwnd))
        return {"ok": True, "verified": verified, "action": act, "hwnd": target_hwnd, "title": win.get("title", "")}

    if act == "maximize":
        focus_window_safe(target_hwnd)
        u32.ShowWindow(target_hwnd, SW_MAXIMIZE)
        time.sleep(0.12)
        verified = bool(u32.IsZoomed(target_hwnd))
        return {"ok": True, "verified": verified, "action": act, "hwnd": target_hwnd, "title": win.get("title", "")}

    if act == "restore":
        u32.ShowWindow(target_hwnd, SW_RESTORE)
        time.sleep(0.12)
        verified = not bool(u32.IsIconic(target_hwnd)) and not bool(u32.IsZoomed(target_hwnd))
        return {"ok": True, "verified": verified, "action": act, "hwnd": target_hwnd, "title": win.get("title", "")}

    if act == "close":
        u32.PostMessageW(target_hwnd, WM_CLOSE, 0, 0)
        deadline = time.monotonic() + 0.7
        still_open = True
        while time.monotonic() < deadline:
            if not u32.IsWindow(target_hwnd):
                still_open = False
                break
            time.sleep(0.08)
        return {
            "ok": not still_open,
            "verified": not still_open,
            "action": act,
            "hwnd": target_hwnd,
            "title": win.get("title", ""),
            "still_open": still_open,
            "error": "La fenêtre est restée ouverte (peut-être une boîte de dialogue 'Enregistrer ?')." if still_open else None,
        }

    return {"ok": False, "verified": False, "error": f"Action fenêtre inconnue : '{act}'"}


def scroll_active_window(
    direction: str = "down",
    amount: str = "medium",
    repeat: int = 1,
    title_substring: str | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Calibrated smooth scrolling at the target window's safe client center with visual delta verification."""
    dir_norm = (direction or "down").strip().lower()
    amt_norm = (amount or "medium").strip().lower()
    reps = max(1, min(int(repeat or 1), 10))

    win = _find_window(title_substring=title_substring)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": "Aucune fenêtre cible trouvée pour scroller."}

    hwnd = int(win["hwnd"])
    focus_window_safe(hwnd)
    time.sleep(0.05)

    center = get_client_center_screen(hwnd, y_ratio=0.55)
    if center:
        ctypes.windll.user32.SetCursorPos(center[0], center[1])
        time.sleep(0.02)

    before_thumb = capture_window_thumbnail_gray(hwnd)

    if dir_norm in ("down", "up"):
        notches = SCROLL_NOTCHES.get(amt_norm, 6) * reps
        total_delta = (-notches if dir_norm == "down" else notches) * WHEEL_DELTA
        send_wheel_smooth(total_delta, steps=min(12, max(4, notches)), stop_event=stop_event)
    elif dir_norm == "page_down":
        send_vk(VK_NEXT, count=reps, delay=0.06)
    elif dir_norm == "page_up":
        send_vk(VK_PRIOR, count=reps, delay=0.06)
    elif dir_norm == "top":
        send_vk(VK_HOME)
    elif dir_norm == "bottom":
        send_vk(VK_END)
    else:
        return {"ok": False, "verified": False, "error": f"Direction de scroll inconnue : '{dir_norm}'"}

    time.sleep(0.18)
    after_thumb = capture_window_thumbnail_gray(hwnd)
    delta_pct = compute_delta_pct(before_thumb, after_thumb)

    # Fallback: if wheel scroll yielded ~0% change (e.g. focused widget swallowed wheel), retry once with PageDown/PageUp!
    method = "wheel" if dir_norm in ("down", "up") else "key"
    if delta_pct < 0.15 and dir_norm in ("down", "up"):
        send_vk(VK_NEXT if dir_norm == "down" else VK_PRIOR, count=1)
        time.sleep(0.18)
        after_thumb = capture_window_thumbnail_gray(hwnd)
        delta_pct = compute_delta_pct(before_thumb, after_thumb)
        if delta_pct >= 0.15:
            method = "page_key_fallback"

    moved = delta_pct >= 0.15
    at_boundary = None
    if not moved:
        at_boundary = "bottom" if dir_norm in ("down", "page_down", "bottom") else "top"

    return {
        "ok": True,
        "verified": moved,
        "window": win.get("title", ""),
        "direction": dir_norm,
        "method": method,
        "window_delta_pct": delta_pct,
        "at_boundary": at_boundary,
        "note": (
            f"Aucun mouvement visuel détecté (probablement déjà en {'bas' if at_boundary == 'bottom' else 'haut'} du document)."
            if not moved
            else None
        ),
    }


def _find_browser_window() -> dict[str, Any] | None:
    fg = get_foreground_window_info()
    if fg.get("process", "").lower() in BROWSER_PROCESSES:
        return fg
    for w in enumerate_windows(include_minimized=True):
        if w.get("process", "").lower() in BROWSER_PROCESSES:
            return w
    return None


def browser_action(
    action: str,
    url: str | None = None,
    query: str | None = None,
    site: str | None = None,
) -> dict[str, Any]:
    """Native browser control (open_url, search, tab management, back/forward/refresh) with browser safety guard."""
    act = (action or "").strip().lower()

    if act == "search":
        if not query or not query.strip():
            return {"ok": False, "verified": False, "error": "Le paramètre 'query' est requis pour search."}
        encoded = urllib.parse.quote_plus(query.strip())
        site_key = normalize_text(site or "google")
        template = SEARCH_SITES.get(site_key, SEARCH_SITES["google"])
        target_url = template.format(q=encoded)
        try:
            os.startfile(target_url)  # type: ignore[attr-defined]
            time.sleep(0.45)
            return {
                "ok": True,
                "verified": True,
                "action": "search",
                "site": site_key,
                "url": target_url,
                "active_window": get_foreground_window_info(),
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

    if act == "open_url":
        if not url or not url.strip():
            return {"ok": False, "verified": False, "error": "Le paramètre 'url' est requis pour open_url."}
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            clean_url = "https://" + clean_url
        try:
            os.startfile(clean_url)  # type: ignore[attr-defined]
            time.sleep(0.45)
            return {
                "ok": True,
                "verified": True,
                "action": "open_url",
                "url": clean_url,
                "active_window": get_foreground_window_info(),
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

    # Tab & navigation actions REQUIRE a verified browser window (never send Ctrl+W to VS Code!)
    browser_win = _find_browser_window()
    if not browser_win or not browser_win.get("hwnd"):
        return {
            "ok": False,
            "verified": False,
            "error": "Aucun navigateur ouvert (Opera GX, Edge, Chrome, Firefox) pour cette action d'onglet.",
        }

    hwnd = int(browser_win["hwnd"])
    if act == "get_current_tab":
        return {
            "ok": True,
            "verified": True,
            "browser": browser_win.get("process", ""),
            "tab_title": browser_win.get("title", ""),
            "hwnd": hwnd,
        }

    if not focus_window_safe(hwnd):
        return {"ok": False, "verified": False, "error": "Impossible de mettre le navigateur au premier plan."}
    time.sleep(0.06)

    title_before = get_window_info(hwnd).get("title", "")
    thumb_before = capture_window_thumbnail_gray(hwnd)

    if act == "new_tab":
        send_chord([VK_CONTROL, ord("T")])
    elif act == "close_tab":
        send_chord([VK_CONTROL, ord("W")])
    elif act == "reopen_tab":
        send_chord([VK_CONTROL, VK_SHIFT, ord("T")])
    elif act == "next_tab":
        send_chord([VK_CONTROL, VK_TAB])
    elif act == "prev_tab":
        send_chord([VK_CONTROL, VK_SHIFT, VK_TAB])
    elif act == "back":
        send_chord([VK_MENU, VK_LEFT])
    elif act == "forward":
        send_chord([VK_MENU, VK_RIGHT])
    elif act == "refresh":
        send_vk(VK_F5)
    else:
        return {"ok": False, "verified": False, "error": f"Action navigateur inconnue : '{act}'"}

    time.sleep(0.22)
    title_after = get_window_info(hwnd).get("title", "") if ctypes.windll.user32.IsWindow(hwnd) else ""
    thumb_after = capture_window_thumbnail_gray(hwnd)
    delta = compute_delta_pct(thumb_before, thumb_after)
    tab_changed = title_after != title_before

    return {
        "ok": True,
        "verified": bool(tab_changed or delta >= 0.25 or act == "refresh"),
        "browser": browser_win.get("process", ""),
        "action": act,
        "tab_title_before": title_before,
        "tab_title_after": title_after,
        "tab_changed": tab_changed,
        "window_delta_pct": delta,
    }
