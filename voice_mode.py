"""Always-listening ultra-low-latency Windows Voice Assistant (Jarvis + UpDive + Gemini 4 Live).

Native-API-First & Zero-Hallucination Architecture:
1. Single-source-of-truth ToolRegistry (tools/registry.py) exposing 20+ BLOCKING native Windows APIs:
   - Core Audio (pycaw: exact 0-100% master & per-app volume with read-back verification)
   - Screen Brightness (WMI/DDC-CI 0-100% with read-back verification)
   - Media Playback (Win32 SendInput VK_MEDIA_*) & System Telemetry
   - PDF & Document Control (PyMuPDF TOC/full-text search <20ms, direct #page=N launch, COM IUIAutomation page jump, AZERTY-safe zoom/Ctrl+F)
   - Calibrated Smooth Scrolling (Win32 WHEEL_DELTA=120 pulses at window client center + delta verification)
   - Browser Tabs & DWM Window Tiling (snap_left/right, close verification)
   - Instant RapidFuzz + Everything CLI file & app navigator
2. TurnActionGuard (tools/guardrails.py): tracks every tool call's domain, mutating status, ok/verified/
   ambiguous receipt — intercepts domain mismatches, zero-tool claims, and failed-receipt contradictions!
3. Immediate fresh screen frame pushed after visual/PC actions before send_tool_response.
4. Infinite session stability via ContextWindowCompression (SlidingWindow) + SessionResumption.
5. Laptop speaker Echo Gating + thread-safe zero-padded audio buffers.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any

import numpy as np
import sounddevice as sd
from google import genai
from google.genai import types

from tools.guardrails import TurnActionGuard
from updive_bridge import UpDiveDesktopBridge

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
CHANNELS = 1
CHUNK_SAMPLES = 1280  # 80 ms chunks
PRE_ROLL_CHUNKS = 12  # ~960 ms continuous rolling audio buffer

DEFAULT_WAKE_WORD = "hey_jarvis"
DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_VOICE = "Kore"
DEFAULT_HOTKEY = "ctrl+alt+v"
DEFAULT_STOP_HOTKEY = "esc"


def play_chime_async(kind: str) -> None:
    """Play a brief non-blocking Windows chime."""
    if winsound is None:
        return

    def _beep() -> None:
        try:
            if kind == "wake":
                winsound.Beep(740, 60)
                winsound.Beep(980, 75)
            elif kind == "sleep":
                winsound.Beep(740, 60)
                winsound.Beep(480, 85)
            elif kind == "stop":
                winsound.Beep(360, 130)
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def build_desktop_tool_declarations(include_standby: bool = True) -> list[types.FunctionDeclaration]:
    """Convenience helper returning all BLOCKING tool declarations from ToolRegistry."""
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    return bridge.registry.build_declarations(include_standby=include_standby)


class JarvisLiveAssistant:
    """Always-recording mic + openWakeWord + Gemini 4 Live + Native Windows API & UpDive Control."""

    def __init__(
        self,
        wake_word: str = DEFAULT_WAKE_WORD,
        threshold: float = 0.45,
        model_name: str = DEFAULT_LIVE_MODEL,
        voice: str = DEFAULT_VOICE,
        hotkey: str | None = DEFAULT_HOTKEY,
        mic_index: int | None = None,
        speaker_index: int | None = None,
        always_live: bool = False,
        enable_screen: bool = True,
        screen_fps: float = 0.5,
        enable_overlay: bool = True,
        enable_echo_gate: bool = True,
    ) -> None:
        self.wake_word = wake_word
        self.threshold = threshold
        self.model_name = model_name
        self.voice = voice
        self.hotkey = hotkey
        self.mic_index = mic_index
        self.speaker_index = speaker_index
        self.always_live = always_live
        self.enable_screen = enable_screen
        self.screen_fps = max(0.2, min(2.0, screen_fps))
        self.enable_echo_gate = enable_echo_gate

        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            print("[ERROR] GEMINI_API_KEY est absente. Définis-la dans tes variables d'environnement.")
            sys.exit(1)

        self.client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        self.desktop = UpDiveDesktopBridge(enable_overlay=enable_overlay)

        # Thread-safe audio & mode state
        self._mode_lock = threading.Lock()
        self._in_live_mode = False
        self._pre_roll: deque[bytes] = deque(maxlen=PRE_ROLL_CHUNKS)
        self._standby_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=100)
        self._live_audio_queue: asyncio.Queue[bytes] | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None

        # Thread-safe speaker output buffer + echo gating
        self._audio_lock = threading.Lock()
        self._play_queue: deque[bytes] = deque()
        self._out_buf = bytearray()
        self._is_speaking = False
        self._mute_mic_until: float = 0.0
        self._speaker_rms: float = 0.0

        self._wake_event = threading.Event()
        self._standby_requested = threading.Event()
        self._shutdown_event = threading.Event()
        self._resumption_handle: str | None = None

        self.oww_model: Any = None
        self.model_key = wake_word
        if not self.always_live:
            self._load_wake_word_model()
        self._register_hotkeys()

    def _load_wake_word_model(self) -> None:
        import openwakeword
        from openwakeword.model import Model

        print(f"[WakeWord] Chargement du modèle '{self.wake_word}' (ONNX)...")
        try:
            openwakeword.utils.download_models(model_names=[self.wake_word])
        except TypeError:
            openwakeword.utils.download_models()

        if Path(self.wake_word).exists():
            self.oww_model = Model(wakeword_models=[self.wake_word], inference_framework="onnx")
            self.model_key = Path(self.wake_word).stem
        else:
            self.oww_model = Model(wakeword_models=[self.wake_word], inference_framework="onnx")
            self.model_key = self.wake_word
        print(f"[WakeWord] Prêt — dis '{self.model_key}' (seuil={self.threshold}).")

    def _register_hotkeys(self) -> None:
        try:
            import keyboard

            if self.hotkey:
                keyboard.add_hotkey(self.hotkey, self._trigger_wake)
                print(f"[Hotkey] '{self.hotkey}' -> Activer Jarvis immédiatement.")
            keyboard.add_hotkey(DEFAULT_STOP_HOTKEY, self._trigger_emergency_stop)
            print(f"[Safety] '{DEFAULT_STOP_HOTKEY}' (en mode actif) ou souris en (0,0) -> STOP instantané.")
        except Exception as exc:
            print(f"[Hotkey] Raccourcis globaux indisponibles ({exc}).")

    def _trigger_wake(self) -> None:
        self._wake_event.set()

    def _trigger_emergency_stop(self) -> None:
        with self._mode_lock:
            active = self._in_live_mode
        if not active:
            return
        self.desktop.request_stop()
        self._flush_speaker()
        play_chime_async("stop")
        print("\n[STOP] Action interrompue par l'utilisateur (Esc).", flush=True)

    def _flush_speaker(self) -> None:
        with self._audio_lock:
            self._play_queue.clear()
            self._out_buf.clear()
            self._is_speaking = False
            self._speaker_rms = 0.0

    def _has_pending_audio(self) -> bool:
        with self._audio_lock:
            return bool(self._play_queue) or bool(self._out_buf) or self._is_speaking

    @staticmethod
    def _enqueue_live_chunk(live_q: asyncio.Queue[bytes], pcm_bytes: bytes) -> None:
        if live_q.full():
            try:
                live_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            live_q.put_nowait(pcm_bytes)
        except asyncio.QueueFull:
            pass

    def _mic_callback(self, indata: np.ndarray, _frames: int, _time_info: Any, _status: Any) -> None:
        mono = indata[:, 0].copy()
        now = time.monotonic()

        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            live_q = self._live_audio_queue

        if live and loop is not None and live_q is not None:
            if self.enable_echo_gate and (self._is_speaking or now < self._mute_mic_until):
                mic_rms = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
                barge_threshold = max(2800.0, self._speaker_rms * 3.2)
                if mic_rms < barge_threshold:
                    pcm_bytes = bytes(len(mono) * 2)
                else:
                    pcm_bytes = mono.tobytes()
            else:
                pcm_bytes = mono.tobytes()
            try:
                loop.call_soon_threadsafe(self._enqueue_live_chunk, live_q, pcm_bytes)
            except Exception:
                pass
        else:
            if now < self._mute_mic_until:
                return
            pcm_bytes = mono.tobytes()
            with self._mode_lock:
                self._pre_roll.append(pcm_bytes)
            try:
                self._standby_queue.put_nowait(mono)
            except queue.Full:
                try:
                    self._standby_queue.get_nowait()
                    self._standby_queue.put_nowait(mono)
                except queue.Empty:
                    pass

    def _speaker_callback(
        self, outdata: np.ndarray, frames: int, _time_info: Any, _status: Any
    ) -> None:
        needed = frames * 2
        chunk: bytes | None = None

        with self._audio_lock:
            while len(self._out_buf) < needed and self._play_queue:
                self._out_buf.extend(self._play_queue.popleft())

            if len(self._out_buf) >= needed:
                chunk = bytes(self._out_buf[:needed])
                del self._out_buf[:needed]
                self._is_speaking = True
            elif len(self._out_buf) > 0:
                chunk = bytes(self._out_buf) + bytes(needed - len(self._out_buf))
                self._out_buf.clear()
                self._is_speaking = True
                self._mute_mic_until = time.monotonic() + 0.35
            else:
                if self._is_speaking:
                    self._is_speaking = False
                    self._speaker_rms = 0.0
                    self._mute_mic_until = time.monotonic() + 0.35

        if chunk is not None:
            samples = np.frombuffer(chunk, dtype=np.int16)
            outdata[:] = samples.reshape(-1, 1)
            self._speaker_rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
        else:
            outdata.fill(0)

    def _build_system_instruction(self) -> str:
        screen_info = self.desktop.engine.get_screen_info()
        monitors = screen_info.get("monitors", [])
        primary = (
            monitors[1]
            if len(monitors) > 1
            else (monitors[0] if monitors else {"width": 1920, "height": 1080, "left": 0, "top": 0})
        )
        engine_label = "UpDive Desktop Engine" if self.desktop.using_updive else "Windows Desktop Engine"
        standby_rule = (
            "- Tu es en mode Always-Live permanent : n'essaie pas de te mettre en veille."
            if self.always_live
            else "- Si l'utilisateur dit 'au revoir Jarvis', 'mets-toi en veille', 'pause' ou 'dors', dis un bref au revoir et appelle enter_standby."
        )
        return (
            f"Tu es Jarvis, un assistant vocal ultra-rapide et 100% honnête sur Windows connecté à {engine_label}.\n"
            f"Écran principal : {primary['width']}x{primary['height']} (vidéo redimensionnée à 1024px : utilise TOUJOURS inspect_ui_tree avant tout clic).\n\n"
            "RÈGLE ABSOLUE ANTI-HALLUCINATION :\n"
            "- Ne dis JAMAIS que tu as fait une action (son, luminosité, média, ouvrir un fichier/app, scroller, changer de page, fermer un onglet) "
            "sans avoir RÉELLEMENT appelé l'outil natif correspondant et reçu ok=true.\n"
            "- Annonce TOUJOURS les chiffres exacts renvoyés par l'API (ex. volume_after, brightness_after, page_opened, page_after). "
            "Si ok=false, ambiguous=true, verified=false ou at_boundary est signalé, dis-le HONNÊTEMENT.\n\n"
            "TABLE DE ROUTAGE DIRECTE (APIs NATIVES D'ABORD — JAMAIS DE CLICS AVEUGLES) :\n"
            "- Son / Volume / Muet (PC ou app précise) -> audio_control (action='set'/'change'/'mute'/'unmute'/'get', app_name=...)\n"
            "- Luminosité écran -> brightness_control (action='set'/'change'/'get')\n"
            "- Musique / Vidéo (play/pause/suivant/précédent) -> media_control\n"
            "- Batterie / Heure / Presse-papiers / État -> system_status\n"
            "- Ouvrir un fichier, dossier ou PDF à une page précise -> open_file_or_folder(query_or_path=..., page=N ou search_in_pdf='sujet') EN UN SEUL APPEL !\n"
            "- Chercher des fichiers / contenu dossier / récents -> search_files / list_directory / get_recent_files\n"
            "- Lancer une application -> launch_app(app_name_or_path=...)\n"
            "- Naviguer dans un PDF/document déjà ouvert (aller page N, chercher dans le PDF, page suivante/précédente, zoom, Ctrl+F) -> document_action\n"
            "- Scroller n'importe quelle fenêtre (PDF, site web, éditeur) -> scroll_active_window(direction='down'/'up'/'page_down'/'page_up'/'top'/'bottom', amount='small'/'medium'/'large')\n"
            "- Navigateur (recherche Google/YouTube/Wikipedia, URL, onglets, retour/avancer/actualiser) -> browser_action\n"
            "- Fenêtres (focus, minimiser, maximiser, fermer, snap_left, snap_right) -> list_windows / window_action\n"
            "- Dernier recours uniquement -> inspect_ui_tree puis mouse_action / keyboard_action\n\n"
            "CONDUITE :\n"
            "- Réponds en français naturel, direct et concis (1 à 2 phrases courtes à l'oral).\n"
            "- Demande TOUJOURS confirmation orale avant toute action irréversible (supprimer, envoyer un mail/message, acheter, sécurité).\n"
            f"{standby_rule}"
        )

    async def _send_fresh_screen_frame(self, session: Any) -> None:
        if not self.enable_screen:
            return
        try:
            jpeg_bytes, _meta = await asyncio.to_thread(
                self.desktop.capture_screen_jpeg, 1, 1024, 60
            )
            await session.send_realtime_input(
                video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
            )
        except Exception as exc:
            print(f"[Screen] Capture post-action échouée: {exc}")

    async def _run_live_session(self) -> None:
        self._standby_requested.clear()
        self.desktop.clear_stop()
        await asyncio.to_thread(self.desktop.start_overlay)
        await asyncio.to_thread(self.desktop.set_overlay_status, "Jarvis • Live Actif", True)
        self._mute_mic_until = time.monotonic() + 0.30
        play_chime_async("wake")

        system_prompt = await asyncio.to_thread(self._build_system_instruction)
        decls = self.desktop.registry.build_declarations(include_standby=not self.always_live)

        loop = asyncio.get_running_loop()
        live_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=120)

        with self._mode_lock:
            self._pre_roll.clear()
            self._async_loop = loop
            self._live_audio_queue = live_queue
            self._in_live_mode = True

        try:
            while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
                config = types.LiveConnectConfig(
                    response_modalities=[types.Modality.AUDIO],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice)
                        )
                    ),
                    input_audio_transcription=types.AudioTranscriptionConfig(),
                    output_audio_transcription=types.AudioTranscriptionConfig(),
                    context_window_compression=types.ContextWindowCompressionConfig(
                        sliding_window=types.SlidingWindow()
                    ),
                    session_resumption=types.SessionResumptionConfig(
                        handle=self._resumption_handle
                    ),
                    tools=[types.Tool(function_declarations=decls)],
                    system_instruction=types.Content(parts=[types.Part(text=system_prompt)]),
                )

                while not live_queue.empty():
                    try:
                        live_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                try:
                    print(
                        f"\n=== JARVIS LIVE ACTIF ({self.model_name}, voix {self.voice}, {len(decls)} APIs natives BLOCKING) ===",
                        flush=True,
                    )
                    print("[Live] Micro toujours ouvert — parle librement !", flush=True)
                    async with self.client.aio.live.connect(
                        model=self.model_name, config=config
                    ) as session:
                        session_done = asyncio.Event()
                        tasks = [
                            asyncio.create_task(self._task_send_audio(session, live_queue)),
                            asyncio.create_task(self._task_receive(session, session_done)),
                            asyncio.create_task(session_done.wait()),
                        ]
                        if self.enable_screen:
                            tasks.append(asyncio.create_task(self._task_send_screen(session, session_done)))

                        done, pending = await asyncio.wait(
                            tasks, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)

                        for task in done:
                            exc = task.exception()
                            if exc and not isinstance(exc, asyncio.CancelledError):
                                raise exc

                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if self._shutdown_event.is_set() or self._standby_requested.is_set():
                        break
                    print(f"[Live] Session interrompue ({exc}) — reconnexion dans 1s...", flush=True)
                    await asyncio.sleep(1.0)
        finally:
            with self._mode_lock:
                self._in_live_mode = False
                self._live_audio_queue = None
                self._async_loop = None
            self._flush_speaker()
            self._mute_mic_until = time.monotonic() + 0.40
            await asyncio.to_thread(self.desktop.set_overlay_status, "Jarvis • Veille", False)
            play_chime_async("sleep")
            print("=== RETOUR EN VEILLE ===\n", flush=True)

    async def _task_send_audio(
        self, session: Any, live_queue: asyncio.Queue[bytes]
    ) -> None:
        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            try:
                chunk = await asyncio.wait_for(live_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
            )

    async def _task_send_screen(self, session: Any, session_done: asyncio.Event) -> None:
        interval = 1.0 / self.screen_fps
        consecutive_errors = 0
        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            try:
                jpeg_bytes, _meta = await asyncio.to_thread(
                    self.desktop.capture_screen_jpeg, 1, 1024, 55
                )
                await session.send_realtime_input(
                    video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                )
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    print(f"[Screen] Envoi vidéo échoué ({exc}), rotation de session...")
                    session_done.set()
                    return
            await asyncio.sleep(interval)

    async def _task_receive(self, session: Any, session_done: asyncio.Event) -> None:
        tool_lock = asyncio.Lock()
        cancelled_ids: set[str] = set()
        pending_standby = False
        go_away_pending = False

        guard = TurnActionGuard()
        current_speaker: str | None = None
        turn_output_text: list[str] = []
        turn_user_text: list[str] = []

        def _print_stream(speaker: str, delta: str) -> None:
            nonlocal current_speaker
            if current_speaker != speaker:
                if current_speaker is not None:
                    print("", flush=True)
                print(f"[{speaker}] {delta}", end="", flush=True)
                current_speaker = speaker
            else:
                print(delta, end="", flush=True)

        async def _execute_tool_batch(function_calls: list[Any]) -> None:
            nonlocal pending_standby
            async with tool_lock:
                responses: list[types.FunctionResponse] = []
                needs_post_frame = False
                for fc in function_calls:
                    fc_id = getattr(fc, "id", None)
                    if fc_id and fc_id in cancelled_ids:
                        cancelled_ids.discard(fc_id)
                        continue
                    name = fc.name
                    args = dict(fc.args or {})
                    if current_speaker is not None:
                        print("", flush=True)
                    print(f"[PC API] {name}({args})", flush=True)

                    if name == "enter_standby":
                        if self.always_live:
                            result: dict[str, Any] = {
                                "ok": False,
                                "verified": False,
                                "error": "Mode Always-Live actif : la mise en veille est désactivée.",
                            }
                        else:
                            result = {"ok": True, "verified": True, "status": "entering_standby"}
                            pending_standby = True
                        guard.record_outcome("enter_standby", "session", True, result)
                    else:
                        spec = self.desktop.registry.get_spec(name)
                        result = await asyncio.to_thread(self.desktop.execute_tool, name, args)
                        if spec is not None:
                            is_mut = spec.is_mutating_call(args)
                            guard.record_outcome(name, spec.domain, is_mut, result)
                            if spec.needs_post_frame and is_mut:
                                needs_post_frame = True
                        else:
                            guard.record_outcome(name, "unknown", False, result)

                    summary = f"ok={result.get('ok')}, verified={result.get('verified')}"
                    for key in ("volume_after", "brightness_after", "page_opened", "page_after", "window_delta_pct", "error"):
                        if result.get(key) is not None:
                            summary += f", {key}={result.get(key)}"
                    print(f"[PC API Result] {name} -> {summary}", flush=True)

                    responses.append(
                        types.FunctionResponse(
                            name=name,
                            id=fc_id,
                            response={"result": result},
                        )
                    )

                if needs_post_frame:
                    await self._send_fresh_screen_frame(session)

                if responses:
                    await session.send_tool_response(function_responses=responses)

        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            async for response in session.receive():
                resumption = getattr(response, "session_resumption_update", None)
                if resumption and getattr(resumption, "resumable", False) and getattr(resumption, "new_handle", None):
                    self._resumption_handle = resumption.new_handle

                if getattr(response, "go_away", None):
                    print("\n[Live] GoAway reçu — rotation fluide à la fin du tour...", flush=True)
                    go_away_pending = True

                cancellation = getattr(response, "tool_call_cancellation", None)
                if cancellation and getattr(cancellation, "ids", None):
                    for cid in cancellation.ids:
                        cancelled_ids.add(cid)
                    self.desktop.request_stop()
                    print(f"\n[PC API] Annulation demandée par le serveur: {list(cancellation.ids)}", flush=True)

                content = getattr(response, "server_content", None)
                if content:
                    if getattr(content, "interrupted", False):
                        self._flush_speaker()
                        if current_speaker is not None:
                            print("", flush=True)
                            current_speaker = None
                        print("[Live] (Interrompu)", flush=True)
                        turn_output_text.clear()
                        guard.reset()

                    in_tx = getattr(content, "input_transcription", None)
                    if in_tx and getattr(in_tx, "text", None):
                        self.desktop.clear_stop()
                        if current_speaker == "Jarvis":
                            guard.reset()
                            turn_output_text.clear()
                            turn_user_text.clear()
                        turn_user_text.append(in_tx.text)
                        guard.record_user_text("".join(turn_user_text))
                        _print_stream("Toi", in_tx.text)

                    out_tx = getattr(content, "output_transcription", None)
                    if out_tx and getattr(out_tx, "text", None):
                        _print_stream("Jarvis", out_tx.text)
                        turn_output_text.append(out_tx.text)

                    model_turn = getattr(content, "model_turn", None)
                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                with self._audio_lock:
                                    self._play_queue.append(bytes(inline.data))

                    if getattr(content, "turn_complete", False):
                        if current_speaker is not None:
                            print("", flush=True)
                            current_speaker = None

                        full_spoken = "".join(turn_output_text).strip()
                        turn_output_text.clear()

                        correction = guard.evaluate_turn(full_spoken)
                        if correction:
                            print(f"[GUARD] {correction}", flush=True)
                            await session.send_client_content(
                                turns=types.Content(
                                    role="user",
                                    parts=[types.Part(text=correction)],
                                ),
                                turn_complete=True,
                            )
                        else:
                            guard.reset()
                            turn_user_text.clear()

                        if pending_standby:
                            deadline = time.monotonic() + 6.0
                            while self._has_pending_audio() and time.monotonic() < deadline:
                                await asyncio.sleep(0.08)
                            self._standby_requested.set()
                            session_done.set()
                            return

                        if go_away_pending:
                            deadline = time.monotonic() + 4.0
                            while self._has_pending_audio() and time.monotonic() < deadline:
                                await asyncio.sleep(0.08)
                            session_done.set()
                            return

                tool_call = getattr(response, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    asyncio.create_task(_execute_tool_batch(list(tool_call.function_calls)))

    def _wait_for_wake_word(self) -> bool:
        assert self.oww_model is not None
        self.oww_model.reset()
        self._wake_event.clear()

        while not self._standby_queue.empty():
            try:
                self._standby_queue.get_nowait()
            except queue.Empty:
                break

        print(
            f"\n[Veille — micro toujours ouvert] Dis '{self.model_key}' ou appuie sur '{self.hotkey}' (Ctrl+C pour quitter)...",
            flush=True,
        )
        while not self._shutdown_event.is_set():
            if self._wake_event.is_set():
                print("[Trigger] Raccourci clavier détecté !", flush=True)
                return True
            try:
                mono = self._standby_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            prediction = self.oww_model.predict(mono)
            score = max(prediction.values()) if prediction else 0.0
            if score >= self.threshold:
                detected = max(prediction, key=prediction.get)
                print(f"[WakeWord] '{detected}' détecté (score={score:.2f}) !", flush=True)
                return True
        return False

    def run(self, start_active: bool = False) -> None:
        engine_status = "UpDive connecté" if self.desktop.using_updive else "Moteur Windows intégré"
        print(
            f"[Init] {engine_status} | Modèle: {self.model_name} | Vision écran: {self.enable_screen} | Echo-gate: {self.enable_echo_gate}",
            flush=True,
        )

        with (
            sd.InputStream(
                samplerate=INPUT_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SAMPLES,
                device=self.mic_index,
                callback=self._mic_callback,
            ),
            sd.OutputStream(
                samplerate=OUTPUT_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=1200,
                device=self.speaker_index,
                callback=self._speaker_callback,
            ),
        ):
            try:
                if self.always_live or start_active:
                    asyncio.run(self._run_live_session())

                while not self._shutdown_event.is_set():
                    if self.always_live:
                        asyncio.run(self._run_live_session())
                    elif self._wait_for_wake_word():
                        asyncio.run(self._run_live_session())
            except KeyboardInterrupt:
                print("\n[Exit] Arrêt de Jarvis.", flush=True)
            finally:
                self._shutdown_event.set()
                self._flush_speaker()
                try:
                    import keyboard

                    keyboard.unhook_all_hotkeys()
                except Exception:
                    pass


def list_microphones() -> None:
    devices = sd.query_devices()
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            marker = " (default)" if idx == sd.default.device[0] else ""
            print(f"  [{idx}] {dev['name']} — {dev['max_input_channels']}ch{marker}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Jarvis + UpDive: Native-API-First Grounded Windows Voice Assistant"
    )
    parser.add_argument("--wake-word", default=DEFAULT_WAKE_WORD, help="openWakeWord model name or .onnx path")
    parser.add_argument("--threshold", type=float, default=0.45, help="Wake-word sensitivity (default: 0.45)")
    parser.add_argument("--model", default=DEFAULT_LIVE_MODEL, help="Gemini Live model ID (default: gemini-4-live)")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help="Gemini Live prebuilt voice (e.g. Kore, Puck, Fenrir)")
    parser.add_argument("--hotkey", default=DEFAULT_HOTKEY, help="Global hotkey to activate Jarvis")
    parser.add_argument("--mic-index", type=int, default=None, help="Input microphone device index")
    parser.add_argument("--speaker-index", type=int, default=None, help="Output speaker device index")
    parser.add_argument("--always-live", action="store_true", help="Stay continuously in Gemini Live recording mode")
    parser.add_argument("--start-active", action="store_true", help="Start directly in Live mode, return to standby on exit")
    parser.add_argument("--no-screen", action="store_true", help="Disable live screen vision frames")
    parser.add_argument("--fps", type=float, default=0.5, help="Screen capture FPS (default: 0.5)")
    parser.add_argument("--no-overlay", action="store_true", help="Disable UpDive visual overlay IPC")
    parser.add_argument("--no-echo-gate", action="store_true", help="Disable laptop speaker echo gating (recommended with headphones)")
    parser.add_argument("--list-mics", action="store_true", help="List available microphones and exit")
    parser.add_argument("--download-only", action="store_true", help="Download wake-word model and exit")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.list_mics:
        list_microphones()
        return
    if args.download_only:
        import openwakeword

        try:
            openwakeword.utils.download_models(model_names=[args.wake_word])
        except TypeError:
            openwakeword.utils.download_models()
        print(f"Downloaded wake-word model: {args.wake_word}")
        return

    assistant = JarvisLiveAssistant(
        wake_word=args.wake_word,
        threshold=args.threshold,
        model_name=args.model,
        voice=args.voice,
        hotkey=args.hotkey,
        mic_index=args.mic_index,
        speaker_index=args.speaker_index,
        always_live=args.always_live,
        enable_screen=not args.no_screen,
        screen_fps=args.fps,
        enable_overlay=not args.no_overlay,
        enable_echo_gate=not args.no_echo_gate,
    )
    assistant.run(start_active=args.start_active)


if __name__ == "__main__":
    main()
