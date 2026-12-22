"""Always-listening ultra-low-latency Windows Voice Assistant (Jarvis + UpDive + Gemini 4 Live).

Reliability & Anti-Hallucination Architecture:
1. Explicit BLOCKING behavior on every tool declaration: Gemini 4 Live MUST wait for real
   execution + ground-truth verification receipts before telling the user an action succeeded.
2. Fresh screen frame pushed IMMEDIATELY after every mutating PC tool (before send_tool_response)
   so Gemini sees the real post-action desktop with 0 ms staleness.
3. Runtime Action-Hallucination Guard: monitors Jarvis's spoken transcript each turn; if Jarvis
   claims it performed an action ("j'ai ouvert...", "c'est fait...", "j'ai cliqué...") with
   ZERO real tool calls executed in that turn, automatically interrupts & injects a corrective
   client turn forcing real tool execution!
4. Infinite session stability: enables ContextWindowCompression (SlidingWindow) + SessionResumption
   handles so audio+screen sessions never crash at the 2-minute limit or lose memory on GoAway.
5. Laptop speaker Echo Gating: suppresses mic echo during TTS playback (while still allowing loud
   deliberate barge-in, or disabled cleanly with --no-echo-gate when using headphones).
6. Full thread safety: lock-protected audio output ring buffer (zero clipped tail syllables),
   atomic pre-roll queue, drop-oldest live audio enqueue, proper tool_call_cancellation handling,
   and clean standby drain after goodbye audio completes.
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
CHUNK_SAMPLES = 1280  # 80 ms chunks
PRE_ROLL_CHUNKS = 12  # ~960 ms continuous rolling audio buffer

DEFAULT_WAKE_WORD = "hey_jarvis"
DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_VOICE = "Kore"
DEFAULT_HOTKEY = "ctrl+alt+v"
DEFAULT_STOP_HOTKEY = "esc"

# Detects when the model verbally claims it just performed a PC action without actually calling any tool
ACTION_CLAIM_REGEX = re.compile(
    r"\b("
    r"j'ai (?:ouvert|lancé|fermé|cliqué|tapé|écrit|cherché|trouvé|affiché|minimisé|maximisé|effectué|fait)|"
    r"je viens (?:de |d')(?:ouvrir|lancer|fermer|cliquer|taper|écrire|afficher|chercher)|"
    r"c'est (?:ouvert|lancé|fermé|fait)|"
    r"voilà[, ]+(?:j'ai|c'est)"
    r")\b",
    flags=re.IGNORECASE,
)

MUTATING_TOOLS = {
    "open_file_or_folder",
    "find_and_launch_app",
    "launch_app",
    "web_search",
    "focus_window",
    "mouse_action",
    "keyboard_action",
    "draw_annotation",
    "clear_annotations",
}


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
    """Declare BLOCKING Windows navigation & UpDive desktop-control tools for Gemini 4 Live."""
    blocking = types.Behavior.BLOCKING
    decls = [
        types.FunctionDeclaration(
            name="search_files",
            behavior=blocking,
            description=(
                "MANDATORY tool to search files and folders on the user's PC (Desktop, Documents, Downloads, "
                "OneDrive, UV courses, plus Everything CLI if installed). NEVER guess file names or claim "
                "you searched without calling this tool first."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Keywords, file name, course name, or topic."},
                    "file_type": {
                        "type": "STRING",
                        "description": "Optional filter: 'pdf', 'doc', 'word', 'excel', 'ppt', 'slides', 'image', 'video', 'code', 'folder', or extension.",
                    },
                    "folder": {
                        "type": "STRING",
                        "description": "Optional folder filter or shortcut: 'desktop', 'bureau', 'documents', 'downloads', 'telechargements', 'uv', or a path.",
                    },
                    "limit": {"type": "INTEGER", "description": "Max number of results (default 8)."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="open_file_or_folder",
            behavior=blocking,
            description=(
                "MANDATORY tool to open a file or folder directly via Windows OS (<50 ms). Accepts an exact path, "
                "a folder shortcut ('bureau', 'documents', 'downloads', 'uv'), or a spoken search query. "
                "NEVER claim a file is open unless this tool returns ok=true. If ambiguous=true, ask the user which candidate to open."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query_or_path": {"type": "STRING", "description": "File/folder name, spoken query, shortcut, or full path."},
                    "file_type": {"type": "STRING", "description": "Optional filter: 'pdf', 'doc', 'folder', 'image', etc."},
                    "folder": {"type": "STRING", "description": "Optional folder scope (e.g. 'bureau', 'documents', 'uv')."},
                    "reveal_in_explorer": {
                        "type": "BOOLEAN",
                        "description": "If true, reveal and select the item in Windows Explorer instead of opening it.",
                    },
                },
                "required": ["query_or_path"],
            },
        ),
        types.FunctionDeclaration(
            name="list_directory",
            behavior=blocking,
            description="MANDATORY tool to inspect the real contents of a folder or shortcut ('bureau', 'documents', 'downloads', 'uv', or full path). NEVER invent directory contents.",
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
            behavior=blocking,
            description="Return the real most recently modified/opened files on the PC (optionally filtered by file_type like 'pdf' or 'doc').",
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
            behavior=blocking,
            description=(
                "MANDATORY tool to launch any installed Windows app by spoken name (Start Menu shortcuts, aliases like "
                "'calculatrice', 'parametres', 'opera', 'vs code', 'notion', 'anki', 'word', 'chrome'). "
                "NEVER claim an app was launched unless this tool returns ok=true."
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
            behavior=blocking,
            description="Open a web search directly in the default browser (site: 'google', 'youtube', 'wikipedia', 'github', 'maps', 'scholar', 'reddit', 'amazon').",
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
            behavior=blocking,
            description="Refresh the local file and application index when a brand-new file was just created or downloaded.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="get_screen_info",
            behavior=blocking,
            description="Return physical monitor dimensions, active foreground window, and cursor position.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="list_windows",
            behavior=blocking,
            description="List currently open Windows desktop windows with hwnd, title, and process name.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "include_minimized": {"type": "BOOLEAN", "description": "Include minimized windows."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="focus_window",
            behavior=blocking,
            description="Focus, minimize, maximize, restore, or close a desktop window. Check ok and active_window in the response.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "title_substring": {"type": "STRING", "description": "Part of the window title or process name."},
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
            behavior=blocking,
            description="Launch an explicit Windows executable path or URL. Prefer find_and_launch_app for spoken app names.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "command": {"type": "STRING", "description": "Executable name, full path, or URL."},
                    "args": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "wait_seconds": {"type": "NUMBER"},
                },
                "required": ["command"],
            },
        ),
        types.FunctionDeclaration(
            name="inspect_ui_tree",
            behavior=blocking,
            description="Inspect Windows UI Automation elements of the active/target window to obtain exact physical screen coordinates center [x, y]. ALWAYS call this before guessing click coordinates.",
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
            behavior=blocking,
            description="Move, click, double_click, right_click, drag, or scroll at physical screen coordinates. Check verified and screen_changed in the response before confirming.",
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
            behavior=blocking,
            description="Type Unicode text, press a single key, or trigger a hotkey (e.g. ['ctrl', 'c']). Check verified in the response before claiming success.",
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
            behavior=blocking,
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
            behavior=blocking,
            description="Clear all visual annotations currently displayed on the UpDive overlay.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="wait",
            behavior=blocking,
            description="Wait briefly (0.1 to 10 seconds) for a window or app to finish loading.",
            parameters={
                "type": "OBJECT",
                "properties": {"seconds": {"type": "NUMBER"}},
            },
        ),
    ]
    if include_standby:
        decls.append(
            types.FunctionDeclaration(
                name="enter_standby",
                behavior=blocking,
                description="Return Jarvis to wake-word standby mode when the user says goodbye, pause, or asks to go back to sleep.",
                parameters={"type": "OBJECT", "properties": {}},
            )
        )
    return decls


class JarvisLiveAssistant:
    """Always-recording mic + openWakeWord + Gemini 4 Live + Grounded UpDive PC Control."""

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
        # Never interfere with Esc in other apps while Jarvis is asleep in standby!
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
        """Drop-oldest non-blocking enqueue executed safely inside the asyncio loop thread."""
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
        """Persistent 16 kHz mic callback — always open, thread-safe, with laptop echo gating."""
        mono = indata[:, 0].copy()
        now = time.monotonic()

        with self._mode_lock:
            live = self._in_live_mode
            loop = self._async_loop
            live_q = self._live_audio_queue

        if live and loop is not None and live_q is not None:
            # Echo gating: prevent laptop speaker output from triggering false self-interruptions
            if self.enable_echo_gate and (self._is_speaking or now < self._mute_mic_until):
                mic_rms = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
                # Allow deliberate loud barge-in (> 3.2x speaker level and > 2800 RMS)
                barge_threshold = max(2800.0, self._speaker_rms * 3.2)
                if mic_rms < barge_threshold:
                    pcm_bytes = bytes(len(mono) * 2)  # Send clean digital silence instead of echo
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
        """Thread-safe 24 kHz PCM playback callback with zero-padded tail drain (no clipped endings)."""
        needed = frames * 2  # int16 mono = 2 bytes/sample
        chunk: bytes | None = None

        with self._audio_lock:
            while len(self._out_buf) < needed and self._play_queue:
                self._out_buf.extend(self._play_queue.popleft())

            if len(self._out_buf) >= needed:
                chunk = bytes(self._out_buf[:needed])
                del self._out_buf[:needed]
                self._is_speaking = True
            elif len(self._out_buf) > 0:
                # Pad the final tail chunk with zeros so the last syllable is NEVER cut off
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
            "7. Tu es en mode Always-Live permanent : n'essaie pas de te mettre en veille."
            if self.always_live
            else "7. Si l'utilisateur dit 'au revoir Jarvis', 'mets-toi en veille', 'pause' ou 'dors', dis un bref au revoir et appelle enter_standby."
        )
        return (
            f"Tu es Jarvis, un assistant vocal ultra-rapide et 100% honnête sur Windows connecté à {engine_label}.\n"
            f"Résolution physique de l'écran principal : {primary['width']}x{primary['height']} "
            f"(origine {primary['left']},{primary['top']}). Note : le flux vidéo reçu est redimensionné à 1024px de large, "
            "donc utilise TOUJOURS inspect_ui_tree pour obtenir les coordonnées physiques exactes avant de cliquer.\n\n"
            "RÈGLE ABSOLUE ANTI-HALLUCINATION (ZÉRO MENSONGE) :\n"
            "- Il t'est STRICTEMENT INTERDIT de dire que tu as ouvert, lancé, cliqué, tapé, cherché ou fermé quoi que ce soit "
            "sans avoir RÉELLEMENT appelé l'outil correspondant et reçu une réponse avec ok=true.\n"
            "- Si l'outil renvoie ok=false, ambiguous=true, ou verified=false avec un avertissement, "
            "dis-le HONNÊTEMENT à l'utilisateur (ex. 'Je n'ai pas réussi à ouvrir...' ou 'J'ai trouvé plusieurs fichiers...'). "
            "Ne prétends JAMAIS qu'une action a réussi si la vérification a échoué.\n\n"
            "RÈGLES OPÉRATIONNELLES :\n"
            "1. Réponds TOUJOURS en français naturel, direct et concis (1 à 2 phrases courtes à l'oral).\n"
            "2. POUR OUVRIR OU CHERCHER UN FICHIER, DOSSIER, APP OU RECHERCHE WEB : n'essaie JAMAIS de cliquer dans "
            "l'Explorateur Windows ni d'utiliser Win+S ! Appelle TOUJOURS tes outils directs :\n"
            "   - open_file_or_folder : ouvre directement un fichier/dossier par nom approximatif ou raccourci ('bureau', 'documents', 'telechargements', 'uv').\n"
            "   - search_files : recherche floue instantanée (tolère les accents et fautes) avec filtres file_type / folder.\n"
            "   - list_directory : liste le contenu réel d'un dossier.\n"
            "   - get_recent_files : liste tes derniers fichiers modifiés/ouverts.\n"
            "   - find_and_launch_app : lance une application installée.\n"
            "   - web_search : lance une recherche Google, YouTube, Wikipedia, GitHub, Maps directement.\n"
            "3. Utilise list_windows / inspect_ui_tree / mouse_action / keyboard_action uniquement pour agir à l'intérieur "
            "d'une application déjà ouverte ou manipuler des fenêtres.\n"
            "4. Si open_file_or_folder renvoie ambiguous=true, cite les 2-3 meilleurs candidats et demande lequel ouvrir.\n"
            "5. Après un clic ou une frappe, vérifie screen_changed / active_window dans le résultat et regarde la nouvelle capture reçue.\n"
            "6. Demande TOUJOURS une confirmation orale claire avant toute action irréversible "
            "(supprimer des fichiers, envoyer un email/message, valider un achat, modifier des paramètres de sécurité).\n"
            f"{standby_rule}"
        )

    async def _send_fresh_screen_frame(self, session: Any) -> None:
        """Push an immediate fresh desktop JPEG frame right after a PC action."""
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
        """Continuous full-duplex Gemini 4 Live session with compression, resumption, and anti-hallucination guard."""
        self._standby_requested.clear()
        self.desktop.clear_stop()
        await asyncio.to_thread(self.desktop.start_overlay)
        await asyncio.to_thread(self.desktop.set_overlay_status, "Jarvis • Live Actif", True)
        self._mute_mic_until = time.monotonic() + 0.30
        play_chime_async("wake")

        system_prompt = await asyncio.to_thread(self._build_system_instruction)
        decls = build_desktop_tool_declarations(include_standby=not self.always_live)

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

                # Clear stale buffered audio queued while connecting/reconnecting
                while not live_queue.empty():
                    try:
                        live_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                try:
                    print(
                        f"\n=== JARVIS LIVE ACTIF ({self.model_name}, voix {self.voice}, {len(decls)} outils BLOCKING) ===",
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

        # Runtime Anti-Hallucination & Clean Transcript Tracking
        tools_called_this_turn = 0
        correction_sent_this_turn = False
        current_speaker: str | None = None
        turn_output_text: list[str] = []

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
                any_mutating = False
                for fc in function_calls:
                    fc_id = getattr(fc, "id", None)
                    if fc_id and fc_id in cancelled_ids:
                        cancelled_ids.discard(fc_id)
                        continue
                    name = fc.name
                    args = dict(fc.args or {})
                    if current_speaker is not None:
                        print("", flush=True)
                    print(f"[PC Tool] {name}({args})", flush=True)

                    if name == "enter_standby":
                        if self.always_live:
                            result: dict[str, Any] = {
                                "ok": False,
                                "error": "Mode Always-Live actif : la mise en veille est désactivée.",
                            }
                        else:
                            result = {"ok": True, "status": "entering_standby"}
                            pending_standby = True
                    else:
                        if name in MUTATING_TOOLS:
                            any_mutating = True
                        result = await asyncio.to_thread(self.desktop.execute_tool, name, args)

                    status_str = f"ok={result.get('ok')}"
                    if "verified" in result:
                        status_str += f", verified={result.get('verified')}"
                    if result.get("error"):
                        status_str += f", error={result.get('error')}"
                    print(f"[PC Tool Result] {name} -> {status_str}", flush=True)

                    responses.append(
                        types.FunctionResponse(
                            name=name,
                            id=fc_id,
                            response={"result": result},
                        )
                    )

                if any_mutating:
                    await self._send_fresh_screen_frame(session)

                if responses:
                    await session.send_tool_response(function_responses=responses)

        while not self._shutdown_event.is_set() and not self._standby_requested.is_set():
            async for response in session.receive():
                # 1. Session resumption handle persistence
                resumption = getattr(response, "session_resumption_update", None)
                if resumption and getattr(resumption, "resumable", False) and getattr(resumption, "new_handle", None):
                    self._resumption_handle = resumption.new_handle

                # 2. Graceful GoAway handling (wait for current turn to complete before rotating)
                if getattr(response, "go_away", None):
                    print("\n[Live] GoAway reçu — rotation fluide à la fin du tour...", flush=True)
                    go_away_pending = True

                # 3. Handle server tool_call_cancellation
                cancellation = getattr(response, "tool_call_cancellation", None)
                if cancellation and getattr(cancellation, "ids", None):
                    for cid in cancellation.ids:
                        cancelled_ids.add(cid)
                    self.desktop.request_stop()
                    print(f"\n[PC Tool] Annulation demandée par le serveur: {list(cancellation.ids)}", flush=True)

                # 4. Server audio / transcripts / turn lifecycle
                content = getattr(response, "server_content", None)
                if content:
                    if getattr(content, "interrupted", False):
                        self._flush_speaker()
                        if current_speaker is not None:
                            print("", flush=True)
                            current_speaker = None
                        print("[Live] (Interrompu)", flush=True)
                        turn_output_text.clear()

                    in_tx = getattr(content, "input_transcription", None)
                    if in_tx and getattr(in_tx, "text", None):
                        # New user turn starts -> clear any prior Esc STOP flag & reset turn counters
                        self.desktop.clear_stop()
                        if current_speaker == "Jarvis":
                            tools_called_this_turn = 0
                            correction_sent_this_turn = False
                            turn_output_text.clear()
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

                        # Runtime Anti-Hallucination Guard:
                        # If Jarvis claimed it performed an action WITHOUT calling ANY tool this turn, force real execution!
                        if (
                            full_spoken
                            and tools_called_this_turn == 0
                            and not correction_sent_this_turn
                            and ACTION_CLAIM_REGEX.search(full_spoken)
                        ):
                            correction_sent_this_turn = True
                            print(
                                "[GUARD] Action annoncée SANS appel d'outil détectée ! Injection d'une correction...",
                                flush=True,
                            )
                            await session.send_client_content(
                                turns=types.Content(
                                    role="user",
                                    parts=[
                                        types.Part(
                                            text=(
                                                "ALERTE SYSTÈME : Tu viens d'affirmer avoir fait une action "
                                                "mais tu n'as appelé AUCUN outil ! Appelle RÉELLEMENT l'outil "
                                                "nécessaire maintenant et attends son résultat avant de répondre."
                                            )
                                        )
                                    ],
                                ),
                                turn_complete=True,
                            )
                        else:
                            tools_called_this_turn = 0
                            correction_sent_this_turn = False

                        # Cleanly finish standby after goodbye audio has fully finished playing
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

                # 5. Execute tool calls asynchronously so receive() stays responsive to cancellations
                tool_call = getattr(response, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    tools_called_this_turn += len(tool_call.function_calls)
                    asyncio.create_task(_execute_tool_batch(list(tool_call.function_calls)))

    def _wait_for_wake_word(self) -> bool:
        """Consume chunks from the always-open mic stream until wake word or hotkey fires."""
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
        """Keep persistent mic & speaker streams open for instant switching and zero lag."""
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
        description="Jarvis + UpDive: Grounded Always-Listening Windows Voice Assistant"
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
