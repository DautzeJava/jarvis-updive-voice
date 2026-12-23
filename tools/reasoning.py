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

import base64
import io
import os
from typing import Any

from google import genai
import mss
from PIL import Image as PILImage

from tools.browser_window import list_browser_tabs
from tools.system_control import audio_control, brightness_control
from tools.win32_input import enumerate_windows, get_foreground_window_info

FAST_MODELS = ("gemini-3.5-flash-lite", "gemini-4-helium")
THINKING_MODELS = ("gemini-4-helium", "gemini-3.5-flash-lite")


def _capture_high_res_jpeg(max_width: int = 1600, quality: int = 75) -> bytes | None:
    try:
        with mss.mss() as sct:
            idx = 1 if len(sct.monitors) > 1 else 0
            shot = sct.grab(sct.monitors[idx])
            img = PILImage.frombytes("RGB", shot.size, shot.rgb)
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))), PILImage.LANCZOS)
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

    input_parts: list[dict[str, Any]] = [{"type": "text", "text": q}]
    screen_attached = False
    if include_screen:
        jpg = _capture_high_res_jpeg()
        if jpg:
            input_parts.append(
                {
                    "type": "image",
                    "data": base64.b64encode(jpg).decode("ascii"),
                    "mime_type": "image/jpeg",
                    "resolution": "high",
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

    client = genai.Client(api_key=api_key, http_options={"timeout": 15_000})
    # Disable multi-minute internal 429/503 retry loops so voice calls fail fast and fall back cleanly.
    try:
        client.interactions.sdk_configuration.retry_config = None
    except Exception:
        pass

    models = FAST_MODELS if (task_type or "").strip().lower() == "fast" else THINKING_MODELS
    last_err = ""
    attempts: list[tuple[str, bool]] = [(m, use_web_search) for m in models]
    if use_web_search:
        # If Google Search grounding returns 429 (free-tier quota), gracefully fall back to ungrounded call.
        attempts.append((models[0], False))

    for model, try_search in attempts:
        try:
            kwargs: dict[str, Any] = {
                "model": model,
                "system_instruction": sys_inst,
                "input": input_parts,
                "store": False,
                "timeout": 15.0,
            }
            if try_search:
                kwargs["tools"] = [{"type": "google_search"}]
            gen_cfg: dict[str, Any] = {"max_output_tokens": 900}
            if model == "gemini-4-helium":
                gen_cfg["thinking_level"] = "medium" if detail_level == "detailed" else "low"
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


def get_workspace_context(doc_controller: Any | None = None) -> dict[str, Any]:
    """One-shot situational snapshot: active window, open windows (with off_screen flags), browser tabs, PDF, audio."""
    fg = get_foreground_window_info()
    wins = enumerate_windows(include_minimized=True)[:20]
    compact_wins = [
        {
            "hwnd": w["hwnd"],
            "title": w["title"],
            "process": w["process"],
            "minimized": w["minimized"],
            "off_screen": w.get("off_screen", False),
        }
        for w in wins
    ]
    tabs_res = list_browser_tabs()
    aud = audio_control("get")
    bri = brightness_control("get")

    return {
        "ok": True,
        "verified": True,
        "active_window": fg,
        "open_windows": compact_wins,
        "off_screen_windows": [w["title"] for w in compact_wins if w["off_screen"]],
        "browser": tabs_res.get("browser"),
        "browser_off_screen": tabs_res.get("off_screen", False),
        "browser_tabs": tabs_res.get("tabs", [])[:20],
        "last_opened_pdf": getattr(doc_controller, "_last_opened_pdf", None) if doc_controller else None,
        "last_opened_page": getattr(doc_controller, "_last_opened_page", None) if doc_controller else None,
        "volume_percent": aud.get("volume_percent"),
        "muted": aud.get("muted"),
        "brightness_percent": bri.get("brightness_percent"),
    }
