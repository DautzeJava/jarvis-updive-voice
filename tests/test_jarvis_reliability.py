"""Comprehensive reliability, native Windows API, PDF, and Gemini Live verification suite."""

from __future__ import annotations

import asyncio
import ctypes
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google import genai
from google.genai import types

from file_navigator import FastFileNavigator, _path_is_under
from tools.document_control import DocumentController, _resolve_default_pdf_viewer
from tools.guardrails import TurnActionGuard
from tools.system_control import audio_control, brightness_control, system_status
from tools.win32_input import INPUT
from updive_bridge import UpDiveDesktopBridge
from voice_mode import DEFAULT_LIVE_MODEL, DEFAULT_VOICE


def test_win32_struct_layout() -> None:
    if os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8:
        size = ctypes.sizeof(INPUT)
        assert size == 40, f"64-bit Win32 INPUT struct must be 40 bytes, got {size}"
    print(f"[PASS] Win32 64-bit INPUT struct layout verified ({ctypes.sizeof(INPUT)} bytes).")


def test_registry_and_blocking_schemas() -> None:
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    decls = bridge.registry.build_declarations(include_standby=True)
    names = [d.name for d in decls]
    assert len(names) == len(set(names)), "Duplicate tool declaration names!"
    assert len(decls) >= 20, f"Expected >= 20 declarations, got {len(decls)}"
    for d in decls:
        assert d.behavior == types.Behavior.BLOCKING, f"{d.name} is NOT BLOCKING!"

    # Ensure mouse_action no longer exposes 'scroll' (owned exclusively by scroll_active_window)
    mouse_spec = bridge.registry.get_spec("mouse_action")
    assert mouse_spec is not None
    mouse_enum = mouse_spec.parameters["properties"]["action"]["enum"]
    assert "scroll" not in mouse_enum, "mouse_action must not include 'scroll'!"

    # Ensure Always-Live excludes enter_standby
    live_names = {d.name for d in bridge.registry.build_declarations(include_standby=False)}
    assert "enter_standby" not in live_names

    # Ensure Native-First Policy blocks keyboard volume/media shortcuts
    vol_block = bridge.execute_tool("keyboard_action", {"action": "press_key", "key": "volumeup"})
    assert vol_block["ok"] is False and vol_block.get("redirect_tool") == "audio_control"
    media_block = bridge.execute_tool("keyboard_action", {"action": "press_key", "key": "playpause"})
    assert media_block["ok"] is False and media_block.get("redirect_tool") == "media_control"
    print(f"[PASS] ToolRegistry ({len(decls)} BLOCKING tools, zero overlap, Native-First Policy verified).")


def test_turn_action_guard_all_vectors() -> None:
    # Vector 1: Zero tools called + volume hallucination
    g = TurnActionGuard()
    c1 = g.evaluate_turn("Le volume est maintenant à 30%.")
    assert c1 is not None and "audio_control" in c1

    # Vector 2: Read-only tool bypass (search_files ran, claimed file opened)
    g = TurnActionGuard()
    g.record_outcome("search_files", "files", mutating=False, result={"ok": True, "verified": True})
    c2 = g.evaluate_turn("J'ai ouvert ton cours d'algèbre !")
    assert c2 is not None

    # Vector 3: Domain mismatch (scrolled, but claimed brightness changed)
    g = TurnActionGuard()
    g.record_outcome("scroll_active_window", "scroll", mutating=True, result={"ok": True, "verified": True})
    c3 = g.evaluate_turn("J'ai baissé la luminosité à 40%.")
    assert c3 is not None and "brightness_control" in c3

    # Vector 4: Contradiction with failed/ambiguous receipt
    g = TurnActionGuard()
    g.record_outcome("open_file_or_folder", "files", mutating=True, result={"ok": False, "ambiguous": True})
    c4 = g.evaluate_turn("C'est ouvert !")
    assert c4 is not None

    # Legitimate success passes cleanly
    g = TurnActionGuard()
    g.record_outcome("audio_control", "system_audio", mutating=True, result={"ok": True, "verified": True})
    assert g.evaluate_turn("Le volume est maintenant à 30%.") is None

    # Honest failure / clarification never triggers false positives
    g = TurnActionGuard()
    assert g.evaluate_turn("Je n'ai pas réussi à trouver ce fichier, lequel veux-tu ouvrir ?") is None
    print("[PASS] TurnActionGuard caught all 4 hallucination vectors with 0 false positives.")


def test_native_audio_brightness_status() -> None:
    # Core Audio exact read -> tiny reversible set -> exact restore!
    before = audio_control("get")
    assert before["ok"] and before["verified"], f"audio_control(get) failed: {before}"
    orig_vol = int(before["volume_percent"])
    orig_muted = bool(before["muted"])
    test_vol = orig_vol - 2 if orig_vol >= 4 else orig_vol + 2

    try:
        changed = audio_control("set", level=test_vol)
        assert changed["ok"] and changed["verified"], f"audio_control(set) failed: {changed}"
        assert abs(changed["volume_after"] - test_vol) <= 2
    finally:
        audio_control("set", level=orig_vol)
        audio_control("mute" if orig_muted else "unmute")

    apps_res = audio_control("list_apps")
    assert apps_res["ok"]

    bri = brightness_control("get")
    assert bri["ok"] and bri["verified"] and 0 <= bri["brightness_percent"] <= 100, f"brightness_control failed: {bri}"

    status = system_status("overview")
    assert status["ok"] and "time" in status and "volume_percent" in status
    print(
        f"[PASS] Native Core Audio (orig={orig_vol}%, verified set={test_vol}% & restored), "
        f"Brightness ({bri['brightness_percent']}%), and Telemetry OK."
    )


def test_pdf_intelligence_and_viewer_detection() -> None:
    viewer_exe, viewer_name = _resolve_default_pdf_viewer()
    assert viewer_exe is not None and Path(viewer_exe).is_file(), "Default PDF viewer not found!"

    # Find a real PDF inside UV workspace to benchmark PyMuPDF TOC + accent-insensitive search
    uv_root = Path(r"C:\Users\studi\Desktop\UV")
    pdfs = list(uv_root.rglob("*.pdf"))
    assert pdfs, "No PDF found in UV workspace for test"
    sample_pdf = max(pdfs, key=lambda p: p.stat().st_size if p.stat().st_size < 15_000_000 else 0)

    dc = DocumentController()
    info = dc.inspect_pdf(str(sample_pdf))
    assert info["ok"] and info["page_count"] >= 1, f"inspect_pdf failed: {info}"

    # Search a word present on page 1 (or any page) via accent-insensitive search
    sr = dc.search_pdf(str(sample_pdf), "champ" if "phys" in sample_pdf.name.lower() else "de")
    assert sr["ok"], f"search_pdf failed: {sr}"
    print(
        f"[PASS] PDF Engine (viewer={viewer_name}, sample='{sample_pdf.name}', "
        f"{info['page_count']} pages, inspect={info['elapsed_ms']}ms, search={sr['elapsed_ms']}ms)."
    )


def test_file_navigator_and_bridge() -> None:
    assert _path_is_under(r"c:\users\studi\desktop\uv\math", r"c:\users\studi\desktop\uv")
    assert not _path_is_under(r"c:\users\studi\desktop\uv_backup\math", r"c:\users\studi\desktop\uv")

    bridge = UpDiveDesktopBridge(enable_overlay=False)
    bridge.navigator.ensure_ready(timeout=5.0)

    bad = bridge.execute_tool("search_files", {"query": "algebre", "folder": "dossier_inexistant_999"})
    assert bad["ok"] is False

    res = bridge.execute_tool("search_files", {"query": "algebre", "limit": 3})
    assert res["ok"] and res["count"] > 0

    bridge.request_stop()
    stopped = bridge.execute_tool("list_windows", {})
    assert stopped["ok"] is False and stopped.get("stopped") is True
    bridge.clear_stop()
    print(f"[PASS] FastFileNavigator & UpDiveDesktopBridge (using_updive={bridge.using_updive}) verified.")


async def test_gemini_live_full_config() -> None:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    assert api_key, "GEMINI_API_KEY must be set"
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    decls = bridge.registry.build_declarations(include_standby=True)
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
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
        print(f"[PASS] Gemini 4 Live ({DEFAULT_LIVE_MODEL}) connected with {len(decls)} BLOCKING native tools + compression + resumption.")


def test_desktop_exe_and_startup() -> None:
    exe = Path.home() / "Desktop" / "Jarvis.exe"
    lnk = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "JarvisStartup.lnk"
    assert exe.is_file() and exe.stat().st_size > 10_000, f"Missing or invalid {exe}"
    assert lnk.is_file(), f"Missing startup shortcut {lnk}"
    print(f"[PASS] Desktop Jarvis.exe ({exe.stat().st_size / 1024:.1f} KB) and Startup shortcut verified.")


def main() -> None:
    test_win32_struct_layout()
    test_registry_and_blocking_schemas()
    test_turn_action_guard_all_vectors()
    test_native_audio_brightness_status()
    test_pdf_intelligence_and_viewer_detection()
    test_file_navigator_and_bridge()
    asyncio.run(test_gemini_live_full_config())
    test_desktop_exe_and_startup()
    print("\nALL NATIVE API & RELIABILITY TESTS PASSED!")


if __name__ == "__main__":
    main()
