"""Consolidated Single-Source-of-Truth ToolRegistry (20 Super-Cohesive BLOCKING Tools).

Architecture v3.0:
- Always-on-top multi-monitor HUD + sub-second instant display canvas (`hud_display`: cards, math plots,
  diagrams, bar charts, checklists, images, annotations, Paint export, voice repositioning)
- True Butler / Majordome suite (`butler_action`: daily briefing, persistent tasks, timed reminders,
  smart multi-action scenes, Pomodoro, Clipboard Butler, 0-token background watchdog)
- 3-Phase Parallel Swarm Research (`web_research(mode='swarm_research')`: Web + local memory + local PDFs -> Helium)
- Persistent local SQLite FTS5 memory (`memory_action`), Universal document reading (`document_action`),
  Safe Recycle Bin + ZIP (`file_action`), WinRT SMTC Media & Radios (`system_control`), Multi-monitor
  `window_action`, 3-Tier UI Control (`inspect_screen`, `interact_ui`), and full legacy aliases.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Callable

from google.genai import types

from tools import agent_desktop_client as ad_client
from tools.browser_window import browser_action, scroll_active_window, window_action
from tools.butler import butler_action
from tools.compaction import compact_result as _compact_result  # re-exported for tests
from tools.document_control import DocumentController
from tools.guardrails import check_keyboard_policy
from tools.memory_store import memory_action
from tools.productivity import archive_action, clipboard_action, quick_pc_action, timer_alarm, trash_file
from tools.reasoning import deep_think_and_research, get_workspace_context, verify_screen_visual
from tools.screen_ocr import click_screen_text, find_screen_text
from tools.system_control import (
    audio_control,
    brightness_control,
    media_control,
    radio_control,
    system_status,
    theme_control,
)
from tools.ui_control import click_ui_element, list_ui_controls, type_into_field
from tools.web_agents import firecrawl_scrape, perplexity_search, playwright_automate, swarm_research
from tools.web_images import pull_web_image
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
            act = str(args.get("action") or args.get("mode") or "").strip().lower()
            if act in self.read_only_actions:
                return False
            cat = str(args.get("category") or "").strip().lower()
            if cat == "status" or (cat == "media" and act == "now_playing"):
                return False
            if cat in ("brightness", "radio", "theme") and act == "get":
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
    """Central registry exposing 20 consolidated BLOCKING tools (+ full legacy alias dispatch)."""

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
                    description="Return to wake-word standby on goodbye/pause/sleep.",
                    parameters={"type": "OBJECT", "properties": {}},
                )
            )
        return decls

    def _map_legacy_call(self, name: str, raw_args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Transparently translate legacy v1 tool names into v2 consolidated tools."""
        a = dict(raw_args or {})
        if name == "open_file_or_folder":
            return "file_action", {"action": "open", **a}
        if name == "search_files":
            return "file_action", {"action": "search", "query_or_path": a.pop("query", ""), **a}
        if name == "list_directory":
            return "file_action", {"action": "list_dir", "query_or_path": a.pop("path_or_shortcut", "desktop"), **a}
        if name == "get_recent_files":
            return "file_action", {"action": "recent", **a}
        if name == "brightness_control":
            return "system_control", {"category": "brightness", **a}
        if name == "media_control":
            return "system_control", {"category": "media", **a}
        if name == "system_status":
            return "system_control", {"category": "status", "action": a.pop("info", "overview"), **a}
        if name == "quick_pc_action":
            return "system_control", {"category": "quick", **a}
        if name == "read_pdf_page":
            return "document_action", {"action": "read_page", **a}
        if name == "list_windows":
            return "window_action", {"action": "list", **a}
        if name == "get_workspace_context":
            return "window_action", {"action": "workspace_context"}
        if name == "list_ui_controls":
            return "inspect_screen", {"mode": "controls", "query": a.pop("filter_text", None), **a}
        if name == "find_screen_text":
            return "inspect_screen", {"mode": "ocr", **a}
        if name == "click_ui_element":
            return "interact_ui", {"action": a.pop("action", "invoke"), "target": a.pop("name", None), **a}
        if name == "type_into_field":
            return "interact_ui", {"action": "type", "target": a.pop("field_name", None), **a}
        if name == "click_screen_text":
            return "interact_ui", {"action": a.pop("action", "click"), "target": a.pop("text", None), "ocr_only": True, **a}
        if name == "perplexity_search":
            m = "deep_search" if str(a.pop("mode", "fast")).lower() == "deep" else "search"
            return "web_research", {"mode": m, "query_or_url": a.pop("query", ""), **a}
        if name == "firecrawl_scrape":
            return "web_research", {"mode": a.pop("mode", "scrape"), "query_or_url": a.pop("url_or_query", ""), **a}
        if name == "clipboard_action":
            act = str(a.pop("action", "get")).lower()
            mapped = {"get": "clipboard_get", "set": "clipboard_set", "copy_selection": "copy_selection", "paste": "paste"}.get(act, act)
            return "productivity_action", {"action": mapped, **a}
        if name == "timer_alarm":
            act = str(a.pop("action", "set")).lower()
            mapped = {"set": "timer_set", "list": "timer_list", "cancel": "timer_cancel"}.get(act, act)
            return "productivity_action", {"action": mapped, **a}
        if name == "mouse_action":
            return "raw_input", {"kind": "mouse", **a}
        if name == "keyboard_action":
            return "raw_input", {"kind": "keyboard", **a}
        if name == "overlay_annotation":
            act = str(a.pop("action", "draw")).strip().lower()
            return "hud_display", {"action": "hide" if act == "clear" else "annotate", **a}
        return name, a

    def execute(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        stop_reason = self.bridge.check_user_stop()
        if stop_reason:
            return {"ok": False, "verified": False, "stopped": True, "error": stop_reason}

        mapped_name, mapped_args = self._map_legacy_call(name, raw_args)
        spec = self._specs.get(mapped_name)
        if spec is None:
            return {"ok": False, "verified": False, "error": f"Outil inconnu : '{name}'"}

        args = _clean_kwargs(mapped_args, spec.parameters)
        required = spec.parameters.get("required") or []
        missing = [r for r in required if r not in args]
        if missing:
            return {
                "ok": False,
                "verified": False,
                "error": f"Paramètre(s) manquant(s) pour {mapped_name} : {', '.join(missing)}",
            }

        try:
            result = spec.handler(args)
            if not isinstance(result, dict):
                result = {"ok": True, "value": result}
            result.setdefault("ok", "error" not in result)
            result.setdefault("verified", bool(result.get("ok")))
            return _compact_result(result)
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"{type(exc).__name__}: {exc}"}

    # --- Handlers ---

    def _handle_system_control(self, args: dict[str, Any]) -> dict[str, Any]:
        cat = str(args.get("category") or "status").strip().lower()
        act = str(args.get("action") or "get").strip().lower()
        if cat == "brightness":
            return brightness_control(action=act, level=args.get("level"), delta=args.get("delta"))
        if cat == "media":
            return media_control(action=act if act != "get" else "now_playing")
        if cat == "radio":
            return radio_control(kind=str(args.get("target") or "bluetooth"), action=act)
        if cat == "theme":
            return theme_control(mode=act)
        if cat == "notifications":
            return ad_client.list_notifications(limit=int(args.get("limit") or 10))
        if cat == "quick":
            return quick_pc_action(action=act, region=str(args.get("region") or "full"))
        if cat == "status":
            info = act if act in ("overview", "battery", "audio_and_brightness", "clipboard_text", "time_and_date") else "overview"
            return system_status(info=info)
        return {"ok": False, "verified": False, "error": f"Catégorie système inconnue : '{cat}'"}

    def _handle_file_action(self, args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "open").strip().lower()
        q = str(args.get("query_or_path") or "").strip()
        file_type = args.get("file_type")
        folder = args.get("folder")
        limit = int(args.get("limit") or 8)

        if act == "search":
            if not q:
                return {"ok": False, "verified": False, "error": "Requête de recherche manquante (query_or_path)."}
            return self.bridge.navigator.search_files(query=q, file_type=file_type, folder=folder, limit=limit)
        if act == "list_dir":
            return self.bridge.navigator.list_directory(path_or_shortcut=q or folder or "desktop", limit=limit)
        if act == "recent":
            return self.bridge.navigator.get_recent_files(limit=limit, file_type=file_type)
        if act == "archive_list":
            return archive_action("list", archive_path=q)
        if act == "archive_extract":
            return archive_action("extract", archive_path=q, dest_dir=folder)
        if act == "trash":
            return trash_file(q)
        if act != "open":
            return {"ok": False, "verified": False, "error": f"Action fichier inconnue : '{act}'"}

        if not q:
            return {"ok": False, "verified": False, "error": "Nom ou chemin manquant (query_or_path)."}
        return self._open_file_or_folder_smart(
            query_or_path=q,
            file_type=file_type,
            folder=folder,
            page=args.get("page"),
            search_in_pdf=args.get("search_in_pdf"),
            reveal=bool(args.get("reveal_in_explorer", False)),
        )

    def _open_file_or_folder_smart(
        self,
        query_or_path: str,
        file_type: str | None = None,
        folder: str | None = None,
        page: int | None = None,
        search_in_pdf: str | None = None,
        reveal: bool = False,
    ) -> dict[str, Any]:
        """1-turn smart open: supports `~` paths, memory aliases, PDF page-count tie-breaker, and DocumentController tracking!"""
        wants_pdf_nav = (page is not None) or bool(search_in_pdf)
        if wants_pdf_nav and not file_type:
            file_type = "pdf"

        direct = Path(os.path.expandvars(query_or_path)).expanduser()
        target_path: Path | None = direct.resolve() if (direct.is_absolute() and direct.exists()) else None
        matched_meta: dict[str, Any] = {}

        if target_path is None:
            # Resolve folder shortcuts directly when no PDF navigation is requested
            if not wants_pdf_nav and not file_type:
                maybe_dir = self.bridge.navigator.resolve_folder_path(query_or_path)
                if maybe_dir is not None and maybe_dir.is_dir():
                    before_fg = get_foreground_window_info()
                    res = self.bridge.navigator._open_path(maybe_dir, reveal_in_explorer=reveal)
                    return self.bridge._verify_launch_or_open(before_fg, res)

            search = self.bridge.navigator.search_files(
                query=query_or_path, file_type=file_type, folder=folder, limit=6
            )
            if search.get("ok") and not search.get("results"):
                self.bridge.navigator.rebuild_index()
                search = self.bridge.navigator.search_files(
                    query=query_or_path, file_type=file_type, folder=folder, limit=6
                )
            if not search.get("ok"):
                return search
            results = list(search.get("results") or [])
            if not results:
                return {"ok": False, "verified": False, "error": f"Aucun fichier trouvé pour '{query_or_path}'."}

            # Smart 1-turn PDF page-count tie-breaker! (e.g. page=27 drops a 9-page PDF and keeps the 49-page PDF!)
            if page is not None and len(results) > 1:
                req_pg = int(page)
                feasible: list[dict[str, Any]] = []
                for r in results:
                    rp = Path(r["path"])
                    if rp.suffix.lower() == ".pdf" and rp.is_file():
                        try:
                            pc = self.docs._get_pdf_index(str(rp)).page_count
                            r = dict(r, page_count=pc)
                            if pc >= req_pg:
                                feasible.append(r)
                        except Exception:
                            feasible.append(r)
                if feasible:
                    results = feasible

            best = results[0]
            second_score = results[1]["score"] if len(results) > 1 else 0.0
            clear_winner = (
                len(results) == 1
                or (best["score"] - second_score >= 4.0)
                or (best["score"] >= 100.0 and second_score < 98.0)
            )
            if not (best["score"] >= 68.0 and clear_winner):
                enriched = []
                for r in results[:4]:
                    rp = Path(r["path"])
                    item = {"name": r["name"], "folder": rp.parent.name, "path": r["path"]}
                    if rp.suffix.lower() == ".pdf" and rp.is_file():
                        try:
                            item["pages"] = self.docs._get_pdf_index(str(rp)).page_count
                        except Exception:
                            pass
                    enriched.append(item)
                return {
                    "ok": False,
                    "verified": False,
                    "ambiguous": True,
                    "message": "Plusieurs fichiers correspondent ; demande lequel ouvrir.",
                    "candidates": enriched,
                }
            target_path = Path(best["path"])
            matched_meta = {
                "matched_name": best["name"],
                "other_candidates": [r["name"] for r in results[1:3]] if len(results) > 1 else [],
            }

        # ALWAYS open PDFs through DocumentController so `_last_opened_pdf` is tracked for subsequent `goto_page`!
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

    def _handle_inspect_screen(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "auto").strip().lower()
        win_title = args.get("window_title")
        query = args.get("query")
        limit = int(args.get("limit") or 20)
        if mode == "ocr":
            return find_screen_text(
                query=query,
                window_title=win_title,
                region=str(args.get("region") or "active_window"),
                limit=limit,
            )
        ui_res = list_ui_controls(
            window_title=win_title,
            filter_text=query,
            control_type=args.get("control_type"),
            limit=limit,
        )
        if mode == "auto" and (not ui_res.get("ok") or ui_res.get("count", 0) == 0):
            return find_screen_text(
                query=query,
                window_title=win_title,
                region=str(args.get("region") or "active_window"),
                limit=limit,
            )
        return ui_res

    def _handle_interact_ui(self, args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "invoke").strip().lower()
        if act == "batch":
            steps = args.get("batch_steps")
            if not isinstance(steps, list) or not steps:
                return {"ok": False, "verified": False, "error": "Paramètre batch_steps (liste) requis pour batch."}
            res = ad_client.run_batch(steps, stop_on_error=True)
            return {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")), "backend": "agent_desktop_batch", "data": res.get("data"), "error": res.get("error")}
        if act == "type":
            return type_into_field(
                field_name=args.get("target"),
                text=str(args.get("text") or ""),
                ref=args.get("ref"),
                submit=bool(args.get("submit", False)),
                clear_first=bool(args.get("clear_first", True)),
                window_title=args.get("window_title"),
                engine=self.bridge.engine,
            )
        if args.get("ocr_only"):
            return click_screen_text(
                text=str(args.get("target") or ""),
                action=act if act in ("click", "double_click", "right_click") else "click",
                window_title=args.get("window_title"),
                region=str(args.get("region") or "active_window"),
                occurrence=int(args.get("occurrence") or 1),
                engine=self.bridge.engine,
            )
        return click_ui_element(
            name=args.get("target"),
            ref=args.get("ref"),
            control_type=args.get("control_type"),
            window_title=args.get("window_title"),
            action=act,
            ocr_fallback=True,
            engine=self.bridge.engine,
        )

    def _handle_web_research(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "search").strip().lower()
        target = str(args.get("query_or_url") or "").strip()
        if mode == "swarm_research":
            return swarm_research(
                query=target,
                detail_level=str(args.get("detail_level") or "concise"),
                navigator=self.bridge.navigator,
                doc_controller=self.docs,
                bridge=self.bridge,
            )
        if mode in ("search", "deep_search"):
            return perplexity_search(
                query=target,
                mode="deep" if mode == "deep_search" else "fast",
                recency=args.get("recency"),
            )
        if mode in ("scrape", "map"):
            return firecrawl_scrape(
                url_or_query=target,
                mode=mode,
                max_chars=int(args.get("max_chars") or 1600),
            )
        return {"ok": False, "verified": False, "error": f"Mode web_research inconnu : '{mode}'"}

    def _handle_productivity(self, args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "").strip().lower()
        if act in ("clipboard_get", "clipboard_set", "copy_selection", "paste"):
            cb_act = {"clipboard_get": "get", "clipboard_set": "set"}.get(act, act)
            return clipboard_action(action=cb_act, text=args.get("text"))
        if act in ("timer_set", "timer_list", "timer_cancel"):
            tm_act = act.replace("timer_", "")
            return timer_alarm(
                action=tm_act,
                seconds=args.get("seconds"),
                minutes=args.get("minutes"),
                label=str(args.get("label") or "Minuteur Jarvis"),
            )
        return {"ok": False, "verified": False, "error": f"Action productivité inconnue : '{act}'"}

    def _handle_raw_input(self, args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "").strip().lower()
        if act in ("type_text", "press_key", "hotkey") or args.get("kind") == "keyboard":
            kb_args = {k: v for k, v in args.items() if k in ("action", "text", "key", "keys", "use_clipboard")}
            blocked = check_keyboard_policy(kb_args)
            if blocked is not None:
                return blocked
            fg_before = get_foreground_window_info()
            thumb_before = capture_window_thumbnail_gray(fg_before.get("hwnd") or None)
            kw = dict(kb_args)
            if self.bridge.using_updive and "key" in kw:
                single_key = kw.pop("key")
                if "keys" not in kw:
                    kw["keys"] = [single_key]
            res = self.bridge.engine.keyboard_action(**kw)
            if isinstance(res, dict):
                res.setdefault("ok", "error" not in res)
            return self._verify_gui(fg_before, thumb_before, res)

        m_args = {k: v for k, v in args.items() if k in ("action", "x", "y", "button", "clicks", "to_x", "to_y")}
        fg_before = get_foreground_window_info()
        thumb_before = capture_window_thumbnail_gray(fg_before.get("hwnd") or None)
        res = self.bridge.engine.mouse_action(**m_args)
        if isinstance(res, dict):
            res.setdefault("ok", "error" not in res)
        return self._verify_gui(fg_before, thumb_before, res)

    @staticmethod
    def _verify_gui(before_fg: dict[str, Any], before_thumb: Any, raw_result: dict[str, Any]) -> dict[str, Any]:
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
        return result

    def _handle_hud_display(self, args: dict[str, Any]) -> dict[str, Any]:
        hud = getattr(self.bridge, "hud", None)
        act = str(args.get("action") or "card").strip().lower()

        if act == "status":
            if hud is not None:
                return hud.get_status()
            return {"ok": True, "verified": True, "running": False, "message": "HUD non démarré."}

        if act == "hide":
            res = (
                hud.hide_display(target=str(args.get("target") or "all"), window_id=args.get("window_id"))
                if hud is not None
                else {"ok": True, "verified": True}
            )
            if getattr(self.bridge, "overlay", None) and not args.get("window_id"):
                self.bridge.clear_annotations()
            return res

        if act == "list":
            if hud is None:
                return {"ok": False, "verified": False, "error": "HUD non démarré."}
            return hud.list_windows()

        if act == "arrange":
            if hud is None:
                return {"ok": False, "verified": False, "error": "HUD non démarré."}
            return hud.arrange_windows(workspace_layout=str(args.get("workspace_layout") or "auto"))

        if act == "style":
            if hud is None:
                return {"ok": False, "verified": False, "error": "HUD non démarré."}
            res = hud.style_window(
                window_id=args.get("window_id"),
                font_scale=args.get("font_scale"),
                font_size=args.get("font_size"),
                font_delta=args.get("font_delta"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
                pinned=args.get("pinned"),
                title=args.get("title"),
                body=args.get("body"),
                formulas=args.get("formulas"),
                latex=args.get("latex"),
            )
            if res.get("ok"):
                try:
                    from config_manager import load_config, save_config

                    cfg = load_config()
                    if res.get("font_scale") is not None:
                        cfg["hud_font_scale"] = float(res["font_scale"])
                    if args.get("opacity") is not None:
                        cfg["hud_card_opacity"] = float(hud.card_opacity)
                    if args.get("acrylic") is not None:
                        cfg["hud_acrylic"] = bool(hud.acrylic)
                    save_config(cfg)
                except Exception:
                    pass
            return res

        if act == "move":
            if hud is None:
                return {"ok": False, "verified": False, "error": "HUD non démarré."}
            res = hud.reconfigure(
                monitor=args.get("monitor"),
                corner=args.get("corner"),
                opacity=args.get("opacity"),
                window_id=args.get("window_id"),
                x=args.get("x"),
                y=args.get("y"),
                position=args.get("position"),
            )
            if res.get("ok") and not args.get("window_id"):
                try:
                    from config_manager import load_config, save_config

                    cfg = load_config()
                    if args.get("monitor"):
                        cfg["hud_monitor"] = hud.monitor
                    if args.get("corner"):
                        cfg["hud_corner"] = hud.corner
                    if args.get("opacity") is not None:
                        cfg["hud_opacity"] = hud.opacity
                    save_config(cfg)
                except Exception:
                    pass
            return res

        if act == "annotate":
            if hud is not None and hud.get_status().get("running"):
                return hud.show_annotation(
                    kind=str(args.get("kind") or "box"),
                    x=int(args.get("x") or 100),
                    y=int(args.get("y") or 100),
                    width=int(args.get("width") or 220),
                    height=int(args.get("height") or 120),
                    to_x=args.get("to_x"),
                    to_y=args.get("to_y"),
                    label=args.get("label"),
                    color=str(args.get("color") or "#38BDF8"),
                    ttl_seconds=float(args.get("ttl_seconds") or 4.0),
                )
            draw_args = {k: v for k, v in args.items() if k in ("kind", "x", "y", "width", "height", "label")}
            if "kind" not in draw_args or "x" not in draw_args or "y" not in draw_args:
                return {"ok": False, "verified": False, "error": "annotate exige kind, x et y."}
            return self.bridge.draw_annotation(**draw_args)

        if hud is None or not hud.get_status().get("running"):
            return {"ok": False, "verified": False, "error": "Le HUD Jarvis est désactivé ou non démarré."}

        if act == "web_image":
            q = str(args.get("image_query") or args.get("title") or "").strip()
            pulled = pull_web_image(q)
            if not pulled.get("ok"):
                return pulled
            res = hud.show_image(
                image_path=pulled["image_path"],
                title=str(args.get("title") or pulled.get("title") or q),
                caption=f"{pulled.get('title') or q} ({pulled.get('source')})",
                is_photo=pulled.get("source") != "Wikimedia Commons",
                body=str(args.get("body") or ""),
                formulas=args.get("formulas"),
                monitor=args.get("monitor"),
                position=str(args.get("position") or "near_hud"),
                ttl_seconds=float(args.get("ttl_seconds") or 60.0),
                pinned=bool(args.get("pinned", False)),
                window_id=args.get("window_id"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
            )
            res["image_source"] = pulled.get("source")
            res["image_cached"] = pulled.get("cached", False)
            return res

        if act in ("card", "quiz"):
            img_path = args.get("image_path")
            img_caption = None
            img_is_photo = False
            if args.get("image_query") and not img_path:
                pulled = pull_web_image(str(args["image_query"]))
                if pulled.get("ok"):
                    img_path = pulled["image_path"]
                    img_caption = f"{pulled.get('title') or args['image_query']} ({pulled.get('source')})"
                    img_is_photo = pulled.get("source") != "Wikimedia Commons"
            return hud.show_card(
                title=str(args.get("title") or ("Quiz Interactif" if act == "quiz" else "Jarvis")),
                body=str(args.get("body") or ""),
                bullets=args.get("bullets"),
                code=args.get("code"),
                formulas=args.get("formulas"),
                latex=args.get("latex"),
                mermaid=args.get("mermaid"),
                choices=args.get("choices"),
                questions=args.get("questions"),
                correct_index=args.get("correct_index"),
                explanation=args.get("explanation"),
                layout=str(args.get("layout") or "auto"),
                blocks=args.get("blocks"),
                workspace_layout=args.get("workspace_layout"),
                badge=args.get("badge"),
                functions=args.get("functions"),
                x_range=args.get("x_range"),
                shapes=args.get("shapes"),
                bars=args.get("bars"),
                items=args.get("items"),
                image_path=img_path,
                image_caption=img_caption,
                image_is_photo=img_is_photo,
                subtitle=args.get("subtitle"),
                monitor=args.get("monitor"),
                position=args.get("position"),
                ttl_seconds=float(args.get("ttl_seconds") or (90.0 if act == "quiz" else 55.0)),
                pinned=bool(args.get("pinned", False)),
                window_id=args.get("window_id") or ("jarvis_quiz" if act == "quiz" else None),
                font_scale=args.get("font_scale"),
                font_size=args.get("font_size"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
                is_quiz=(act == "quiz"),
            )

        if act == "mermaid":
            return hud.show_card(
                title=str(args.get("title") or "Schéma Jarvis"),
                body=str(args.get("body") or ""),
                formulas=args.get("formulas"),
                latex=args.get("latex"),
                mermaid=str(args.get("mermaid") or ""),
                monitor=args.get("monitor"),
                position=str(args.get("position") or "near_hud"),
                ttl_seconds=float(args.get("ttl_seconds") or 60.0),
                pinned=bool(args.get("pinned", False)),
                window_id=args.get("window_id") or ("jarvis_quiz" if act == "quiz" else None),
                font_scale=args.get("font_scale"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
            )

        if act in ("diagram", "plot", "bar_chart", "checklist"):
            return hud.show_diagram(
                title=str(args.get("title") or "Visuel Jarvis"),
                kind=act,
                shapes=args.get("shapes"),
                functions=args.get("functions"),
                x_range=args.get("x_range"),
                bars=args.get("bars"),
                items=args.get("items"),
                width=int(args.get("width") or 560),
                height=int(args.get("height") or 380),
                monitor=args.get("monitor"),
                position=str(args.get("position") or "near_hud"),
                ttl_seconds=float(args.get("ttl_seconds") or 60.0),
                pinned=bool(args.get("pinned", False)),
                window_id=args.get("window_id") or ("jarvis_quiz" if act == "quiz" else None),
                font_scale=args.get("font_scale"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
            )

        if act == "image":
            return hud.show_image(
                image_path=str(args.get("image_path") or ""),
                title=args.get("title"),
                monitor=args.get("monitor"),
                position=str(args.get("position") or "near_hud"),
                ttl_seconds=float(args.get("ttl_seconds") or 45.0),
                pinned=bool(args.get("pinned", False)),
                window_id=args.get("window_id"),
                opacity=args.get("opacity"),
                acrylic=args.get("acrylic"),
            )

        return {"ok": False, "verified": False, "error": f"Action hud_display inconnue : '{act}'"}

    def _register_all(self) -> None:
        # 1. Audio (standalone: #1 most frequent voice command)
        self.register(
            ToolSpec(
                name="audio_control",
                domain="system_audio",
                mutating=True,
                read_only_actions=frozenset({"get", "list_apps"}),
                description="Windows Core Audio volume/mute (master or per-app). Report verified volume_after.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["get", "set", "change", "mute", "unmute", "toggle_mute", "list_apps"],
                        },
                        "level": {"type": "INTEGER"},
                        "delta": {"type": "INTEGER"},
                        "app_name": {"type": "STRING"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: audio_control(**a),
            )
        )

        # 2. Unified System Control (Brightness + WinRT SMTC Media + Wi-Fi/BT Radios + Dark Mode + Status + Quick + Notifications)
        self.register(
            ToolSpec(
                name="system_control",
                domain="system",
                mutating=True,
                read_only_actions=frozenset({"get", "now_playing", "overview", "battery", "audio_and_brightness", "clipboard_text", "time_and_date"}),
                description="OS control: brightness(get/set/change), media(now_playing/play/pause/toggle_play_pause/next/previous/stop), radio(wifi/bluetooth get/on/off/toggle), theme(dark/light/toggle/get), status(overview/battery/time_and_date), notifications, quick(lock_screen/show_desktop/task_view/screenshot_to_desktop).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "category": {
                            "type": "STRING",
                            "enum": ["brightness", "media", "radio", "theme", "status", "notifications", "quick"],
                        },
                        "action": {"type": "STRING"},
                        "level": {"type": "INTEGER"},
                        "delta": {"type": "INTEGER"},
                        "target": {"type": "STRING", "description": "wifi or bluetooth (for radio)"},
                        "region": {"type": "STRING", "enum": ["full", "active_window", "left_half", "right_half", "top_half", "bottom_half"]},
                        "limit": {"type": "INTEGER"},
                    },
                    "required": ["category"],
                },
                handler=self._handle_system_control,
            )
        )

        # 3. Unified File, Folder, PDF & Archive Control
        self.register(
            ToolSpec(
                name="file_action",
                domain="files",
                mutating=True,
                read_only_actions=frozenset({"search", "list_dir", "recent", "archive_list"}),
                needs_post_frame=True,
                description="Files/folders/PDFs/ZIPs: open (1-turn fuzzy + PDF page=N or search_in_pdf!), search, list_dir (also lists .zip!), recent, archive_list, archive_extract, trash (safe Recycle Bin).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["open", "search", "list_dir", "recent", "archive_list", "archive_extract", "trash"],
                        },
                        "query_or_path": {"type": "STRING"},
                        "file_type": {"type": "STRING"},
                        "folder": {"type": "STRING"},
                        "page": {"type": "INTEGER"},
                        "search_in_pdf": {"type": "STRING"},
                        "reveal_in_explorer": {"type": "BOOLEAN"},
                        "limit": {"type": "INTEGER"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_file_action,
            )
        )

        # 4. Launch Installed App
        self.register(
            ToolSpec(
                name="launch_app",
                domain="apps",
                mutating=True,
                needs_post_frame=True,
                description="Launch installed Windows app by name (opera, chrome, vscode, notion, anki, word, etc.).",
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

        # 5. Universal Document Intelligence & PDF Navigation (PyMuPDF + Microsoft MarkItDown)
        self.register(
            ToolSpec(
                name="document_action",
                domain="document",
                mutating=True,
                read_only_actions=frozenset({"get_info", "inspect_pdf", "search_pdf", "read_page", "read_document"}),
                needs_post_frame=True,
                description="PDF & Office (.docx/.pptx/.xlsx/.md) control: goto_page, next/prev/first/last_page, zoom_in/out/reset, find_text/next/prev, inspect_pdf, search_pdf, read_page, read_document.",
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
                                "zoom_in",
                                "zoom_out",
                                "zoom_reset",
                                "find_text",
                                "find_next",
                                "find_prev",
                                "inspect_pdf",
                                "search_pdf",
                                "read_page",
                                "read_document",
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

        # 6. Calibrated Smooth Scrolling
        self.register(
            ToolSpec(
                name="scroll_active_window",
                domain="scroll",
                mutating=True,
                needs_post_frame=True,
                description="Verified smooth scroll for PDFs, web pages, and apps (auto-clicks margin if focus is stuck).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "direction": {"type": "STRING", "enum": ["down", "up", "page_down", "page_up", "top", "bottom"]},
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

        # 7. Native Browser Control
        self.register(
            ToolSpec(
                name="browser_action",
                domain="browser",
                mutating=True,
                read_only_actions=frozenset({"get_current_tab", "list_tabs"}),
                needs_post_frame=True,
                description="Browser control (Opera/Edge/Chrome): search, open_url, list_tabs, switch_tab, tab/history nav.",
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
                        "query": {"type": "STRING"},
                        "site": {"type": "STRING", "enum": ["google", "youtube", "wikipedia", "github", "maps", "scholar", "reddit", "amazon"]},
                        "url": {"type": "STRING"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: browser_action(**a),
            )
        )

        # 8. Multi-Monitor Window & Workspace Control
        self.register(
            ToolSpec(
                name="window_action",
                domain="window",
                mutating=True,
                read_only_actions=frozenset({"list", "workspace_context"}),
                needs_post_frame=True,
                description="Multi-monitor windows & workspace: workspace_context, list, focus, bring_to_primary, move_to_monitor, snap_left/right/top/bottom, center, minimize/maximize/restore/close.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "workspace_context",
                                "list",
                                "focus",
                                "bring_to_primary",
                                "move_to_monitor",
                                "snap_left",
                                "snap_right",
                                "snap_top",
                                "snap_bottom",
                                "center",
                                "minimize",
                                "maximize",
                                "restore",
                                "close",
                            ],
                        },
                        "title_substring": {"type": "STRING"},
                        "hwnd": {"type": "INTEGER"},
                        "monitor": {"type": "STRING", "description": "primary, left, right, top, bottom, or 1..3"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: (
                    get_workspace_context(self.docs)
                    if str(a.get("action", "")).lower() == "workspace_context"
                    else (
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
                    )
                ),
            )
        )

        # 9. Unified Screen Inspection (agent-desktop @eN + COM UIA + WinRT OCR, 0 video tokens!)
        self.register(
            ToolSpec(
                name="inspect_screen",
                domain="ui_control",
                mutating=False,
                description="Inspect UI controls with @eN refs (controls) or read visible text via WinRT OCR (ocr/auto), 0 video tokens.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "mode": {"type": "STRING", "enum": ["auto", "controls", "ocr"]},
                        "query": {"type": "STRING"},
                        "window_title": {"type": "STRING"},
                        "control_type": {"type": "STRING"},
                        "region": {"type": "STRING", "enum": ["active_window", "full"]},
                        "limit": {"type": "INTEGER"},
                    },
                },
                handler=self._handle_inspect_screen,
            )
        )

        # 10. Unified 3-Tier UI Interaction (agent-desktop + batch -> COM UIA -> WinRT OCR fallback!)
        self.register(
            ToolSpec(
                name="interact_ui",
                domain="ui_control",
                mutating=True,
                needs_post_frame=True,
                description="Click/select/type on UI buttons/links/fields by @eN ref or visible target text (auto agent-desktop -> UIA -> WinRT OCR fallback; supports batch).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["invoke", "click", "select", "double_click", "right_click", "focus", "type", "batch"]},
                        "ref": {"type": "STRING"},
                        "target": {"type": "STRING"},
                        "text": {"type": "STRING"},
                        "submit": {"type": "BOOLEAN"},
                        "clear_first": {"type": "BOOLEAN"},
                        "window_title": {"type": "STRING"},
                        "control_type": {"type": "STRING"},
                        "region": {"type": "STRING", "enum": ["active_window", "full"]},
                        "ocr_only": {"type": "BOOLEAN"},
                        "occurrence": {"type": "INTEGER"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_interact_ui,
            )
        )

        # 11. Mandatory Visual Screenshot Verification (standalone for TurnActionGuard Vector 5!)
        self.register(
            ToolSpec(
                name="verify_screen_visual",
                domain="verification",
                mutating=False,
                description="MANDATORY real screenshot check (active monitor) whenever user doubts/asks if something is displayed or at page N.",
                parameters={
                    "type": "OBJECT",
                    "properties": {"expectation": {"type": "STRING"}},
                    "required": ["expectation"],
                },
                handler=lambda a: verify_screen_visual(**a),
            )
        )

        # 12. Routed Deep Reasoning & Screen Analysis (gemini-4-helium / gemini-3.5-flash-lite)
        self.register(
            ToolSpec(
                name="deep_think_and_research",
                domain="reasoning",
                mutating=False,
                description="Reasoning/analysis + on-demand screenshot via gemini-4-helium (or gemini-3.5-flash-lite if task_type='fast').",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "question": {"type": "STRING"},
                        "include_screen": {"type": "BOOLEAN"},
                        "use_web_search": {"type": "BOOLEAN"},
                        "detail_level": {"type": "STRING", "enum": ["concise", "detailed"]},
                        "task_type": {"type": "STRING", "enum": ["fast", "reasoning"]},
                    },
                    "required": ["question"],
                },
                handler=lambda a: deep_think_and_research(**a),
            )
        )

        # 13. Unified Web & Parallel Swarm Research (Perplexity + Firecrawl + DuckDuckGo + Swarm + Playwright)
        self.register(
            ToolSpec(
                name="web_research",
                domain="web_agent",
                mutating=False,
                description="Real-time cited web search (search/deep_search), parallel multi-source research swarm (swarm_research: Web+Memory+PDFs->Helium+HUD card), or webpage Markdown/links (scrape/map).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "mode": {"type": "STRING", "enum": ["search", "deep_search", "swarm_research", "scrape", "map"]},
                        "query_or_url": {"type": "STRING"},
                        "recency": {"type": "STRING", "enum": ["hour", "day", "week", "month", "year"]},
                        "detail_level": {"type": "STRING", "enum": ["concise", "detailed"]},
                        "max_chars": {"type": "INTEGER"},
                    },
                    "required": ["mode", "query_or_url"],
                },
                handler=self._handle_web_research,
            )
        )

        # 14. Stateful Background Browser Automation (Playwright)
        self.register(
            ToolSpec(
                name="playwright_automate",
                domain="web_agent",
                mutating=True,
                read_only_actions=frozenset({"read_page"}),
                description="Background Playwright Chromium automation (goto, read_page, click, fill, press_key, screenshot, close).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["goto", "read_page", "click", "fill", "press_key", "screenshot", "close"]},
                        "url": {"type": "STRING"},
                        "selector_or_text": {"type": "STRING"},
                        "text": {"type": "STRING"},
                        "submit": {"type": "BOOLEAN"},
                        "headless": {"type": "BOOLEAN"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: playwright_automate(**a),
            )
        )

        # 15. Persistent Local SQLite FTS5 Memory (aliases, preferences, facts, corrections)
        self.register(
            ToolSpec(
                name="memory_action",
                domain="memory",
                mutating=True,
                read_only_actions=frozenset({"search", "list"}),
                description="Persistent local memory across restarts: save/search/list/delete user preferences, folder aliases, notes, corrections.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["save", "search", "list", "delete"]},
                        "category": {"type": "STRING", "enum": ["alias", "preference", "fact", "correction"]},
                        "key": {"type": "STRING"},
                        "value": {"type": "STRING"},
                        "query": {"type": "STRING"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: memory_action(**a),
            )
        )

        # 16. Productivity (Clipboard + Windows 11 Toast Timers)
        self.register(
            ToolSpec(
                name="productivity_action",
                domain="productivity",
                mutating=True,
                read_only_actions=frozenset({"clipboard_get", "timer_list"}),
                description="Clipboard (clipboard_get/set, copy_selection, paste) and Windows 11 Toast timers (timer_set/list/cancel).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["clipboard_get", "clipboard_set", "copy_selection", "paste", "timer_set", "timer_list", "timer_cancel"],
                        },
                        "text": {"type": "STRING"},
                        "seconds": {"type": "INTEGER"},
                        "minutes": {"type": "NUMBER"},
                        "label": {"type": "STRING"},
                    },
                    "required": ["action"],
                },
                handler=self._handle_productivity,
            )
        )

        # 17. Last-Resort Raw Mouse / Keyboard (with Native-First policy guard)
        self.register(
            ToolSpec(
                name="raw_input",
                domain="gui",
                mutating=True,
                needs_post_frame=True,
                description="LAST-RESORT raw mouse (move/click/double_click/right_click/drag) or keyboard (type_text/press_key/hotkey). Forbidden for volume/media/scroll/tabs/PDF.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["move", "click", "double_click", "right_click", "drag", "type_text", "press_key", "hotkey"],
                        },
                        "x": {"type": "INTEGER"},
                        "y": {"type": "INTEGER"},
                        "button": {"type": "STRING", "enum": ["left", "right", "middle"]},
                        "to_x": {"type": "INTEGER"},
                        "to_y": {"type": "INTEGER"},
                        "text": {"type": "STRING"},
                        "key": {"type": "STRING"},
                        "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["action"],
                },
                handler=self._handle_raw_input,
            )
        )

        # 18. Context-Adaptive Generative Modular HUD (A2UI Bento + Interactive Quiz + KaTeX + Mermaid + Web Images + Tiling)
        self.register(
            ToolSpec(
                name="hud_display",
                domain="hud",
                mutating=True,
                read_only_actions=frozenset({"status", "list"}),
                description="Context-adaptive modular translucent HUD windows (zero focus theft): quiz (interactive A/B/C/D cards with optional KaTeX & hidden spoiler explanation), card (auto-adapts stack/split/bento layout with KaTeX + Mermaid + plots + web image_query + A2UI blocks), web_image, mermaid, style (font_delta/font_scale/opacity/acrylic), arrange (smart tiling: auto/study_split/side_by_side/dock_right/dock_left/grid_2x2/focus_center), plot, diagram, bar_chart, checklist, image, annotate, move, list, hide, status.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": ["quiz", "card", "web_image", "mermaid", "style", "diagram", "plot", "bar_chart", "checklist", "image", "annotate", "move", "arrange", "list", "hide", "status"],
                        },
                        "window_id": {"type": "STRING", "description": "Optional target modular window id or title substring"},
                        "title": {"type": "STRING"},
                        "subtitle": {"type": "STRING"},
                        "badge": {"type": "STRING"},
                        "layout": {"type": "STRING", "enum": ["auto", "stack", "split", "bento"], "description": "Card internal layout: auto (split when text+visual), stack, split (2-col), bento (multi-tile)"},
                        "workspace_layout": {"type": "STRING", "enum": ["auto", "study_split", "side_by_side", "dock_right", "dock_left", "grid_2x2", "focus_center"], "description": "Multi-window tiling preset across screen"},
                        "body": {"type": "STRING", "description": "Question text (for quiz) or prose with inline/block KaTeX $$...$$"},
                        "choices": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "For single quiz: 2-4 clickable answer choices (supports KaTeX, e.g. ['$F/2$', '$F/4$', '$2F$', '$F$'])"},
                        "questions": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "For multi-question quiz (e.g. 3 questions): array of {body, choices, correct_index, explanation} so clicking the right answer auto-advances INSTANTLY on screen!"},
                        "correct_index": {"type": "INTEGER", "description": "0-based index of right choice (hidden until user clicks or reveals!)"},
                        "explanation": {"type": "STRING", "description": "Hidden spoiler explanation shown only after user clicks/reveals"},
                        "blocks": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "A2UI Bento tiles: [{type:'formula'|'prose'|'bullets'|'code'|'callout'|'metric'|'mermaid'|'quiz', title, content, span:1|2}]"},
                        "formulas": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Pure LaTeX formulas rendered with KaTeX"},
                        "latex": {"type": "STRING", "description": "Single main LaTeX formula"},
                        "mermaid": {"type": "STRING", "description": "Mermaid.js diagram code"},
                        "image_query": {"type": "STRING", "description": "Search & instantly pop a scientific diagram or web image"},
                        "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "code": {"type": "STRING"},
                        "font_scale": {"type": "NUMBER", "description": "Text & LaTeX zoom multiplier (0.65 to 2.6, default 1.15)"},
                        "font_size": {"type": "INTEGER", "description": "Target body font size in pt"},
                        "font_delta": {"type": "STRING", "enum": ["bigger", "smaller"]},
                        "acrylic": {"type": "BOOLEAN"},
                        "functions": {"type": "ARRAY", "items": {"type": "OBJECT"}},
                        "x_range": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                        "shapes": {"type": "ARRAY", "items": {"type": "OBJECT"}},
                        "bars": {"type": "ARRAY", "items": {"type": "OBJECT"}},
                        "items": {"type": "ARRAY", "items": {"type": "OBJECT"}},
                        "image_path": {"type": "STRING"},
                        "kind": {"type": "STRING", "enum": ["box", "circle", "arrow", "label"]},
                        "x": {"type": "INTEGER"},
                        "y": {"type": "INTEGER"},
                        "to_x": {"type": "INTEGER"},
                        "to_y": {"type": "INTEGER"},
                        "width": {"type": "INTEGER"},
                        "height": {"type": "INTEGER"},
                        "label": {"type": "STRING"},
                        "color": {"type": "STRING"},
                        "monitor": {"type": "STRING"},
                        "corner": {"type": "STRING", "enum": ["top_right", "top_left", "bottom_right", "bottom_left"]},
                        "opacity": {"type": "NUMBER"},
                        "position": {"type": "STRING", "enum": ["near_hud", "center"]},
                        "ttl_seconds": {"type": "NUMBER"},
                        "pinned": {"type": "BOOLEAN"},
                        "target": {"type": "STRING", "enum": ["all", "card", "annotation"]},
                    },
                    "required": ["action"],
                },
                handler=self._handle_hud_display,
            )
        )

        # 19. True Butler / Majordome Suite (Briefing, Tasks, Reminders, Smart Scenes, Pomodoro, Clipboard Butler)
        self.register(
            ToolSpec(
                name="butler_action",
                domain="butler",
                mutating=True,
                read_only_actions=frozenset({"briefing", "task_list", "reminder_list", "scene_list", "pomodoro_status"}),
                description="Majordome assistant: briefing (weather/date/battery/tasks/reminders/notifications + HUD), task_add/list/done, reminder_set/list/cancel (due e.g. '+15m','14h30','demain 8h'), scene_run/save/list (etude/focus/travail/nuit/detente), pomodoro_start/stop/status, clipboard_butler (inspect/summarize/translate/explain/clean/extract_links/extract_tasks).",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "action": {
                            "type": "STRING",
                            "enum": [
                                "briefing",
                                "task_add",
                                "task_list",
                                "task_done",
                                "reminder_set",
                                "reminder_list",
                                "reminder_cancel",
                                "scene_run",
                                "scene_save",
                                "scene_list",
                                "pomodoro_start",
                                "pomodoro_stop",
                                "pomodoro_status",
                                "clipboard_butler",
                            ],
                        },
                        "title": {"type": "STRING", "description": "Task/reminder label or scene name (etude, focus, travail, nuit, detente)"},
                        "due": {"type": "STRING", "description": "Time spec: '+15m', '+1h30', '14h30', 'demain 8h'"},
                        "priority": {"type": "STRING", "enum": ["low", "normal", "high"]},
                        "repeat": {"type": "STRING", "enum": ["none", "daily", "weekdays", "weekly"]},
                        "id": {"type": "INTEGER"},
                        "city": {"type": "STRING"},
                        "subaction": {"type": "STRING", "enum": ["inspect", "summarize", "translate", "explain", "clean", "extract_links", "extract_tasks"]},
                        "scene_config": {"type": "OBJECT"},
                        "work_minutes": {"type": "INTEGER"},
                        "break_minutes": {"type": "INTEGER"},
                        "show_hud": {"type": "BOOLEAN"},
                        "copy_result": {"type": "BOOLEAN"},
                    },
                    "required": ["action"],
                },
                handler=lambda a: butler_action(**a, bridge=self.bridge),
            )
        )
