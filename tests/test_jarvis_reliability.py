"""Automated reliability & integration verification suite for Jarvis + UpDive."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google import genai
from google.genai import types

from file_navigator import FastFileNavigator, _path_is_under
from updive_bridge import UpDiveDesktopBridge
from voice_mode import (
    ACTION_CLAIM_REGEX,
    DEFAULT_LIVE_MODEL,
    DEFAULT_VOICE,
    build_desktop_tool_declarations,
)


def test_blocking_declarations() -> None:
    decls = build_desktop_tool_declarations(include_standby=True)
    assert len(decls) == 18, f"Expected 18 declarations, got {len(decls)}"
    for d in decls:
        assert d.behavior == types.Behavior.BLOCKING, f"{d.name} is not BLOCKING!"
    decls_live = build_desktop_tool_declarations(include_standby=False)
    names_live = {d.name for d in decls_live}
    assert "enter_standby" not in names_live
    print(f"[PASS] All {len(decls)} tool declarations are explicitly BLOCKING.")


def test_hallucination_regex() -> None:
    should_match = [
        "C'est fait, j'ai ouvert ton cours d'algèbre.",
        "J'ai lancé Chrome pour toi.",
        "Je viens de cliquer sur le bouton.",
        "Voilà, c'est ouvert !",
    ]
    should_not_match = [
        "Il fait 15 degrés à Bruxelles.",
        "Je n'ai pas réussi à trouver ce fichier.",
        "Tu veux lequel : le cours 1 ou le cours 2 ?",
    ]
    for s in should_match:
        assert ACTION_CLAIM_REGEX.search(s), f"Failed to detect action claim: {s}"
    for s in should_not_match:
        assert not ACTION_CLAIM_REGEX.search(s), f"False positive on: {s}"
    print("[PASS] Hallucination action-claim guard regex verified.")


def test_file_navigator_hardening() -> None:
    assert _path_is_under(r"c:\users\studi\desktop\uv\math", r"c:\users\studi\desktop\uv")
    assert not _path_is_under(r"c:\users\studi\desktop\uv_backup\math", r"c:\users\studi\desktop\uv")

    nav = FastFileNavigator()
    nav.ensure_ready(timeout=5.0)

    # Non-existent folder must return ok=False (not silently search whole PC)
    bad = nav.search_files("algebre", folder="dossier_qui_nexiste_pas_xyz_999")
    assert bad["ok"] is False, f"Expected ok=False for missing folder, got {bad}"

    # Fast accent- & typo-tolerant searches
    for q in ("algebre", "algbre", "revision hub", "chimie"):
        t0 = time.perf_counter()
        res = nav.search_files(q, limit=3)
        dt_ms = (time.perf_counter() - t0) * 1000
        assert res["ok"] and res["count"] > 0, f"No results for {q}"
        print(f"       search({q!r}) -> {dt_ms:.1f}ms, top={res['results'][0]['name']} ({res['results'][0]['score']})")
    print("[PASS] FastFileNavigator boundary, error, and speed checks verified.")


def test_updive_bridge_safety_and_mapping() -> None:
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    info = bridge.execute_tool("get_screen_info", {})
    assert info.get("ok") is True and len(info.get("monitors", [])) >= 1

    # Emergency STOP must actually block tools until explicitly cleared
    bridge.request_stop()
    blocked = bridge.execute_tool("list_windows", {})
    assert blocked.get("ok") is False and blocked.get("stopped") is True
    bridge.clear_stop()

    wins = bridge.execute_tool("list_windows", {})
    assert wins.get("ok") is True

    # Unknown tool returns explicit ok=False, verified=False
    unk = bridge.execute_tool("nonexistent_tool", {})
    assert unk["ok"] is False and unk["verified"] is False
    print(f"[PASS] UpDiveDesktopBridge (using_updive={bridge.using_updive}) safety & verification checks passed.")


async def test_gemini_live_full_config() -> None:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    assert api_key, "GEMINI_API_KEY must be set"
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    decls = build_desktop_tool_declarations(include_standby=True)
    cfg = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=DEFAULT_VOICE)
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()
        ),
        session_resumption=types.SessionResumptionConfig(handle=None),
        tools=[types.Tool(function_declarations=decls)],
        system_instruction=types.Content(parts=[types.Part(text="Tu es Jarvis.")]),
    )
    async with client.aio.live.connect(model=DEFAULT_LIVE_MODEL, config=cfg) as _session:
        print(f"[PASS] Gemini 4 Live ({DEFAULT_LIVE_MODEL}) connected with {len(decls)} BLOCKING tools + compression + resumption.")


def test_desktop_exe_and_startup() -> None:
    exe = Path.home() / "Desktop" / "Jarvis.exe"
    lnk = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "JarvisStartup.lnk"
    assert exe.is_file() and exe.stat().st_size > 10_000, f"Missing or invalid {exe}"
    assert lnk.is_file(), f"Missing startup shortcut {lnk}"
    print(f"[PASS] Desktop executable ({exe.stat().st_size / 1024:.1f} KB) and Windows Startup shortcut verified.")


def main() -> None:
    test_blocking_declarations()
    test_hallucination_regex()
    test_file_navigator_hardening()
    test_updive_bridge_safety_and_mapping()
    asyncio.run(test_gemini_live_full_config())
    test_desktop_exe_and_startup()
    print("\nALL RELIABILITY TESTS PASSED!")


if __name__ == "__main__":
    main()
