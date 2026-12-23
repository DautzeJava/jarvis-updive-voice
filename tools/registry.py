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
from tools.reasoning import deep_think_and_research, get_workspace_context, verify_screen_visual
from tools.system_control import (
    audio_control,
    brightness_control,
    media_control,
    system_status,
)
from tools.ui_control import click_ui_element, list_ui_controls, type_into_field
from tools.screen_ocr import click_screen_text, find_screen_text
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


_HOME_PREFIX = str(Path.home())
_DROP_RESULT_KEYS = frozenset({
    "tool",
    "domain",
    "elapsed_ms",
    "perplexity_key_configured",
    "monitors",
    "device",
    "sources",
})
_LONG_TEXT_LIMITS = {
    "markdown": 1500,
    "text": 1600,
    "answer": 1400,
    "clipboard_text": 1000,
    "copied_text": 1000,
}


def _shorten_home(val: Any) -> Any:
    if isinstance(val, str) and _HOME_PREFIX and val.startswith(_HOME_PREFIX):
        return "~" + val[len(_HOME_PREFIX):]
    return val


def _compact_result(raw: dict[str, Any], max_json_chars: int = 1800) -> dict[str, Any]:
    """Strip noise and cap verbose tool JSON outputs to <= ~450 tokens while keeping all ground-truth fields."""
    import json

    out: dict[str, Any] = {}
    is_ambiguous = bool(raw.get("ambiguous"))
    for k, v in raw.items():
        if k in _DROP_RESULT_KEYS:
            continue
        if v is None or v == [] or v == "":
            continue
        if k == "score" and not is_ambiguous:
            continue
        if k == "active_window" and isinstance(v, dict):
            t = str(v.get("title") or "")[:55]
            p = str(v.get("process") or "")
            out[k] = f"{t} ({p})" if p else t
            continue
        if k in _LONG_TEXT_LIMITS and isinstance(v, str):
            lim = _LONG_TEXT_LIMITS[k]
            out[k] = v[:lim] + ("…" if len(v) > lim else "")
            continue
        if isinstance(v, str):
            out[k] = _shorten_home(v)
        elif isinstance(v, list):
            capped = []
            for item in v[:20]:
                if isinstance(item, dict):
                    clean_item = {
                        ik: _shorten_home(iv)
                        for ik, iv in item.items()
                        if iv is not None and iv != "" and ik not in ("score", "modified", "rect")
                    }
                    capped.append(clean_item)
                else:
                    capped.append(_shorten_home(item))
            out[k] = capped
        else:
            out[k] = v

    # Progressive list tail trimming if serialized payload still exceeds token budget
    try:
        encoded = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > max_json_chars:
            for list_key in ("controls", "windows", "open_windows", "browser_tabs", "results", "items", "lines", "matches", "links", "citations"):
                val = out.get(list_key)
                if isinstance(val, list) and len(val) > 5:
                    while len(val) > 5 and len(json.dumps(out, ensure_ascii=False, separators=(",", ":"))) > max_json_chars:
                        val.pop()
                    out["truncated"] = True
    except Exception:
        pass
    return out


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
        hidden = {"list_windows", "get_screen_info", "wait"}
        if not getattr(self.bridge, "enable_overlay", False):
            hidden.add("overlay_annotation")
        decls = [spec.to_declaration() for name, spec in self._specs.items() if name not in hidden]
        if include_standby:
            decls.append(
                types.FunctionDeclaration(
                    name="enter_standby",
                    behavior=types.Behavior.BLOCKING,
                    description="Return to wake-word standby on goodbye/pause/sleep.",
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
            return _compact_result(result)
        except Exception as exc:
            return {
                "ok": False,
                "verified": False,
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
            # Fast-path for non-PDF opens: avoid running search_files() twice!
            if not wants_pdf_nav:
                before_fg = get_foreground_window_info()
                res = self.bridge.navigator.open_file_or_folder(
                    query_or_path=query_or_path,
                    file_type=file_type,
                    folder=folder,
                    reveal_in_explorer=reveal,
                )
                return self.bridge._verify_launch_or_open(before_fg, res)

            # Auto-refresh once if index returns 0 hits
            search = self.bridge.navigator.search_files(
                query=query_or_path, file_type=file_type, folder=folder, limit=5
            )
            if search.get("ok") and not search.get("results"):
                self.bridge.navigator.rebuild_index()
                search = self.bridge.navigator.search_files(
                    query=query_or_path, file_type=file_type, folder=folder, limit=5
                )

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
        time.sleep(0.08)
        after_fg = get_foreground_window_info()
        win_changed = (
            after_fg.get("hwnd") != before_fg.get("hwnd")
            or after_fg.get("title") != before_fg.get("title")
        )
        delta = 0.0
        visual_changed = False
        if not win_changed:
            after_thumb = capture_window_thumbnail_gray(after_fg.get("hwnd") or None)
            delta = compute_delta_pct(before_thumb, after_thumb)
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
                description="Native Core Audio volume/mute (master or per-app). Always report verified volume_after.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["get", "set", "change", "mute", "unmute", "toggle_mute", "list_apps"],
                        },
                        "level": {"type": "INTEGER", "description": "0..100 (for set)"},
                        "delta": {"type": "INTEGER", "description": "+/-% (for change)"},
                        "app_name": {"type": "STRING", "description": "Optional app (spotify, opera)"},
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
                description="Native WMI screen brightness (0-100%). Report brightness_after.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["get", "set", "change"]},
                        "level": {"type": "INTEGER"},
                        "delta": {"type": "INTEGER"},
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
                description="Native media playback control (Spotify, YouTube, VLC).",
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
                description="Read PC telemetry: battery, audio/brightness, time/date, or clipboard.",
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
                description="Fast fuzzy search across PC files & folders (Desktop, Documents, Downloads, UV, OneDrive).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING"},
                        "file_type": {"type": "STRING", "description": "pdf, doc, excel, ppt, image, video, code, folder"},
                        "folder": {"type": "STRING", "description": "bureau, documents, downloads, uv, or path"},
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
                description="Open any file, folder, or PDF (supports page=N or search_in_pdf='topic').",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query_or_path": {"type": "STRING"},
                        "file_type": {"type": "STRING"},
                        "folder": {"type": "STRING"},
                        "page": {"type": "INTEGER", "description": "1-based PDF page"},
                        "search_in_pdf": {"type": "STRING", "description": "Locate topic in PDF & open page"},
                        "reveal_in_explorer": {"type": "BOOLEAN"},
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
                description="List items in a folder or shortcut (bureau, documents, downloads, uv).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "path_or_shortcut": {"type": "STRING"},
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
                description="List recently modified/opened files (optional file_type filter).",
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
                description="Launch installed Windows app by name or path (opera, chrome, vscode, notion, anki, word, etc.).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "app_name_or_path": {"type": "STRING"},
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
                description="Native PDF/document navigation: goto_page, next/prev_page, scroll, zoom, find_text, inspect/search_pdf.",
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
                        "page": {"type": "INTEGER"},
                        "steps": {"type": "INTEGER"},
                        "query": {"type": "STRING"},
                        "window_title": {"type": "STRING"},
                        "pdf_path": {"type": "STRING"},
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
                description="Verified smooth scrolling for PDFs, web pages, and apps.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "direction": {
                            "type": "STRING",
                            "enum": ["down", "up", "page_down", "page_up", "top", "bottom"],
                        },
                        "amount": {"type": "STRING", "enum": ["small", "medium", "large"]},
                        "repeat": {"type": "INTEGER"},
                        "title_substring": {"type": "STRING"},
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
                description="Native browser control (Opera/Edge/Chrome): search, open_url, list_tabs, switch_tab, navigation.",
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
                        "query": {"type": "STRING", "description": "Search query or tab title"},
                        "site": {
                            "type": "STRING",
                            "enum": ["google", "youtube", "wikipedia", "github", "maps", "scholar", "reddit", "amazon"],
                        },
                        "url": {"type": "STRING"},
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
                description="List open windows (hwnd, title, process, minimized, off_screen).",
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
                read_only_actions=frozenset({"list"}),
                needs_post_frame=True,
                description="Win32 windows: list, focus, bring_to_primary (off-screen rescue), snap, minimize/maximize/close.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "list",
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
                        "title_substring": {"type": "STRING"},
                        "hwnd": {"type": "INTEGER"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: (
                    {
                        "ok": True,
                        "verified": True,
                        "windows": [
                            {
                                "hwnd": w["hwnd"],
                                "title": w["title"][:60],
                                "process": w["process"],
                                **({"minimized": True} if w["minimized"] else {}),
                                **({"off_screen": True} if w.get("off_screen") else {}),
                            }
                            for w in enumerate_windows(include_minimized=True)[:20]
                        ],
                    }
                    if str(a.get("action", "")).lower() == "list"
                    else window_action(**a)
                ),
            )
        )

        # --- 4b. Deep Reasoning, Screen Analysis, PDF Reading & Workspace Orientation ---
        self.register(
            ToolSpec(
                name="deep_think_and_research",
                domain="reasoning",
                mutating=False,
                needs_post_frame=False,
                description="Reasoning/prediction/analysis + on-demand screenshot via gemini-4-helium (or gemini-3.5-flash-lite when task_type='fast').",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "question": {"type": "STRING"},
                        "include_screen": {"type": "BOOLEAN", "description": "Attach high-res screenshot (default true)"},
                        "use_web_search": {"type": "BOOLEAN"},
                        "detail_level": {"type": "STRING", "enum": ["concise", "detailed"]},
                        "task_type": {"type": "STRING", "enum": ["fast", "reasoning"]},
                    },
                    "required": ["question"],
                },
                handler=lambda a: deep_think_and_research(**a),
            )
        )

        self.register(
            ToolSpec(
                name="verify_screen_visual",
                domain="verification",
                mutating=False,
                needs_post_frame=False,
                description="MANDATORY real screenshot verification whenever user doubts/asks if something is displayed or at page N (never rely on memory or OCR alone!).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "expectation": {"type": "STRING", "description": "What to verify on screen e.g. 'PDF PHYSH1001_MS_Ch02 à la page 27'"},
                    },
                    "required": ["expectation"],
                },
                handler=lambda a: verify_screen_visual(**a),
            )
        )

        self.register(
            ToolSpec(
                name="get_workspace_context",
                domain="reasoning",
                mutating=False,
                needs_post_frame=False,
                description="One-shot snapshot: active window, open/off-screen windows, browser tabs, PDF, volume, brightness.",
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
                description="Extract exact text from a PDF page via PyMuPDF.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "pdf_path": {"type": "STRING"},
                        "page": {"type": "INTEGER"},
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
                description="Cited real-time web research (Perplexity Sonar or free DuckDuckGo+Gemini fallback).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING"},
                        "mode": {"type": "STRING", "enum": ["fast", "deep"]},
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
                description="Extract webpage Markdown (scrape), site links (map), or search via Firecrawl/Playwright.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "url_or_query": {"type": "STRING"},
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
                description="Background Playwright Chromium automation (goto, read_page, click, fill, press_key, screenshot, close).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["goto", "read_page", "click", "fill", "press_key", "screenshot", "close"],
                        },
                        "url": {"type": "STRING"},
                        "selector_or_text": {"type": "STRING"},
                        "text": {"type": "STRING"},
                        "submit": {"type": "BOOLEAN"},
                        "headless": {"type": "BOOLEAN"},
                        "wait_seconds": {"type": "NUMBER"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: playwright_automate(**a),
            )
        )

        # --- 5. Semantic UI Automation (agent-desktop + UIA + WinRT OCR) & Productivity ---
        self.register(
            ToolSpec(
                name="click_ui_element",
                domain="ui_control",
                mutating=True,
                needs_post_frame=True,
                description="Click button/tab/menu/link by @eN ref or NAME (agent-desktop -> UIA -> OCR fallback).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING"},
                        "ref": {"type": "STRING", "description": "Short ref from list_ui_controls e.g. @e3"},
                        "control_type": {"type": "STRING"},
                        "window_title": {"type": "STRING"},
                        "action": {
                            "type": "STRING",
                            "enum": ["invoke", "click", "double_click", "right_click", "focus"],
                        },
                    },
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
                description="Type text into input/search field by @eN ref or NAME.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "field_name": {"type": "STRING"},
                        "ref": {"type": "STRING"},
                        "text": {"type": "STRING"},
                        "submit": {"type": "BOOLEAN"},
                        "clear_first": {"type": "BOOLEAN"},
                        "window_title": {"type": "STRING"},
                    },
                    "required": ["text"],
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
                description="List clickable controls with @eN refs (agent-desktop Rust / COM UIA).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "window_title": {"type": "STRING"},
                        "filter_text": {"type": "STRING"},
                        "control_type": {"type": "STRING"},
                        "limit": {"type": "INTEGER"},
                    },
                },
                handler=lambda a: list_ui_controls(**a),
            )
        )

        self.register(
            ToolSpec(
                name="find_screen_text",
                domain="ui_control",
                mutating=False,
                needs_post_frame=False,
                description="Local Windows 11 OCR: read visible screen/window text with 0 video tokens.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING"},
                        "window_title": {"type": "STRING"},
                        "region": {"type": "STRING", "enum": ["active_window", "full"]},
                        "limit": {"type": "INTEGER"},
                    },
                },
                handler=lambda a: find_screen_text(**a),
            )
        )

        self.register(
            ToolSpec(
                name="click_screen_text",
                domain="ui_control",
                mutating=True,
                needs_post_frame=True,
                description="Click any visible text via local WinRT OCR (scanned PDFs, canvas, custom apps, 0 video tokens).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "text": {"type": "STRING"},
                        "action": {"type": "STRING", "enum": ["click", "double_click", "right_click"]},
                        "window_title": {"type": "STRING"},
                        "region": {"type": "STRING", "enum": ["active_window", "full"]},
                        "occurrence": {"type": "INTEGER"},
                    },
                    "required": ["text"],
                },
                handler=lambda a: click_screen_text(**a, engine=self.bridge.engine),
            )
        )

        self.register(
            ToolSpec(
                name="clipboard_action",
                domain="productivity",
                mutating=True,
                read_only_actions=frozenset({"get"}),
                needs_post_frame=False,
                description="Get/set clipboard, copy selection (Ctrl+C), or paste (Ctrl+V).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["get", "set", "copy_selection", "paste"]},
                        "text": {"type": "STRING"},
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
                description="Set, list, or cancel a Windows timer with chime.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["set", "list", "cancel"]},
                        "seconds": {"type": "INTEGER"},
                        "minutes": {"type": "NUMBER"},
                        "label": {"type": "STRING"},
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
                description="Quick Windows action: lock_screen, show_desktop, task_view, or screenshot_to_desktop.",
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
                description="Return monitor size, active window, and cursor position.",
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
                description="LAST-RESORT raw mouse click/move/drag only if click_ui_element fails.",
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
                description="LAST-RESORT keyboard typing/shortcut (forbidden for volume/media/scroll/tabs/PDF).",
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
                description="Draw or clear visual highlights on the UpDive overlay.",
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
                description="Wait briefly (0.1-10s) for an app or dialog.",
                parameters={
                    "type": "OBJECT",
                    "properties": {"seconds": {"type": "NUMBER"}},
                },
                handler=lambda a: self.bridge.engine.wait(**a),
            )
        )
