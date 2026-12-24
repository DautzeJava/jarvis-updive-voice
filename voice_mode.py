"""Always-listening ultra-low-latency Windows Voice Assistant (Jarvis + UpDive + Gemini 4 Live).

Hardened Voice & Wake-Word Pipeline:
1. Silero VAD gated openWakeWord ('vad_threshold=0.35' default) + custom multi-frame confirmation
   ('wake_patience=2' consecutive 80ms frames — avoids openwakeword 0.6.0's broken built-in patience!).
2. Complete model + Silero VAD state reset + 16-frame silence pre-warm on standby entry.
3. Bulletproof post-standby anti-reactivation cooldown ('post_standby_cooldown=3.0s'):
   - Mutes mic BEFORE switching out of Live mode (zero leaked tail audio)
   - Clears Gemini session resumption handle on intentional standby (no stale goodbye loop)
   - Never lets _speaker_callback shorten an active standby cooldown
   - Standby speech safety net if Gemini says goodbye without emitting enter_standby
4. Zero-lag wake-up: immediate chime (<20ms), async background overlay, preserves post-wake audio
   while connecting to Gemini 4 Live so "Hey Jarvis, monte le son" works in one breath!
5. Shared JSON config (%LOCALAPPDATA%\\Jarvis\\config.json) synced live with Jarvis.exe Settings UI.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Any

import numpy as np
from scipy.signal import lfilter
import sounddevice as sd
from google import genai
from google.genai import types

from config_manager import load_config
from jarvis_hud import JarvisHUD
from tools.butler import ButlerWatchdog, get_butler_prompt_pulse
from tools.dialogue_state import get_dialogue_state
from tools.guardrails import TurnActionGuard
from tools.screen_awareness import SmartVisionGate
from updive_bridge import UpDiveDesktopBridge

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
CHANNELS = 1
CHUNK_SAMPLES = 1280  # 80 ms chunks

DEFAULT_WAKE_WORD = "hey_jarvis"
DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_VOICE = "fr-fr-assistant-2"
DEFAULT_HOTKEY = "ctrl+alt+v"
DEFAULT_STOP_HOTKEY = "esc"

# Safety net: if Jarvis explicitly says it is going back to sleep without emitting enter_standby
STANDBY_SPEECH_REGEX = re.compile(
    r"\b(je me (?:re)?mets en veille|je repasse en veille|passage en veille|je passe en veille)\b",
    flags=re.IGNORECASE,
)


def play_chime_async(kind: str, enabled: bool = True) -> None:
    """Play a brief non-blocking Windows chime."""
    if not enabled or winsound is None:
        return

    def _beep() -> None:
        try:
            if kind == "wake":
                winsound.Beep(740, 40)
                winsound.Beep(980, 50)
            elif kind == "sleep":
                winsound.Beep(740, 55)
                winsound.Beep(480, 80)
            elif kind == "stop":
                winsound.Beep(360, 120)
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def build_desktop_tool_declarations(include_standby: bool = True) -> list[types.FunctionDeclaration]:
    """Convenience helper returning all BLOCKING tool declarations from ToolRegistry."""
    bridge = UpDiveDesktopBridge(enable_overlay=False)
    return bridge.registry.build_declarations(include_standby=include_standby)


class JarvisLiveAssistant:
    """Always-recording mic + VAD-hardened openWakeWord + Gemini 4 Live + Native Windows APIs."""

    def __init__(
        self,
        wake_word: str = DEFAULT_WAKE_WORD,
        threshold: float = 0.55,
        vad_threshold: float = 0.35,
        wake_patience: int = 2,
        post_standby_cooldown: float = 3.0,
        min_speech_rms: float = 80.0,
        model_name: str = DEFAULT_LIVE_MODEL,
        voice: str = DEFAULT_VOICE,
        hotkey: str | None = DEFAULT_HOTKEY,
        mic_index: int | None = None,
        speaker_index: int | None = None,
        always_live: bool = False,
        enable_screen: bool = True,
        vision_mode: str = "speech_gated",
        screen_fps: float = 0.5,
        enable_overlay: bool = True,
        enable_echo_gate: bool = True,
        enable_chimes: bool = True,
        enable_pc_control: bool = True,
        confirm_destructive: bool = True,
        smart_screen_tokens: bool = True,
        hud_enabled: bool = True,
        hud_monitor: str = "primary",
        hud_corner: str = "top_right",
        hud_opacity: float = 0.80,
        hud_card_opacity: float = 0.60,
        hud_font_scale: float = 1.15,
        hud_acrylic: bool = False,
        debug_wake: bool = False,
    ) -> None:
        self.wake_word = wake_word
        self.threshold = max(0.15, min(0.95, float(threshold)))
        self.vad_threshold = max(0.0, min(0.95, float(vad_threshold)))
        self.wake_patience = max(1, min(6, int(wake_patience)))
        self.post_standby_cooldown = max(0.5, min(15.0, float(post_standby_cooldown)))
        self.min_speech_rms = max(0.0, float(min_speech_rms))
        self.model_name = model_name
        self.voice = voice
        self.hotkey = hotkey
        self.mic_index = mic_index
        self.speaker_index = speaker_index
        self.always_live = always_live
        self.enable_screen = enable_screen
        self.vision_mode = vision_mode if vision_mode in ("speech_gated", "on_demand", "live_eco") else "speech_gated"
        self.screen_fps = max(0.2, min(2.0, float(screen_fps)))
        self.enable_echo_gate = enable_echo_gate
        self.enable_chimes = enable_chimes
        self.enable_pc_control = enable_pc_control
        self.confirm_destructive = confirm_destructive
        self.smart_screen_tokens = smart_screen_tokens
        self.hud_enabled = bool(hud_enabled)
        self.debug_wake = debug_wake

        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            print("[ERROR] GEMINI_API_KEY est absente. Définis-la dans tes variables d'environnement.")
            sys.exit(1)

        self.client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        self.desktop = UpDiveDesktopBridge(enable_overlay=enable_overlay)
        self.hud = JarvisHUD(
            enabled=self.hud_enabled,
            monitor=hud_monitor,
            corner=hud_corner,
            opacity=hud_opacity,
            card_opacity=hud_card_opacity,
            font_scale=hud_font_scale,
            acrylic=hud_acrylic,
            on_toggle_live=self._hud_toggle_live,
            on_toggle_vision=self._hud_toggle_vision,
            on_quick_action=self._hud_quick_action,
            on_ui_event=self._hud_ui_event,
        )
        self._active_session: Any = None
        self.desktop.hud = self.hud
        self.watchdog = ButlerWatchdog(bridge=self.desktop, enable_chimes=self.enable_chimes)
        self._vision_gate = SmartVisionGate(prefer_window_roi=True)
        self._dialogue_state = get_dialogue_state()

        # Thread-safe audio & mode state (tight standby queue = ~0.96s max so zero stale lag)
        self._mode_lock = threading.Lock()
        self._in_live_mode = False
        self._standby_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=12)
        self._live_audio_queue: asyncio.Queue[bytes] | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._speech_vision_event: asyncio.Event | None = None

        # Thread-safe speaker output buffer + monotonic echo/standby mute timer
        self._audio_lock = threading.Lock()
        self._play_queue: deque[bytes] = deque()
        self._out_buf = bytearray()
        self._is_speaking = False
        self._mute_mic_until: float = 0.0
        self._speaker_rms: float = 0.0
        self._last_voice_sent_at: float = 0.0
        self._tool_running: bool = False
        self._lp_zi = np.zeros(1, dtype=np.float32)  # C-level 1-pole warmth filter state

        self._wake_event = threading.Event()
        self._standby_requested = threading.Event()
        self._shutdown_event = threading.Event()
        self._resumption_handle: str | None = None

        self.oww_model: Any = None
        self.model_key = wake_word
        if not self.always_live:
            self._load_wake_word_model()
        self._register_hotkeys()

    def _extend_mic_mute(self, seconds: float) -> None:
        """Extend mic mute deadline monotonically under _audio_lock."""
        target = time.monotonic() + max(0.0, seconds)
        with self._audio_lock:
            if target > self._mute_mic_until:
                self._mute_mic_until = target

    def _load_wake_word_model(self) -> None:
        import openwakeword
        from openwakeword.model import Model

        print(
            f"[WakeWord] Chargement '{self.wake_word}' (ONNX, seuil={self.threshold:.2f}, "
            f"Silero VAD={self.vad_threshold:.2f}, patience={self.wake_patience})...",
            flush=True,
        )
        # Skip slow network download check when the ONNX model already exists locally!
        oww_pkg_dir = Path(openwakeword.__file__).resolve().parent / "resources" / "models"
        has_local = Path(self.wake_word).is_file() or any(
            oww_pkg_dir.glob(f"{self.wake_word}*.onnx")
        )
        if not has_local:
            try:
                openwakeword.utils.download_models(model_names=[self.wake_word])
            except TypeError:
                openwakeword.utils.download_models()

        kwargs: dict[str, Any] = {
            "wakeword_models": [self.wake_word],
            "inference_framework": "onnx",
            "enable_speex_noise_suppression": False,
        }
        if self.vad_threshold > 0.0:
            kwargs["vad_threshold"] = self.vad_threshold

        self.oww_model = Model(**kwargs)
        self.model_key = Path(self.wake_word).stem if Path(self.wake_word).exists() else self.wake_word
        self._reset_wake_model()
        print(f"[WakeWord] Prêt — dis '{self.model_key}' (cooldown après veille: {self.post_standby_cooldown:.1f}s).", flush=True)

    def _reset_wake_model(self) -> None:
        """Reset openWakeWord + Silero VAD LSTM states + pre-warm 16 silence frames cleanly."""
        if self.oww_model is None:
            return
        self.oww_model.reset()
        # Critical openwakeword 0.6.0 fix: Model.reset() does NOT reset internal Silero VAD state!
        vad = getattr(self.oww_model, "vad", None)
        if vad is not None:
            try:
                vad.reset_states()
            except Exception:
                pass
            buf = getattr(vad, "prediction_buffer", None)
            if buf is not None:
                buf.clear()

        # Pre-warm 16 frames (1.28s) of digital silence (~70ms CPU) to flush random-noise init
        # and satisfy openWakeWord's 5-frame prediction & [-7:-4] VAD lookback windows immediately.
        zero_chunk = np.zeros(CHUNK_SAMPLES, dtype=np.int16)
        for _ in range(16):
            self.oww_model.predict(zero_chunk)

    def _register_hotkeys(self) -> None:
        try:
            import keyboard

            if self.hotkey:
                keyboard.add_hotkey(self.hotkey, self._trigger_wake)
                print(f"[Hotkey] '{self.hotkey}' -> Activer Jarvis immédiatement.", flush=True)
            keyboard.add_hotkey(DEFAULT_STOP_HOTKEY, self._trigger_emergency_stop)
            print(f"[Safety] '{DEFAULT_STOP_HOTKEY}' (en mode actif) ou souris en (0,0) -> STOP instantané.", flush=True)
        except Exception as exc:
            print(f"[Hotkey] Raccourcis globaux indisponibles ({exc}).", flush=True)

    def _trigger_wake(self) -> None:
        self._wake_event.set()

    def _hud_toggle_live(self) -> None:
        """Click on HUD mic icon: wake Jarvis immediately, or enter standby if already live."""
        with self._mode_lock:
            live = self._in_live_mode
        if live and not self.always_live:
            self._standby_requested.set()
        else:
            self._wake_event.set()

    def _hud_ui_event(self, event_name: str, data: dict[str, Any]) -> None:
        """Real-time HTML card click -> Gemini Live trigger (instant quiz auto-advance + voice readout!)."""
        if event_name not in ("quiz_answer", "quiz_next"):
            return
        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            sess = self._active_session
        if not (live and loop is not None and sess is not None):
            return

        is_correct = data.get("is_correct")
        auto_adv = bool(data.get("auto_advanced", False))
        finished = bool(data.get("finished", False))
        needs_next = bool(data.get("needs_next_from_jarvis", False))
        title = str(data.get("title") or "Quiz")
        selected_txt = str(data.get("selected_text") or "")

        turn_complete = True
        if finished:
            score = data.get("score", 0)
            total = data.get("total_questions", 0)
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur vient de terminer « {title} » "
                f"avec un score de {score}/{total}. Félicite-le très brièvement (1 phrase courte)."
            )
        elif auto_adv and isinstance(data.get("next_question"), dict):
            nq = data["next_question"]
            n_body = str(nq.get("body") or "")
            n_sub = str(nq.get("subtitle") or "")
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur a cliqué la bonne réponse ! "
                f"La question suivante ({n_sub}) est DÉJÀ affichée à l'écran : « {n_body} ». "
                f"N'appelle PAS hud_display et ne fais aucun commentaire : lis directement cette nouvelle question à voix haute maintenant (sans donner la réponse) !"
            )
            self._flush_speaker()
        elif needs_next or event_name == "quiz_next":
            sub = str(data.get("subtitle") or "")
            q_prev = str(data.get("question") or "")
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur vient de valider « {selected_txt} » sur « {title} » ({sub}, Q précédente : {q_prev[:80]}). "
                f"Enchaîne IMMÉDIATEMENT sans commentaire inutile : appelle hud_display(action='quiz', window_id='jarvis_quiz', ...) pour afficher la question suivante à l'écran ET lis-la directement à voix haute (sans donner la réponse) !"
            )
            self._flush_speaker()
        elif is_correct is False:
            # Silent context update only so Jarvis knows what was clicked without interrupting!
            corr_txt = str(data.get("correct_text") or "")
            msg = f"[INFO UI SILENCIEUSE] L'utilisateur a cliqué « {selected_txt} » (mauvaise réponse, bonne réponse affichée : « {corr_txt} »)."
            turn_complete = False
        else:
            return

        print(f"[Quiz Live] {event_name} (correct={is_correct}, auto_adv={auto_adv}, finished={finished})", flush=True)

        async def _push() -> None:
            try:
                await sess.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(text=msg)]),
                    turn_complete=turn_complete,
                )
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_push(), loop)
        except Exception:
            pass

    def _hud_toggle_vision(self) -> None:
        """Click on HUD eye icon: toggle live active-monitor vision on the fly."""
        self.enable_screen = not self.enable_screen
        self.hud.set_vision_active(self.enable_screen)
        print(f"[Vision] Analyse écran en direct : {'ACTIVÉE' if self.enable_screen else 'COUPÉE'}", flush=True)

    def _hud_quick_action(self, action_name: str) -> None:
        """Handle real-time 1-click actions from the Modular Hub Drawer (AG-UI bidirectional events!)."""
        print(f"[Hub] Action rapide : {action_name}", flush=True)
        if action_name == "quick_briefing":
            self.desktop.execute_tool("butler_action", {"action": "briefing", "show_hud": True})
            return
        if action_name == "quick_pomodoro":
            self.desktop.execute_tool("butler_action", {"action": "pomodoro_start", "work_minutes": 25, "break_minutes": 5, "show_hud": True})
            return

        # Voice/LLM quick triggers -> wake if needed, or push directly into active Gemini Live session!
        prompts = {
            "quick_quiz": "Lance immédiatement une nouvelle question de quiz interactive (hud_display action='quiz' avec 4 choix) sur le sujet actif ou ce qui est à l'écran, SANS donner la réponse.",
            "quick_analyze": "Analyse rapidement ce qui est affiché sur mon écran actif (verify_screen_visual ou deep_think_and_research) et affiche un résumé clair sur le HUD.",
        }
        prompt = prompts.get(action_name)
        if not prompt:
            return
        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            sess = self._active_session
        if live and loop is not None and sess is not None:
            async def _push() -> None:
                try:
                    await sess.send_client_content(
                        turns=types.Content(role="user", parts=[types.Part(text=prompt)]),
                        turn_complete=True,
                    )
                except Exception:
                    pass
            try:
                asyncio.run_coroutine_threadsafe(_push(), loop)
            except Exception:
                pass
        else:
            self._wake_event.set()

    def _hud_ui_event(self, event_name: str, data: dict[str, Any]) -> None:
        """Real-time HTML card click -> Gemini Live trigger (instant quiz auto-advance + voice readout!)."""
        if event_name not in ("quiz_answer", "quiz_next"):
            return
        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            sess = self._active_session
        if not (live and loop is not None and sess is not None):
            return

        is_correct = data.get("is_correct")
        auto_adv = bool(data.get("auto_advanced", False))
        finished = bool(data.get("finished", False))
        needs_next = bool(data.get("needs_next_from_jarvis", False))
        title = str(data.get("title") or "Quiz")
        selected_txt = str(data.get("selected_text") or "")

        turn_complete = True
        if finished:
            score = data.get("score", 0)
            total = data.get("total_questions", 0)
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur vient de terminer « {title} » "
                f"avec un score de {score}/{total}. Félicite-le très brièvement (1 phrase courte)."
            )
        elif auto_adv and isinstance(data.get("next_question"), dict):
            nq = data["next_question"]
            n_body = str(nq.get("body") or "")
            n_sub = str(nq.get("subtitle") or "")
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur a cliqué la bonne réponse ! "
                f"La question suivante ({n_sub}) est DÉJÀ affichée à l'écran : « {n_body} ». "
                f"N'appelle PAS hud_display et ne fais aucun commentaire : lis directement cette nouvelle question à voix haute maintenant (sans donner la réponse) !"
            )
            self._flush_speaker()
        elif needs_next or event_name == "quiz_next":
            sub = str(data.get("subtitle") or "")
            q_prev = str(data.get("question") or "")
            msg = (
                f"[ÉVÉNEMENT CLIC QUIZ EN DIRECT] L'utilisateur vient de valider « {selected_txt} » sur « {title} » ({sub}, Q précédente : {q_prev[:80]}). "
                f"Enchaîne IMMÉDIATEMENT sans commentaire inutile : appelle hud_display(action='quiz', window_id='jarvis_quiz', ...) pour afficher la question suivante à l'écran ET lis-la directement à voix haute (sans donner la réponse) !"
            )
            self._flush_speaker()
        elif is_correct is False:
            # Silent context update only so Jarvis knows what was clicked without interrupting!
            corr_txt = str(data.get("correct_text") or "")
            msg = f"[INFO UI SILENCIEUSE] L'utilisateur a cliqué « {selected_txt} » (mauvaise réponse, bonne réponse affichée : « {corr_txt} »)."
            turn_complete = False
        else:
            return

        print(f"[Quiz Live] {event_name} (correct={is_correct}, auto_adv={auto_adv}, finished={finished})", flush=True)

        async def _push() -> None:
            try:
                await sess.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(text=msg)]),
                    turn_complete=turn_complete,
                )
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_push(), loop)
        except Exception:
            pass

    def _trigger_emergency_stop(self) -> None:
        with self._mode_lock:
            active = self._in_live_mode
        if not active:
            return
        self.desktop.request_stop()
        self._flush_speaker()
        self.hud.set_state("stopped", "STOP — Action interrompue")
        play_chime_async("stop", enabled=self.enable_chimes)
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
            mic_rms = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
            with self._audio_lock:
                is_spk = self._is_speaking
                mute_until = self._mute_mic_until
                spk_rms = self._speaker_rms
                last_voice = self._last_voice_sent_at
                tool_busy = self._tool_running
            if not is_spk:
                self.hud.set_audio_level(min(1.0, mic_rms / 2200.0))

            if self.enable_echo_gate and (is_spk or now < mute_until):
                barge_threshold = max(1800.0, spk_rms * 2.5)
                if mic_rms < barge_threshold:
                    # Drop echo frames instead of burning audio tokens on dead silence!
                    return
                with self._audio_lock:
                    self._last_voice_sent_at = now
                pcm_bytes = mono.tobytes()
            else:
                # Live RMS silence gate: stream speech + 800ms hang-time tail (ensures 350ms server VAD closes cleanly),
                # skip endless dead-silence PCM during idle or long blocking tool calls (-50% to -70% audio tokens!).
                speech_floor = max(float(self.min_speech_rms), 90.0)
                if mic_rms >= speech_floor:
                    speech_burst_started = (now - last_voice) >= 1.6
                    with self._audio_lock:
                        self._last_voice_sent_at = now
                    if speech_burst_started and self.enable_screen and self.vision_mode == "speech_gated":
                        ev = self._speech_vision_event
                        if ev is not None:
                            try:
                                loop.call_soon_threadsafe(ev.set)
                            except Exception:
                                pass
                    pcm_bytes = mono.tobytes()
                elif not tool_busy and (now - last_voice) <= 0.80:
                    pcm_bytes = mono.tobytes()
                else:
                    return
            try:
                loop.call_soon_threadsafe(self._enqueue_live_chunk, live_q, pcm_bytes)
            except Exception:
                pass
        else:
            with self._audio_lock:
                if now < self._mute_mic_until:
                    return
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
                target = time.monotonic() + 0.18
                if target > self._mute_mic_until:
                    self._mute_mic_until = target
            else:
                if self._is_speaking:
                    self._is_speaking = False
                    self._speaker_rms = 0.0
                    target = time.monotonic() + 0.18
                    if target > self._mute_mic_until:
                        self._mute_mic_until = target

        if chunk is not None:
            raw = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
            # Fast C-level 1-pole warmth / de-harshing filter (0.02ms, softens sharp sibilants, 0.90x headroom)
            alpha = 0.74
            filtered, self._lp_zi = lfilter([alpha], [1.0, -(1.0 - alpha)], raw, zi=self._lp_zi)
            filtered = filtered * 0.90
            samples = np.clip(filtered, -32768.0, 32767.0).astype(np.int16)
            outdata[:] = samples.reshape(-1, 1)
            rms_val = float(np.sqrt(np.mean(filtered * filtered)))
            self.hud.set_audio_level(min(1.0, rms_val / 2800.0))
            with self._audio_lock:
                self._speaker_rms = rms_val
        else:
            self._lp_zi.fill(0.0)
            outdata.fill(0)

    def _build_system_instruction(self) -> str:
        from tools.memory_store import get_prompt_summary
        from tools.win32_input import get_monitors_info

        mons = get_monitors_info()
        mon_desc = ", ".join(f"#{m['index']}({m['label']},{m['width']}x{m['height']})" for m in mons) or "1920x1080"
        mem_summary = get_prompt_summary(max_items=6, max_chars=360)
        mem_line = f"\nMÉMOIRE UTILISATEUR : {mem_summary}" if mem_summary else ""
        butler_pulse = get_butler_prompt_pulse()
        butler_line = f"\nMAJORDOME : {butler_pulse}" if butler_pulse else ""
        active_ctx = self._vision_gate.get_compact_context_line()
        active_ctx_line = f"\nCONTEXTE ÉCRAN (0 token vidéo) : {active_ctx}" if active_ctx else ""
        conv_ctx = self._dialogue_state.build_prompt_context(max_turns=5, max_chars=560)
        conv_line = f"\nMÉMOIRE CONVERSATION RÉCENTE (sujet implicite) :\n{conv_ctx}" if conv_ctx else ""
        engine_label = "UpDive" if self.desktop.using_updive else "Windows"
        standby_rule = (
            "- Mode Always-Live permanent."
            if self.always_live
            else "- Si l'utilisateur dit 'au revoir', 'bye', 'mets-toi en veille', 'dors' ou 'pause', dis un bref au revoir SANS prononcer ton nom et appelle enter_standby."
        )
        confirm_rule = (
            "- Demande confirmation orale avant toute action irréversible (supprimer, envoyer mail/message, acheter, sécurité)."
            if self.confirm_destructive
            else "- Agis rapidement et prudemment sur demande."
        )
        if not self.enable_pc_control:
            return (
                "Tu es Jarvis, assistant vocal français concis et posé (1 à 2 phrases courtes). "
                "Contrôle PC désactivé.\n"
                f"{standby_rule}{mem_line}{butler_line}"
            )
        if not self.enable_screen or self.vision_mode == "on_demand":
            vision_note = (
                f"Écrans: {mon_desc} (mode 0 token vidéo continu : utilise inspect_screen(mode='ocr'/'controls') pour lire l'écran en 0 token vidéo, "
                "ou verify_screen_visual / deep_think_and_research(include_screen=True) pour une capture HD à la demande)."
            )
        elif self.vision_mode == "speech_gated":
            vision_note = (
                f"Écrans: {mon_desc} (vision ultra-éco déclenchée à la parole + ROI fenêtre active + dHash : 1 image nette est envoyée dès que tu parles si l'écran a changé ; "
                "privilégie inspect_screen(mode='ocr'/'controls') pour lire du texte précis en 0 token vidéo)."
            )
        else:
            vision_note = (
                f"Écrans: {mon_desc} (analyse en direct éco par dHash perceptuel sur l'écran actif)."
            )
        return (
            f"Tu es Jarvis, majordome et assistant vocal Windows calme, posé, concis et 100% honnête ({engine_label}). {vision_note}\n"
            "STYLE : ton posé, sobre, 1 phrase courte (12-18 mots max) sauf demande détaillée.\n"
            "CONTINUITÉ CONTEXTUELLE & QUIZ : garde TOUJOURS en mémoire les tours précédents et le sujet actif. "
            "Si l'utilisateur dit 'une autre', 'encore', 'la suivante', 'continue', 'comme avant' ou 'et le quiz ?', NE REDEMANDE JAMAIS le sujet : enchaîne directement sur le sujet actif ! "
            "EN MODE QUIZ / QCM : appelle TOUJOURS hud_display(action='quiz', title=..., ...) — "
            "SI l'utilisateur demande plusieurs questions (ex: 'fais-moi 3 questions'), passe TOUTES les questions en un seul appel dans questions=[{body, choices, correct_index, explanation}, ...] pour que chaque clic sur la bonne réponse passe INSTANTANÉMENT à la suivante ! "
            "Si tu enchaînes question par question (à l'oral ou après clic), appelle OBLIGATOIREMENT hud_display(action='quiz', ...) pour CHAQUE nouvelle question (ne pose JAMAIS une nouvelle question uniquement à l'oral sans l'afficher !). "
            "Sur [ÉVÉNEMENT CLIC QUIZ EN DIRECT], enchaîne immédiatement et lis la question suivante sans bavardage. "
            "NE DONNE JAMAIS LA RÉPONSE à l'oral avant que l'utilisateur ait répondu ! Ne lance JAMAIS un outil hors-sujet (pomodoro, presse-papiers, fichier d'un autre cours) pendant un quiz.\n"
            "ANTI-HALLUCINATION : n'affirme JAMAIS une action sans l'avoir exécutée et reçu ok=true & verified=true. "
            "Annonce les valeurs exactes retournées (volume_after, brightness_after, page_opened, tab_selected, matched_name).\n"
            "VÉRIFICATION VISUELLE OBLIGATOIRE : si l'utilisateur doute ou contredit ('tu l'as pas affiché', 'tu y es pas', 'tu hallucines', 't'es sûr ?'), "
            "ne réponds JAMAIS 'oui/si' de mémoire ni sur le seul OCR : appelle D'ABORD verify_screen_visual(expectation=...).\n"
            "AFFICHAGE MODULAIRE ADAPTATIF (A2UI Bento + Split + KaTeX + Mermaid + Images Web) & MAJORDOME : "
            "TON HUB FLOTTANT : 🎙=micro/veille, 👁=vision éco on/off, ⊞=tiroir Hub Modulaire (widgets rapides Quiz/Briefing/Pomodoro/Télémétrie + 6 dispositions spatiales + liste des fenêtres), ✕/−=fermer cartes ou réduire en mini-orbe, ⚙=paramètres Jarvis.exe. "
            "adapte la mise en page au contexte : action='quiz' pour QCM, layout='split' ou 'bento' (blocks=[...]) pour combiner formules LaTeX + explication + image_query ou schéma Mermaid côte à côte, "
            "et action='arrange' (workspace_layout='study_split'|'side_by_side'|'grid_2x2'|'dock_right'|'focus_center') pour organiser plusieurs fenêtres modulaires sans chevauchement ; "
            "si l'utilisateur demande 'écris plus grand/plus petit', 'plus transparent', 'flou/acrylic' ou de déplacer/fermer une fenêtre, appelle hud_display(action='style'/'move'/'hide', font_delta='bigger'|'smaller', font_scale=..., opacity=..., acrylic=...) ; "
            "pour briefing, tâches, rappels, scènes (étude/focus/travail/nuit/détente), Pomodoro ou presse-papiers intelligent, utilise butler_action ; "
            "pour une recherche approfondie multi-sources (Web + mémoire + PDFs), utilise web_research(mode='swarm_research').\n"
            "EFFICACITÉ : ouvre directement en 1 coup via file_action(action='open', query_or_path=..., page=N) ; "
            "memory_action(action='save') pour 'souviens-toi'/'note que' ; window_action(..., monitor='left'/'right'/'top'/'primary') sur multi-écran.\n"
            f"{confirm_rule}\n"
            f"{standby_rule}{mem_line}{butler_line}{active_ctx_line}{conv_line}"
        )

    async def _send_fresh_screen_frame(self, session: Any) -> None:
        if not self.enable_screen or self.vision_mode == "on_demand":
            return
        try:
            jpeg_bytes, _meta = await asyncio.to_thread(
                self._vision_gate.capture_if_changed,
                trigger="post_action",
                max_width=768,
                quality=55,
            )
            if jpeg_bytes is not None:
                await session.send_realtime_input(
                    video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                )
        except Exception as exc:
            print(f"[Screen] Capture post-action échouée: {exc}", flush=True)

    async def _run_live_session(self) -> None:
        self._standby_requested.clear()
        self.desktop.clear_stop()

        # Instant acoustic feedback (<20ms) + HUD state + non-blocking background overlay launch!
        self._extend_mic_mute(0.11)
        self.hud.set_state("always_live" if self.always_live else "listening")
        self.hud.set_vision_active(self.enable_screen)
        play_chime_async("wake", enabled=self.enable_chimes)
        threading.Thread(
            target=lambda: (
                self.desktop.start_overlay(),
                self.desktop.set_overlay_status("Jarvis • Live Actif", True),
            ),
            daemon=True,
        ).start()

        loop = asyncio.get_running_loop()
        live_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=120)
        self._vision_gate.reset_session()
        self._speech_vision_event = asyncio.Event()

        # Flip to live mode IMMEDIATELY so words spoken right after "Hey Jarvis" are buffered during connect!
        with self._mode_lock:
            self._async_loop = loop
            self._live_audio_queue = live_queue
            self._in_live_mode = True

        # Refresh system prompt on wake (picks up newly saved persistent memories & monitor layout in <5ms!)
        system_prompt = await asyncio.to_thread(self._build_system_instruction)
        with self._audio_lock:
            self._last_voice_sent_at = time.monotonic()
            self._tool_running = False

        if not hasattr(self, "_cached_decls"):
            if self.enable_pc_control:
                self._cached_decls = self.desktop.registry.build_declarations(include_standby=not self.always_live)
            else:
                self._cached_decls = (
                    [
                        types.FunctionDeclaration(
                            name="enter_standby",
                            behavior=types.Behavior.BLOCKING,
                            description="Return to wake-word standby on goodbye or pause.",
                            parameters={"type": "OBJECT", "properties": {}},
                        )
                    ]
                    if not self.always_live
                    else []
                )
        decls = self._cached_decls

        try:
            first_attempt = True
            while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
                config_kwargs: dict[str, Any] = {
                    "response_modalities": [types.Modality.AUDIO],
                    "speech_config": types.SpeechConfig(
                        language_code="fr-FR",
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice)
                        ),
                    ),
                    "input_audio_transcription": types.AudioTranscriptionConfig(),
                    "output_audio_transcription": types.AudioTranscriptionConfig(),
                    # Fast server-side end-of-speech VAD (-250 to -500ms EVERY turn!)
                    "realtime_input_config": types.RealtimeInputConfig(
                        automatic_activity_detection=types.AutomaticActivityDetection(
                            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                            prefix_padding_ms=100,
                            silence_duration_ms=350,
                        )
                    ),
                    # Calibrated sliding-window compression: baseline with 20 tools is ~13k tokens,
                    # so target_tokens MUST stay >= 22k to preserve 10+ conversational turns without amnesia!
                    "context_window_compression": types.ContextWindowCompressionConfig(
                        trigger_tokens=38_000,
                        sliding_window=types.SlidingWindow(target_tokens=22_000),
                    ),
                    "session_resumption": types.SessionResumptionConfig(
                        handle=self._resumption_handle
                    ),
                    "media_resolution": types.MediaResolution.MEDIA_RESOLUTION_LOW,
                    "system_instruction": types.Content(parts=[types.Part(text=system_prompt)]),
                }
                if decls:
                    config_kwargs["tools"] = [types.Tool(function_declarations=decls)]
                config = types.LiveConnectConfig(**config_kwargs)

                # On reconnects (not initial wake!), drain stale audio queued while offline
                if not first_attempt:
                    while not live_queue.empty():
                        try:
                            live_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                first_attempt = False

                try:
                    print(
                        f"\n=== JARVIS LIVE ACTIF ({self.model_name}, voix {self.voice}, {len(decls)} APIs BLOCKING) ===",
                        flush=True,
                    )
                    print("[Live] Micro toujours ouvert — parle librement !", flush=True)
                    async with self.client.aio.live.connect(
                        model=self.model_name, config=config
                    ) as session:
                        with self._mode_lock:
                            self._active_session = session
                        session_done = asyncio.Event()
                        tasks = [
                            asyncio.create_task(self._task_send_audio(session, live_queue)),
                            asyncio.create_task(self._task_receive(session, session_done)),
                            asyncio.create_task(self._task_send_screen(session, session_done)),
                            asyncio.create_task(session_done.wait()),
                        ]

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
            # CRITICAL anti-self-reactivation ordering:
            # 1. Extend mic mute BEFORE leaving Live mode so zero tail audio leaks into _standby_queue!
            self._extend_mic_mute(self.post_standby_cooldown)
            with self._mode_lock:
                self._in_live_mode = False
                self._live_audio_queue = None
                self._async_loop = None
                self._active_session = None
                self._speech_vision_event = None
            vs = self._vision_gate.get_savings_summary()
            if vs["frames_checked"] > 0:
                print(
                    f"[Vision Eco ({self.vision_mode})] envoyées={vs['frames_sent']}, ignorées={vs['frames_skipped']} "
                    f"(~{vs['est_vision_tokens_used']} tok vidéo utilisés, ~{vs['est_vision_tokens_saved']} tok économisés)",
                    flush=True,
                )
            self._flush_speaker()
            # 2. Clear session resumption handle on intentional standby so next wake starts fresh!
            if self._standby_requested.is_set():
                self._resumption_handle = None
            play_chime_async("sleep", enabled=self.enable_chimes)
            self.hud.set_audio_level(0.0)
            self.hud.set_state("standby")
            threading.Thread(
                target=self.desktop.set_overlay_status,
                args=("Jarvis • Veille", False),
                daemon=True,
            ).start()
            # 3. Guarantee full cooldown window AFTER chime completes!
            self._extend_mic_mute(max(1.2, self.post_standby_cooldown * 0.7))
            print(f"=== RETOUR EN VEILLE (cooldown {self.post_standby_cooldown:.1f}s) ===\n", flush=True)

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
        """Ultra-eco hybrid screen awareness: speech-gated dHash64 + Smart ROI (-90% tokens) or dHash live_eco."""
        consecutive_errors = 0
        initial_sent = False
        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            if not self.enable_screen or self.vision_mode == "on_demand":
                await asyncio.sleep(0.6)
                continue

            if self.vision_mode == "speech_gated":
                if not initial_sent:
                    trigger = "wake"
                    initial_sent = True
                else:
                    ev = self._speech_vision_event
                    if ev is None:
                        await asyncio.sleep(0.5)
                        continue
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=2.0)
                        ev.clear()
                        trigger = "speech"
                    except asyncio.TimeoutError:
                        # Pure 0-token local window tracker while silent
                        await asyncio.to_thread(self._vision_gate.record_local_activity)
                        continue
            else:
                trigger = "wake" if not initial_sent else "live_poll"
                initial_sent = True

            with self._audio_lock:
                tool_busy = self._tool_running
                is_spk = self._is_speaking
            if tool_busy or (self.vision_mode == "live_eco" and is_spk):
                await asyncio.sleep(0.4)
                continue

            try:
                jpeg_bytes, _meta = await asyncio.to_thread(
                    self._vision_gate.capture_if_changed,
                    trigger=trigger,
                    max_width=768,
                    quality=50,
                )
                if jpeg_bytes is not None:
                    await session.send_realtime_input(
                        video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                    )
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    print(f"[Screen] Envoi vidéo échoué ({exc}), rotation de session...", flush=True)
                    session_done.set()
                    return

            if self.vision_mode == "live_eco":
                await asyncio.sleep(max(2.0, 1.0 / self.screen_fps))

    async def _task_receive(self, session: Any, session_done: asyncio.Event) -> None:
        tool_lock = asyncio.Lock()
        cancelled_ids: set[str] = set()
        pending_standby = False
        go_away_pending = False

        guard = TurnActionGuard()
        current_speaker: str | None = None
        turn_output_text: list[str] = []
        turn_user_text: list[str] = []
        turn_tool_names: list[str] = []
        turn_tool_calls: int = 0
        seen_turn_calls: set[str] = set()
        active_tool_tasks: set[asyncio.Task[Any]] = set()
        prev_prompt_tokens: int = 0
        compression_reanchor_needed: bool = False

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
            nonlocal pending_standby, turn_tool_calls
            async with tool_lock:
                responses: list[types.FunctionResponse] = []
                needs_post_frame = False
                with self._audio_lock:
                    self._tool_running = True
                try:
                    for fc in function_calls:
                        fc_id = getattr(fc, "id", None)
                        if fc_id and fc_id in cancelled_ids:
                            cancelled_ids.discard(fc_id)
                            continue
                        name = fc.name
                        args = dict(fc.args or {})
                        self.hud.set_state("thinking", f"Action : {name}")
                        call_sig = f"{name}:{sorted(args.items())}"
                        if current_speaker is not None:
                            print("", flush=True)
                        print(f"[PC API] {name}({args})", flush=True)

                        # Circuit-breaker: prevent 15-tool 250k-token runaway retry spirals in one turn!
                        turn_tool_calls += 1
                        if call_sig in seen_turn_calls and name != "enter_standby":
                            result: dict[str, Any] = {
                                "ok": False,
                                "verified": False,
                                "error": "Appel identique déjà exécuté dans ce tour : n'insiste pas en boucle, change d'approche ou réponds à l'utilisateur.",
                            }
                        elif turn_tool_calls > 7 and name not in ("enter_standby", "verify_screen_visual"):
                            result = {
                                "ok": False,
                                "verified": False,
                                "error": "Limite de 7 outils atteinte sur ce tour : résume honnêtement la situation à l'utilisateur.",
                            }
                        elif name == "enter_standby":
                            if self.always_live:
                                result = {
                                    "ok": False,
                                    "verified": False,
                                    "error": "Mode Always-Live actif : la mise en veille est désactivée.",
                                }
                            else:
                                result = {"ok": True, "verified": True, "status": "entering_standby"}
                                pending_standby = True
                            guard.record_outcome("enter_standby", "session", True, result)
                        else:
                            seen_turn_calls.add(call_sig)
                            self.desktop.clear_stop()
                            spec = self.desktop.registry.get_spec(name)
                            result = await asyncio.to_thread(self.desktop.execute_tool, name, args)

                            # CRITICAL: Re-check cancellation AFTER worker thread finishes!
                            if fc_id and fc_id in cancelled_ids:
                                cancelled_ids.discard(fc_id)
                                print(f"[PC API] Résultat ignoré car annulé : {name}", flush=True)
                                continue

                            if spec is not None:
                                is_mut = spec.is_mutating_call(args)
                                guard.record_outcome(name, spec.domain, is_mut, result)
                                if spec.needs_post_frame and is_mut:
                                    needs_post_frame = True
                            else:
                                guard.record_outcome(name, "unknown", False, result)
                            turn_tool_names.append(name)
                            self._dialogue_state.record_tool_event(name, args, result)

                        summary = f"ok={result.get('ok')}, verified={result.get('verified')}"
                        for key in ("volume_after", "brightness_after", "page_opened", "page_after", "matched_name", "method", "visual_matches", "error"):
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
                finally:
                    with self._audio_lock:
                        self._tool_running = False
                        self._last_voice_sent_at = time.monotonic()
                    self.hud.set_state("always_live" if self.always_live else "listening")

                if responses and not session_done.is_set():
                    await session.send_tool_response(function_responses=responses)

                if needs_post_frame and self.enable_screen and not session_done.is_set():
                    asyncio.create_task(self._send_fresh_screen_frame(session))

        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            async for response in session.receive():
                resumption = getattr(response, "session_resumption_update", None)
                if resumption and getattr(resumption, "resumable", False) and getattr(resumption, "new_handle", None):
                    self._resumption_handle = resumption.new_handle

                if getattr(response, "go_away", None):
                    print("\n[Live] GoAway reçu — rotation fluide à la fin du tour...", flush=True)
                    go_away_pending = True

                usage = getattr(response, "usage_metadata", None)
                if usage is not None:
                    tot = getattr(usage, "total_token_count", None)
                    p_tok = getattr(usage, "prompt_token_count", None)
                    r_tok = getattr(usage, "response_token_count", None)
                    if tot:
                        print(f"\n[Tokens] total={tot} (in={p_tok}, out={r_tok})", flush=True)
                        vs = self._vision_gate.get_savings_summary()
                        self.hud.set_telemetry(
                            tokens_total=int(tot),
                            vision_sent=vs["frames_sent"],
                            vision_saved=vs["est_vision_tokens_saved"],
                            vision_mode=self.vision_mode,
                            active_topic=self._dialogue_state.active_topic,
                        )
                    if isinstance(p_tok, int) and p_tok > 0:
                        # Detect server sliding-window eviction drop (>= 7k tokens dropped) -> re-anchor working memory!
                        if prev_prompt_tokens > 0 and (prev_prompt_tokens - p_tok) >= 7_000:
                            compression_reanchor_needed = True
                        prev_prompt_tokens = p_tok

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
                        self.hud.set_state("always_live" if self.always_live else "listening")
                        if current_speaker is not None:
                            print("", flush=True)
                            current_speaker = None
                        print("[Live] (Interrompu)", flush=True)
                        if turn_user_text:
                            self._dialogue_state.record_turn("".join(turn_user_text), "".join(turn_output_text), tools_used=turn_tool_names)
                        turn_output_text.clear()
                        turn_user_text.clear()
                        turn_tool_names.clear()
                        turn_tool_calls = 0
                        seen_turn_calls.clear()
                        guard.reset()

                    in_tx = getattr(content, "input_transcription", None)
                    if in_tx and getattr(in_tx, "text", None):
                        self.desktop.clear_stop()
                        if current_speaker == "Jarvis":
                            guard.reset()
                            turn_output_text.clear()
                            turn_user_text.clear()
                            turn_tool_names.clear()
                            turn_tool_calls = 0
                            seen_turn_calls.clear()
                        turn_user_text.append(in_tx.text)
                        guard.record_user_text("".join(turn_user_text))
                        _print_stream("Toi", in_tx.text)
                        self.hud.set_state("always_live" if self.always_live else "listening")
                        self.hud.set_transcript("Toi", "".join(turn_user_text))

                    out_tx = getattr(content, "output_transcription", None)
                    if out_tx and getattr(out_tx, "text", None):
                        _print_stream("Jarvis", out_tx.text)
                        turn_output_text.append(out_tx.text)
                        self.hud.set_state("speaking")
                        self.hud.set_transcript("Jarvis", "".join(turn_output_text))

                    model_turn = getattr(content, "model_turn", None)
                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                with self._audio_lock:
                                    self._play_queue.append(bytes(inline.data))

                    if getattr(content, "turn_complete", False):
                        self.hud.set_state("always_live" if self.always_live else "listening")
                        if current_speaker is not None:
                            print("", flush=True)
                            current_speaker = None

                        full_spoken = "".join(turn_output_text).strip()
                        full_user = "".join(turn_user_text).strip()
                        turn_output_text.clear()

                        # Safety net: if Jarvis said "je me mets en veille" without calling enter_standby, honor it!
                        if not self.always_live and not pending_standby and STANDBY_SPEECH_REGEX.search(full_spoken):
                            print("[GUARD] Mise en veille vocale détectée — retour en veille forcé.", flush=True)
                            pending_standby = True

                        if not pending_standby:
                            # Check both Action Hallucination Guard AND Contextual Amnesia Guard!
                            amnesia_fix = self._dialogue_state.check_amnesia_response(full_user, full_spoken)
                            correction = amnesia_fix or guard.evaluate_turn(full_spoken)
                            if not amnesia_fix:
                                self._dialogue_state.record_turn(full_user, full_spoken, tools_used=turn_tool_names)
                            if correction:
                                print(f"[GUARD] {correction}", flush=True)
                                turn_user_text.clear()
                                turn_tool_names.clear()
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
                                turn_tool_names.clear()
                                turn_tool_calls = 0
                                seen_turn_calls.clear()
                                if compression_reanchor_needed:
                                    compression_reanchor_needed = False
                                    anchor = self._dialogue_state.build_compression_anchor()
                                    if anchor:
                                        print("[Memory] Ré-ancrage silencieux après compression fenêtre.", flush=True)
                                        await session.send_client_content(
                                            turns=types.Content(
                                                role="user",
                                                parts=[types.Part(text=anchor)],
                                            ),
                                            turn_complete=False,
                                        )

                        if pending_standby:
                            deadline = time.monotonic() + 5.0
                            while self._has_pending_audio() and time.monotonic() < deadline:
                                await asyncio.sleep(0.08)
                            # Extra 350ms so hardware MME playback buffer finishes before sleep chime
                            await asyncio.sleep(0.35)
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
                    t = asyncio.create_task(_execute_tool_batch(list(tool_call.function_calls)))
                    active_tool_tasks.add(t)
                    t.add_done_callback(active_tool_tasks.discard)

    def _drain_standby_queue(self) -> None:
        while not self._standby_queue.empty():
            try:
                self._standby_queue.get_nowait()
            except queue.Empty:
                break

    def _wait_for_wake_word(self) -> bool:
        """Silero-VAD + multi-frame patience + post-standby cooldown wake-word loop."""
        assert self.oww_model is not None
        self._wake_event.clear()

        # Reset openWakeWord + Silero VAD + pre-warm with silence (absorbs ~180ms of cooldown usefully)
        self._reset_wake_model()
        self._drain_standby_queue()

        # Wait out post-standby cooldown completely so sleep chime / speaker tail NEVER re-triggers!
        while not self._shutdown_event.is_set() and time.monotonic() < self._mute_mic_until:
            if self._wake_event.is_set():
                print("[Trigger] Raccourci clavier détecté !", flush=True)
                return True
            self._drain_standby_queue()
            time.sleep(0.05)

        self._drain_standby_queue()
        consecutive_hits = 0
        recent_rms: deque[float] = deque(maxlen=10)

        print(
            f"\n[Veille — Silero VAD={self.vad_threshold:.2f}, seuil={self.threshold:.2f}, patience={self.wake_patience}] "
            f"Dis '{self.model_key}' ou '{self.hotkey}'...",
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

            rms = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
            recent_rms.append(rms)

            # NEVER pass patience= to openwakeword 0.6.0 (bugged deadlock); enforce patience ourselves!
            prediction = self.oww_model.predict(mono)
            score = max(prediction.values()) if prediction else 0.0
            detected = max(prediction, key=prediction.get) if prediction else self.model_key
            peak_recent_rms = max(recent_rms) if recent_rms else 0.0

            if self.debug_wake and score >= 0.20:
                print(
                    f"[WakeDebug] {detected}={score:.2f} rms={rms:.0f} peak_rms={peak_recent_rms:.0f} hits={consecutive_hits}/{self.wake_patience}",
                    flush=True,
                )

            if score >= self.threshold and peak_recent_rms >= self.min_speech_rms:
                consecutive_hits += 1
                if consecutive_hits >= self.wake_patience:
                    print(
                        f"[WakeWord] '{detected}' confirmé (score={score:.2f}, trames={consecutive_hits}, rms={peak_recent_rms:.0f}) !",
                        flush=True,
                    )
                    return True
            else:
                consecutive_hits = 0
        return False

    def run(self, start_active: bool = False) -> None:
        engine_status = "UpDive connecté" if self.desktop.using_updive else "Moteur Windows intégré"
        print(
            f"[Init] {engine_status} | Modèle: {self.model_name} | Voix: {self.voice} | "
            f"Vision: {self.enable_screen} ({self.vision_mode}) | HUD: {self.hud_enabled} ({self.hud.monitor}/{self.hud.corner}) | Echo-gate: {self.enable_echo_gate}",
            flush=True,
        )
        if self.hud_enabled:
            hud_ok = self.hud.start()
            if hud_ok:
                self.hud.set_vision_active(self.enable_screen)
                self.hud.set_state("always_live" if self.always_live else "standby")
        self.watchdog.start()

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
                blocksize=480,
                device=self.speaker_index,
                callback=self._speaker_callback,
            ),
        ):
            live_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(live_loop)
            try:
                if self.always_live or start_active:
                    live_loop.run_until_complete(self._run_live_session())

                while not self._shutdown_event.is_set():
                    if self.always_live:
                        live_loop.run_until_complete(self._run_live_session())
                    elif self._wait_for_wake_word():
                        live_loop.run_until_complete(self._run_live_session())
            except KeyboardInterrupt:
                print("\n[Exit] Arrêt de Jarvis.", flush=True)
            finally:
                self._shutdown_event.set()
                self._flush_speaker()
                self.watchdog.stop()
                self.hud.stop()
                try:
                    live_loop.close()
                except Exception:
                    pass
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
    parser.add_argument("--config", default=None, help="Path to config.json (default: %LOCALAPPDATA%\\Jarvis\\config.json)")
    parser.add_argument("--wake-word", default=None, help="openWakeWord model name or .onnx path")
    parser.add_argument("--threshold", type=float, default=None, help="Wake-word confidence threshold (0.15-0.95)")
    parser.add_argument("--vad-threshold", type=float, default=None, help="Silero VAD threshold (0 disables, default 0.35)")
    parser.add_argument("--patience", type=int, default=None, help="Consecutive frames required to confirm wake word (default 2)")
    parser.add_argument("--cooldown", type=float, default=None, help="Post-standby anti-reactivation cooldown in seconds (default 3.0)")
    parser.add_argument("--model", default=None, help="Gemini Live model ID (default: gemini-4-live)")
    parser.add_argument("--voice", default=None, help="Gemini Live prebuilt voice (Kore, Puck, Fenrir, Aoede...)")
    parser.add_argument("--hotkey", default=None, help="Global hotkey to activate Jarvis")
    parser.add_argument("--mic-index", type=int, default=None, help="Input microphone device index")
    parser.add_argument("--speaker-index", type=int, default=None, help="Output speaker device index")
    parser.add_argument("--always-live", action="store_true", help="Stay continuously in Gemini Live recording mode")
    parser.add_argument("--wake-mode", action="store_true", help="Force wake-word standby mode (overrides config default_mode)")
    parser.add_argument("--start-active", action="store_true", help="Start directly in Live mode, return to standby on exit")
    parser.add_argument("--no-screen", action="store_true", help="Disable live screen vision frames")
    parser.add_argument("--vision-mode", choices=["speech_gated", "on_demand", "live_eco"], default=None, help="Eco vision mode (default: speech_gated)")
    parser.add_argument("--fps", type=float, default=None, help="Screen capture FPS (for live_eco mode)")
    parser.add_argument("--no-overlay", action="store_true", help="Disable UpDive visual overlay IPC")
    parser.add_argument("--no-hud", action="store_true", help="Disable persistent corner HUD overlay")
    parser.add_argument("--hud-monitor", default=None, help="HUD monitor: primary, left, right, top, bottom, or 1..3")
    parser.add_argument("--hud-corner", default=None, help="HUD corner: top_right, top_left, bottom_right, bottom_left")
    parser.add_argument("--no-echo-gate", action="store_true", help="Disable laptop speaker echo gating")
    parser.add_argument("--debug-wake", action="store_true", help="Print wake-word near-miss scores for tuning")
    parser.add_argument("--list-mics", action="store_true", help="List available microphones and exit")
    parser.add_argument("--download-only", action="store_true", help="Download wake-word model and exit")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config(args.config)

    if args.list_mics:
        list_microphones()
        return
    if args.download_only:
        import openwakeword

        ww = args.wake_word or cfg["wake_word"]
        try:
            openwakeword.utils.download_models(model_names=[ww])
        except TypeError:
            openwakeword.utils.download_models()
        print(f"Downloaded wake-word model: {ww}")
        return

    always_live = bool(args.always_live or (cfg["default_mode"] == "always_live" and not args.wake_mode))
    assistant = JarvisLiveAssistant(
        wake_word=args.wake_word if args.wake_word is not None else cfg["wake_word"],
        threshold=args.threshold if args.threshold is not None else cfg["wake_threshold"],
        vad_threshold=args.vad_threshold if args.vad_threshold is not None else cfg["vad_threshold"],
        wake_patience=args.patience if args.patience is not None else cfg["wake_patience"],
        post_standby_cooldown=args.cooldown if args.cooldown is not None else cfg["post_standby_cooldown"],
        min_speech_rms=cfg["min_speech_rms"],
        model_name=args.model if args.model is not None else cfg["model"],
        voice=args.voice if args.voice is not None else cfg["voice"],
        hotkey=args.hotkey if args.hotkey is not None else cfg["hotkey"],
        mic_index=args.mic_index if args.mic_index is not None else cfg["mic_index"],
        speaker_index=args.speaker_index if args.speaker_index is not None else cfg["speaker_index"],
        always_live=always_live,
        enable_screen=(not args.no_screen) and bool(cfg["enable_screen_vision"]),
        vision_mode=args.vision_mode if args.vision_mode is not None else str(cfg.get("vision_mode", "speech_gated")),
        screen_fps=args.fps if args.fps is not None else cfg["screen_fps"],
        enable_overlay=(not args.no_overlay) and bool(cfg["enable_overlay"]),
        enable_echo_gate=(not args.no_echo_gate) and bool(cfg["enable_echo_gate"]),
        enable_chimes=bool(cfg["enable_chimes"]),
        enable_pc_control=bool(cfg["enable_pc_control"]),
        confirm_destructive=bool(cfg["confirm_destructive"]),
        smart_screen_tokens=bool(cfg.get("smart_screen_tokens", True)),
        hud_enabled=(not args.no_hud) and bool(cfg.get("hud_enabled", True)),
        hud_monitor=args.hud_monitor if args.hud_monitor is not None else str(cfg.get("hud_monitor", "primary")),
        hud_corner=args.hud_corner if args.hud_corner is not None else str(cfg.get("hud_corner", "top_right")),
        hud_opacity=float(cfg.get("hud_opacity", 0.80)),
        hud_card_opacity=float(cfg.get("hud_card_opacity", 0.60)),
        hud_font_scale=float(cfg.get("hud_font_scale", 1.15)),
        hud_acrylic=bool(cfg.get("hud_acrylic", False)),
        debug_wake=args.debug_wake,
    )
    assistant.run(start_active=args.start_active)


if __name__ == "__main__":
    main()
