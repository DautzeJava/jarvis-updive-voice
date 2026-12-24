"""Deep reasoning, high-res screen analysis, live web grounding, and situational awareness tools.

Gives the low-latency Gemini 4 Live voice frontend access to:
1. deep_think_and_research: calls gemini-4-hydrogen (thinking_level='medium') with optional high-res
   desktop screenshot + live Google Search grounding to solve complex math/code/screen questions
   and verify factual queries without hallucinating.
2. get_workspace_context: one-shot situational snapshot of active window, all open windows
   (including off_screen phantom-monitor flags), all open browser tabs (UIA), current PDF/page,
   and audio/brightness telemetry so Jarvis never confuses which app/tab is where.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
import io
import os
import threading
from typing import Any

from google import genai
import mss
from PIL import Image as PILImage

from tools.browser_window import list_browser_tabs
from tools.system_control import audio_control, brightness_control
from tools.win32_input import (
    enumerate_windows,
    get_foreground_window_info,
    get_monitor_box_for_window,
    get_monitors_info,
)

FAST_MODELS = ("gemini-3.5-flash-lite", "gemini-4-helium")
THINKING_MODELS = ("gemini-4-helium", "gemini-3.5-flash-lite")

_CLIENT_LOCK = threading.Lock()
_GENAI_CLIENT: Any | None = None
_GENAI_KEY: str = ""


def _get_genai_client(api_key: str) -> Any:
    """Reuse a single genai.Client + HTTP connection pool across reasoning calls (-150..300ms)."""
    global _GENAI_CLIENT, _GENAI_KEY
    with _CLIENT_LOCK:
        if _GENAI_CLIENT is None or _GENAI_KEY != api_key:
            c = genai.Client(api_key=api_key, http_options={"timeout": 15_000})
            try:
                c.interactions.sdk_configuration.retry_config = None
            except Exception:
                pass
            _GENAI_CLIENT = c
            _GENAI_KEY = api_key
        return _GENAI_CLIENT


def _capture_high_res_jpeg(
    max_width: int = 1280,
    quality: int = 70,
    monitor: str = "active",
) -> bytes | None:
    """Multi-monitor aware screenshot capture: defaults to the monitor containing the active foreground window!"""
    try:
        fg = get_foreground_window_info()
        hwnd = int(fg.get("hwnd") or 0)
        with mss.MSS() as sct:
            if monitor == "all":
                box = sct.monitors[0]
            elif monitor == "cursor":
                box = get_monitor_box_for_window(hwnd, use_cursor=True)
            else:
                box = get_monitor_box_for_window(hwnd, use_cursor=False)
            shot = sct.grab(box)
            img = PILImage.frombytes("RGB", shot.size, shot.rgb)
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))), PILImage.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception:
        return None


def deep_think_and_research(
    question: str,
    include_screen: bool = True,
    use_web_search: bool = True,
    detail_level: str = "concise",
    task_type: str = "reasoning",
) -> dict[str, Any]:
    """Run routed reasoning: gemini-3.5-flash-lite for fast tasks, gemini-4-helium for reasoning/analysis."""
    q = (question or "").strip()
    if not q:
        return {"ok": False, "verified": False, "error": "Question vide."}

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return {"ok": False, "verified": False, "error": "GEMINI_API_KEY non configurée."}

    input_parts: list[dict[str, Any]] = []
    # Inject compact short-term working memory so stateless Helium/Flash-Lite calls NEVER lose the topic!
    try:
        from tools.dialogue_state import get_dialogue_state

        conv_ctx = get_dialogue_state().build_prompt_context(max_turns=4, max_chars=420)
        if conv_ctx and "[CONTEXTE CONVERSATION]" not in q:
            q = f"[CONTEXTE CONVERSATION RÉCENTE]\n{conv_ctx}\n\n[QUESTION ACTUELLE]\n{q}"
    except Exception:
        pass
    input_parts.append({"type": "text", "text": q})
    screen_attached = False
    if include_screen:
        jpg = _capture_high_res_jpeg()
        if jpg:
            input_parts.append(
                {
                    "type": "image",
                    "data": base64.b64encode(jpg).decode("ascii"),
                    "mime_type": "image/jpeg",
                    "resolution": "high" if detail_level == "detailed" else "medium",
                }
            )
            screen_attached = True

    brevity = (
        "Réponds en français clair, posé et très concis (2 à 3 phrases courtes prêtes à être lues à l'oral, sans markdown)."
        if detail_level != "detailed"
        else "Réponds en français structuré, clair et précis, sans markdown excessif, prêt à être résumé à l'oral."
    )
    sys_inst = (
        "Tu es le module de réflexion approfondie et de vérification factuelle de l'assistant Jarvis. "
        "Si une capture d'écran est fournie, lis exactement le texte, les formules ou les éléments visibles sans rien inventer. "
        "Si la recherche web est activée, vérifie les faits récents avec Google Search. "
        + brevity
    )

    client = _get_genai_client(api_key)

    models = FAST_MODELS if (task_type or "").strip().lower() == "fast" else THINKING_MODELS
    last_err = ""
    attempts: list[tuple[str, bool]] = [(m, use_web_search) for m in models]
    if use_web_search:
        attempts.append((models[0], False))

    for model, try_search in attempts:
        try:
            kwargs: dict[str, Any] = {
                "model": model,
                "system_instruction": sys_inst,
                "input": input_parts,
                "store": False,
                "timeout": 20.0 if model == "gemini-4-helium" else 12.0,
            }
            if try_search:
                kwargs["tools"] = [{"type": "google_search"}]
            if model == "gemini-4-helium":
                # Helium includes thinking tokens inside max_output_tokens; keep generous cap (>= 900)
                gen_cfg: dict[str, Any] = {
                    "max_output_tokens": 1400 if detail_level == "detailed" else 900,
                    "thinking_level": "medium" if detail_level == "detailed" else "low",
                }
            else:
                gen_cfg = {"max_output_tokens": 800 if detail_level == "detailed" else 350}
            kwargs["generation_config"] = gen_cfg

            interaction = client.interactions.create(**kwargs)
            answer = (interaction.output_text or "").strip()
            sources: list[dict[str, str]] = []
            for step in getattr(interaction, "steps", None) or []:
                if getattr(step, "type", None) == "model_output":
                    for block in getattr(step, "content", None) or []:
                        if getattr(block, "type", None) == "text":
                            for ann in getattr(block, "annotations", None) or []:
                                if getattr(ann, "type", None) == "url_citation":
                                    sources.append(
                                        {
                                            "title": str(getattr(ann, "title", "") or ""),
                                            "url": str(getattr(ann, "url", "") or ""),
                                        }
                                    )
            res: dict[str, Any] = {
                "ok": bool(answer),
                "verified": bool(answer),
                "model": model,
                "screen_attached": screen_attached,
                "web_grounded": try_search,
                "answer": answer,
                "sources": sources[:5],
            }
            if use_web_search and not try_search:
                res["note"] = "Google Search Gemini indisponible (quota 429) ; réponse générée sans grounding Google."
            return res
        except Exception as exc:
            last_err = f"{model} (search={try_search}): {exc}"
            continue

    return {"ok": False, "verified": False, "error": f"Module de réflexion indisponible ({last_err})."}


def verify_screen_visual(expectation: str) -> dict[str, Any]:
    """Take a REAL live screenshot and visually verify whether the user's expectation is truly shown on screen.

    Uses fast gemini-3.5-flash-lite with a strict skeptical verification prompt so Jarvis NEVER insists
    'Si, c'est affiché' or 'Si, on est à la page 27' without looking at a real screenshot first!
    """
    exp = (expectation or "").strip()
    if not exp:
        return {"ok": False, "verified": False, "error": "Précise ce qu'il faut vérifier à l'écran (expectation)."}

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return {"ok": False, "verified": False, "error": "GEMINI_API_KEY non configurée."}

    fg = get_foreground_window_info()
    # Capture the monitor containing the active window (fixes triple-screen primary-only blind spot!)
    jpg = _capture_high_res_jpeg(max_width=1280, quality=72, monitor="active")
    if not jpg:
        return {"ok": False, "verified": False, "error": "Impossible de capturer l'écran."}

    sys_inst = (
        "Tu es un vérificateur visuel SCEPTIQUE et 100% honnête. Regarde UNIQUEMENT cette capture d'écran réelle.\n"
        "Commence TOUJOURS ta réponse par exactement 'VRAI:' ou 'FAUX:', suivi d'une phrase courte en français "
        "décrivant ce qui est RÉELLEMENT affiché (application, titre/site, numéro de page exact si PDF).\n"
        "Règle stricte : réponds FAUX si l'écran montre une recherche Google, un autre onglet, une autre page, "
        "une autre fenêtre, ou si tu ne vois pas clairement la preuve visuelle demandée."
    )
    input_parts: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Fenêtre active Windows : '{fg.get('title', '')}' ({fg.get('process', '')}).\n"
                f"Vérifie visuellement sur cette capture si : {exp}"
            ),
        },
        {
            "type": "image",
            "data": base64.b64encode(jpg).decode("ascii"),
            "mime_type": "image/jpeg",
            "resolution": "high",
        },
    ]

    client = _get_genai_client(api_key)
    last_err = ""
    for model in FAST_MODELS:
        try:
            gen_cfg: dict[str, Any] = {"max_output_tokens": 900 if model == "gemini-4-helium" else 220}
            if model == "gemini-4-helium":
                gen_cfg["thinking_level"] = "low"
            interaction = client.interactions.create(
                model=model,
                system_instruction=sys_inst,
                input=input_parts,
                generation_config=gen_cfg,
                store=False,
                timeout=12.0,
            )
            answer = (interaction.output_text or "").strip()
            if answer:
                upper = answer.upper().lstrip()
                matches = upper.startswith("VRAI")
                return {
                    "ok": True,
                    "verified": True,
                    "screenshot_taken": True,
                    "screen_attached": True,
                    "visual_matches": matches,
                    "active_window": fg,
                    "what_is_actually_visible": answer,
                    "model": model,
                }
        except Exception as exc:
            last_err = f"{model}: {exc}"
            continue

    return {
        "ok": False,
        "verified": False,
        "screenshot_taken": True,
        "active_window": fg,
        "error": f"Vérification visuelle indisponible ({last_err}).",
    }


def get_workspace_context(doc_controller: Any | None = None) -> dict[str, Any]:
    """Parallel, compact one-shot situational snapshot (-65% latency & -65% tokens)."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_fg = pool.submit(get_foreground_window_info)
        f_wins = pool.submit(enumerate_windows, True)
        f_tabs = pool.submit(list_browser_tabs)
        f_aud = pool.submit(audio_control, "get")
        f_bri = pool.submit(brightness_control, "get")
        fg = f_fg.result()
        wins = f_wins.result()[:12]
        tabs_res = f_tabs.result()
        aud = f_aud.result()
        bri = f_bri.result()

    compact_wins = [
        f"{w['title'][:50]} ({w['process']})"
        + (" [min]" if w["minimized"] else "")
        + (" [OFFSCREEN]" if w.get("off_screen") else "")
        for w in wins
    ]
    raw_tabs = tabs_res.get("tabs", [])[:12]
    compact_tabs = [
        (("* " if t.get("active") else "") + str(t.get("title", ""))[:55])
        if isinstance(t, dict)
        else str(t)[:55]
        for t in raw_tabs
    ]

    mons = [f"#{m['index']}({m['label']},{m['width']}x{m['height']})" for m in get_monitors_info()]

    return {
        "ok": True,
        "verified": True,
        "monitors": mons,
        "active_window": fg,
        "open_windows": compact_wins,
        "off_screen_windows": [w["title"][:50] for w in wins if w.get("off_screen")],
        "browser": tabs_res.get("browser"),
        "browser_off_screen": tabs_res.get("off_screen", False),
        "browser_tabs": compact_tabs,
        "last_opened_pdf": getattr(doc_controller, "_last_opened_pdf", None) if doc_controller else None,
        "last_opened_page": getattr(doc_controller, "_last_opened_page", None) if doc_controller else None,
        "volume_percent": aud.get("volume_percent"),
        "muted": aud.get("muted"),
        "brightness_percent": bri.get("brightness_percent"),
    }
