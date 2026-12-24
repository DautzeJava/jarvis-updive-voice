"""3-Tier Resilient Windows UI Control Engine:
  Tier 1: `vercel-labs/agent-desktop` Rust CLI (headless accessibility refs `@eN` -> `@snapshot:eN`)
  Tier 2: Native COM `IUIAutomation6` + CacheRequest (`_UiaSession`, also shared with `browser_window.py`)
  Tier 3: Local Windows 11 WinRT OCR (`Windows.Media.Ocr` via `tools/screen_ocr.py`, 0 video tokens!)

Key optimizations:
- Thread-safe `_RefCache` (30s TTL) exposing compact `@e1`, `@e2` refs across BOTH agent-desktop & COM UIA.
- Skips wasted ~550ms visual thumbnail verification when semantic UIA / agent-desktop patterns confirm delivery.
- Automatic OCR fallback when `click_ui_element(name=...)` finds no accessible node (canvas, scanned PDF, custom UI).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
import threading
import time
from typing import Any

from rapidfuzz import fuzz

from file_navigator import normalize_text
from tools import agent_desktop_client as ad_client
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
    send_mouse_click,
    send_unicode_text,
    send_vk,
)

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
    "textfield": {50004, 50030, 50003},
    "textbox": {50004, 50030, 50003},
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
    50031,  # SplitButton
}

TEXT_INPUT_TYPES = {50004, 50030, 50003}  # Edit, Document, ComboBox
AD_TEXT_ROLES = {"textfield", "textbox", "edit", "combobox", "searchfield", "textarea"}


@dataclass(slots=True)
class CachedRef:
    short_ref: str
    qualified_ref: str | None
    backend: str  # "agent_desktop" | "uia"
    hwnd: int
    window_id: str | None
    name: str
    role: str
    center: tuple[int, int] | None
    created_at: float


class _RefCache:
    """Thread-safe 30s TTL ref registry mapping `@e1..@eN` (and `@snap:eN`) to live UI metadata."""

    TTL_SECONDS = 30.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_key: dict[str, CachedRef] = {}
        self._last_hwnd: int = 0
        self._last_updated: float = 0.0

    def store_snapshot(self, hwnd: int, entries: list[CachedRef]) -> None:
        now = time.monotonic()
        with self._lock:
            self._by_key.clear()
            for e in entries:
                self._by_key[e.short_ref.lower()] = e
                if e.qualified_ref:
                    self._by_key[e.qualified_ref.lower()] = e
            self._last_hwnd = hwnd
            self._last_updated = now

    def resolve(self, ref: str) -> CachedRef | None:
        key = (ref or "").strip().lower()
        if not key:
            return None
        if not key.startswith("@") and key.startswith("e") and key[1:].isdigit():
            key = "@" + key
        now = time.monotonic()
        with self._lock:
            item = self._by_key.get(key)
            if item is None or (now - item.created_at) > self.TTL_SECONDS:
                return None
            return item

    def find_by_name(self, hwnd: int, query: str, max_age: float = 4.0) -> CachedRef | None:
        now = time.monotonic()
        nq = normalize_text(query)
        if not nq:
            return None
        with self._lock:
            if hwnd != self._last_hwnd or (now - self._last_updated) > max_age:
                return None
            best: tuple[float, CachedRef] | None = None
            seen_short: set[str] = set()
            for item in self._by_key.values():
                if item.short_ref in seen_short:
                    continue
                seen_short.add(item.short_ref)
                ni = normalize_text(item.name)
                if not ni:
                    continue
                sc = 100.0 if ni == nq else (92.0 if nq in ni else float(fuzz.WRatio(nq, ni)) * 0.85)
                if sc >= 82.0 and (best is None or sc > best[0]):
                    best = (sc, item)
            return best[1] if best else None


_REF_CACHE = _RefCache()


def _resolve_target_window(window_title: str | None = None, hwnd: int | None = None) -> dict[str, Any] | None:
    if hwnd:
        info = get_window_info(int(hwnd))
        if info.get("hwnd"):
            return info
    if window_title:
        needle = normalize_text(window_title)
        wins = enumerate_windows(include_minimized=True)
        for w in wins:
            if needle in normalize_text(w["title"]) or needle in w["process"].lower():
                return w
        # Fuzzy fallback (handles Opera tab title changing right after a click!)
        best: tuple[float, dict[str, Any]] | None = None
        for w in wins:
            sc = max(
                fuzz.partial_ratio(needle, normalize_text(w["title"])),
                fuzz.WRatio(needle, normalize_text(w["process"].replace(".exe", ""))),
            )
            if sc >= 74.0 and (best is None or sc > best[0]):
                best = (sc, w)
        if best is not None:
            return best[1]
        # Last fallback: if active foreground window is a browser and title contained 'opera'/'chrome'/'edge'
        fg = get_foreground_window_info()
        if fg.get("hwnd") and any(b in needle for b in ("opera", "chrome", "edge", "firefox")):
            return fg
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
        import comtypes
        import comtypes.client
        from comtypes.gen import UIAutomationClient as uia

        self._hr_init = int(ctypes.windll.ole32.CoInitializeEx(None, 0))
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

        try:
            root = auto.ElementFromHandleBuildCache(hwnd, cr)
        except Exception:
            # Massive Chromium/Opera tabs can reject full-subtree single-RPC build cache (-2147220991);
            # fall back to bounded shallow child walk (depth <= 5, max 120 nodes).
            cr_shallow = auto.CreateCacheRequest()
            for pid in (
                uia.UIA_ControlTypePropertyId,
                uia.UIA_NamePropertyId,
                uia.UIA_AutomationIdPropertyId,
                uia.UIA_IsEnabledPropertyId,
                uia.UIA_IsOffscreenPropertyId,
                uia.UIA_BoundingRectanglePropertyId,
            ):
                cr_shallow.AddProperty(pid)
            cr_shallow.TreeScope = uia.TreeScope_Element | uia.TreeScope_Children
            cr_shallow.TreeFilter = auto.ControlViewCondition
            cr_shallow.AutomationElementMode = uia.AutomationElementMode_Full
            try:
                root = auto.ElementFromHandleBuildCache(hwnd, cr_shallow)
            except Exception:
                return []
        if not root:
            return []

        nodes: list[dict[str, Any]] = []
        stack = [root]
        visited = 0

        first_children = root.GetCachedChildren()
        if not first_children or first_children.Length <= 1:
            time.sleep(0.12)
            try:
                root = auto.ElementFromHandleBuildCache(hwnd, cr)
            except Exception:
                pass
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
                if children:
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
            if not unk:
                return None
            return unk.QueryInterface(iface_map[pattern_id])
        except Exception:
            return None


def _score_control(norm_query: str, tokens: list[str], node: dict[str, Any]) -> float:
    name = node["norm_name"]
    aid = node.get("norm_auto_id", "")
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


def _role_matches_filter(role: str, control_type: str | None) -> bool:
    if not control_type:
        return True
    rl = normalize_text(role)
    cl = normalize_text(control_type)
    if cl in rl or rl in cl:
        return True
    aliases = {
        "button": ("button", "splitbutton", "pushbutton"),
        "bouton": ("button", "splitbutton"),
        "edit": ("textfield", "textbox", "edit", "searchfield", "combobox", "textarea"),
        "field": ("textfield", "textbox", "edit", "searchfield", "combobox"),
        "champ": ("textfield", "textbox", "edit", "searchfield", "combobox"),
        "tab": ("tab", "tabitem"),
        "onglet": ("tab", "tabitem"),
        "link": ("link", "hyperlink"),
        "lien": ("link", "hyperlink"),
        "checkbox": ("checkbox", "switch", "toggle"),
        "case": ("checkbox", "switch", "toggle"),
    }
    return any(a in rl for a in aliases.get(cl, ()))


def _snapshot_via_agent_desktop(
    win: dict[str, Any],
    *,
    norm_filter: str = "",
    tokens: list[str] | None = None,
    control_type: str | None = None,
    limit: int = 25,
) -> dict[str, Any] | None:
    """Tier 1: Rust agent-desktop snapshot returning compact `@eN` refs + qualified refs."""
    if not ad_client.is_available():
        return None
    hwnd = int(win["hwnd"])
    wid = ad_client.resolve_window_id(
        hwnd=hwnd,
        pid=win.get("pid"),
        title=str(win.get("title") or ""),
        process_name=str(win.get("process") or ""),
    )
    if not wid:
        return None

    snap = ad_client.snapshot_window(window_id=wid, interactive=True, max_depth=6, max_items=60, timeout=0.65)
    if not snap.get("ok"):
        return None
    raw_controls = snap.get("controls") or []
    if not raw_controls:
        return None

    toks = tokens or []
    scored: list[tuple[float, dict[str, Any]]] = []
    for c in raw_controls:
        if not _role_matches_filter(c.get("type", ""), control_type):
            continue
        node = {"norm_name": normalize_text(c.get("name", "")), "norm_auto_id": ""}
        if norm_filter:
            sc = _score_control(norm_filter, toks, node)
            if sc < 55.0:
                continue
        else:
            sc = 100.0
        scored.append((sc, c))

    if norm_filter:
        scored.sort(key=lambda pair: pair[0], reverse=True)

    now = time.monotonic()
    cached_entries: list[CachedRef] = []
    compact_out: list[dict[str, Any]] = []
    for idx, (_sc, c) in enumerate(scored[:limit], start=1):
        sref = f"@e{idx}"
        center_val = c.get("center")
        ctr = (int(center_val[0]), int(center_val[1])) if center_val else None
        cached_entries.append(
            CachedRef(
                short_ref=sref,
                qualified_ref=c["qualified_ref"],
                backend="agent_desktop",
                hwnd=hwnd,
                window_id=wid,
                name=c["name"],
                role=c["type"],
                center=ctr,
                created_at=now,
            )
        )
        entry: dict[str, Any] = {"ref": sref, "name": c["name"][:70], "type": c["type"]}
        if ctr:
            entry["xy"] = [ctr[0], ctr[1]]
        compact_out.append(entry)

    _REF_CACHE.store_snapshot(hwnd, cached_entries)
    return {
        "ok": True,
        "verified": True,
        "backend": "agent_desktop",
        "window": win.get("title", ""),
        "count": len(compact_out),
        "controls": compact_out,
    }


def list_ui_controls(
    window_title: str | None = None,
    filter_text: str | None = None,
    control_type: str | None = None,
    limit: int = 20,
    backend: str = "auto",
) -> dict[str, Any]:
    """Fast semantic summary of interactive controls with compact `@eN` refs (agent-desktop -> COM UIA)."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    norm_filter = normalize_text(filter_text or "")
    tokens = [t for t in norm_filter.split() if len(t) >= 2 or t.isdigit()]
    max_out = max(1, min(int(limit or 20), 35))
    t0 = time.perf_counter()

    # Tier 1: agent-desktop Rust CLI (skip deep Chromium/Electron trees in auto mode where COM UIA cache is 10x faster)
    proc_lower = str(win.get("process") or "").lower()
    _heavy_electron = {"antigravity.exe", "code.exe", "opera.exe", "chrome.exe", "msedge.exe", "discord.exe", "spotify.exe"}
    if backend == "agent_desktop" or (backend == "auto" and proc_lower not in _heavy_electron):
        ad_res = _snapshot_via_agent_desktop(
            win, norm_filter=norm_filter, tokens=tokens, control_type=control_type, limit=max_out
        )
        if ad_res is not None and ad_res.get("controls"):
            ad_res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return ad_res

    # Tier 2: COM IUIAutomation6 in-process
    wanted_types = CONTROL_TYPE_BY_LABEL.get(normalize_text(control_type or ""), None)
    try:
        with _UiaSession() as sess:
            nodes = sess.snapshot_controls(hwnd, interactive_only=True)
    except Exception as exc:
        # Fallback to agent-desktop Rust CLI if Chromium/Electron COM UIA throws transient IPC COMError!
        ad_fb = _snapshot_via_agent_desktop(
            win, norm_filter=norm_filter, tokens=tokens, control_type=control_type, limit=max_out
        )
        if ad_fb is not None and ad_fb.get("ok"):
            ad_fb["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return ad_fb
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

    now = time.monotonic()
    cached_entries: list[CachedRef] = []
    items: list[dict[str, Any]] = []
    for idx, (_sc, n) in enumerate(filtered[:max_out], start=1):
        sref = f"@e{idx}"
        label = (n["name"] or n["automation_id"])[:70]
        cached_entries.append(
            CachedRef(
                short_ref=sref,
                qualified_ref=None,
                backend="uia",
                hwnd=hwnd,
                window_id=None,
                name=label,
                role=n["control_type"],
                center=(n["center"][0], n["center"][1]),
                created_at=now,
            )
        )
        items.append({"ref": sref, "name": label, "type": n["control_type"], "xy": n["center"]})

    if cached_entries:
        _REF_CACHE.store_snapshot(hwnd, cached_entries)

    return {
        "ok": True,
        "verified": True,
        "backend": "uia",
        "window": win.get("title", ""),
        "count": len(items),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "controls": items,
    }


def _try_agent_desktop_click(cached: CachedRef, action: str) -> dict[str, Any] | None:
    if not cached.qualified_ref or not ad_client.is_available():
        return None
    res = ad_client.act_on_ref(action, cached.qualified_ref)
    if res.get("ok"):
        return {
            "ok": True,
            "verified": True,
            "backend": "agent_desktop",
            "matched_name": cached.name,
            "ref": cached.short_ref,
            "control_type": cached.role,
            "method": f"agent_desktop_{action}",
        }
    return None


def click_ui_element(
    name: str | None = None,
    ref: str | None = None,
    control_type: str | None = None,
    window_title: str | None = None,
    action: str = "invoke",
    ocr_fallback: bool = True,
    engine: Any | None = None,
) -> dict[str, Any]:
    """3-Tier UI activation: ref/agent-desktop -> COM IUIAutomation6 -> local WinRT OCR fallback."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}

    act = (action or "invoke").strip().lower()
    target_name = (name or "").strip()

    # Fast-path Tier 1: Direct ref lookup from _RefCache (~20-50ms, skips tree scan!)
    if ref:
        cached = _REF_CACHE.resolve(ref)
        if cached is not None:
            ad_hit = _try_agent_desktop_click(cached, act)
            if ad_hit is not None:
                return ad_hit
            # If ref came from COM UIA (or stale agent-desktop), fall through using cached name + hwnd!
            if not target_name:
                target_name = cached.name
            if not window_title and cached.hwnd:
                win_info = get_window_info(cached.hwnd)
                window_title = win_info.get("title") or window_title
        elif not target_name:
            return {
                "ok": False,
                "verified": False,
                "error": f"Référence '{ref}' expirée ou inconnue ; rappelle list_ui_controls.",
            }

    norm_q = normalize_text(target_name)
    if not norm_q:
        return {"ok": False, "verified": False, "error": "Indique name ou ref pour click_ui_element."}

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    # Fast-path Tier 1b: recent cached agent-desktop ref matching `name` on same hwnd!
    cached_by_name = _REF_CACHE.find_by_name(hwnd, target_name)
    if cached_by_name is not None and cached_by_name.qualified_ref:
        ad_hit = _try_agent_desktop_click(cached_by_name, act)
        if ad_hit is not None:
            return ad_hit

    # Focus target window (instant <1ms if already foreground!)
    was_fg = int(get_foreground_window_info().get("hwnd") or 0) == hwnd
    focus_window_safe(hwnd)
    if not was_fg:
        time.sleep(0.04)

    wanted_types = CONTROL_TYPE_BY_LABEL.get(normalize_text(control_type or ""), None)
    tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
    fg_before = get_foreground_window_info()

    # Tier 2: Native COM IUIAutomation6
    try:
        with _UiaSession() as sess:
            uia = sess.uia
            nodes = sess.snapshot_controls(hwnd, interactive_only=True)
            if not nodes:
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
                # Tier 3: Automatic local WinRT OCR fallback (0 video tokens, works on canvas/PDFs/custom UI!)
                if ocr_fallback:
                    from tools.screen_ocr import click_screen_text

                    ocr_act = act if act in ("click", "double_click", "right_click") else "click"
                    ocr_res = click_screen_text(
                        text=target_name, action=ocr_act, window_title=window_title, engine=engine
                    )
                    if ocr_res.get("ok"):
                        return ocr_res
                sample = [n["name"][:40] for n in nodes[:10] if n["name"]]
                return {
                    "ok": False,
                    "verified": False,
                    "window": win.get("title", ""),
                    "error": f"Élément '{target_name}' introuvable dans '{win.get('title', '')}'.",
                    "available_sample": sample,
                }

            best_score, target = scored[0]
            el = target["element"]
            cx, cy = target["center"]
            method = ""
            extra_state: dict[str, Any] = {}
            thumb_before = None

            if act in ("invoke", "click", "select"):
                inv = sess.get_pattern(el, uia.UIA_InvokePatternId)
                sel = sess.get_pattern(el, uia.UIA_SelectionItemPatternId)
                tog = sess.get_pattern(el, uia.UIA_TogglePatternId)
                exp = sess.get_pattern(el, uia.UIA_ExpandCollapsePatternId)
                leg = sess.get_pattern(el, uia.UIA_LegacyIAccessiblePatternId)

                if act == "select" and sel is not None:
                    sel.Select()
                    method = "uia_select"
                    try:
                        extra_state["selected_after"] = bool(sel.CurrentIsSelected)
                    except Exception:
                        pass
                elif inv is not None:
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
                    time.sleep(0.05)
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
                        thumb_before = capture_window_thumbnail_gray(hwnd)
                        leg.DoDefaultAction()
                        method = "uia_legacy_default_action"
                    except Exception:
                        method = ""

                # Only capture visual thumbnail when falling back to raw pixel click!
                if not method:
                    thumb_before = capture_window_thumbnail_gray(hwnd)
                    try:
                        pt, got = el.GetClickablePoint()
                        if got and pt.x > 0 and pt.y > 0:
                            cx, cy = int(pt.x), int(pt.y)
                    except Exception:
                        pass
                    if engine is not None:
                        engine.mouse_action(action="click", x=cx, y=cy)
                    else:
                        send_mouse_click(cx, cy, button="left", clicks=1)
                    method = "uia_rect_click"
            elif act == "double_click":
                thumb_before = capture_window_thumbnail_gray(hwnd)
                if engine is not None:
                    engine.mouse_action(action="double_click", x=cx, y=cy)
                else:
                    send_mouse_click(cx, cy, button="left", clicks=2)
                method = "uia_double_click"
            elif act == "right_click":
                thumb_before = capture_window_thumbnail_gray(hwnd)
                if engine is not None:
                    engine.mouse_action(action="right_click", x=cx, y=cy)
                else:
                    send_mouse_click(cx, cy, button="right", clicks=1)
                method = "uia_right_click"
            elif act == "focus":
                el.SetFocus()
                method = "uia_focus"
            else:
                return {"ok": False, "verified": False, "error": f"Action UI inconnue : '{act}'"}
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur activation UI : {exc}"}

    # Fast-path verification: semantic UIA patterns confirm immediately (saves ~550ms!)
    semantic_confirmed = (
        method in ("uia_invoke", "uia_select", "uia_toggle", "uia_expand_collapse", "uia_focus")
        or bool(extra_state.get("selected_after"))
        or (extra_state.get("toggle_before") != extra_state.get("toggle_after"))
    )
    if semantic_confirmed:
        return {
            "ok": True,
            "verified": True,
            "backend": "uia",
            "matched_name": target["name"] or target["automation_id"],
            "control_type": target["control_type"],
            "method": method,
            **extra_state,
        }

    time.sleep(0.22 if method == "uia_legacy_default_action" else 0.12)
    fg_after = get_foreground_window_info()
    win_changed = (
        fg_after.get("hwnd") != fg_before.get("hwnd")
        or fg_after.get("title") != fg_before.get("title")
    )
    delta = 0.0
    if not win_changed and thumb_before is not None:
        thumb_after = capture_window_thumbnail_gray(fg_after.get("hwnd") or hwnd)
        delta = compute_delta_pct(thumb_before, thumb_after)

    return {
        "ok": True,
        "verified": bool(win_changed or delta >= 0.12),
        "backend": "uia",
        "matched_name": target["name"] or target["automation_id"],
        "control_type": target["control_type"],
        "method": method,
        "window_changed": win_changed,
        "window_delta_pct": delta,
        **extra_state,
    }


def type_into_field(
    field_name: str | None = None,
    text: str = "",
    ref: str | None = None,
    submit: bool = False,
    clear_first: bool = True,
    window_title: str | None = None,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Type Unicode text into a named or `@eN`-ref input field (agent-desktop -> COM UIA)."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows UI Automation uniquement."}
    if not text:
        return {"ok": False, "verified": False, "error": "Le texte à saisir est vide."}

    target_field = (field_name or "").strip()

    # Tier 1: Direct agent-desktop ref typing via --stdin (headless, UTF-8 safe!)
    if ref:
        cached = _REF_CACHE.resolve(ref)
        if cached is not None and cached.qualified_ref and ad_client.is_available():
            res = ad_client.act_on_ref("type", cached.qualified_ref, text=text, clear_first=clear_first)
            if res.get("ok"):
                if submit:
                    ad_client.run_command(["press", "return"], headed=True, timeout=2.0)
                return {
                    "ok": True,
                    "verified": True,
                    "backend": "agent_desktop",
                    "field": cached.name,
                    "ref": cached.short_ref,
                    "typed_chars": len(text),
                    "submitted": submit,
                }
        if cached is not None and not target_field:
            target_field = cached.name

    win = _resolve_target_window(window_title=window_title)
    if not win or not win.get("hwnd"):
        return {"ok": False, "verified": False, "error": f"Fenêtre introuvable : '{window_title}'."}
    hwnd = int(win["hwnd"])

    was_fg = int(get_foreground_window_info().get("hwnd") or 0) == hwnd
    focus_window_safe(hwnd)
    if not was_fg:
        time.sleep(0.04)

    norm_q = normalize_text(target_field)
    tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
    thumb_before: Any = None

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
                    "error": f"Champ '{target_field}' introuvable.",
                    "available_fields": [n["name"] or n["automation_id"] for n in nodes[:8]],
                }

            _best_score, target = scored[0]
            el = target["element"]
            cx, cy = target["center"]

            vpat = sess.get_pattern(el, uia.UIA_ValuePatternId)
            if vpat is None:
                thumb_before = capture_window_thumbnail_gray(hwnd)

            focused_ok = False
            try:
                el.SetFocus()
                time.sleep(0.03)
                focused_ok = True
            except Exception:
                pass

            if not focused_ok:
                if engine is not None:
                    engine.mouse_action(action="click", x=cx, y=cy)
                else:
                    send_mouse_click(cx, cy, button="left", clicks=1)
                time.sleep(0.03)

            if clear_first:
                send_chord([VK_CONTROL, ord("A")], hold_delay=0.015)
                time.sleep(0.02)

            send_unicode_text(text)
            time.sleep(0.04)

            value_readback: str | None = None
            if vpat is not None:
                try:
                    value_readback = str(vpat.CurrentValue or "")
                except Exception:
                    pass

            if submit:
                send_vk(VK_RETURN, delay=0)
                time.sleep(0.10)
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur saisie champ : {exc}"}

    if value_readback is not None and text.lower() in value_readback.lower():
        return {
            "ok": True,
            "verified": True,
            "backend": "uia",
            "field": target["name"] or target["automation_id"],
            "typed_chars": len(text),
            "submitted": submit,
            "value_readback": value_readback[:100],
        }

    delta = 0.0
    if thumb_before is not None:
        thumb_after = capture_window_thumbnail_gray(hwnd)
        delta = compute_delta_pct(thumb_before, thumb_after)

    return {
        "ok": True,
        "verified": bool(delta >= 0.10 or value_readback is not None),
        "backend": "uia",
        "field": target["name"] or target["automation_id"],
        "typed_chars": len(text),
        "submitted": submit,
        "value_readback": value_readback[:100] if value_readback else None,
        "window_delta_pct": delta,
    }
