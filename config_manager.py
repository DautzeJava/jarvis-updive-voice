"""Shared JSON configuration manager (%LOCALAPPDATA%\\Jarvis\\config.json).

Read and written identically by both Python (voice_mode.py) and C# (JarvisLauncher.cs)
so every setting changed in the Jarvis Settings dashboard takes effect immediately.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "startup_enabled": True,
    "startup_behavior": "wake_word",  # "wake_word" (direct silent) | "prompt" | "always_live"
    "startup_delay_seconds": 3,
    "default_mode": "wake_word",   # "wake_word" | "always_live"
    "wake_word": "hey_jarvis",
    "wake_threshold": 0.55,
    "vad_threshold": 0.35,
    "wake_patience": 2,
    "post_standby_cooldown": 3.0,
    "min_speech_rms": 80,
    "hotkey": "ctrl+alt+v",
    "model": "gemini-4-live",
    "voice": "fr-fr-assistant-2",
    "mic_index": None,
    "speaker_index": None,
    "enable_echo_gate": True,
    "enable_chimes": True,
    "enable_pc_control": True,
    "enable_screen_vision": True,
    "vision_mode": "speech_gated", # "speech_gated" (ultra-eco -90%) | "on_demand" (0 continuous) | "live_eco" (dHash continuous)
    "screen_fps": 0.5,
    "enable_overlay": True,
    "hud_enabled": True,
    "hud_monitor": "primary",      # "primary" | "left" | "right" | "top" | "bottom" | "1" | "2" | "3"
    "hud_corner": "top_right",     # "top_left" | "top_right" | "bottom_left" | "bottom_right"
    "hud_opacity": 0.80,
    "hud_card_opacity": 0.60,      # True see-through glass translucency for modular cards (0.25..0.96)
    "hud_font_scale": 1.15,        # Default readable scale for card text & LaTeX equations (0.65..2.60)
    "hud_acrylic": False,          # Optional native Win11 frosted Acrylic blur (qframelesswindow)
    "confirm_destructive": True,
    "show_console": False,
    "smart_screen_tokens": True,
    "perplexity_api_key": "",
    "firecrawl_api_key": "",
}


def get_config_path(custom_path: str | None = None) -> Path:
    if custom_path:
        return Path(custom_path).expanduser()
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return base / "Jarvis" / "config.json"


def _clamp_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in cfg.items() if k in DEFAULT_CONFIG})

    out["wake_threshold"] = max(0.15, min(0.95, float(out.get("wake_threshold", 0.58))))
    out["vad_threshold"] = max(0.0, min(0.95, float(out.get("vad_threshold", 0.50))))
    out["wake_patience"] = max(1, min(6, int(out.get("wake_patience", 2))))
    out["post_standby_cooldown"] = max(0.5, min(15.0, float(out.get("post_standby_cooldown", 3.5))))
    out["min_speech_rms"] = max(0, min(3000, int(out.get("min_speech_rms", 280))))
    out["screen_fps"] = max(0.2, min(2.0, float(out.get("screen_fps", 0.5))))
    if out.get("vision_mode") not in ("speech_gated", "on_demand", "live_eco"):
        out["vision_mode"] = "speech_gated"
    out["startup_delay_seconds"] = max(0, min(30, int(out.get("startup_delay_seconds", 3))))
    out["hud_enabled"] = bool(out.get("hud_enabled", True))
    out["hud_opacity"] = max(0.35, min(1.0, float(out.get("hud_opacity", 0.80))))
    out["hud_card_opacity"] = max(0.25, min(0.96, float(out.get("hud_card_opacity", 0.60))))
    out["hud_font_scale"] = max(0.65, min(2.60, float(out.get("hud_font_scale", 1.15))))
    out["hud_acrylic"] = bool(out.get("hud_acrylic", False))
    if out.get("hud_corner") not in ("top_left", "top_right", "bottom_left", "bottom_right"):
        out["hud_corner"] = "top_right"
    hm = str(out.get("hud_monitor", "primary")).strip().lower()
    if hm not in ("primary", "left", "right", "top", "bottom", "1", "2", "3"):
        hm = "primary"
    out["hud_monitor"] = hm

    if out.get("startup_behavior") not in ("prompt", "wake_word", "always_live"):
        out["startup_behavior"] = "wake_word"
    if out.get("default_mode") not in ("wake_word", "always_live"):
        out["default_mode"] = "wake_word"

    if not out.get("wake_word"):
        out["wake_word"] = "hey_jarvis"
    if not out.get("model"):
        out["model"] = "gemini-4-live"
    if not out.get("voice"):
        out["voice"] = "fr-fr-assistant-2"
    return out


def load_config(custom_path: str | None = None) -> dict[str, Any]:
    """Load %LOCALAPPDATA%\\Jarvis\\config.json (creating defaults if missing)."""
    path = get_config_path(custom_path)
    if not path.is_file():
        cfg = _clamp_config({})
        save_config(cfg, custom_path)
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return _clamp_config(raw)
    except Exception:
        pass
    return _clamp_config({})


def save_config(cfg: dict[str, Any], custom_path: str | None = None) -> Path:
    """Atomically save config JSON (UTF-8 without BOM)."""
    path = get_config_path(custom_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = _clamp_config(cfg)
    fd, tmp = tempfile.mkstemp(prefix="cfg_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
