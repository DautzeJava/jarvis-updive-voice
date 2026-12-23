"""Single-source-of-truth ToolRegistry unifying all native Windows APIs and UpDive desktop tools.

Eliminates schema/dispatch drift:
- Every tool has ONE ToolSpec defining its Gemini BLOCKING declaration, domain, mutating flag,
  post-action screen refresh policy, argument whitelist, and handler.
- Automatically enforces STOP checks, Native-First Policy (keyboard_action guard), and uniform
  ground-truth receipts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from google.genai import types

from tools.browser_window import browser_action, scroll_active_window, window_action
from tools.document_control import DocumentController
from tools.guardrails import check_keyboard_policy
from tools.productivity import clipboard_action, quick_pc_action, timer_alarm
from tools.reasoning import deep_think_and_research, get_workspace_context
from tools.system_control import (
    audio_control,
    brightness_control,
    media_control,
    system_status,
)
from tools.ui_control import click_ui_element, list_ui_controls, type_into_field
from tools.web_agents import firecrawl_scrape, perplexity_search, playwright_automate
from tools.win32_input import (
    capture_window_thumbnail_gray,
    compute_delta_pct,
    enumerate_windows,
    get_foreground_window_info,
)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    domain: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    mutating: bool = False
    read_only_actions: frozenset[str] = frozenset()
    needs_post_frame: bool = False
    behavior: types.Behavior = types.Behavior.BLOCKING

    def is_mutating_call(self, args: dict[str, Any]) -> bool:
        if not self.mutating:
            return False
        if self.read_only_actions:
            act = str(args.get("action", "")).strip().lower()
            if act in self.read_only_actions:
                return False
        return True

    def to_declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(
            name=self.name,
            behavior=self.behavior,
            description=self.description,
            parameters=self.parameters,
        )


def _clean_kwargs(args: dict[str, Any], schema_params: dict[str, Any]) -> dict[str, Any]:
    allowed = set((schema_params.get("properties") or {}).keys())
    return {k: v for k, v in args.items() if k in allowed and v is not None}


class ToolRegistry:
    """Central registry for all Jarvis native PC & UpDive tools."""

    def __init__(self, bridge: Any) -> None:
        self.bridge = bridge
        self.docs = DocumentController()
        self._specs: dict[str, ToolSpec] = {}
        self._register_all()

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"Duplicate tool name: {spec.name}")
        self._specs[spec.name] = spec

    def get_spec(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def build_declarations(self, include_standby: bool = True) -> list[types.FunctionDeclaration]:
        decls = [spec.to_declaration() for spec in self._specs.values()]
        if include_standby:
            decls.append(
                types.FunctionDeclaration(
                    name="enter_standby",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Return Jarvis to low-power wake-word standby mode when the user says goodbye, "
                        "pause, or asks to go back to sleep."
                    ),
                    parameters={"type": "OBJECT", "properties": {}},
                )
            )
        return decls

    def execute(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        stop_reason = self.bridge.check_user_stop()
        if stop_reason:
            return {
                "ok": False,
                "verified": False,
                "stopped": True,
                "tool": name,
                "error": stop_reason,
            }

        spec = self._specs.get(name)
        if spec is None:
            return {
                "ok": False,
                "verified": False,
                "tool": name,
                "error": f"Outil inconnu : '{name}'",
            }

        args = _clean_kwargs(raw_args or {}, spec.parameters)
        required = spec.parameters.get("required") or []
        missing = [r for r in required if r not in args]
        if missing:
            return {
                "ok": False,
                "verified": False,
                "tool": name,
                "domain": spec.domain,
                "error": f"Paramètre(s) manquant(s) pour {name} : {', '.join(missing)}",
            }

        try:
            result = spec.handler(args)
            if not isinstance(result, dict):
                result = {"ok": True, "value": result}
            result.setdefault("ok", "error" not in result)
            result.setdefault("verified", bool(result.get("ok")))
            result["tool"] = name
            result["domain"] = spec.domain
            return result
        except Exception as exc:
            return {
                "ok": False,
                "verified": False,
                "tool": name,
                "domain": spec.domain,
                "error": f"{type(exc).__name__}: {exc}",
            }

    # --- Handlers combining navigator, document controller, native Win32 & UpDive ---

    def _handle_open_file_or_folder(self, args: dict[str, Any]) -> dict[str, Any]:
        query_or_path = str(args["query_or_path"])
        file_type = args.get("file_type")
        folder = args.get("folder")
        page = args.get("page")
        search_in_pdf = args.get("search_in_pdf")
        reveal = bool(args.get("reveal_in_explorer", False))

        # If page or search_in_pdf is requested, default file_type to 'pdf' if omitted!
        wants_pdf_nav = (page is not None) or bool(search_in_pdf)
        if wants_pdf_nav and not file_type:
            file_type = "pdf"

        # 1. Resolve exact path or fuzzy match via FastFileNavigator
        direct = Path(query_or_path).expanduser()
        target_path: Path | None = direct.resolve() if (direct.is_absolute() and direct.exists()) else None
        matched_meta: dict[str, Any] = {}

        if target_path is None:
            # Auto-refresh once if index returns 0 hits
            search = self.bridge.navigator.search_files(
                query=query_or_path, file_type=file_type, folder=folder, limit=5
            )
            if search.get("ok") and not search.get("results"):
                self.bridge.navigator.rebuild_index()
                search = self.bridge.navigator.search_files(
                    query=query_or_path, file_type=file_type, folder=folder, limit=5
                )

            if not wants_pdf_nav:
                before_fg = get_foreground_window_info()
                res = self.bridge.navigator.open_file_or_folder(
                    query_or_path=query_or_path,
                    file_type=file_type,
                    folder=folder,
                    reveal_in_explorer=reveal,
                )
                return self.bridge._verify_launch_or_open(before_fg, res)

            if not search.get("ok"):
                return search
            results = search.get("results", [])
            if not results:
                return {
                    "ok": False,
                    "verified": False,
                    "error": f"Aucun PDF trouvé pour '{query_or_path}'.",
                }
            best = results[0]
            second_score = results[1]["score"] if len(results) > 1 else 0.0
            clear_winner = (
                len(results) == 1
                or (best["score"] - second_score >= 4.0)
                or (best["score"] >= 100.0 and second_score < 98.0)
            )
            if not (best["score"] >= 72.0 and clear_winner):
                return {
                    "ok": False,
                    "verified": False,
                    "ambiguous": True,
                    "message": "Plusieurs PDF correspondent ; demande à l'utilisateur lequel ouvrir.",
                    "candidates": results,
                }
            target_path = Path(best["path"])
            matched_meta = {
                "matched_name": best["name"],
                "score": best["score"],
                "other_candidates": [r["name"] for r in results[1:4]] if len(results) > 1 else [],
            }

        # 2. If target is a PDF (or PDF navigation requested), open via DocumentController (direct #page=N + PyMuPDF!)
        if target_path.suffix.lower() == ".pdf" and not reveal:
            out = self.docs.open_pdf(
                str(target_path),
                page=int(page) if page is not None else None,
                search_text=str(search_in_pdf) if search_in_pdf else None,
            )
            out.update(matched_meta)
            return out

        before_fg = get_foreground_window_info()
        res = self.bridge.navigator._open_path(target_path, reveal_in_explorer=reveal)
        res.update(matched_meta)
        return self.bridge._verify_launch_or_open(before_fg, res)

    def _handle_launch_app(self, args: dict[str, Any]) -> dict[str, Any]:
        app_target = str(args["app_name_or_path"])
        extra_args = args.get("args")
        before_fg = get_foreground_window_info()
        if extra_args:
            res = self.bridge.engine.launch_app(command=app_target, args=extra_args)
        else:
            res = self.bridge.navigator.find_and_launch_app(app_target)
            if not res.get("ok"):
                res = self.bridge.engine.launch_app(command=app_target)
        return self.bridge._verify_launch_or_open(before_fg, res)

    def _handle_mouse_action(self, args: dict[str, Any]) -> dict[str, Any]:
        fg_before = get_foreground_window_info()
        thumb_before = capture_window_thumbnail_gray(fg_before.get("hwnd") or None)
        res = self.bridge.engine.mouse_action(**args)
        if isinstance(res, dict):
            res.setdefault("ok", "error" not in res)
        return self._verify_gui(fg_before, thumb_before, res)

    def _handle_keyboard_action(self, args: dict[str, Any]) -> dict[str, Any]:
        blocked = check_keyboard_policy(args)
        if blocked is not None:
            return blocked
        fg_before = get_foreground_window_info()
        thumb_before = capture_window_thumbnail_gray(fg_before.get("hwnd") or None)
        kw = dict(args)
        # Critical UpDive signature adaptation: press_key expects keys=[key], NOT key=...
        if self.bridge.using_updive and "key" in kw:
            single_key = kw.pop("key")
            if "keys" not in kw:
                kw["keys"] = [single_key]
        res = self.bridge.engine.keyboard_action(**kw)
        if isinstance(res, dict):
            res.setdefault("ok", "error" not in res)
        return self._verify_gui(fg_before, thumb_before, res)

    @staticmethod
    def _verify_gui(
        before_fg: dict[str, Any],
        before_thumb: Any,
        raw_result: dict[str, Any],
    ) -> dict[str, Any]:
        import time

        result = dict(raw_result)
        if not result.get("ok"):
            result["verified"] = False
            result["active_window"] = get_foreground_window_info()
            return result
        time.sleep(0.16)
        after_fg = get_foreground_window_info()
        after_thumb = capture_window_thumbnail_gray(after_fg.get("hwnd") or None)
        delta = compute_delta_pct(before_thumb, after_thumb)
        win_changed = (
            after_fg.get("hwnd") != before_fg.get("hwnd")
            or after_fg.get("title") != before_fg.get("title")
        )
        visual_changed = delta >= 0.15
        result["active_window"] = after_fg
        result["window_changed"] = win_changed
        result["window_delta_pct"] = delta
        result["screen_changed"] = visual_changed
        result["verified"] = bool(win_changed or visual_changed)
        if not result["verified"]:
            result["verification_note"] = (
                "AUCUN changement visuel ou de fenêtre détecté après cette action GUI. "
                "Ne prétends PAS qu'elle a réussi !"
            )
        return result

    def _handle_overlay_annotation(self, args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action", "draw")).strip().lower()
        if act == "clear":
            return self.bridge.clear_annotations()
        draw_args = {k: v for k, v in args.items() if k != "action"}
        if "kind" not in draw_args or "x" not in draw_args or "y" not in draw_args:
            return {"ok": False, "verified": False, "error": "action='draw' exige kind, x et y."}
        return self.bridge.draw_annotation(**draw_args)

    def _register_all(self) -> None:
        # --- 1. Native System Audio, Brightness, Media & Telemetry ---
        self.register(
            ToolSpec(
                name="audio_control",
                domain="system_audio",
                mutating=True,
                read_only_actions=frozenset({"get", "list_apps"}),
                needs_post_frame=False,
                description=(
                    "MANDATORY native Windows Core Audio API (pycaw) for ALL volume and mute requests — "
                    "master PC volume OR per-app volume (e.g. Spotify, Opera). Reads back exact verified 0-100% level. "
                    "NEVER click taskbar volume or send keyboard volume keys; ALWAYS report the exact volume_after returned."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["get", "set", "change", "mute", "unmute", "toggle_mute", "list_apps"],
                            "description": "Use 'set' with level (0-100), 'change' with delta (+15/-15), 'mute'/'unmute', or 'get'.",
                        },
                        "level": {"type": "INTEGER", "description": "Exact target volume percentage 0..100 (for action='set')."},
                        "delta": {"type": "INTEGER", "description": "Relative volume change e.g. +15 or -20 (for action='change')."},
                        "app_name": {
                            "type": "STRING",
                            "description": "Optional app/process name (e.g. 'spotify', 'opera', 'discord') for per-app mixer volume.",
                        },
                    },
                    "required": ["action"],
                },
                handler=lambda a: audio_control(**a),
            )
        )

        self.register(
            ToolSpec(
                name="brightness_control",
                domain="system_display",
                mutating=True,
                read_only_actions=frozenset({"get"}),
                needs_post_frame=False,
                description=(
                    "MANDATORY native Windows WMI/DDC-CI API for ALL screen brightness requests (0-100%). "
                    "Reads back exact verified brightness_after. NEVER open Windows Settings to change brightness."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["get", "set", "change"]},
                        "level": {"type": "INTEGER", "description": "Target brightness 0..100 (for 'set')."},
                        "delta": {"type": "INTEGER", "description": "Relative brightness change e.g. +20 or -20 (for 'change')."},
                    },
                    "required": ["action"],
                },
                handler=lambda a: brightness_control(**a),
            )
        )

        self.register(
            ToolSpec(
                name="media_control",
                domain="system_media",
                mutating=True,
                needs_post_frame=False,
                description=(
                    "MANDATORY native media playback controller for Spotify, YouTube, VLC, etc. "
                    "(play/pause, next track, previous track, stop). NEVER use keyboard_action for media keys."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["toggle_play_pause", "play", "pause", "next", "previous", "stop"],
                        }
                    },
                    "required": ["action"],
                },
                handler=lambda a: media_control(**a),
            )
        )

        self.register(
            ToolSpec(
                name="system_status",
                domain="system_info",
                mutating=False,
                needs_post_frame=False,
                description="Read factual Windows telemetry: battery %, current volume & brightness, date/time, or clipboard text.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "info": {
                            "type": "STRING",
                            "enum": ["overview", "battery", "audio_and_brightness", "clipboard_text", "time_and_date"],
                        }
                    },
                    "required": ["info"],
                },
                handler=lambda a: system_status(**a),
            )
        )

        # --- 2. Files, Folders, PDFs & Apps ---
        self.register(
            ToolSpec(
                name="search_files",
                domain="files",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Instant accent- & typo-tolerant fuzzy search over the user's PC files & folders "
                    "(Desktop, Documents, Downloads, UV courses, OneDrive, plus Everything CLI if installed)."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "File/folder keywords (e.g. 'algebre', 'electrostatique', 'cv')."},
                        "file_type": {"type": "STRING", "description": "Optional filter: 'pdf', 'doc', 'word', 'excel', 'ppt', 'image', 'video', 'code', 'folder'."},
                        "folder": {"type": "STRING", "description": "Optional folder shortcut: 'bureau', 'desktop', 'documents', 'downloads', 'uv', or path."},
                        "limit": {"type": "INTEGER"},
                    },
                    "required": ["query"],
                },
                handler=lambda a: self.bridge.navigator.search_files(**a),
            )
        )

        self.register(
            ToolSpec(
                name="open_file_or_folder",
                domain="files",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "MANDATORY tool to open ANY file, folder, or PDF directly via Windows OS. "
                    "For PDFs, pass page=N (to open straight at page N!) OR search_in_pdf='topic' "
                    "(searches the PDF text/TOC in <20ms with PyMuPDF and opens straight to the matching page!). "
                    "NEVER claim a file is open unless ok=true. If ambiguous=true, list the top 2-3 candidates and ask."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query_or_path": {"type": "STRING", "description": "File/folder spoken name, shortcut ('bureau', 'uv', 'downloads'), or full path."},
                        "file_type": {"type": "STRING", "description": "Optional filter: 'pdf', 'doc', 'folder', 'image', etc."},
                        "folder": {"type": "STRING", "description": "Optional folder scope (e.g. 'uv', 'documents')."},
                        "page": {"type": "INTEGER", "description": "Optional 1-based page number to open a PDF directly at that page!"},
                        "search_in_pdf": {"type": "STRING", "description": "Optional keyword/chapter to locate inside the PDF and open directly at that page!"},
                        "reveal_in_explorer": {"type": "BOOLEAN", "description": "Highlight item in Explorer instead of opening it."},
                    },
                    "required": ["query_or_path"],
                },
                handler=self._handle_open_file_or_folder,
            )
        )

        self.register(
            ToolSpec(
                name="list_directory",
                domain="files",
                mutating=False,
                needs_post_frame=False,
                description="List folders and files inside a directory or shortcut ('bureau', 'documents', 'downloads', 'uv', or full path).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "path_or_shortcut": {"type": "STRING", "description": "Folder shortcut or full path (default 'desktop')."},
                        "limit": {"type": "INTEGER"},
                    },
                },
                handler=lambda a: self.bridge.navigator.list_directory(**a),
            )
        )

        self.register(
            ToolSpec(
                name="get_recent_files",
                domain="files",
                mutating=False,
                needs_post_frame=False,
                description="List the most recently modified/opened files on the PC (optionally filtered by file_type like 'pdf').",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "limit": {"type": "INTEGER"},
                        "file_type": {"type": "STRING"},
                    },
                },
                handler=lambda a: self.bridge.navigator.get_recent_files(**a),
            )
        )

        self.register(
            ToolSpec(
                name="launch_app",
                domain="apps",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "MANDATORY tool to launch ANY installed Windows application by spoken name or path "
                    "(Start Menu shortcuts + aliases: 'opera', 'chrome', 'vs code', 'notion', 'anki', 'calculatrice', 'parametres', 'word', etc.). "
                    "NEVER use for files/folders (use open_file_or_folder) or URLs/web search (use browser_action)."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "app_name_or_path": {"type": "STRING", "description": "Spoken app name or executable path."},
                        "args": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["app_name_or_path"],
                },
                handler=self._handle_launch_app,
            )
        )

        # --- 3. Native PDF & Document Navigation ---
        self.register(
            ToolSpec(
                name="document_action",
                domain="document",
                mutating=True,
                read_only_actions=frozenset({"get_info", "inspect_pdf", "search_pdf"}),
                needs_post_frame=True,
                description=(
                    "MANDATORY native controller for PDF/Word/document navigation WITHOUT blind clicking: "
                    "goto_page (jumps directly via UIA page input or #page=N!), next_page, prev_page, first_page, "
                    "last_page, scroll_down, scroll_up, zoom_in, zoom_out, zoom_reset, find_text, find_next, find_prev, "
                    "inspect_pdf (TOC + page count), search_pdf (find exact page for a topic in <20ms), get_info."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "goto_page",
                                "next_page",
                                "prev_page",
                                "first_page",
                                "last_page",
                                "scroll_down",
                                "scroll_up",
                                "zoom_in",
                                "zoom_out",
                                "zoom_reset",
                                "find_text",
                                "find_next",
                                "find_prev",
                                "inspect_pdf",
                                "search_pdf",
                                "get_info",
                            ],
                        },
                        "page": {"type": "INTEGER", "description": "1-based target page number (for goto_page)."},
                        "steps": {"type": "INTEGER", "description": "Number of pages/zoom/scroll steps (default 1)."},
                        "query": {"type": "STRING", "description": "Search text (for find_text or search_pdf)."},
                        "window_title": {"type": "STRING", "description": "Optional window title substring to focus first."},
                        "pdf_path": {"type": "STRING", "description": "Optional local PDF path (for inspect_pdf/search_pdf/goto_page)."},
                    },
                    "required": ["action"],
                },
                handler=lambda a: self.docs.document_action(
                    **a, stop_event=getattr(self.bridge.engine, "stop_event", None)
                ),
            )
        )

        # --- 4. Calibrated Scrolling, Browser & Window Management ---
        self.register(
            ToolSpec(
                name="scroll_active_window",
                domain="scroll",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "MANDATORY calibrated smooth scrolling tool for PDFs, web pages, code editors, and lists. "
                    "Automatically focuses the target window, moves cursor inside its client area, sends proper "
                    "Win32 WHEEL_DELTA smooth pulses (or PageDown/Up/Home/End), and verifies visual movement."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "direction": {
                            "type": "STRING",
                            "enum": ["down", "up", "page_down", "page_up", "top", "bottom"],
                        },
                        "amount": {
                            "type": "STRING",
                            "enum": ["small", "medium", "large"],
                            "description": "Scroll distance: small (~9 lines), medium (~half screen), large (~full screen).",
                        },
                        "repeat": {"type": "INTEGER", "description": "Repeat count 1..10 (default 1)."},
                        "title_substring": {"type": "STRING", "description": "Optional target window title to focus before scrolling."},
                    },
                    "required": ["direction"],
                },
                handler=lambda a: scroll_active_window(
                    **a, stop_event=getattr(self.bridge.engine, "stop_event", None)
                ),
            )
        )

        self.register(
            ToolSpec(
                name="browser_action",
                domain="browser",
                mutating=True,
                read_only_actions=frozenset({"get_current_tab", "list_tabs"}),
                needs_post_frame=True,
                description=(
                    "MANDATORY native browser tool (Opera GX, Edge, Chrome, Firefox): search, open_url "
                    "(automatically rescues off-screen browser onto primary monitor & brings it to foreground!), "
                    "list_tabs, switch_tab (switches directly to any background tab by title via UIA!), "
                    "new_tab, close_tab, next_tab, prev_tab, reopen_tab, back, forward, refresh, get_current_tab."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "search",
                                "open_url",
                                "list_tabs",
                                "switch_tab",
                                "new_tab",
                                "close_tab",
                                "next_tab",
                                "prev_tab",
                                "reopen_tab",
                                "back",
                                "forward",
                                "refresh",
                                "get_current_tab",
                            ],
                        },
                        "query": {"type": "STRING", "description": "Search query (for 'search') OR tab title keywords (for 'switch_tab')."},
                        "site": {
                            "type": "STRING",
                            "enum": ["google", "youtube", "wikipedia", "github", "maps", "scholar", "reddit", "amazon"],
                        },
                        "url": {"type": "STRING", "description": "Target URL (for action='open_url')."},
                    },
                    "required": ["action"],
                },
                handler=lambda a: browser_action(**a),
            )
        )

        self.register(
            ToolSpec(
                name="list_windows",
                domain="window",
                mutating=False,
                needs_post_frame=False,
                description="List currently open Windows desktop windows with hwnd, title, process, minimized, and off_screen flags.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "include_minimized": {"type": "BOOLEAN"},
                    },
                },
                handler=lambda a: {
                    "ok": True,
                    "verified": True,
                    "windows": enumerate_windows(include_minimized=bool(a.get("include_minimized", False)))[:50],
                },
            )
        )

        self.register(
            ToolSpec(
                name="window_action",
                domain="window",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "Verified Win32 window control with automatic off-screen/phantom-monitor rescue & background-tab fallback: "
                    "focus, bring_to_primary (forces a hidden/off-screen window like Opera GX back onto the main monitor!), "
                    "minimize, maximize, restore, close, snap_left, snap_right, snap_top, snap_bottom, center."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "focus",
                                "bring_to_primary",
                                "minimize",
                                "maximize",
                                "restore",
                                "close",
                                "snap_left",
                                "snap_right",
                                "snap_top",
                                "snap_bottom",
                                "center",
                            ],
                        },
                        "title_substring": {"type": "STRING", "description": "Part of window title, app/process name (e.g. 'opera'), or browser tab title."},
                        "hwnd": {"type": "INTEGER"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: window_action(**a),
            )
        )

        # --- 4b. Deep Reasoning, Screen Analysis, PDF Reading & Workspace Orientation ---
        self.register(
            ToolSpec(
                name="deep_think_and_research",
                domain="reasoning",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Deep reasoning & verification engine (gemini-4-hydrogen + high-res screenshot + live Google Search). "
                    "Call this whenever the user asks a complex question (math, physics, code, explaining what is on screen, "
                    "or up-to-date web facts) instead of guessing in fast voice mode!"
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "question": {"type": "STRING", "description": "Precise question or task to analyze/verify."},
                        "include_screen": {"type": "BOOLEAN", "description": "Attach a crisp high-res screenshot of the current screen (default true)."},
                        "use_web_search": {"type": "BOOLEAN", "description": "Enable live Google Search verification (default true)."},
                        "detail_level": {"type": "STRING", "enum": ["concise", "detailed"]},
                    },
                    "required": ["question"],
                },
                handler=lambda a: deep_think_and_research(**a),
            )
        )

        self.register(
            ToolSpec(
                name="get_workspace_context",
                domain="reasoning",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Instant one-shot situational snapshot: active window, ALL open windows (flags any off_screen window!), "
                    "ALL open browser tabs (Opera/Edge/Chrome), current PDF/page, volume, brightness. "
                    "Call this whenever you are unsure which window/tab is open or where a window is located!"
                ),
                parameters={"type": "OBJECT", "properties": {}},
                handler=lambda _a: get_workspace_context(self.docs),
            )
        )

        self.register(
            ToolSpec(
                name="read_pdf_page",
                domain="document",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Extract exact clean text from a specific page of the currently opened (or given) PDF in <5ms "
                    "via PyMuPDF so you can read, summarize, or solve exercises accurately without squinting at screenshots."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "pdf_path": {"type": "STRING", "description": "Optional full path (defaults to last opened PDF)."},
                        "page": {"type": "INTEGER", "description": "1-based page number (defaults to current opened page)."},
                    },
                },
                handler=lambda a: self.docs.read_pdf_page(**a),
            )
        )

        # --- 4c. Perplexity, Firecrawl & Playwright Web Agents ---
        self.register(
            ToolSpec(
                name="perplexity_search",
                domain="web_agent",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Cited real-time web research via Perplexity Sonar API (auto-falls back to Gemini Google Search "
                    "if PERPLEXITY_API_KEY is not set). Ideal for current news, comparisons, docs, and verified facts."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "Web research question."},
                        "mode": {"type": "STRING", "enum": ["fast", "deep"], "description": "fast=sonar, deep=sonar-pro."},
                        "recency": {"type": "STRING", "enum": ["hour", "day", "week", "month", "year"]},
                    },
                    "required": ["query"],
                },
                handler=lambda a: perplexity_search(**a),
            )
        )

        self.register(
            ToolSpec(
                name="firecrawl_scrape",
                domain="web_agent",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Extract clean Markdown content from ANY webpage URL (mode='scrape'), list site links (mode='map'), "
                    "or web search (mode='search') via Firecrawl API — automatically falls back to local Playwright Chromium "
                    "extraction for free when FIRECRAWL_API_KEY is not configured!"
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "url_or_query": {"type": "STRING", "description": "Target webpage URL (for scrape/map) or search query."},
                        "mode": {"type": "STRING", "enum": ["scrape", "search", "map"]},
                        "max_chars": {"type": "INTEGER"},
                    },
                    "required": ["url_or_query"],
                },
                handler=lambda a: firecrawl_scrape(**a),
            )
        )

        self.register(
            ToolSpec(
                name="playwright_automate",
                domain="web_agent",
                mutating=True,
                read_only_actions=frozenset({"read_page"}),
                needs_post_frame=False,
                description=(
                    "Persistent Playwright Chromium browser automation in the background (never steals user's mouse!). "
                    "Use to navigate websites (goto), read JS-rendered pages (read_page), click web buttons/links by text (click), "
                    "fill web forms (fill), press keys (press_key), save page screenshots (screenshot), or close."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["goto", "read_page", "click", "fill", "press_key", "screenshot", "close"],
                        },
                        "url": {"type": "STRING", "description": "Target URL (for action='goto')."},
                        "selector_or_text": {"type": "STRING", "description": "Visible button/link text, field label/placeholder, or CSS selector."},
                        "text": {"type": "STRING", "description": "Text to type (for fill) or key name (for press_key)."},
                        "submit": {"type": "BOOLEAN", "description": "Press Enter after filling (for fill)."},
                        "headless": {"type": "BOOLEAN", "description": "Run headless in background (default true; set false to show browser window)."},
                        "wait_seconds": {"type": "NUMBER"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: playwright_automate(**a),
            )
        )

        # --- 5. Semantic UI Automation (Buttons, Tabs, Fields) & Productivity ---
        self.register(
            ToolSpec(
                name="click_ui_element",
                domain="ui_control",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "PREFERRED tool to click ANY button, tab, menu item, checkbox, switch, dropdown, or link by NAME "
                    "(e.g. 'Enregistrer', 'Lecture', 'Paramètres', 'Nouveau', 'Accepter'). Uses native Windows COM "
                    "IUIAutomation6 patterns (InvokePattern/TogglePattern/SelectionItemPattern) in <50ms WITHOUT blind coordinates!"
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Spoken/visible label or partial name of the button/control."},
                        "control_type": {
                            "type": "STRING",
                            "description": "Optional type hint: 'button', 'tab', 'checkbox', 'link', 'menuitem', 'edit', 'combobox', 'listitem'.",
                        },
                        "window_title": {"type": "STRING", "description": "Optional window title substring to focus first."},
                        "action": {
                            "type": "STRING",
                            "enum": ["invoke", "click", "double_click", "right_click", "focus"],
                            "description": "Default 'invoke' (uses native UIA Invoke/Toggle/Select pattern first).",
                        },
                    },
                    "required": ["name"],
                },
                handler=lambda a: click_ui_element(**a, engine=self.bridge.engine),
            )
        )

        self.register(
            ToolSpec(
                name="type_into_field",
                domain="ui_control",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "PREFERRED tool to type text into a named input box, search bar, or text field inside an open app "
                    "(e.g. field_name='Rechercher', text='algèbre', submit=True). Focuses natively via UIA and types French Unicode cleanly."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "field_name": {"type": "STRING", "description": "Visible label/placeholder of the input field (e.g. 'Rechercher', 'Adresse', 'Message')."},
                        "text": {"type": "STRING", "description": "Exact text to type."},
                        "submit": {"type": "BOOLEAN", "description": "Press Enter after typing (default false)."},
                        "clear_first": {"type": "BOOLEAN", "description": "Select-all and replace existing text (default true)."},
                        "window_title": {"type": "STRING", "description": "Optional window title substring to focus first."},
                    },
                    "required": ["field_name", "text"],
                },
                handler=lambda a: type_into_field(**a, engine=self.bridge.engine),
            )
        )

        self.register(
            ToolSpec(
                name="list_ui_controls",
                domain="ui_control",
                mutating=False,
                needs_post_frame=False,
                description=(
                    "Fast (<60ms) semantic snapshot of all clickable buttons, tabs, fields, checkboxes, and links "
                    "in the active or named window, returning exact name, type, and physical center [x, y]."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "window_title": {"type": "STRING", "description": "Optional target window title."},
                        "filter_text": {"type": "STRING", "description": "Optional keyword filter."},
                        "control_type": {"type": "STRING", "description": "Optional filter: 'button', 'edit', 'tab', 'checkbox', 'link', etc."},
                        "limit": {"type": "INTEGER"},
                    },
                },
                handler=lambda a: list_ui_controls(**a),
            )
        )

        self.register(
            ToolSpec(
                name="clipboard_action",
                domain="productivity",
                mutating=True,
                read_only_actions=frozenset({"get"}),
                needs_post_frame=False,
                description="Read clipboard text, copy text to clipboard, copy current selection (Ctrl+C), or paste (Ctrl+V).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["get", "set", "copy_selection", "paste"]},
                        "text": {"type": "STRING", "description": "Text to put into clipboard (for action='set')."},
                    },
                    "required": ["action"],
                },
                handler=lambda a: clipboard_action(**a),
            )
        )

        self.register(
            ToolSpec(
                name="timer_alarm",
                domain="productivity",
                mutating=True,
                read_only_actions=frozenset({"list"}),
                needs_post_frame=False,
                description="Set, list, or cancel a non-blocking Windows timer/reminder with chime alert.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["set", "list", "cancel"]},
                        "seconds": {"type": "INTEGER"},
                        "minutes": {"type": "NUMBER"},
                        "label": {"type": "STRING", "description": "Short label for the timer (e.g. 'Pause révision')."},
                    },
                    "required": ["action"],
                },
                handler=lambda a: timer_alarm(**a),
            )
        )

        self.register(
            ToolSpec(
                name="quick_pc_action",
                domain="productivity",
                mutating=True,
                needs_post_frame=False,
                description=(
                    "Instant Windows quick actions: lock_screen, show_desktop (Win+D), task_view (Win+Tab), or "
                    "screenshot_to_desktop (supports region='full', 'active_window', 'left_sidebar', 'right_sidebar', 'left_half', 'right_half', 'top_half', 'bottom_half')."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["lock_screen", "show_desktop", "task_view", "screenshot_to_desktop"],
                        },
                        "region": {
                            "type": "STRING",
                            "enum": [
                                "full",
                                "active_window",
                                "left_sidebar",
                                "right_sidebar",
                                "left_half",
                                "right_half",
                                "top_half",
                                "bottom_half",
                            ],
                            "description": "Optional screen region for screenshot_to_desktop (default 'full').",
                        },
                    },
                    "required": ["action"],
                },
                handler=lambda a: quick_pc_action(**a),
            )
        )

        # --- 6. Last-Resort GUI Fallback & UpDive Overlay ---
        self.register(
            ToolSpec(
                name="get_screen_info",
                domain="gui",
                mutating=False,
                needs_post_frame=False,
                description="Return physical monitor dimensions, active foreground window, and cursor position.",
                parameters={"type": "OBJECT", "properties": {}},
                handler=lambda _a: self.bridge.engine.get_screen_info(),
            )
        )

        self.register(
            ToolSpec(
                name="mouse_action",
                domain="gui",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "LAST-RESORT GUI mouse tool ONLY when click_ui_element cannot target a canvas/custom widget. "
                    "ALWAYS call list_ui_controls first. NEVER use for named buttons (use click_ui_element), scrolling "
                    "(use scroll_active_window), volume, brightness, media, browser tabs, PDF pages, or opening files/apps."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["move", "click", "double_click", "right_click", "drag"],
                        },
                        "x": {"type": "INTEGER"},
                        "y": {"type": "INTEGER"},
                        "button": {"type": "STRING", "enum": ["left", "right", "middle"]},
                        "clicks": {"type": "INTEGER"},
                        "to_x": {"type": "INTEGER"},
                        "to_y": {"type": "INTEGER"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_mouse_action,
            )
        )

        self.register(
            ToolSpec(
                name="keyboard_action",
                domain="gui",
                mutating=True,
                needs_post_frame=True,
                description=(
                    "LAST-RESORT keyboard tool ONLY to type text into a focused field or trigger an app-specific shortcut. "
                    "FORBIDDEN for volume/media keys (use audio_control / media_control), scrolling (use scroll_active_window), "
                    "browser tabs (use browser_action), or PDF pages (use document_action)."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["type_text", "press_key", "hotkey"]},
                        "text": {"type": "STRING"},
                        "key": {"type": "STRING"},
                        "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "use_clipboard": {"type": "BOOLEAN"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_keyboard_action,
            )
        )

        self.register(
            ToolSpec(
                name="overlay_annotation",
                domain="gui",
                mutating=True,
                needs_post_frame=False,
                description="Draw or clear visual highlights (box, circle, arrow, label) on the UpDive screen overlay.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["draw", "clear"]},
                        "kind": {"type": "STRING", "enum": ["box", "circle", "arrow", "label"]},
                        "x": {"type": "INTEGER"},
                        "y": {"type": "INTEGER"},
                        "width": {"type": "INTEGER"},
                        "height": {"type": "INTEGER"},
                        "to_x": {"type": "INTEGER"},
                        "to_y": {"type": "INTEGER"},
                        "label": {"type": "STRING"},
                        "color": {"type": "STRING"},
                        "duration": {"type": "NUMBER"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_overlay_annotation,
            )
        )

        self.register(
            ToolSpec(
                name="wait",
                domain="gui",
                mutating=False,
                needs_post_frame=False,
                description="Wait briefly (0.1 to 10 seconds) for an application or dialog to finish loading.",
                parameters={
                    "type": "OBJECT",
                    "properties": {"seconds": {"type": "NUMBER"}},
                },
                handler=lambda a: self.bridge.engine.wait(**a),
            )
        )
