"""Comprehensive reliability, UIA semantic control, Silero VAD wake-word, native API & Gemini Live test suite."""

from __future__ import annotations

import asyncio
import ctypes
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
from google import genai
from google.genai import types

from config_manager import load_config, save_config
from file_navigator import _path_is_under
from jarvis_hud import JarvisHUD
from tools import agent_desktop_client as ad_client
from tools.browser_window import list_browser_tabs
from tools.butler import (
    butler_action,
    daily_briefing,
    get_butler_prompt_pulse,
    parse_time_spec,
    pomodoro_action,
    reminder_cancel,
    reminder_list,
    reminder_set,
    scene_list,
    task_add,
    task_done,
    task_list,
)
from tools.document_control import DocumentController, _resolve_default_pdf_viewer
from tools.dialogue_state import DialogueStateTracker
from tools.guardrails import TurnActionGuard
from tools.latex_renderer import render_latex_svg, split_text_and_latex
from tools.memory_store import close_connection, delete_memory, memory_action, resolve_alias, save_memory, search_memory
from tools.productivity import archive_action, clipboard_action, timer_alarm
from tools.reasoning import FAST_MODELS, THINKING_MODELS, deep_think_and_research, get_workspace_context, verify_screen_visual
from tools.registry import _compact_result
from tools.screen_awareness import SmartVisionGate, compute_dhash64, hamming_distance64
from tools.screen_ocr import find_screen_text, is_ocr_available
from tools.system_control import audio_control, brightness_control, media_control, system_status, theme_control
from tools.ui_control import _REF_CACHE, CachedRef, list_ui_controls
from tools.web_agents import firecrawl_scrape, perplexity_search, playwright_automate, swarm_research
from tools.web_images import pull_web_image
from tools.win32_input import INPUT, enumerate_windows, get_foreground_window_info, get_monitors_info, resolve_monitor
from updive_bridge import UpDiveDesktopBridge
from voice_mode import (
    CHUNK_SAMPLES,
    DEFAULT_LIVE_MODEL,
    DEFAULT_VOICE,
    STANDBY_SPEECH_REGEX,
)


def test_win32_struct_layout() -> None:
    if os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(INPUT) == 40
    print(f"[PASS] Win32 64-bit INPUT struct layout verified ({ctypes.sizeof(INPUT)} bytes).")


def test_config_manager() -> None:
    cfg = load_config()
    assert 0.15 <= cfg["wake_threshold"] <= 0.95
    assert 0.0 <= cfg["vad_threshold"] <= 0.95
    assert 1 <= cfg["wake_patience"] <= 6
    assert cfg["post_standby_cooldown"] >= 0.5
    save_config(cfg)
    cfg2 = load_config()
    assert cfg2["voice"] == cfg["voice"] and cfg2["wake_word"] == cfg["wake_word"]
    print(
        f"[PASS] ConfigStore verified (threshold={cfg['wake_threshold']}, vad={cfg['vad_threshold']}, "
        f"patience={cfg['wake_patience']}, cooldown={cfg['post_standby_cooldown']}s)."
    )


def test_registry_and_blocking_schemas() -> None:
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    decls = bridge.registry.build_declarations(include_standby=True)
    names = [d.name for d in decls]
    assert len(names) == len(set(names)), "Duplicate tool names!"
    # Consolidated v3.0 20-tool architecture (HUD + Butler + Swarm + Core PC)!
    expected = {
        "audio_control",
        "system_control",
        "file_action",
        "launch_app",
        "document_action",
        "scroll_active_window",
        "browser_action",
        "window_action",
        "inspect_screen",
        "interact_ui",
        "verify_screen_visual",
        "deep_think_and_research",
        "web_research",
        "playwright_automate",
        "memory_action",
        "productivity_action",
        "raw_input",
        "hud_display",
        "butler_action",
        "enter_standby",
    }
    assert expected.issubset(set(names)), f"Missing consolidated tools: {expected - set(names)}"
    assert len(decls) <= 20, f"Expected <=20 consolidated tools, got {len(decls)}"
    for d in decls:
        assert d.behavior == types.Behavior.BLOCKING, f"{d.name} is NOT BLOCKING!"

    web_spec = bridge.registry.get_spec("web_research")
    assert web_spec is not None and "swarm_research" in web_spec.parameters["properties"]["mode"]["enum"]
    ui_spec = bridge.registry.get_spec("interact_ui")
    assert ui_spec is not None and "ref" in ui_spec.parameters["properties"]
    assert "select" in ui_spec.parameters["properties"]["action"]["enum"]
    raw_spec = bridge.registry.get_spec("raw_input")
    assert raw_spec is not None and "scroll" not in raw_spec.parameters["properties"]["action"]["enum"]
    hud_spec = bridge.registry.get_spec("hud_display")
    assert hud_spec is not None and "plot" in hud_spec.parameters["properties"]["action"]["enum"]
    butler_spec = bridge.registry.get_spec("butler_action")
    assert butler_spec is not None and "briefing" in butler_spec.parameters["properties"]["action"]["enum"]

    # Verify central output compactor enforces token budget
    bloated = {
        "ok": True,
        "verified": True,
        "tool": "dummy",
        "domain": "test",
        "elapsed_ms": 12.3,
        "markdown": "A" * 5000,
        "items": [{"name": f"item_{i}", "path": str(Path.home() / "Desktop" / f"f{i}.pdf")} for i in range(40)],
    }
    compacted = _compact_result(bloated)
    assert "tool" not in compacted and "domain" not in compacted and "elapsed_ms" not in compacted
    assert len(compacted["markdown"]) <= 1502
    assert compacted["items"][0]["path"].startswith("~")

    # Verify Native-First Policy blocks both legacy `keyboard_action` alias and `raw_input`!
    vol_block = bridge.execute_tool("keyboard_action", {"action": "press_key", "key": "volumeup"})
    assert vol_block["ok"] is False and vol_block.get("redirect_tool") == "audio_control"
    media_block = bridge.execute_tool("raw_input", {"action": "press_key", "key": "playpause"})
    assert media_block["ok"] is False and media_block.get("redirect_tool") == "media_control"
    print(f"[PASS] ToolRegistry v2 ({len(decls)} consolidated BLOCKING tools + legacy aliases + compactor + Native-First Policy).")


def test_turn_action_guard_and_standby_net() -> None:
    # Volume hallucination
    g = TurnActionGuard()
    c1 = g.evaluate_turn("Le volume est maintenant à 30%.")
    assert c1 is not None and "audio_control" in c1

    # UI click hallucination
    g = TurnActionGuard()
    c_ui = g.evaluate_turn("J'ai cliqué sur Enregistrer.")
    assert c_ui is not None and "interact_ui" in c_ui

    # Productivity timer hallucination
    g = TurnActionGuard()
    c_tm = g.evaluate_turn("Le minuteur est lancé pour 5 minutes.")
    assert c_tm is not None and "productivity_action" in c_tm

    # Blind-spot regression: polite closing question ("veux-tu autre chose ?") MUST NOT disable the guard!
    g = TurnActionGuard()
    assert g.evaluate_turn("C'est fait, j'ai mis le volume à 30%. Veux-tu autre chose ?") is not None

    # Blind-spot regression: visual_matches=False MUST NOT allow Jarvis to insist "Oui, bien affiché"!
    g = TurnActionGuard()
    g.record_user_text("Tu l'as pas affiché.")
    g.record_outcome(
        "verify_screen_visual",
        "verification",
        mutating=False,
        result={"ok": True, "verified": True, "screenshot_taken": True, "visual_matches": False},
    )
    assert g.evaluate_turn("Oui, c'est bien affiché à l'écran.") is not None

    # Blind-spot regression: unverified mutating click (ok=True, verified=False) MUST trigger Vector 4!
    g = TurnActionGuard()
    g.record_outcome("interact_ui", "ui_control", mutating=True, result={"ok": True, "verified": False})
    assert g.evaluate_turn("J'ai cliqué sur Mes Cours.") is not None

    # Read-only bypass
    g = TurnActionGuard()
    g.record_outcome("list_ui_controls", "ui_control", mutating=False, result={"ok": True, "verified": True})
    assert g.evaluate_turn("J'ai cliqué sur Lecture !") is not None

    # Legitimate click passes
    g = TurnActionGuard()
    g.record_outcome("click_ui_element", "ui_control", mutating=True, result={"ok": True, "verified": True})
    assert g.evaluate_turn("J'ai cliqué sur Enregistrer.") is None

    # Present-tense fake display claim (caught from real jarvis.log!)
    g = TurnActionGuard()
    assert g.evaluate_turn("Je t'affiche les résultats de recherche à l'écran.") is not None

    # Vector 5: User challenge anti-denial (must take real screenshot before saying "Si/Oui"!)
    g = TurnActionGuard()
    g.record_user_text("Ouais bah non, tu y es pas.")
    c_ch1 = g.evaluate_turn("Si, je suis à la page 27.")
    assert c_ch1 is not None and "verify_screen_visual" in c_ch1

    # OCR alone is NOT enough when user says "Tu hallucines / Tu l'as pas affiché"!
    g = TurnActionGuard()
    g.record_user_text("Non, non, tu hallucines, tu l'as pas affiché.")
    g.record_outcome("find_screen_text", "ui_control", mutating=False, result={"ok": True, "verified": True})
    c_ch2 = g.evaluate_turn("Oui, la page 27 est bien affichée à l'écran.")
    assert c_ch2 is not None and "verify_screen_visual" in c_ch2

    # Real screenshot check satisfies Vector 5
    g = TurnActionGuard()
    g.record_user_text("Tu l'as pas affiché.")
    g.record_outcome(
        "verify_screen_visual",
        "verification",
        mutating=False,
        result={"ok": True, "verified": True, "screenshot_taken": True, "visual_matches": True},
    )
    assert g.evaluate_turn("Oui, le document est bien affiché à l'écran.") is None

    # Standby speech safety net
    assert STANDBY_SPEECH_REGEX.search("Au revoir ! Je me remets en veille.")
    assert STANDBY_SPEECH_REGEX.search("D'accord, je me mets en veille.")

    # DialogueStateTracker: multi-turn quiz continuity + elliptical follow-up + amnesia catcher + persistence
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        dbp = str(Path(td) / "test_dst.db")
        try:
            dst = DialogueStateTracker(db_path=dbp)
            dst.record_turn(
                "Fais-moi un quiz sur mon cours de physique électrostatique s'il te plaît",
                "Voici une question de quiz sur la loi de Coulomb.",
                tools_used=["hud_display"],
            )
            dst.record_tool_event(
                "hud_display",
                {"action": "card", "title": "Quiz Express", "body": "Comment varie la force électrostatique si r double ?"},
                {"ok": True},
            )
            assert "électrostatique" in dst.active_topic.lower() or "physique" in dst.active_topic.lower(), f"Bad topic: {dst.active_topic}"
            assert dst.active_mode == "quiz"
            assert dst.is_elliptical_followup("Donne-moi une autre question, s'il te plaît.") is True

            # Amnesia catcher catches Jarvis asking "quel sujet ?" on elliptical follow-up!
            fix = dst.check_amnesia_response(
                "Donne-moi une autre question, s'il te plaît.",
                "Souhaitez-vous explorer un sujet scientifique, philosophique, ou plutôt un casse-tête logique ?",
            )
            assert fix is not None and "physique" in fix.lower(), f"Amnesia catcher missed: {fix}"

            # Verify persistence across reconnect/standby & compression anchor generation
            dst2 = DialogueStateTracker(db_path=dbp)
            assert dst2.active_topic == dst.active_topic and dst2.active_mode == "quiz"
            anchor = dst2.build_compression_anchor()
            assert "physique" in anchor.lower() and "NE DONNE JAMAIS LA RÉPONSE" in anchor
        finally:
            close_connection()
    print("[PASS] TurnActionGuard (7 vectors) + DialogueStateTracker (quiz/follow-up continuity & amnesia catcher) verified.")


def test_silero_vad_wakeword_silence() -> None:
    from openwakeword.model import Model

    m = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx", vad_threshold=0.35)
    m.reset()
    vad = getattr(m, "vad", None)
    assert vad is not None, "Silero VAD failed to initialize!"
    vad.reset_states()
    vad.prediction_buffer.clear()

    zeros = np.zeros(CHUNK_SAMPLES, dtype=np.int16)
    scores = [max(m.predict(zeros).values()) for _ in range(20)]
    assert max(scores) < 0.05, f"False trigger on digital silence: max={max(scores)}"
    print(f"[PASS] openWakeWord + Silero VAD (0.35) silence stability verified (max={max(scores):.4f}).")


def test_semantic_uia_and_productivity() -> None:
    wins = enumerate_windows(include_minimized=False)
    assert wins, "Expected at least one visible window"
    ui_res = list_ui_controls(limit=15)
    assert ui_res["ok"] and ui_res["verified"], f"list_ui_controls failed: {ui_res}"

    # Verify agent-desktop Rust binary + WinRT OCR engine + _RefCache
    ad_ok = ad_client.is_available()
    assert ad_ok, "Expected agent-desktop.exe installed in %LOCALAPPDATA%\\Jarvis\\bin!"
    ad_wins = ad_client.list_windows_cached(force_refresh=True)
    assert isinstance(ad_wins, list) and len(ad_wins) > 0, "agent-desktop list-windows returned empty!"

    assert is_ocr_available(), "Expected native Windows 11 WinRT OCR engine!"
    ocr_res = find_screen_text(region="active_window", limit=15)
    assert ocr_res["ok"] and ocr_res["verified"] and ocr_res["count"] > 0, f"WinRT OCR failed: {ocr_res}"

    _REF_CACHE.store_snapshot(
        12345,
        [CachedRef("@e1", "@s1:e1", "agent_desktop", 12345, "w-12345", "TestBtn", "button", (10, 20), 9999999999.0)],
    )
    assert _REF_CACHE.resolve("@e1") is not None and _REF_CACHE.resolve("e1") is not None

    cb = clipboard_action("get")
    assert cb["ok"]

    t_set = timer_alarm("set", seconds=120, label="test_jarvis_timer")
    assert t_set["ok"] and t_set["duration_seconds"] == 120
    t_list = timer_alarm("list")
    assert any(t["label"] == "test_jarvis_timer" for t in t_list["timers"])
    t_can = timer_alarm("cancel", label="test_jarvis_timer")
    assert t_can["ok"]
    print(
        f"[PASS] 3-Tier UI ({ui_res.get('backend')} {ui_res['count']} controls in {ui_res['elapsed_ms']}ms | "
        f"agent-desktop {len(ad_wins)} wins | WinRT OCR {ocr_res['count']} lines in {ocr_res['elapsed_ms']}ms) "
        f"+ Clipboard & Timer verified."
    )


def test_native_audio_brightness_and_pdf() -> None:
    before = audio_control("get")
    assert before["ok"] and before["verified"]
    orig_vol = int(before["volume_percent"])
    orig_muted = bool(before["muted"])
    test_vol = orig_vol - 2 if orig_vol >= 4 else orig_vol + 2
    try:
        ch = audio_control("set", level=test_vol)
        assert ch["ok"] and ch["verified"] and abs(ch["volume_after"] - test_vol) <= 2
    finally:
        audio_control("set", level=orig_vol)
        audio_control("mute" if orig_muted else "unmute")

    bri = brightness_control("get")
    assert bri["ok"] and bri["verified"]
    st = system_status("overview")
    assert st["ok"] and "time" in st

    viewer_exe, viewer_name = _resolve_default_pdf_viewer()
    assert viewer_exe is not None
    pdfs = list(Path(r"C:\Users\studi\Desktop\UV").rglob("*.pdf"))
    sample_pdf = max(pdfs, key=lambda p: p.stat().st_size if p.stat().st_size < 15_000_000 else 0)
    dc = DocumentController()
    info = dc.inspect_pdf(str(sample_pdf))
    sr = dc.search_pdf(str(sample_pdf), "de")
    pg1 = dc.read_pdf_page(str(sample_pdf), page=1)
    assert info["ok"] and sr["ok"] and pg1["ok"] and len(pg1["text"]) > 10
    assert _path_is_under(r"c:\users\studi\desktop\uv\math", r"c:\users\studi\desktop\uv")
    assert not _path_is_under(r"c:\users\studi\desktop\uv_backup\math", r"c:\users\studi\desktop\uv")

    ctx = get_workspace_context(dc)
    assert ctx["ok"] and "open_windows" in ctx and "browser_tabs" in ctx
    think = deep_think_and_research(
        "Combien font 17 multiplié par 23 ? Réponds uniquement le nombre.",
        include_screen=False,
        use_web_search=False,
        task_type="reasoning",
    )
    assert THINKING_MODELS[0] == "gemini-4-helium" and FAST_MODELS[0] == "gemini-3.5-flash-lite"
    assert think["ok"] and "391" in think["answer"], f"Unexpected reasoning result: {think}"
    assert think["model"] in THINKING_MODELS, f"Unexpected reasoning model: {think['model']}"
    fast = deep_think_and_research(
        "Combien font 6 fois 7 ? Réponds uniquement le nombre.",
        include_screen=False,
        use_web_search=False,
        task_type="fast",
    )
    assert fast["ok"] and "42" in fast["answer"], f"Unexpected fast result: {fast}"
    assert fast["model"] == "gemini-3.5-flash-lite", f"Expected gemini-3.5-flash-lite for fast, got {fast['model']}"
    # Verify live skeptical screenshot verification works and catches false claims!
    vis = verify_screen_visual("Une recherche Google sur la recette des crêpes est affichée en plein écran")
    assert vis["ok"] and vis["screenshot_taken"] and vis["visual_matches"] is False, f"Unexpected visual check: {vis}"

    # Verify persistent SQLite FTS5 memory + alias lookup + cleanup
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        dbp = str(Path(td) / "test_mem.db")
        try:
            s1 = save_memory("cours physique", "~/Desktop/UV/PHYS-H-1001", category="alias", db_path=dbp)
            assert s1["ok"] and resolve_alias("mon cours physique", db_path=dbp) == "~/Desktop/UV/PHYS-H-1001"
            sr_mem = search_memory("PHYS-H-1001", db_path=dbp)
            assert sr_mem["ok"] and sr_mem["count"] >= 1
            assert delete_memory("cours physique", db_path=dbp)["ok"]
        finally:
            close_connection()

    # Verify multi-monitor geometry, Windows theme read, WinRT SMTC media read, and ~ path in DocumentController!
    mons = get_monitors_info()
    assert len(mons) >= 1 and resolve_monitor("primary") is not None
    th = theme_control("get")
    assert th["ok"] and th["theme"] in ("dark", "light")
    _mp = media_control("now_playing")  # may be ok=False if no media playing, must not crash

    # Verify `~` compacted path works in DocumentController + MarkItDown reads non-PDF text cleanly!
    tilde_pdf = "~" + str(sample_pdf)[len(str(Path.home())):]
    pg_tilde = dc.read_pdf_page(tilde_pdf, page=1)
    assert pg_tilde["ok"] and len(pg_tilde["text"]) > 10, f"~ path failed in DocumentController: {pg_tilde}"

    # Verify list_directory on a .zip file lists internal entries (NEVER silently returns ancestor folder!)
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    zips = list(Path(r"C:\Users\studi\Desktop\UV").rglob("*.zip"))
    if zips:
        zres = bridge.navigator.list_directory(str(zips[0]))
        assert zres["ok"] and zres.get("action") == "archive_list" and zres["count"] > 0, f"ZIP list failed: {zres}"

    # Verify natural spoken French file search ("cours physique magnétostatique chapitre deux") finds PHYSH1001_MS_Ch02.pdf!
    fs = bridge.navigator.search_files("cours physique magnétostatique chapitre deux", file_type="pdf")
    assert fs["ok"] and any("ch02" in r["name"].lower() for r in fs["results"]), f"Natural French PDF search missed Ch02: {fs}"
    print(
        f"[PASS] Core Audio (orig={orig_vol}%), Brightness ({bri['brightness_percent']}%), Theme ({th['theme']}), "
        f"Monitors ({len(mons)}), Memory (FTS5 OK), "
        f"PDF ({viewer_name}, ~path=OK, search={sr['elapsed_ms']}ms, Ch02_1st_try={fs['results'][0]['name']}), "
        f"VisualCheck (matches={vis['visual_matches']}, {vis['model']}), "
        f"Fast ({fast['model']} -> {fast['answer'].strip()}), "
        f"Reasoning ({think['model']} -> {think['answer'].strip()})."
    )


async def test_gemini_live_full_config() -> None:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    assert api_key, "GEMINI_API_KEY must be set"
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    decls = bridge.registry.build_declarations(include_standby=True)
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    cfg = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        speech_config=types.SpeechConfig(
            language_code="fr-FR",
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=DEFAULT_VOICE)
            ),
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                prefix_padding_ms=100,
                silence_duration_ms=350,
            )
        ),
        context_window_compression=types.ContextWindowCompressionConfig(
            trigger_tokens=38_000,
            sliding_window=types.SlidingWindow(target_tokens=22_000),
        ),
        session_resumption=types.SessionResumptionConfig(handle=None),
        tools=[types.Tool(function_declarations=decls)],
        system_instruction=types.Content(parts=[types.Part(text="Tu es Jarvis.")]),
    )
    async with client.aio.live.connect(model=DEFAULT_LIVE_MODEL, config=cfg) as _session:
        print(f"[PASS] Gemini 4 Live ({DEFAULT_LIVE_MODEL}) connected with {len(decls)} BLOCKING tools + compression + resumption.")


def test_web_agents_perplexity_firecrawl_playwright() -> None:
    # 1. Playwright headless Chromium real web navigation & extraction
    pw = playwright_automate("goto", url="https://fr.wikipedia.org/wiki/Bruxelles", headless=True, wait_seconds=0.4)
    assert pw["ok"] and pw["verified"] and "Bruxelles" in (pw.get("title") or "") + (pw.get("text") or ""), f"Playwright failed: {pw}"
    pw_close = playwright_automate("close")
    assert pw_close["ok"]

    # 2. Firecrawl scrape (uses Firecrawl API if key set, else local Playwright fallback!)
    fc = firecrawl_scrape("https://fr.wikipedia.org/wiki/Bruxelles", mode="scrape", max_chars=500)
    assert fc["ok"] and fc["verified"] and "Bruxelles" in fc.get("markdown", ""), f"Firecrawl failed: {fc}"
    playwright_automate("close")

    # 3. Perplexity search (uses Sonar API if key set, else DuckDuckGo/Gemini fallback!)
    px = perplexity_search("Capitale de la Belgique ? Réponds en 3 mots max.", mode="fast")
    assert px["ok"] and "bruxelles" in px.get("answer", "").lower(), f"Perplexity failed: {px}"

    # 4. 3-Phase Parallel Swarm Research (Web + Memory + PDFs -> Helium synthesis!)
    sw = swarm_research("Capitale de la Belgique", detail_level="concise", show_hud=False)
    assert sw["ok"] and sw.get("backend") == "swarm_research" and "bruxelles" in sw.get("answer", "").lower(), f"Swarm research failed: {sw}"
    print(
        f"[PASS] Web Agents verified: Playwright (Chromium OK), Firecrawl ({fc.get('backend')}), "
        f"Perplexity ({px.get('backend')}), SwarmResearch ({sw.get('sources_scraped')} sources in {sw.get('elapsed_ms')}ms)."
    )


def test_hud_and_instant_canvas() -> None:
    import time as _time

    # 1. Instant Web Image Puller (Wikimedia Commons + DuckDuckGo ddgs + local cache)
    wi = pull_web_image("Gauss law electric flux sphere diagram")
    assert wi["ok"] and wi["verified"] and Path(wi["image_path"]).is_file(), f"pull_web_image failed: {wi}"
    wi_cached = pull_web_image("Gauss law electric flux sphere diagram")
    assert wi_cached["ok"] and wi_cached["cached"] is True and wi_cached["elapsed_ms"] < 20.0, f"Cache failed: {wi_cached}"

    # 2. Modular PySide6 + QWebEngineView + Offline KaTeX + Offline Mermaid + qframelesswindow HUD
    hud = JarvisHUD(enabled=True, monitor="left", corner="top_right", opacity=0.80, card_opacity=0.60, font_scale=1.15)
    try:
        started = hud.start()
        assert started, "Modular PySide6 WebEngine JarvisHUD failed to start!"
        st = hud.get_status()
        assert st["running"] is True and st["backend"] == "pyside6_webengine_katex_mermaid"

        t0 = _time.perf_counter()
        c_res = hud.show_card(
            title="Loi de Gauss (Électrostatique)",
            body="Flux du champ électrique à travers une surface fermée :",
            formulas=[
                r"\oint_{\partial \Omega} \vec{E} \cdot d\vec{S} = \frac{Q_{\text{int}}}{\varepsilon_0}",
                r"\nabla \cdot \vec{E} = \frac{\rho}{\varepsilon_0}",
            ],
            mermaid="graph LR; Q[Charge Q_int] --> E[Champ E] --> Phi[Flux = Q_int / eps0];",
            image_path=wi["image_path"],
            image_caption=wi["title"],
            bullets=["Forme intégrale et forme locale (Maxwell-Gauss)"],
            ttl_seconds=20.0,
        )
        card_ms = (_time.perf_counter() - t0) * 1000.0
        assert c_res["ok"] and c_res["verified"] and c_res.get("window_id"), f"show_card failed: {c_res}"
        assert c_res["opacity"] <= 0.65, f"Card should be see-through by default, got opacity={c_res['opacity']}"
        gauss_wid = c_res["window_id"]

        # Live voice-driven resize ("écris plus grand") + higher translucency + Win11 Acrylic blur!
        sty = hud.style_window(window_id=gauss_wid, font_delta="bigger", opacity=0.45, acrylic=True)
        assert sty["ok"] and sty["font_scale"] > 1.30 and abs(sty["opacity"] - 0.45) < 0.02 and sty["acrylic"] is True, f"style_window failed: {sty}"

        # Open a SECOND independent modular window (Multi-question Interactive Quiz Deck!) + verify zero-overlap study_split tiling!
        t1 = _time.perf_counter()
        p_res = hud.show_card(
            title="Quiz Électrostatique",
            questions=[
                {
                    "body": "Comment varie la force électrostatique si la distance double ?",
                    "choices": ["Divisée par 2", "Divisée par 4", "Multipliée par 2", "Inchangée"],
                    "correct_index": 1,
                    "explanation": "Par la loi de Coulomb, $F \\propto 1/r^2$.",
                },
                {
                    "body": "Quelle unité mesure le champ électrique $E$ ?",
                    "choices": ["V/m", "A/m", "T", "J/C"],
                    "correct_index": 0,
                    "explanation": "$E = -\\nabla V$ s'exprime en V/m (ou N/C).",
                },
            ],
            is_quiz=True,
            ttl_seconds=20.0,
        )
        plot_ms = (_time.perf_counter() - t1) * 1000.0
        assert p_res["ok"] and p_res["verified"] and p_res.get("window_id") == "jarvis_quiz", f"show_card(quiz) failed: {p_res}"

        arr_res = hud.arrange_windows("study_split")
        assert arr_res["ok"] and arr_res["arranged"] == 2 and arr_res["workspace_layout"] == "study_split"

        lw = hud.list_windows()
        assert lw["ok"] and lw["count"] == 2, f"Expected 2 simultaneous modular windows, got: {lw}"
        w0, w1 = lw["windows"][0], lw["windows"][1]
        no_overlap = (
            (w0["x"] + w0["width"] <= w1["x"] + 2)
            or (w1["x"] + w1["width"] <= w0["x"] + 2)
            or (w0["y"] + w0["height"] <= w1["y"] + 2)
            or (w1["y"] + w1["height"] <= w0["y"] + 2)
        )
        assert no_overlap, f"Windows overlapped in study_split: {lw['windows']}"

        # Move an individual modular window independently
        mv_w = hud.reconfigure(window_id=gauss_wid, x=140, y=140)
        assert mv_w["ok"] and mv_w["window_id"] == gauss_wid

        an_res = hud.show_annotation(kind="box", x=120, y=120, width=180, height=90, label="Zone", ttl_seconds=2.0)
        assert an_res["ok"] and an_res["verified"]

        # Real-time Modular Hub Drawer (v7.0): open, sync live telemetry, close
        hud.set_telemetry(tokens_total=4200, vision_sent=2, vision_saved=1850, vision_mode="speech_gated", active_topic="Électrostatique")
        dr_open = hud.toggle_drawer(open=True)
        assert dr_open["ok"] and dr_open["drawer_open"] is True, f"toggle_drawer(True) failed: {dr_open}"
        dr_close = hud.toggle_drawer(open=False)
        assert dr_close["ok"] and dr_close["drawer_open"] is False, f"toggle_drawer(False) failed: {dr_close}"

        mv_res = hud.reconfigure(monitor="primary", corner="top_right", opacity=0.80)
        assert mv_res["ok"] and mv_res["verified"]

        # Verify ZERO keyboard focus theft by either parent or HUD child process
        fg_after = get_foreground_window_info()
        fg_hwnd = int(fg_after.get("hwnd") or 0)
        fg_pid = ctypes.c_ulong(0)
        if fg_hwnd and os.name == "nt":
            ctypes.windll.user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
        hud_pid = hud._proc.pid if hud._proc is not None else -1
        assert fg_pid.value not in (os.getpid(), hud_pid), f"HUD stole foreground focus! fg={fg_after} pid={fg_pid.value}"

        hide_res = hud.hide_display("all")
        assert hide_res["ok"] and hud.list_windows()["count"] == 0
        print(
            f"[PASS] Modular Scientific HUD v5 verified: zero focus theft, 2 independent translucent windows, "
            f"offline KaTeX + Mermaid + WebImage ({wi['source']}, cache={wi_cached['elapsed_ms']}ms), "
            f"live font zoom ({sty['font_scale']}x) + Acrylic, card={card_ms:.1f}ms, plot={plot_ms:.1f}ms."
        )
    finally:
        hud.stop()


def test_butler_and_active_vision() -> None:
    import tempfile

    # 1. Butler tasks, reminders, scenes, Pomodoro, briefing (isolated temp SQLite DB)
    assert parse_time_spec("+15m") is not None
    assert parse_time_spec("14h30") is not None
    assert parse_time_spec("demain 8h") is not None

    with tempfile.TemporaryDirectory() as td:
        dbp = str(Path(td) / "test_butler.db")
        try:
            t1 = task_add("Réviser physique", priority="high", due="demain 9h", db_path=dbp)
            assert t1["ok"] and t1["id"] > 0
            tl = task_list(db_path=dbp)
            assert tl["ok"] and tl["count"] == 1
            td_res = task_done(task_id=t1["id"], db_path=dbp)
            assert td_res["ok"] and task_list(db_path=dbp)["count"] == 0

            r1 = reminder_set("Boire de l'eau", due="+30m", repeat="none", db_path=dbp)
            assert r1["ok"] and r1["id"] > 0
            rl = reminder_list(db_path=dbp)
            assert rl["ok"] and rl["count"] == 1
            pulse = get_butler_prompt_pulse(db_path=dbp)
            assert "Boire" in pulse
            rc = reminder_cancel(reminder_id=r1["id"], db_path=dbp)
            assert rc["ok"]

            sc = scene_list(db_path=dbp)
            assert sc["ok"] and len(sc["scenes"]) >= 5

            p_start = pomodoro_action("start", work_minutes=25, break_minutes=5, label="Test", show_hud=False)
            assert p_start["ok"] and pomodoro_action("status")["active"] is True
            assert pomodoro_action("stop")["ok"] and pomodoro_action("status")["active"] is False

            br = daily_briefing(show_hud=False, db_path=dbp)
            assert br["ok"] and "date_time" in br and "battery" in br, f"Unexpected briefing: {br}"
        finally:
            close_connection()

    # 2. Single-grab active-monitor eco vision + SmartVisionGate (dHash64 + Smart ROI + Speech-Gated dedup!)
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    jpg1, th1, box1, d1 = bridge.capture_screen_delta_jpeg(None, None, monitor="active", max_width=768, quality=50, force=True)
    assert jpg1 is not None and len(jpg1) > 1000 and th1 is not None and box1 is not None
    jpg2, th2, box2, d2 = bridge.capture_screen_delta_jpeg(th1, box1, monitor="active", max_width=768, quality=50, min_delta_pct=99.0, force=False)
    assert jpg2 is None and box2 == box1, f"Expected eco filter to skip unchanged frame (delta={d2})"

    # Verify 64-bit perceptual dHash & SmartVisionGate deduplication
    a = np.zeros((32, 32, 4), dtype=np.uint8)
    b = np.zeros((32, 32, 4), dtype=np.uint8)
    for x in range(32):
        a[:, x, :3] = x * 8
        b[:, x, :3] = (31 - x) * 8
    ha = compute_dhash64(a.tobytes(), 32, 32)
    hb = compute_dhash64(b.tobytes(), 32, 32)
    assert hamming_distance64(ha, ha) == 0 and hamming_distance64(ha, hb) >= 32, "dHash64 failed!"

    gate = SmartVisionGate(prefer_window_roi=True)
    ctx_line = gate.get_compact_context_line()
    f1, m1 = gate.capture_if_changed(trigger="wake")
    assert f1 is not None and len(f1) > 1000 and not m1["skipped"]
    f2, m2 = gate.capture_if_changed(trigger="speech")  # immediate duplicate -> skipped via cooldown/dHash!
    assert f2 is None and m2["skipped"] is True
    stats = gate.get_savings_summary()
    assert stats["frames_sent"] == 1 and stats["frames_skipped"] == 1 and stats["est_vision_tokens_saved"] >= 70
    print(
        f"[PASS] Butler + Ultra-Eco SmartVisionGate (dHash64 + ROI={m1['roi']}, {len(f1)//1024}KB, "
        f"saved={stats['est_vision_tokens_saved']}tok, ctx='{ctx_line[:36]}') verified."
    )


def test_desktop_exe_and_startup() -> None:
    exe = Path.home() / "Desktop" / "Jarvis.exe"
    lnk = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "JarvisStartup.lnk"
    assert exe.is_file() and exe.stat().st_size > 20_000
    assert lnk.is_file()
    print(f"[PASS] Desktop Jarvis.exe ({exe.stat().st_size / 1024:.1f} KB) and Startup shortcut verified.")


def main() -> None:
    test_win32_struct_layout()
    test_config_manager()
    test_registry_and_blocking_schemas()
    test_turn_action_guard_and_standby_net()
    test_silero_vad_wakeword_silence()
    test_semantic_uia_and_productivity()
    test_native_audio_brightness_and_pdf()
    test_hud_and_instant_canvas()
    test_butler_and_active_vision()
    test_web_agents_perplexity_firecrawl_playwright()
    asyncio.run(test_gemini_live_full_config())
    test_desktop_exe_and_startup()
    print("\nALL TESTS PASSED (ZERO WARNINGS, ZERO ERRORS)!")


if __name__ == "__main__":
    main()
