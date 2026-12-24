"""Native Windows Window Management, Phantom-Monitor Rescue, Smooth Scrolling & UIA Browser Tabs.

Guarantees:
- Automatic off-screen / phantom-monitor rescue whenever focusing, maximizing, or opening URLs!
- COM IUIAutomation6 browser tab listing & direct tab switching (Opera GX, Edge, Chrome, Brave) via
  Tab (50018) -> TabItem (50019) SelectionItemPattern.Select() — so background tabs can be displayed
  instantly by spoken name!
- Calibrated Win32 WHEEL_DELTA (120 units/notch) smooth scrolling centered on the target window.
- Pixel-perfect DWM window tiling (snap_left, snap_right, bring_to_primary).
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any
import urllib.parse

from rapidfuzz import fuzz

from file_navigator import SEARCH_SITES, normalize_text
from tools.ui_control import _UiaSession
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
    is_window_offscreen,
    rescue_window_to_primary_monitor,
    send_chord,
    send_mouse_click,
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
        wins = enumerate_windows(include_minimized=True)
        for w in wins:
            if needle in normalize_text(w["title"]) or needle in w["process"].lower():
                return w
        # Fuzzy fallback on window titles & process names (reusing single enumerate_windows call!)
        best: tuple[float, dict[str, Any]] | None = None
        for w in wins:
            sc = max(
                fuzz.partial_ratio(needle, normalize_text(w["title"])),
                fuzz.WRatio(needle, normalize_text(w["process"].replace(".exe", ""))),
            )
            if sc >= 78.0 and (best is None or sc > best[0]):
                best = (sc, w)
        return best[1] if best else None
    fg = get_foreground_window_info()
    return fg if fg.get("hwnd") else None


def _find_browser_window() -> dict[str, Any] | None:
    fg = get_foreground_window_info()
    if fg.get("process", "").lower() in BROWSER_PROCESSES:
        return fg
    for w in enumerate_windows(include_minimized=True):
        if w.get("process", "").lower() in BROWSER_PROCESSES:
            return w
    return None


def list_browser_tabs(hwnd: int | None = None) -> dict[str, Any]:
    """Enumerate all open tabs in the browser via COM IUIAutomation6 Tab (50018) -> TabItem (50019)."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "tabs": []}
    bwin = get_window_info(hwnd) if hwnd else _find_browser_window()
    if not bwin or not bwin.get("hwnd"):
        return {"ok": False, "verified": False, "error": "Aucun navigateur ouvert.", "tabs": []}
    target_hwnd = int(bwin["hwnd"])

    try:
        with _UiaSession() as sess:
            uia = sess.uia
            auto = sess.auto
            root = auto.ElementFromHandle(target_hwnd)
            if not root:
                return {"ok": False, "verified": False, "error": "Impossible d'inspecter le navigateur.", "tabs": []}

            cond_tabbar = auto.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, 50018)
            cond_tabitem = auto.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, 50019)

            cr = auto.CreateCacheRequest()
            for pid in (
                uia.UIA_NamePropertyId,
                uia.UIA_SelectionItemIsSelectedPropertyId,
            ):
                cr.AddProperty(pid)
            cr.TreeScope = uia.TreeScope_Element
            cr.AutomationElementMode = uia.AutomationElementMode_Full

            tabbar = root.FindFirst(uia.TreeScope_Subtree, cond_tabbar)
            scope_root = tabbar if tabbar else root
            arr = scope_root.FindAllBuildCache(uia.TreeScope_Subtree, cond_tabitem, cr)
            if not arr or arr.Length == 0:
                time.sleep(0.14)
                tabbar = root.FindFirst(uia.TreeScope_Subtree, cond_tabbar)
                scope_root = tabbar if tabbar else root
                arr = scope_root.FindAllBuildCache(uia.TreeScope_Subtree, cond_tabitem, cr)

            tabs: list[dict[str, Any]] = []
            if arr:
                for i in range(arr.Length):
                    el = arr.GetElement(i)
                    try:
                        title = (el.CachedName or "").replace("\xa0", " ").strip()
                        if not title:
                            continue
                        is_sel = False
                        try:
                            is_sel = bool(el.GetCachedPropertyValue(uia.UIA_SelectionItemIsSelectedPropertyId))
                        except Exception:
                            pass
                        tabs.append({"index": len(tabs) + 1, "title": title, "active": is_sel})
                    except Exception:
                        continue
            return {
                "ok": True,
                "verified": True,
                "browser": bwin.get("process", ""),
                "hwnd": target_hwnd,
                "off_screen": is_window_offscreen(target_hwnd),
                "count": len(tabs),
                "tabs": tabs,
            }
    except Exception as exc:
        return {"ok": False, "verified": False, "error": str(exc), "tabs": []}


def switch_browser_tab(query: str, hwnd: int | None = None) -> dict[str, Any]:
    """Fuzzy-find a background browser tab by title, select it via UIA SelectionItemPattern, and bring browser to primary screen."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows uniquement."}
    norm_q = normalize_text(query)
    if not norm_q:
        return {"ok": False, "verified": False, "error": "Nom d'onglet vide."}

    bwin = get_window_info(hwnd) if hwnd else _find_browser_window()
    if not bwin or not bwin.get("hwnd"):
        return {"ok": False, "verified": False, "error": "Aucun navigateur ouvert."}
    target_hwnd = int(bwin["hwnd"])

    # Bring browser onto primary monitor + foreground FIRST so tab selection is immediately visible!
    rescued = False
    if is_window_offscreen(target_hwnd):
        rescued = rescue_window_to_primary_monitor(target_hwnd, maximize=True)
    focused = focus_window_safe(target_hwnd, ensure_on_screen=True)

    tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
    try:
        with _UiaSession() as sess:
            uia = sess.uia
            auto = sess.auto
            root = auto.ElementFromHandle(target_hwnd)
            if not root:
                return {"ok": False, "verified": False, "error": "Impossible d'inspecter le navigateur."}

            cond_tabbar = auto.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, 50018)
            cond_tabitem = auto.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, 50019)
            cr = auto.CreateCacheRequest()
            cr.AddProperty(uia.UIA_NamePropertyId)
            cr.TreeScope = uia.TreeScope_Element
            cr.AutomationElementMode = uia.AutomationElementMode_Full

            tabbar = root.FindFirst(uia.TreeScope_Subtree, cond_tabbar)
            scope_root = tabbar if tabbar else root
            arr = scope_root.FindAllBuildCache(uia.TreeScope_Subtree, cond_tabitem, cr)
            if not arr or arr.Length == 0:
                return {"ok": False, "verified": False, "error": "Aucun onglet détecté dans le navigateur."}

            best: tuple[float, Any, str] | None = None
            all_titles: list[str] = []
            for i in range(arr.Length):
                el = arr.GetElement(i)
                title = (el.CachedName or "").replace("\xa0", " ").strip()
                if not title:
                    continue
                all_titles.append(title)
                norm_t = normalize_text(title)
                if norm_q in norm_t:
                    score = 96.0
                elif tokens and all(tok in norm_t for tok in tokens):
                    score = 90.0
                else:
                    score = max(
                        fuzz.token_set_ratio(norm_q, norm_t) * 0.90,
                        fuzz.partial_ratio(norm_q, norm_t) * 0.85,
                    )
                if score >= 62.0 and (best is None or score > best[0]):
                    best = (score, el, title)

            if best is None:
                return {
                    "ok": False,
                    "verified": False,
                    "error": f"Aucun onglet correspondant à '{query}'.",
                    "open_tabs": all_titles[:15],
                }

            score, el, chosen_title = best
            sel = sess.get_pattern(el, uia.UIA_SelectionItemPatternId)
            if sel is not None:
                sel.Select()
            else:
                leg = sess.get_pattern(el, uia.UIA_LegacyIAccessiblePatternId)
                if leg is not None:
                    leg.DoDefaultAction()
                else:
                    return {"ok": False, "verified": False, "error": "Pattern de sélection indisponible sur cet onglet."}
            time.sleep(0.15)
            after_fg = get_foreground_window_info()
            return {
                "ok": True,
                "verified": bool(focused or after_fg.get("hwnd") == target_hwnd),
                "browser": bwin.get("process", ""),
                "tab_selected": chosen_title,
                "score": round(score, 1),
                "rescued_to_primary_monitor": rescued,
                "active_window": after_fg,
            }
    except Exception as exc:
        return {"ok": False, "verified": False, "error": str(exc)}


def window_action(
    action: str,
    title_substring: str | None = None,
    hwnd: int | None = None,
    monitor: str | int | None = None,
) -> dict[str, Any]:
    """Verified Win32 multi-monitor window control with off-screen rescue & background-tab fallback."""
    act = (action or "focus").strip().lower()
    win = _find_window(title_substring=title_substring, hwnd=hwnd)

    # Smart fallback: if user asks to focus/show/snap a page or doc that is in a BACKGROUND BROWSER TAB!
    if (not win or not win.get("hwnd")) and title_substring and act in (
        "focus",
        "bring_to_primary",
        "maximize",
        "move_to_monitor",
        "snap_left",
        "snap_right",
        "snap_top",
        "snap_bottom",
        "center",
    ):
        tab_res = switch_browser_tab(title_substring)
        if tab_res.get("ok"):
            if act in ("move_to_monitor", "snap_left", "snap_right", "snap_top", "snap_bottom", "center"):
                bwin = _find_browser_window()
                if bwin and bwin.get("hwnd"):
                    snap_res = snap_window(int(bwin["hwnd"]), act, monitor=monitor)
                    snap_res["tab_selected"] = tab_res.get("tab_selected")
                    return snap_res
            return tab_res
        return {
            "ok": False,
            "verified": False,
            "error": f"Aucune fenêtre ni onglet navigateur trouvé pour '{title_substring}'.",
        }

    if not win or not win.get("hwnd"):
        return {
            "ok": False,
            "verified": False,
            "error": f"Fenêtre introuvable : '{title_substring or hwnd}'.",
        }

    target_hwnd = int(win["hwnd"])
    u32 = ctypes.windll.user32

    if act == "bring_to_primary":
        rescued = rescue_window_to_primary_monitor(target_hwnd, maximize=False)
        focused = focus_window_safe(target_hwnd, ensure_on_screen=True)
        return {
            "ok": bool(rescued or focused),
            "verified": bool(focused),
            "action": act,
            "hwnd": target_hwnd,
            "title": win.get("title", ""),
            "active_window": get_foreground_window_info(),
        }

    if act in ("move_to_monitor", "snap_left", "snap_right", "snap_top", "snap_bottom", "center"):
        focus_window_safe(target_hwnd, ensure_on_screen=(monitor is None))
        res = snap_window(target_hwnd, act, monitor=monitor)
        res["title"] = win.get("title", "")
        return res

    if act == "focus":
        was_off = is_window_offscreen(target_hwnd)
        if was_off:
            rescue_window_to_primary_monitor(target_hwnd, maximize=False)
        focused = focus_window_safe(target_hwnd, ensure_on_screen=True)
        actual = get_foreground_window_info()
        verified = focused or actual.get("hwnd") == target_hwnd
        return {
            "ok": verified,
            "verified": verified,
            "action": act,
            "hwnd": target_hwnd,
            "title": win.get("title", ""),
            "rescued_to_primary_monitor": was_off,
            "active_window": actual,
            "error": None if verified else "Windows n'a pas mis la fenêtre au premier plan.",
        }

    if act == "minimize":
        u32.ShowWindow(target_hwnd, SW_MINIMIZE)
        time.sleep(0.12)
        verified = bool(u32.IsIconic(target_hwnd))
        return {"ok": True, "verified": verified, "action": act, "hwnd": target_hwnd, "title": win.get("title", "")}

    if act == "maximize":
        was_off = is_window_offscreen(target_hwnd)
        if was_off:
            rescue_window_to_primary_monitor(target_hwnd, maximize=True)
        focus_window_safe(target_hwnd, ensure_on_screen=True)
        u32.ShowWindow(target_hwnd, SW_MAXIMIZE)
        time.sleep(0.12)
        verified = bool(u32.IsZoomed(target_hwnd))
        return {
            "ok": True,
            "verified": verified,
            "action": act,
            "hwnd": target_hwnd,
            "title": win.get("title", ""),
            "rescued_to_primary_monitor": was_off,
        }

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
    focus_window_safe(hwnd, ensure_on_screen=True)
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

    time.sleep(0.11)
    after_thumb = capture_window_thumbnail_gray(hwnd)
    delta_pct = compute_delta_pct(before_thumb, after_thumb)

    method = "wheel" if dir_norm in ("down", "up") else "key"
    if delta_pct < 0.15 and dir_norm in ("down", "up", "page_down", "page_up"):
        # If focus was trapped in browser URL bar/toolbar, click safe left margin inside client pane then retry!
        if center:
            safe_x = max(20, center[0] - 260)
            send_mouse_click(safe_x, center[1], button="left", clicks=1)
            time.sleep(0.04)
        if dir_norm in ("down", "up"):
            notches = SCROLL_NOTCHES.get(amt_norm, 6) * reps
            total_delta = (-notches if dir_norm == "down" else notches) * WHEEL_DELTA
            send_wheel_smooth(total_delta, steps=min(10, max(4, notches)), stop_event=stop_event)
            time.sleep(0.10)
            after_thumb = capture_window_thumbnail_gray(hwnd)
            delta_pct = compute_delta_pct(before_thumb, after_thumb)
            if delta_pct >= 0.15:
                method = "focus_click_wheel"
        if delta_pct < 0.15:
            send_vk(VK_NEXT if dir_norm in ("down", "page_down") else VK_PRIOR, count=reps if "page" in dir_norm else 1)
            time.sleep(0.12)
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


def _bring_browser_visible() -> tuple[bool, bool, dict[str, Any]]:
    """Wait briefly for browser after URL launch, rescue from off-screen monitor, and force foreground."""
    deadline = time.monotonic() + 1.4
    bwin = None
    while time.monotonic() < deadline:
        bwin = _find_browser_window()
        if bwin and bwin.get("hwnd"):
            break
        time.sleep(0.1)
    if not bwin or not bwin.get("hwnd"):
        return False, False, get_foreground_window_info()

    hwnd = int(bwin["hwnd"])
    rescued = False
    if is_window_offscreen(hwnd):
        rescued = rescue_window_to_primary_monitor(hwnd, maximize=True)
    focused = focus_window_safe(hwnd, ensure_on_screen=True)
    return focused, rescued, get_foreground_window_info()


def browser_action(
    action: str,
    url: str | None = None,
    query: str | None = None,
    site: str | None = None,
) -> dict[str, Any]:
    """Native browser control (open_url, search, list_tabs, switch_tab, tab nav) with automatic foreground + off-screen rescue."""
    act = (action or "").strip().lower()

    if act == "list_tabs":
        return list_browser_tabs()

    if act == "switch_tab":
        if not query or not query.strip():
            return {"ok": False, "verified": False, "error": "Le paramètre 'query' (titre de l'onglet) est requis pour switch_tab."}
        return switch_browser_tab(query)

    if act == "search":
        if not query or not query.strip():
            return {"ok": False, "verified": False, "error": "Le paramètre 'query' est requis pour search."}
        encoded = urllib.parse.quote_plus(query.strip())
        site_key = normalize_text(site or "google")
        template = SEARCH_SITES.get(site_key, SEARCH_SITES["google"])
        target_url = template.format(q=encoded)
        try:
            os.startfile(target_url)  # type: ignore[attr-defined]
            time.sleep(0.10)
            focused, rescued, fg = _bring_browser_visible()
            return {
                "ok": True,
                "verified": bool(focused),
                "action": "search",
                "site": site_key,
                "url": target_url,
                "rescued_to_primary_monitor": rescued,
                "active_window": fg,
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
            time.sleep(0.10)
            focused, rescued, fg = _bring_browser_visible()
            return {
                "ok": True,
                "verified": bool(focused),
                "action": "open_url",
                "url": clean_url,
                "rescued_to_primary_monitor": rescued,
                "active_window": fg,
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

    browser_win = _find_browser_window()
    if not browser_win or not browser_win.get("hwnd"):
        return {
            "ok": False,
            "verified": False,
            "error": "Aucun navigateur ouvert (Opera GX, Edge, Chrome, Firefox).",
        }

    hwnd = int(browser_win["hwnd"])
    if act == "get_current_tab":
        return {
            "ok": True,
            "verified": True,
            "browser": browser_win.get("process", ""),
            "tab_title": browser_win.get("title", ""),
            "off_screen": is_window_offscreen(hwnd),
            "hwnd": hwnd,
        }

    if not focus_window_safe(hwnd, ensure_on_screen=True):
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

    # Poll for title change every 40ms (up to 200ms) and skip thumb_after if title already changed!
    title_after = title_before
    for _ in range(5):
        time.sleep(0.04)
        title_after = get_window_info(hwnd).get("title", "") if ctypes.windll.user32.IsWindow(hwnd) else ""
        if title_after != title_before:
            break
    tab_changed = title_after != title_before
    delta = 0.0
    if not tab_changed:
        thumb_after = capture_window_thumbnail_gray(hwnd)
        delta = compute_delta_pct(thumb_before, thumb_after)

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
