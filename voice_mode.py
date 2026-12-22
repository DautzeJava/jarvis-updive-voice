"""Always-listening ultra-low-latency Windows Voice Assistant (Jarvis + UpDive + Gemini 4 Live).

Architecture:
1. Single persistent 16 kHz microphone stream (always recording into a rolling pre-roll ring buffer,
   never closed/reopened -> 0 ms wake-to-listen latency and zero clipped syllables).
2. Local offline wake-word detection via openWakeWord (ONNX Runtime, e.g. 'Hey Jarvis') + global
   hotkey trigger (Ctrl+Alt+V) + optional '--always-live' continuous mode.
3. Full-duplex real-time Gemini 4 Live API ('gemini-4-live' on v1beta):
   - Sub-second Time-to-First-Audio (native 24 kHz PCM voice streamed straight to speakers)
   - Built-in server VAD + instant barge-in (interrupt Jarvis anytime by speaking)
   - Live screen vision (periodic JPEG frames) + real-time transcripts
   - Automatic session reconnect on GoAway / idle disconnects so it stays continuously recording
4. Direct integration with UpDive DesktopEngine & visual overlay (with standalone fallback):
   - Open apps, manage windows, inspect Windows UI Automation trees, click/drag/scroll,
     type Unicode text, send hotkeys, and highlight elements on screen.
   - Instant safety override via Esc key or moving the mouse to (0, 0).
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

from updive_bridge import UpDiveDesktopBridge

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
CHANNELS = 1
CHUNK_SAMPLES = 1280  # 80 ms chunks (optimal for both openWakeWord and Gemini Live streaming)
PRE_ROLL_CHUNKS = 12  # ~960 ms continuous rolling audio buffer

DEFAULT_WAKE_WORD = "hey_jarvis"
DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_VOICE = "Kore"
DEFAULT_HOTKEY = "ctrl+alt+v"
DEFAULT_STOP_HOTKEY = "esc"


def play_chime_async(kind: str) -> None:
    """Play a crisp non-blocking audio feedback chime without delaying listening."""
    if winsound is None:
        return

    def _beep() -> None:
        try:
            if kind == "wake":
                winsound.Beep(740, 65)
                winsound.Beep(980, 80)
            elif kind == "sleep":
                winsound.Beep(740, 65)
                winsound.Beep(480, 90)
            elif kind == "stop":
                winsound.Beep(360, 140)
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def build_desktop_tool_declarations() -> list[types.FunctionDeclaration]:
    """Declare fast file/app navigation, UpDive desktop-control & session tools for Gemini 4 Live."""
    return [
        types.FunctionDeclaration(
            name="search_files",
            description=(
                "Instantly fuzzy-search files and folders on the user's PC (Desktop, Documents, Downloads, "
                "OneDrive, UV courses, etc., plus Everything CLI if installed). Accent- and typo-tolerant."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Keywords, file name, course name, or topic (e.g. 'algebre', 'chimie pdf', 'cv')."},
                    "file_type": {
                        "type": "STRING",
                        "description": "Optional filter: 'pdf', 'doc', 'word', 'excel', 'ppt', 'slides', 'image', 'video', 'code', 'folder', or extension like 'py'.",
                    },
                    "folder": {
                        "type": "STRING",
                        "description": "Optional folder filter or shortcut: 'desktop', 'bureau', 'documents', 'downloads', 'telechargements', 'uv', or a path.",
                    },
                    "limit": {"type": "INTEGER", "description": "Maximum number of results (default 8)."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="open_file_or_folder",
            description=(
                "Open a file or folder directly with Windows default app in <50 ms. Accepts either an exact path, "
                "a folder shortcut ('bureau', 'documents', 'downloads', 'uv'), or a natural spoken search query "
                "(e.g. 'cours algebre', 'revision hub'). Automatically opens the best match or returns candidates if ambiguous."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query_or_path": {"type": "STRING", "description": "File/folder name, spoken query, shortcut, or full path."},
                    "file_type": {"type": "STRING", "description": "Optional filter: 'pdf', 'doc', 'folder', 'image', etc."},
                    "folder": {"type": "STRING", "description": "Optional folder scope (e.g. 'bureau', 'documents', 'uv')."},
                    "reveal_in_explorer": {
                        "type": "BOOLEAN",
                        "description": "If true, highlight the file inside Windows Explorer instead of opening it.",
                    },
                },
                "required": ["query_or_path"],
            },
        ),
        types.FunctionDeclaration(
            name="list_directory",
            description="List folders and files inside a directory or shortcut ('bureau', 'documents', 'downloads', 'uv', or any full path), sorted by folders and most recent.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path_or_shortcut": {"type": "STRING", "description": "Folder shortcut or full path (default 'desktop')."},
                    "limit": {"type": "INTEGER"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="get_recent_files",
            description="Return the most recently modified files across the user's PC (optionally filtered by file_type like 'pdf' or 'doc').",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "limit": {"type": "INTEGER"},
                    "file_type": {"type": "STRING"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="find_and_launch_app",
            description=(
                "Fuzzy-find and launch any installed Windows application by spoken name "
                "(Start Menu shortcuts, aliases like 'calculatrice', 'parametres', 'opera', 'vs code', 'notion', 'anki', 'word', 'chrome')."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "app_name": {"type": "STRING", "description": "Spoken or partial application name."},
                },
                "required": ["app_name"],
            },
        ),
        types.FunctionDeclaration(
            name="web_search",
            description="Open a web search directly in the default browser (supports site='google', 'youtube', 'wikipedia', 'github', 'maps', 'scholar', 'reddit', 'amazon').",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Search query."},
                    "site": {"type": "STRING", "description": "Target site (default 'google')."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="refresh_file_index",
            description="Immediately refresh the local file and app index if a brand-new file was just created or downloaded.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="get_screen_info",
            description="Return monitor resolutions/bounds, active window, and current cursor position.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="list_windows",
            description="List open Windows desktop windows with hwnd, title, process name, and bounds.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "include_minimized": {
                        "type": "BOOLEAN",
                        "description": "Include minimized windows.",
                    }
                },
            },
        ),
        types.FunctionDeclaration(
            name="focus_window",
            description="Focus, minimize, maximize, restore, or close a desktop window.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "title_substring": {
                        "type": "STRING",
                        "description": "Part of the window title or process name.",
                    },
                    "hwnd": {"type": "INTEGER", "description": "Optional window handle."},
                    "action": {
                        "type": "STRING",
                        "enum": ["focus", "minimize", "maximize", "restore", "close"],
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="launch_app",
            description="Launch an installed Windows application (e.g. 'chrome', 'notepad.exe', 'calc.exe', 'spotify', 'explorer') or open a URL.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "command": {
                        "type": "STRING",
                        "description": "Executable name, file path, or URL.",
                    },
                    "args": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "wait_seconds": {"type": "NUMBER"},
                },
                "required": ["command"],
            },
        ),
        types.FunctionDeclaration(
            name="inspect_ui_tree",
            description="Inspect Windows UI Automation elements of the active or target window to obtain exact physical screen coordinates center [x, y].",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "hwnd": {"type": "INTEGER"},
                    "max_depth": {"type": "INTEGER"},
                    "max_elements": {"type": "INTEGER"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="mouse_action",
            description="Move, click, double_click, right_click, drag, or scroll the mouse at physical screen coordinates.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": ["move", "click", "double_click", "right_click", "drag", "scroll"],
                    },
                    "x": {"type": "INTEGER"},
                    "y": {"type": "INTEGER"},
                    "button": {"type": "STRING", "enum": ["left", "right", "middle"]},
                    "clicks": {"type": "INTEGER"},
                    "amount": {"type": "INTEGER", "description": "Scroll amount (positive up, negative down)."},
                    "to_x": {"type": "INTEGER"},
                    "to_y": {"type": "INTEGER"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="keyboard_action",
            description="Type Unicode text, press a single key, or trigger a keyboard shortcut (e.g. ['ctrl', 'c'], ['alt', 'tab']).",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": ["type_text", "press_key", "hotkey"],
                    },
                    "text": {"type": "STRING"},
                    "key": {"type": "STRING"},
                    "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "use_clipboard": {"type": "BOOLEAN"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="draw_annotation",
            description="Draw a visual highlight on the UpDive overlay (box, circle, arrow, or label).",
            parameters={
                "type": "OBJECT",
                "properties": {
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
                "required": ["kind", "x", "y"],
            },
        ),
        types.FunctionDeclaration(
            name="clear_annotations",
            description="Clear all visual annotations currently shown on the UpDive overlay.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="wait",
            description="Wait briefly (0.1 to 10 seconds) for an application or window to finish opening.",
            parameters={
                "type": "OBJECT",
                "properties": {"seconds": {"type": "NUMBER"}},
            },
        ),
        types.FunctionDeclaration(
            name="enter_standby",
            description="Return Jarvis to low-power wake-word standby mode when the user says goodbye, pause, or asks to go back to sleep.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
    ]


class JarvisLiveAssistant:
    """Persistent always-recording microphone + openWakeWord + Gemini 4 Live + UpDive PC control."""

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

        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            print("[ERROR] GEMINI_API_KEY is not set. Set it in your environment and retry.")
            sys.exit(1)

        self.client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        self.desktop = UpDiveDesktopBridge(enable_overlay=enable_overlay)

        # Shared always-recording audio state
        self._mode_lock = threading.Lock()
        self._in_live_mode = False
        self._pre_roll: deque[bytes] = deque(maxlen=PRE_ROLL_CHUNKS)
        self._standby_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=100)
        self._live_audio_queue: asyncio.Queue[bytes] | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._play_queue: queue.Queue[bytes] = queue.Queue(maxsize=400)
        self._out_buf = bytearray()

        self._wake_event = threading.Event()
        self._standby_requested = threading.Event()
        self._shutdown_event = threading.Event()

        self.oww_model: Any = None
        self.model_key = wake_word
        if not self.always_live:
            self._load_wake_word_model()
        self._register_hotkeys()

    def _load_wake_word_model(self) -> None:
        import openwakeword
        from openwakeword.model import Model

        print(f"[WakeWord] Loading openWakeWord model '{self.wake_word}' (ONNX)...")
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
        print(f"[WakeWord] Ready — say '{self.model_key}' (threshold={self.threshold}).")

    def _register_hotkeys(self) -> None:
        try:
            import keyboard

            if self.hotkey:
                keyboard.add_hotkey(self.hotkey, self._trigger_wake)
                print(f"[Hotkey] '{self.hotkey}' -> Activate Jarvis immediately.")
            keyboard.add_hotkey(DEFAULT_STOP_HOTKEY, self._trigger_emergency_stop)
            print(f"[Safety] '{DEFAULT_STOP_HOTKEY}' or mouse at (0,0) -> Instant STOP.")
        except Exception as exc:
            print(f"[Hotkey] Global hotkeys unavailable ({exc}).")

    def _trigger_wake(self) -> None:
        self._wake_event.set()

    def _trigger_emergency_stop(self) -> None:
        self.desktop.request_stop()
        self._flush_speaker()
        play_chime_async("stop")
        print("\n[STOP] Action interrupted by user (Esc).")

    def _flush_speaker(self) -> None:
        self._out_buf.clear()
        while not self._play_queue.empty():
            try:
                self._play_queue.get_nowait()
            except queue.Empty:
                break

    def _mic_callback(self, indata: np.ndarray, _frames: int, _time_info: Any, _status: Any) -> None:
        """Continuous audio callback — NEVER stops recording while the app is running."""
        mono = indata[:, 0].copy()
        pcm_bytes = mono.tobytes()

        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            live_q = self._live_audio_queue

        if live and loop is not None and live_q is not None:
            try:
                loop.call_soon_threadsafe(live_q.put_nowait, pcm_bytes)
            except Exception:
                pass
        else:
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
        """Low-latency 24 kHz PCM playback callback."""
        needed = frames * 2  # int16 mono = 2 bytes per sample
        while len(self._out_buf) < needed:
            try:
                self._out_buf.extend(self._play_queue.get_nowait())
            except queue.Empty:
                break

        if len(self._out_buf) >= needed:
            chunk = bytes(self._out_buf[:needed])
            del self._out_buf[:needed]
            outdata[:] = np.frombuffer(chunk, dtype=np.int16).reshape(-1, 1)
        else:
            outdata.fill(0)

    def _build_system_instruction(self) -> str:
        screen_info = self.desktop.engine.get_screen_info()
        monitors = screen_info.get("monitors", [])
        primary = monitors[1] if len(monitors) > 1 else (monitors[0] if monitors else {"width": 1920, "height": 1080, "left": 0, "top": 0})
        engine_label = "UpDive Desktop Engine" if self.desktop.using_updive else "Windows Desktop Engine"
        return (
            f"Tu es Jarvis, un assistant vocal ultra-rapide sur Windows connecté à {engine_label}.\n"
            f"Résolution de l'écran principal : {primary['width']}x{primary['height']} "
            f"(origine {primary['left']},{primary['top']}).\n"
            "Règles impératives :\n"
            "1. Réponds TOUJOURS en français naturel, direct et concis (1 à 2 phrases courtes à l'oral).\n"
            "2. POUR OUVRIR OU CHERCHER UN FICHIER, DOSSIER, APP OU RECHERCHE WEB : n'essaie JAMAIS de cliquer dans "
            "l'Explorateur Windows ni d'utiliser Win+S ! Utilise TOUJOURS en priorité tes outils directs ultra-rapides :\n"
            "   - open_file_or_folder : ouvre directement un fichier ou dossier par nom approximatif ou raccourci ('bureau', 'documents', 'telechargements', 'uv').\n"
            "   - search_files : recherche floue instantanée (tolère les accents et fautes) avec filtre optionnel file_type / folder.\n"
            "   - list_directory : explore le contenu d'un dossier.\n"
            "   - get_recent_files : retrouve immédiatement les derniers fichiers modifiés.\n"
            "   - find_and_launch_app : lance n'importe quelle application installée (Menu Démarrer + alias Windows).\n"
            "   - web_search : lance une recherche Google, YouTube, Wikipedia, GitHub, Maps directement dans le navigateur.\n"
            "3. Utilise list_windows / inspect_ui_tree / mouse_action / keyboard_action uniquement pour agir à l'intérieur "
            "d'une application déjà ouverte ou manipuler des fenêtres.\n"
            "4. Si open_file_or_folder renvoie ambiguous=True avec plusieurs candidats, cite brièvement les 2 ou 3 meilleurs choix "
            "et demande à l'utilisateur lequel ouvrir.\n"
            "5. Demande TOUJOURS une confirmation orale claire avant toute action irréversible "
            "(supprimer des fichiers, envoyer un email/message, valider un achat, modifier des paramètres de sécurité).\n"
            "6. Si l'utilisateur dit 'au revoir Jarvis', 'mets-toi en veille', 'pause' ou 'dors', "
            "dis un très court au revoir et appelle l'outil enter_standby."
        )

    async def _run_live_session(self) -> None:
        """Run a continuous full-duplex Gemini 4 Live session with automatic reconnection."""
        self._standby_requested.clear()
        self.desktop.start_overlay()
        self.desktop.set_overlay_status("Jarvis • Live Actif", visible=True)
        play_chime_async("wake")

        system_prompt = self._build_system_instruction()
        config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice)
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            tools=[types.Tool(function_declarations=build_desktop_tool_declarations())],
            system_instruction=types.Content(parts=[types.Part(text=system_prompt)]),
        )

        loop = asyncio.get_running_loop()
        live_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=120)

        # Flush the recent rolling buffer so any words spoken right after "Hey Jarvis" are preserved
        pre_roll_snapshot = list(self._pre_roll)
        self._pre_roll.clear()

        with self._mode_lock:
            self._async_loop = loop
            self._live_audio_queue = live_queue
            self._in_live_mode = True

        for chunk in pre_roll_snapshot[-4:]:  # ~320 ms right after wake word
            try:
                live_queue.put_nowait(chunk)
            except asyncio.QueueFull:
                break

        try:
            while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
                try:
                    print(f"\n=== JARVIS LIVE ACTIF ({self.model_name}, voix {self.voice}) ===")
                    print("[Live] Micro toujours en enregistrement — parle librement !")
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
                            tasks.append(asyncio.create_task(self._task_send_screen(session)))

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
                    print(f"[Live] Session interrupted ({exc}) — reconnecting in 1s...")
                    await asyncio.sleep(1.0)
        finally:
            with self._mode_lock:
                self._in_live_mode = False
                self._live_audio_queue = None
                self._async_loop = None
            self._flush_speaker()
            self.desktop.set_overlay_status("Jarvis • Veille", visible=False)
            play_chime_async("sleep")
            print("=== RETOUR EN VEILLE ===\n")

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

    async def _task_send_screen(self, session: Any) -> None:
        interval = 1.0 / self.screen_fps
        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            try:
                jpeg_bytes, _meta = await asyncio.to_thread(
                    self.desktop.capture_screen_jpeg, 1, 1024, 55
                )
                await session.send_realtime_input(
                    video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                )
            except Exception:
                pass
            await asyncio.sleep(interval)

    async def _task_receive(self, session: Any, session_done: asyncio.Event) -> None:
        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            async for response in session.receive():
                if getattr(response, "go_away", None):
                    print("[Live] Server GoAway received — rotating session seamlessly...")
                    session_done.set()
                    return

                content = getattr(response, "server_content", None)
                if content:
                    if getattr(content, "interrupted", False):
                        self._flush_speaker()
                        print("[Live] (Interrupted by user)")

                    in_tx = getattr(content, "input_transcription", None)
                    if in_tx and getattr(in_tx, "text", None):
                        print(f"[Toi] {in_tx.text}", flush=True)

                    out_tx = getattr(content, "output_transcription", None)
                    if out_tx and getattr(out_tx, "text", None):
                        print(f"[Jarvis] {out_tx.text}", flush=True)

                    model_turn = getattr(content, "model_turn", None)
                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                try:
                                    self._play_queue.put_nowait(bytes(inline.data))
                                except queue.Full:
                                    pass

                tool_call = getattr(response, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    responses: list[types.FunctionResponse] = []
                    go_standby = False
                    for fc in tool_call.function_calls:
                        name = fc.name
                        args = dict(fc.args or {})
                        print(f"[PC Tool] {name}({args})")
                        if name == "enter_standby":
                            result: dict[str, Any] = {"ok": True, "status": "entering_standby"}
                            go_standby = True
                        else:
                            result = await asyncio.to_thread(self.desktop.execute_tool, name, args)
                        responses.append(
                            types.FunctionResponse(
                                name=name,
                                id=fc.id,
                                response={"result": result},
                            )
                        )
                    await session.send_tool_response(function_responses=responses)
                    if go_standby and not self.always_live:
                        # Give final goodbye audio a moment to finish playing before dropping WS
                        await asyncio.sleep(1.5)
                        self._standby_requested.set()
                        session_done.set()
                        return

    def _wait_for_wake_word(self) -> bool:
        """Consume chunks from the always-open mic stream until wake word or hotkey fires."""
        assert self.oww_model is not None
        self.oww_model.reset()
        self._wake_event.clear()

        # Drain any stale standby chunks
        while not self._standby_queue.empty():
            try:
                self._standby_queue.get_nowait()
            except queue.Empty:
                break

        print(
            f"\n[Veille — micro toujours ouvert] Dis '{self.model_key}' ou appuie sur '{self.hotkey}' (Ctrl+C pour quitter)..."
        )
        while not self._shutdown_event.is_set():
            if self._wake_event.is_set():
                print("[Trigger] Raccourci clavier détecté !")
                return True
            try:
                mono = self._standby_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            prediction = self.oww_model.predict(mono)
            score = max(prediction.values()) if prediction else 0.0
            if score >= self.threshold:
                detected = max(prediction, key=prediction.get)
                print(f"[WakeWord] '{detected}' détecté (score={score:.2f}) !")
                return True
        return False

    def run(self, start_active: bool = False) -> None:
        """Keep persistent mic & speaker streams open for instant switching and zero lag."""
        engine_status = "UpDive connecté" if self.desktop.using_updive else "Moteur Windows intégré"
        print(f"[Init] {engine_status} | Modèle: {self.model_name} | Vision écran: {self.enable_screen}")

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
                print("\n[Exit] Arrêt de Jarvis.")
            finally:
                self._shutdown_event.set()
                self._flush_speaker()


def list_microphones() -> None:
    devices = sd.query_devices()
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            marker = " (default)" if idx == sd.default.device[0] else ""
            print(f"  [{idx}] {dev['name']} — {dev['max_input_channels']}ch{marker}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Jarvis + UpDive: Always-listening ultra-low-latency Windows Voice Assistant"
    )
    parser.add_argument("--wake-word", default=DEFAULT_WAKE_WORD, help="openWakeWord model name or .onnx path")
    parser.add_argument("--threshold", type=float, default=0.45, help="Wake-word sensitivity (default: 0.45)")
    parser.add_argument("--model", default=DEFAULT_LIVE_MODEL, help="Gemini Live model ID (default: gemini-4-live)")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help="Gemini Live prebuilt voice (e.g. Kore, Puck, Fenrir)")
    parser.add_argument("--hotkey", default=DEFAULT_HOTKEY, help="Global hotkey to activate Jarvis")
    parser.add_argument("--mic-index", type=int, default=None, help="Input microphone device index")
    parser.add_argument("--speaker-index", type=int, default=None, help="Output speaker device index")
    parser.add_argument("--always-live", action="store_true", help="Stay continuously in Gemini Live recording mode")
    parser.add_argument("--start-active", action="store_true", help="Start directly in Live mode, return to wake-word standby on exit")
    parser.add_argument("--no-screen", action="store_true", help="Disable live screen vision frames")
    parser.add_argument("--fps", type=float, default=0.5, help="Screen capture FPS (default: 0.5)")
    parser.add_argument("--no-overlay", action="store_true", help="Disable UpDive visual overlay IPC")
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
    )
    assistant.run(start_active=args.start_active)


if __name__ == "__main__":
    main()
