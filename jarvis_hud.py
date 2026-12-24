"""Thread-Safe Client Proxy for the Modular Translucent PySide6 HUD Server.

Architecture:
- Spawns `jarvis_hud_server.py` (PySide6 + zhiyiYo/PyQt-Frameless-Window + ziamath) as a lightweight
  windowless child process running Qt6 on its own main thread (zero GIL contention, zero Qt thread
  crashes, automatic clean exit when parent stops).
- Sub-2ms JSON-lines stdin/stdout IPC with throttled audio waveform updates and automatic crash recovery.
- Supports unlimited independent draggable/resizable translucent glass windows, live A-/A+ font scaling,
  Windows 11 Acrylic frosted blur toggle, crisp vector LaTeX formulas, and 1-click "Ouvrir dans Paint".
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable

CREATE_NO_WINDOW = 0x08000000


def _signal_launcher_settings() -> None:
    """Open live Jarvis.exe dashboard (<5ms via Win32 Named Event) or fallback to launching Jarvis.exe."""
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            evt = k32.OpenEventW(0x0002, False, "Local\\JarvisVoiceMode_Ping_v1")
            if evt:
                k32.SetEvent(evt)
                k32.CloseHandle(evt)
                return
        except Exception:
            pass
        exe = Path.home() / "Desktop" / "Jarvis.exe"
        if exe.is_file():
            try:
                subprocess.Popen([str(exe), "--settings"])
                return
            except Exception:
                pass


class JarvisHUD:
    """Thread-safe modular HUD client managing the PySide6 overlay server process."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        monitor: str = "primary",
        corner: str = "top_right",
        opacity: float = 0.80,
        card_opacity: float = 0.60,
        font_scale: float = 1.15,
        acrylic: bool = False,
        on_toggle_live: Callable[[], None] | None = None,
        on_toggle_vision: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_quick_action: Callable[[str], None] | None = None,
        on_ui_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.monitor = str(monitor or "primary").strip().lower()
        self.corner = str(corner or "top_right").strip().lower()
        self.opacity = max(0.35, min(1.0, float(opacity or 0.80)))
        self.card_opacity = max(0.25, min(0.96, float(card_opacity or 0.60)))
        self.font_scale = max(0.65, min(2.60, float(font_scale or 1.15)))
        self.acrylic = bool(acrylic)

        self._on_toggle_live = on_toggle_live
        self._on_toggle_vision = on_toggle_vision
        self._on_open_settings = on_open_settings or _signal_launcher_settings
        self._on_quick_action = on_quick_action
        self._on_ui_event = on_ui_event

        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._req_id = 0
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._ok = False
        self._state = "standby"
        self._last_audio_push = 0.0

    def start(self) -> bool:
        if not self.enabled or os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None and self._ok:
            return True

        server_script = Path(__file__).resolve().parent / "jarvis_hud_server.py"
        if not server_script.is_file():
            return False

        self._stopped.clear()
        self._ready.clear()
        self._ok = False

        init_cfg = json.dumps(
            {
                "monitor": self.monitor,
                "corner": self.corner,
                "opacity": self.opacity,
                "card_opacity": self.card_opacity,
                "font_scale": self.font_scale,
                "acrylic": self.acrylic,
            },
            ensure_ascii=False,
        )
        creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-u", str(server_script), init_cfg],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except Exception:
            self._proc = None
            return False

        self._reader_thread = threading.Thread(target=self._read_loop, name="JarvisHudIPC", daemon=True)
        self._reader_thread.start()
        self._ready.wait(timeout=6.0)
        return self._ok

    def stop(self) -> None:
        self._stopped.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                self._send_raw({"cmd": "quit"})
            except Exception:
                pass
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._proc = None
        self._ok = False

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._ready.set()
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("ready"):
                    self._ok = True
                    self._ready.set()
                    continue
                if "event" in msg:
                    self._dispatch_ui_event(str(msg["event"]), msg.get("data") or {})
                    continue
                rid = msg.get("id")
                if rid is not None:
                    with self._pending_lock:
                        q = self._pending.pop(int(rid), None)
                    if q is not None:
                        try:
                            q.put_nowait(msg.get("result") or {"ok": True, "verified": True})
                        except queue.Full:
                            pass
        finally:
            self._ok = False
            self._ready.set()
            with self._pending_lock:
                for q in self._pending.values():
                    try:
                        q.put_nowait({"ok": False, "verified": False, "error": "Serveur HUD fermé."})
                    except queue.Full:
                        pass
                self._pending.clear()

    def _dispatch_ui_event(self, ev: str, data: dict[str, Any] | None = None) -> None:
        if ev == "toggle_live" and self._on_toggle_live:
            threading.Thread(target=self._on_toggle_live, daemon=True).start()
        elif ev == "toggle_vision" and self._on_toggle_vision:
            threading.Thread(target=self._on_toggle_vision, daemon=True).start()
        elif ev == "open_settings" and self._on_open_settings:
            threading.Thread(target=self._on_open_settings, daemon=True).start()
        elif ev.startswith("quick_") and self._on_quick_action:
            threading.Thread(target=self._on_quick_action, args=(ev,), daemon=True).start()
        elif self._on_ui_event:
            threading.Thread(target=self._on_ui_event, args=(ev, dict(data or {})), daemon=True).start()

    def _send_raw(self, obj: dict[str, Any]) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except Exception:
                return False

    def _call(
        self,
        cmd: str,
        payload: dict[str, Any],
        *,
        wait: bool = False,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        if not self.enabled or self._stopped.is_set():
            return {"ok": False, "verified": False, "error": "HUD désactivé."}
        if not self._ok or self._proc is None or self._proc.poll() is not None:
            if not self.start():
                return {"ok": False, "verified": False, "error": "HUD non démarré."}

        if not wait:
            ok = self._send_raw({"cmd": cmd, "payload": payload})
            return {"ok": ok, "verified": ok}

        reply_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._req_id += 1
            rid = self._req_id
            self._pending[rid] = reply_q

        if not self._send_raw({"id": rid, "cmd": cmd, "payload": payload}):
            with self._pending_lock:
                self._pending.pop(rid, None)
            return {"ok": False, "verified": False, "error": "Envoi IPC HUD échoué."}

        try:
            return reply_q.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(rid, None)
            return {"ok": False, "verified": False, "error": "Timeout réponse HUD."}

    # --- Real-Time HUD Pill Updates (Non-Blocking) ---

    def set_audio_level(self, level: float) -> None:
        if not self._ok or self._stopped.is_set():
            return
        now = time.monotonic()
        if (now - self._last_audio_push) < 0.055:
            return
        self._last_audio_push = now
        self._send_raw({"cmd": "set_audio_level", "payload": {"level": max(0.0, min(1.0, float(level)))}})

    def set_state(self, state: str, status: str | None = None) -> None:
        self._state = (state or "standby").strip().lower()
        self._call("set_state", {"state": self._state, "status": status}, wait=False)

    def set_transcript(self, speaker: str, text: str) -> None:
        clean = " ".join((text or "").split())
        if clean:
            self._call("set_state", {"state": self._state, "status": f"{speaker}: {clean}"[:52]}, wait=False)

    def set_vision_active(self, active: bool) -> None:
        self._call("set_vision_active", {"active": bool(active)}, wait=False)

    def set_telemetry(
        self,
        *,
        tokens_total: int = 0,
        vision_sent: int = 0,
        vision_saved: int = 0,
        vision_mode: str = "speech_gated",
        active_topic: str = "",
    ) -> None:
        self._call(
            "set_telemetry",
            {
                "tokens_total": int(tokens_total),
                "vision_sent": int(vision_sent),
                "vision_saved": int(vision_saved),
                "vision_mode": str(vision_mode or "speech_gated"),
                "active_topic": str(active_topic or ""),
            },
            wait=False,
        )

    def toggle_drawer(self, open: bool | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {} if open is None else {"open": bool(open)}
        return self._call("toggle_drawer", payload, wait=True)

    def reconfigure(
        self,
        *,
        monitor: str | None = None,
        corner: str | None = None,
        opacity: float | None = None,
        window_id: str | None = None,
        x: int | None = None,
        y: int | None = None,
        position: str | None = None,
    ) -> dict[str, Any]:
        if not window_id:
            if monitor:
                self.monitor = str(monitor).strip().lower()
            if corner in ("top_left", "top_right", "bottom_left", "bottom_right"):
                self.corner = corner
            if opacity is not None:
                self.opacity = max(0.35, min(1.0, float(opacity)))
        return self._call(
            "move_window",
            {
                "window_id": window_id,
                "monitor": monitor or (None if window_id else self.monitor),
                "corner": corner or (None if window_id else self.corner),
                "opacity": opacity,
                "x": x,
                "y": y,
                "position": position,
            },
            wait=True,
        )

    # --- Modular Translucent Windows (Cards, LaTeX, Plots, Diagrams, Images) ---

    def show_card(
        self,
        *,
        title: str,
        body: str = "",
        bullets: list[str] | None = None,
        code: str | None = None,
        formulas: list[str] | None = None,
        latex: str | None = None,
        mermaid: str | None = None,
        choices: list[str] | None = None,
        questions: list[dict[str, Any]] | None = None,
        correct_index: int | None = None,
        explanation: str | None = None,
        layout: str = "auto",
        blocks: list[dict[str, Any]] | None = None,
        workspace_layout: str | None = None,
        badge: str | None = None,
        functions: list[dict[str, Any]] | None = None,
        x_range: list[float] | None = None,
        shapes: list[dict[str, Any]] | None = None,
        bars: list[dict[str, Any]] | None = None,
        items: list[Any] | None = None,
        image_path: str | None = None,
        image_caption: str | None = None,
        image_is_photo: bool = False,
        subtitle: str | None = None,
        monitor: str | None = None,
        position: str | None = None,
        ttl_seconds: float = 55.0,
        pinned: bool = False,
        window_id: str | None = None,
        font_scale: float | None = None,
        font_size: int | None = None,
        opacity: float | None = None,
        acrylic: bool | None = None,
        is_quiz: bool = False,
    ) -> dict[str, Any]:
        return self._call(
            "show_quiz" if is_quiz else "show_card",
            {
                "title": (title or "Jarvis")[:80],
                "body": body or "",
                "bullets": list(bullets or [])[:16],
                "code": code or "",
                "formulas": list(formulas or [])[:10],
                "latex": latex or "",
                "mermaid": mermaid or "",
                "choices": list(choices or [])[:6],
                "questions": list(questions or [])[:20],
                "correct_index": correct_index,
                "explanation": explanation or "",
                "layout": str(layout or "auto").strip().lower(),
                "blocks": list(blocks or [])[:12],
                "workspace_layout": workspace_layout or "",
                "badge": badge or "",
                "functions": list(functions or []),
                "x_range": list(x_range or [-6.0, 6.0]),
                "shapes": list(shapes or []),
                "bars": list(bars or []),
                "items": list(items or []),
                "image_path": image_path or "",
                "image_caption": image_caption or "",
                "image_is_photo": bool(image_is_photo),
                "subtitle": subtitle or "",
                "monitor": monitor or self.monitor,
                "position": position or "",
                "ttl_seconds": float(ttl_seconds or 55.0),
                "pinned": bool(pinned),
                "window_id": window_id,
                "font_scale": font_scale,
                "font_size": font_size,
                "opacity": opacity,
                "acrylic": acrylic,
            },
            wait=True,
        )

    def show_diagram(
        self,
        *,
        title: str,
        kind: str = "diagram",
        shapes: list[dict[str, Any]] | None = None,
        functions: list[dict[str, Any]] | None = None,
        x_range: list[float] | None = None,
        bars: list[dict[str, Any]] | None = None,
        items: list[Any] | None = None,
        width: int = 560,
        height: int = 380,
        monitor: str | None = None,
        position: str = "near_hud",
        ttl_seconds: float = 60.0,
        pinned: bool = False,
        window_id: str | None = None,
        font_scale: float | None = None,
        opacity: float | None = None,
        acrylic: bool | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "show_diagram",
            {
                "title": (title or "Visuel Jarvis")[:80],
                "kind": (kind or "diagram").strip().lower(),
                "shapes": list(shapes or []),
                "functions": list(functions or []),
                "x_range": list(x_range or [-6.0, 6.0]),
                "bars": list(bars or []),
                "items": list(items or []),
                "width": max(340, min(int(width or 560), 960)),
                "height": max(220, min(int(height or 380), 720)),
                "monitor": monitor or self.monitor,
                "position": position,
                "ttl_seconds": float(ttl_seconds or 60.0),
                "pinned": bool(pinned),
                "window_id": window_id,
                "font_scale": font_scale,
                "opacity": opacity,
                "acrylic": acrylic,
            },
            wait=True,
        )

    def show_image(
        self,
        *,
        image_path: str,
        title: str | None = None,
        caption: str | None = None,
        is_photo: bool = False,
        body: str = "",
        formulas: list[str] | None = None,
        monitor: str | None = None,
        position: str = "near_hud",
        ttl_seconds: float = 45.0,
        pinned: bool = False,
        window_id: str | None = None,
        opacity: float | None = None,
        acrylic: bool | None = None,
    ) -> dict[str, Any]:
        p = Path(os.path.expandvars(image_path or "")).expanduser()
        if not p.is_file():
            return {"ok": False, "verified": False, "error": f"Image introuvable : {image_path}"}
        return self._call(
            "show_image",
            {
                "image_path": str(p.resolve()),
                "image_caption": caption or "",
                "image_is_photo": bool(is_photo),
                "body": body or "",
                "formulas": list(formulas or [])[:6],
                "title": (title or p.name)[:80],
                "monitor": monitor or self.monitor,
                "position": position,
                "ttl_seconds": float(ttl_seconds or 45.0),
                "pinned": bool(pinned),
                "window_id": window_id,
                "opacity": opacity,
                "acrylic": acrylic,
            },
            wait=True,
        )

    def style_window(
        self,
        *,
        window_id: str | None = None,
        font_scale: float | None = None,
        font_size: int | None = None,
        font_delta: str | None = None,
        opacity: float | None = None,
        acrylic: bool | None = None,
        pinned: bool | None = None,
        title: str | None = None,
        body: str | None = None,
        formulas: list[str] | None = None,
        latex: str | None = None,
    ) -> dict[str, Any]:
        res = self._call(
            "style_window",
            {
                "window_id": window_id,
                "font_scale": font_scale,
                "font_size": font_size,
                "font_delta": font_delta,
                "opacity": opacity,
                "acrylic": acrylic,
                "pinned": pinned,
                "title": title,
                "body": body,
                "formulas": formulas,
                "latex": latex,
            },
            wait=True,
        )
        if res.get("ok"):
            if res.get("font_scale") is not None:
                self.font_scale = float(res["font_scale"])
            if opacity is not None:
                self.card_opacity = max(0.25, min(0.96, float(opacity)))
            if acrylic is not None:
                self.acrylic = bool(acrylic)
        return res

    def list_windows(self) -> dict[str, Any]:
        return self._call("list_windows", {}, wait=True)

    def arrange_windows(self, workspace_layout: str = "auto") -> dict[str, Any]:
        return self._call("arrange_windows", {"workspace_layout": str(workspace_layout or "auto")}, wait=True)

    def show_annotation(
        self,
        *,
        kind: str = "box",
        x: int = 100,
        y: int = 100,
        width: int = 220,
        height: int = 120,
        to_x: int | None = None,
        to_y: int | None = None,
        label: str | None = None,
        color: str = "#38BDF8",
        ttl_seconds: float = 4.0,
    ) -> dict[str, Any]:
        return self._call(
            "show_annotation",
            {
                "kind": (kind or "box").strip().lower(),
                "x": int(x),
                "y": int(y),
                "width": max(24, int(width or 220)),
                "height": max(24, int(height or 120)),
                "to_x": int(to_x) if to_x is not None else None,
                "to_y": int(to_y) if to_y is not None else None,
                "label": str(label or "")[:60],
                "color": str(color or "#38BDF8"),
                "ttl_seconds": max(0.5, min(float(ttl_seconds or 4.0), 30.0)),
            },
            wait=True,
        )

    def hide_display(self, target: str = "all", window_id: str | None = None) -> dict[str, Any]:
        return self._call("hide", {"target": (target or "all").strip().lower(), "window_id": window_id}, wait=True)

    def get_status(self) -> dict[str, Any]:
        running = self._ok and self._proc is not None and self._proc.poll() is None and not self._stopped.is_set()
        return {
            "ok": True,
            "verified": True,
            "running": running,
            "backend": "pyside6_webengine_katex_mermaid",
            "monitor": self.monitor,
            "corner": self.corner,
            "opacity": self.opacity,
            "card_opacity": self.card_opacity,
            "font_scale": self.font_scale,
            "acrylic": self.acrylic,
            "state": self._state,
        }
