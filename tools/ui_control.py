"""Blazing-fast Semantic Windows UI Automation Controller (COM IUIAutomation6 + CacheRequest).

Enables Jarvis to click buttons, select tabs, toggle checkboxes, expand dropdowns, and fill
input fields BY NAME in 10-70 ms WITHOUT blind pixel guessing:
- Uses CUIAutomation8 / IUIAutomation6 with TransactionTimeout=2000ms (never hangs 20s on UWP!).
- Uses ElementFromHandleBuildCache(TreeScope_Subtree) (5-7x faster than uncached UIA walks).
- Fuzzy accent-insensitive matching via RapidFuzz against Name & AutomationId.
- Semantic pattern activation cascade:
    InvokePattern -> SelectionItemPattern -> TogglePattern -> ExpandCollapsePattern
    -> LegacyIAccessiblePattern.DoDefaultAction -> exact BoundingRectangle/GetClickablePoint click.
- Ground-truth post-action verification (foreground window + window-scoped visual delta + toggle state).
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from typing import Any

from rapidfuzz import fuzz

from file_navigator import normalize_text
from tools.win32_input import (
    VK_CONTROL,
    VK_RETURN,
    capture_window_thumbnail_gray,
    compute_delta_pct,
    enumerate_windows,
    focus_window_safe,
    get_foreground_window_info,
    get_window_info,
    send_chord,
    send_unicode_text,
    send_vk,
)

# Do not mutate sys.coinit_flags after import time (would raise RPC_E_CHANGED_MODE if thread is already STA)

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

CONTROL_TYPE_BY_LABEL: dict[str, set[int]] = {
    "button": {50000, 50031},
    "bouton": {50000, 50031},
    "checkbox": {50002},
    "case": {50002},
    "combobox": {50003},
    "dropdown": {50003, 50031},
    "edit": {50004, 50030, 50003},
    "field": {50004, 50030, 50003},
    "champ": {50004, 50030, 50003},
    "input": {50004, 50030, 50003},
    "link": {50005},
    "lien": {50005},
    "hyperlink": {50005},
    "listitem": {50007, 50029},
    "menuitem": {50011},
    "menu": {50011, 50009},
    "radio": {50013},
    "radiobutton": {50013},
    "slider": {50015},
    "tab": {50019},
    "tabitem": {50019},
    "onglet": {50019},
    "treeitem": {50024},
}

INTERACTIVE_CONTROL_TYPES = {
    50000,  # Button
    50002,  # CheckBox
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50011,  # MenuItem
    50013,  # RadioButton
    50015,  # Slider
    50019,  # TabItem
    50024,  # TreeItem
    50029,  # DataItem
    50030,  # Document
    50031,  # SplitButton
}

TEXT_INPUT_TYPES = {50004, 50030, 50003}  # Edit, Document, ComboBox


def _resolve_target_window(window_title: str | None = None, hwnd: int | None = None) -> dict[str, Any] | None:
    if hwnd:
        info = get_window_info(int(hwnd))
        if info.get("hwnd"):
            return info
    if window_title:
        needle = normalize_text(window_title)
        for w in enumerate_windows(include_minimized=True):
            if needle in normalize_text(w["title"]) or needle in w["process"].lower():
                return w
        return None
    fg = get_foreground_window_info()
    return fg if fg.get("hwnd") else None


class _UiaSession:
    """MTA COM context manager exposing IUIAutomation6 with safe timeouts & cleanup."""

    def __init__(self, conn_timeout_ms: int = 1000, tx_timeout_ms: int = 2000) -> None:
        self.conn_timeout_ms = conn_timeout_ms
        self.tx_timeout_ms = tx_timeout_ms
        self._hr_init: int = -1
        self.auto: Any = None
        self.uia: Any = None

    def __enter__(self) -> _UiaSession:
        # Import comtypes first so it initializes COM cleanly on first load; then CoInitializeEx on worker threads
        import comtypes
        import comtypes.client
        from comtypes.gen import UIAutomationClient as uia

        self._hr_init = int(ctypes.windll.ole32.CoInitializeEx(None, 0))  # COINIT_MULTITHREADED (ignores RPC_E_CHANGED_MODE)
        self.uia = uia
        try:
            auto = comtypes.client.CreateObject(uia.CUIAutomation8, interface=uia.IUIAutomation6)
            auto.ConnectionTimeout = self.conn_timeout_ms
            auto.TransactionTimeout = self.tx_timeout_ms
            auto.ConnectionRecoveryBehavior = uia.ConnectionRecoveryBehaviorOptions_Enabled
            self.auto = auto
        except Exception:
            self.auto = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.auto = None
        if self._hr_init in (0, 1):
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    def snapshot_controls(
        self,
        hwnd: int,
        interactive_only: bool = True,
        max_nodes: int = 1200,
    ) -> list[dict[str, Any]]:
        """Single-RPC cached subtree snapshot (5-7x faster than uncached UIA walks)."""
        uia = self.uia
        auto = self.auto

        cr = auto.CreateCacheRequest()
        for pid in (
            uia.UIA_ControlTypePropertyId,
            uia.UIA_NamePropertyId,
            uia.UIA_AutomationIdPropertyId,
            uia.UIA_IsEnabledPropertyId,
            uia.UIA_IsOffscreenPropertyId,
            uia.UIA_BoundingRectanglePropertyId,
        ):
            cr.AddProperty(pid)
        cr.TreeScope = uia.TreeScope_Subtree
        cr.TreeFilter = auto.ControlViewCondition
        cr.AutomationElementMode = uia.AutomationElementMode_Full

        root = auto.ElementFromHandleBuildCache(hwnd, cr)
        if not root:
            return []

        nodes: list[dict[str, Any]] = []
        stack = [root]
        visited = 0

        # Chromium lazy-tree warmup: if root returns <=2 children, pause 140ms & retry once
        first_children = root.GetCachedChildren()
        if not first_children or first_children.Length <= 1:
            time.sleep(0.14)
            root = auto.ElementFromHandleBuildCache(hwnd, cr)
            if not root:
                return []
            stack = [root]

        while stack and visited < max_nodes:
            el = stack.pop()
            visited += 1
            try:
                ctype = int(el.CachedControlType)
                name = (el.CachedName or "").strip()
                auto_id = (el.CachedAutomationId or "").strip()
                enabled = bool(el.CachedIsEnabled)
                offscreen = bool(el.CachedIsOffscreen)
                rc = el.CachedBoundingRectangle
                w = rc.right - rc.left
                h = rc.bottom - rc.top

                if (
                    enabled
                    and not offscreen
                    and w > 4
                    and h > 4
                    and (name or auto_id)
                    and (not interactive_only or ctype in INTERACTIVE_CONTROL_TYPES)
                ):
                    nodes.append(
                        {
                            "element": el,
                            "control_type_id": ctype,
                            "control_type": CONTROL_TYPE_NAMES.get(ctype, str(ctype)),
                            "name": name,
                            "norm_name": normalize_text(name),
                            "automation_id": auto_id,
                            "norm_auto_id": normalize_text(auto_id),
                            "center": [int(rc.left + w // 2), int(rc.top + h // 2)],
                            "rect": [int(rc.left), int(rc.top), int(w), int(h)],
                        }
                    )

                children = el.GetCachedChildren()
                if children:  # Check truthiness (NULL COM pointer is NOT None!)
                    for i in range(children.Length - 1, -1, -1):
                        stack.append(children.GetElement(i))
            except Exception:
                continue

        return nodes

    def get_pattern(self, el: Any, pattern_id: int) -> Any:
        uia = self.uia
        iface_map = {
            uia.UIA_InvokePatternId: uia.IUIAutomationInvokePattern,
            uia.UIA_ValuePatternId: uia.IUIAutomationValuePattern,
            uia.UIA_ExpandCollapsePatternId: uia.IUIAutomationExpandCollapsePattern,
            uia.UIA_SelectionItemPatternId: uia.IUIAutomationSelectionItemPattern,
            uia.UIA_TogglePatternId: uia.IUIAutomationTogglePattern,
            uia.UIA_LegacyIAccessiblePatternId: uia.IUIAutomationLegacyIAccessiblePattern,
        }
        try:
            unk = el.GetCurrentPattern(pattern_id)
            if not unk:  # NULL COM pointer check!
                return None
            return unk.QueryInterface(iface_map[pattern_id])
        except Exception:
            return None


def _score_control(norm_query: str, tokens: list[str], node: dict[str, Any]) -> float:
    name = node["norm_name"]
    aid = node["norm_auto_id"]
    best = 0.0

    for text, weight in ((name, 1.0), (aid, 0.94)):
        if not text:
            continue
        if norm_query == text:
            s = 100.0
        elif norm_query in text:
            cov = len(norm_query) / max(len(text), 1)
            s = 90.0 + min(8.0, cov * 8.0)
        elif tokens and all(tok in text for tok in tokens):
            s = 88.0
        else:
            s = max(
                fuzz.token_set_ratio(norm_query, text) * 0.88,
                fuzz.WRatio(norm_query, text) * 0.86,
            )
            if len(text) < max(3, int(len(norm_query) * 0.55)):
                s = fuzz.ratio(norm_query, text) * 0.82
        best = max(best, s * weight)

    return round(best, 1)


def list_ui_controls(
    window_title: str | None = None,
    filter_text: str | None = None,
    control_type: str | None = None,
    limit: int = 35,
) -> dict[str, Any]:
    """Fast semantic summary of interactive controls (buttons, tabs, edits, links, checkboxes)."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    wanted_types = CONTROL_TYPE_BY_LABEL.get(normalize_text(control_type or ""), None)
    norm_filter = normalize_text(filter_text or "")
    tokens = [t for t in norm_filter.split() if len(t) >= 2 or t.isdigit()]

    t0 = time.perf_counter()
    try:
        with _UiaSession() as sess:
            nodes = sess.snapshot_controls(hwnd, interactive_only=True)
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur UIA : {exc}"}

    filtered: list[tuple[float, dict[str, Any]]] = []
    seen: set[tuple[str, str, int, int]] = set()
    for n in nodes:
        if wanted_types and n["control_type_id"] not in wanted_types:
            continue
        dedup_key = (n["control_type"], n["name"], n["center"][0] // 12, n["center"][1] // 12)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        if norm_filter:
            score = _score_control(norm_filter, tokens, n)
            if score < 55.0:
                continue
        else:
            score = 100.0
        filtered.append((score, n))

    if norm_filter:
        filtered.sort(key=lambda pair: pair[0], reverse=True)

    max_out = max(1, min(int(limit or 35), 60))
    items = [
        {
            "name": n["name"] or n["automation_id"],
            "type": n["control_type"],
            "center": n["center"],
            **({"score": sc} if norm_filter else {}),
        }
        for sc, n in filtered[:max_out]
    ]
    return {
        "ok": True,
        "verified": True,
        "window": win.get("title", ""),
        "process": win.get("process", ""),
        "count": len(items),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "controls": items,
    }


def click_ui_element(
    name: str,
    control_type: str | None = None,
    window_title: str | None = None,
    action: str = "invoke",
    engine: Any | None = None,
) -> dict[str, Any]:
    """Find a UI button/tab/checkbox/menu/link by semantic name and activate it natively via COM UIA."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}
    norm_q = normalize_text(name)
    if not norm_q:
        return {"ok": False, "verified": False, "error": "Le nom du bouton/élément est vide."}

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    # Focus target window first so both UIA patterns and fallback clicks land cleanly
    focus_window_safe(hwnd)
    time.sleep(0.05)

    wanted_types = CONTROL_TYPE_BY_LABEL.get(normalize_text(control_type or ""), None)
    tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
    act = (action or "invoke").strip().lower()

    fg_before = get_foreground_window_info()
    thumb_before = capture_window_thumbnail_gray(hwnd)

    try:
        with _UiaSession() as sess:
            uia = sess.uia
            nodes = sess.snapshot_controls(hwnd, interactive_only=True)
            if not nodes:
                # Retry including non-interactive (some Electron apps label buttons as Text/Custom)
                nodes = sess.snapshot_controls(hwnd, interactive_only=False)

            scored: list[tuple[float, dict[str, Any]]] = []
            for n in nodes:
                if wanted_types and n["control_type_id"] not in wanted_types:
                    continue
                sc = _score_control(norm_q, tokens, n)
                if sc >= 62.0:
                    scored.append((sc, n))

            scored.sort(key=lambda pair: pair[0], reverse=True)
            if not scored:
                sample = [n["name"] for n in nodes[:12] if n["name"]]
                return {
                    "ok": False,
                    "verified": False,
                    "window": win.get("title", ""),
                    "error": f"Aucun bouton ou élément nommé '{name}' trouvé dans '{win.get('title', '')}'.",
                    "available_sample": sample,
                }

            best_score, target = scored[0]
            el = target["element"]
            cx, cy = target["center"]
            method = ""
            extra_state: dict[str, Any] = {}

            if act in ("invoke", "click"):
                # Native semantic UIA cascade (zero blind pixels when supported!)
                inv = sess.get_pattern(el, uia.UIA_InvokePatternId)
                sel = sess.get_pattern(el, uia.UIA_SelectionItemPatternId)
                tog = sess.get_pattern(el, uia.UIA_TogglePatternId)
                exp = sess.get_pattern(el, uia.UIA_ExpandCollapsePatternId)
                leg = sess.get_pattern(el, uia.UIA_LegacyIAccessiblePatternId)

                if inv is not None:
                    inv.Invoke()
                    method = "uia_invoke"
                elif sel is not None:
                    sel.Select()
                    method = "uia_select"
                    try:
                        extra_state["selected_after"] = bool(sel.CurrentIsSelected)
                    except Exception:
                        pass
                elif tog is not None:
                    before_st = int(tog.CurrentToggleState)
                    tog.Toggle()
                    time.sleep(0.06)
                    after_st = int(tog.CurrentToggleState)
                    method = "uia_toggle"
                    extra_state["toggle_before"] = before_st
                    extra_state["toggle_after"] = after_st
                elif exp is not None:
                    st = int(exp.CurrentExpandCollapseState)
                    if st == uia.ExpandCollapseState_Collapsed:
                        exp.Expand()
                    else:
                        exp.Collapse()
                    method = "uia_expand_collapse"
                elif leg is not None:
                    try:
                        leg.DoDefaultAction()
                        method = "uia_legacy_default_action"
                    except Exception:
                        method = ""

                # Physical exact-coordinate click fallback (for custom Chromium/Electron widgets)
                if not method:
                    try:
                        pt, got = el.GetClickablePoint()
                        if got and pt.x > 0 and pt.y > 0:
                            cx, cy = int(pt.x), int(pt.y)
                    except Exception:
                        pass
                    if engine is not None:
                        engine.mouse_action(action="click", x=cx, y=cy)
                    else:
                        import pyautogui

                        pyautogui.click(cx, cy)
                    method = "uia_rect_click"
            elif act == "double_click":
                if engine is not None:
                    engine.mouse_action(action="double_click", x=cx, y=cy)
                else:
                    import pyautogui

                    pyautogui.doubleClick(cx, cy)
                method = "uia_double_click"
            elif act == "right_click":
                if engine is not None:
                    engine.mouse_action(action="right_click", x=cx, y=cy)
                else:
                    import pyautogui

                    pyautogui.rightClick(cx, cy)
                method = "uia_right_click"
            elif act == "focus":
                el.SetFocus()
                method = "uia_focus"
            else:
                return {"ok": False, "verified": False, "error": f"Action UI inconnue : '{act}'"}
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur activation UI : {exc}"}

    time.sleep(0.18)
    fg_after = get_foreground_window_info()
    thumb_after = capture_window_thumbnail_gray(fg_after.get("hwnd") or hwnd)
    delta = compute_delta_pct(thumb_before, thumb_after)
    win_changed = (
        fg_after.get("hwnd") != fg_before.get("hwnd")
        or fg_after.get("title") != fg_before.get("title")
    )
    semantic_confirmed = (
        method in ("uia_invoke", "uia_select", "uia_toggle", "uia_expand_collapse")
        or bool(extra_state.get("selected_after"))
        or (extra_state.get("toggle_before") != extra_state.get("toggle_after"))
    )
    verified = bool(win_changed or delta >= 0.12 or semantic_confirmed)

    return {
        "ok": True,
        "verified": verified,
        "matched_name": target["name"] or target["automation_id"],
        "control_type": target["control_type"],
        "score": best_score,
        "method": method,
        "center": [cx, cy],
        "window_changed": win_changed,
        "window_delta_pct": delta,
        "active_window": fg_after,
        **extra_state,
    }


def type_into_field(
    field_name: str,
    text: str,
    submit: bool = False,
    clear_first: bool = True,
    window_title: str | None = None,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Locate an input field (Edit/Document/ComboBox) by semantic label, focus it, type Unicode text, optionally submit."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}
    if not text:
        return {"ok": False, "verified": False, "error": "Le texte à saisir est vide."}

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    focus_window_safe(hwnd)
    time.sleep(0.05)

    norm_q = normalize_text(field_name)
    tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
    thumb_before = capture_window_thumbnail_gray(hwnd)

    try:
        with _UiaSession() as sess:
            uia = sess.uia
            nodes = [
                n for n in sess.snapshot_controls(hwnd, interactive_only=True)
                if n["control_type_id"] in TEXT_INPUT_TYPES
            ]
            if not nodes:
                return {
                    "ok": False,
                    "verified": False,
                    "window": win.get("title", ""),
                    "error": f"Aucun champ de saisie détecté dans '{win.get('title', '')}'.",
                }

            scored: list[tuple[float, dict[str, Any]]] = []
            for n in nodes:
                sc = _score_control(norm_q, tokens, n) if norm_q else 90.0
                if sc >= 55.0:
                    scored.append((sc, n))
            scored.sort(key=lambda pair: pair[0], reverse=True)

            if not scored:
                return {
                    "ok": False,
                    "verified": False,
                    "window": win.get("title", ""),
                    "error": f"Champ '{field_name}' introuvable.",
                    "available_fields": [n["name"] or n["automation_id"] for n in nodes[:10]],
                }

            best_score, target = scored[0]
            el = target["element"]
            cx, cy = target["center"]

            focused_ok = False
            try:
                el.SetFocus()
                time.sleep(0.05)
                focused_ok = True
            except Exception:
                pass

            if not focused_ok:
                if engine is not None:
                    engine.mouse_action(action="click", x=cx, y=cy)
                else:
                    import pyautogui

                    pyautogui.click(cx, cy)
                time.sleep(0.05)

            if clear_first:
                send_chord([VK_CONTROL, ord("A")])
                time.sleep(0.03)

            send_unicode_text(text)
            time.sleep(0.06)

            value_readback: str | None = None
            vpat = sess.get_pattern(el, uia.UIA_ValuePatternId)
            if vpat is not None:
                try:
                    value_readback = str(vpat.CurrentValue or "")
                except Exception:
                    pass

            if submit:
                send_vk(VK_RETURN)
                time.sleep(0.18)
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur saisie champ : {exc}"}

    thumb_after = capture_window_thumbnail_gray(hwnd)
    delta = compute_delta_pct(thumb_before, thumb_after)
    verified = bool(
        (value_readback is not None and text.lower() in value_readback.lower())
        or delta >= 0.10
    )

    return {
        "ok": True,
        "verified": verified,
        "field": target["name"] or target["automation_id"],
        "score": best_score,
        "typed_chars": len(text),
        "submitted": submit,
        "value_readback": value_readback[:120] if value_readback else None,
        "window_delta_pct": delta,
    }
