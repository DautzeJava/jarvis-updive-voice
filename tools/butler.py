"""Jarvis Butler ("Majordome") Suite — 100% Local & Zero-Key Free APIs.

Capabilities:
1. Daily / Session Briefing (`daily_briefing`): parallel <600ms 1-shot fetch of FR date/time,
   free Open-Meteo weather (auto-cached 20m + IP city cached 6h), battery/audio/brightness,
   active timers/Pomodoro, open tasks, upcoming reminders, Windows notifications, and recent files
   — optionally renders a crisp briefing card straight onto JarvisHUD!
2. Persistent Tasks & Timed Reminders (`task_add/list/done`, `reminder_set/list/cancel`):
   stored in the same `%LOCALAPPDATA%\\Jarvis\\memory.db` WAL database via `shared_db()`.
3. Smart Focus / Study / Work Scenes & Pomodoro (`scene_run/save/list`, `pomodoro_action`):
   1-command routines (brightness, volume, mute, dark/light theme, media pause, apps, multi-monitor layout, Pomodoro).
4. Clipboard Butler (`clipboard_butler`): zero-LLM `inspect`/`extract_links`/`clean` + fast `gemini-3.5-flash-lite`
   `summarize`/`translate`/`explain`/`extract_tasks` with instant HUD display & copy!
5. Proactive 0-Token Background Watchdog (`ButlerWatchdog`): fires Windows 11 Toast + HUD alert + chime
   on low battery (<=20% unplugged), due reminders, and Pomodoro phase completion.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import re
import threading
import time
from typing import Any

import psutil
import pyperclip
from rapidfuzz import fuzz
import requests

from tools import agent_desktop_client as ad_client
from tools.memory_store import _norm, search_memory, shared_db
from tools.productivity import _ACTIVE_TIMERS, _TIMERS_LOCK, _show_windows_toast
from tools.system_control import audio_control, brightness_control, media_control, theme_control

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

_WMO_FR: dict[int, str] = {
    0: "ciel dégagé",
    1: "peu nuageux",
    2: "partiellement nuageux",
    3: "couvert",
    45: "brouillard",
    48: "brouillard givrant",
    51: "bruine légère",
    53: "bruine",
    55: "bruine dense",
    61: "pluie faible",
    63: "pluie modérée",
    65: "pluie forte",
    71: "neige faible",
    73: "neige",
    75: "neige forte",
    80: "averses faibles",
    81: "averses",
    82: "fortes averses",
    95: "orage",
}

BUILTIN_SCENES: dict[str, dict[str, Any]] = {
    "etude": {
        "display_name": "Étude",
        "brightness": 65,
        "volume": 25,
        "theme": "dark",
        "pomodoro_min": 25,
        "break_min": 5,
    },
    "focus": {
        "display_name": "Focus",
        "brightness": 70,
        "mute": True,
        "theme": "dark",
        "media": "pause",
        "pomodoro_min": 50,
        "break_min": 10,
    },
    "travail": {
        "display_name": "Travail",
        "brightness": 80,
        "volume": 40,
        "theme": "light",
        "apps": ["opera"],
    },
    "nuit": {
        "display_name": "Nuit",
        "brightness": 25,
        "volume": 20,
        "theme": "dark",
    },
    "detente": {
        "display_name": "Détente",
        "brightness": 55,
        "volume": 50,
        "theme": "dark",
    },
}

_POMO_LOCK = threading.Lock()
_POMO_STATE: dict[str, Any] = {
    "active": False,
    "phase": "idle",  # "work" | "break" | "idle"
    "label": "Focus",
    "ends_at": 0.0,
    "work_min": 25,
    "break_min": 5,
}

_WATCHDOG_REF: ButlerWatchdog | None = None


def init_butler_schema(db_path: str | None = None) -> None:
    with shared_db(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                norm_title TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
                due_at REAL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority, due_at);

            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                trigger_at REAL NOT NULL,
                repeat_rule TEXT NOT NULL DEFAULT 'none',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                fired_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_pending ON reminders(status, trigger_at);

            CREATE TABLE IF NOT EXISTS scenes (
                name TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                config_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_cache (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )
        conn.commit()


def _cache_get(key: str, *, allow_stale: bool = False, db_path: str | None = None) -> Any | None:
    init_butler_schema(db_path)
    now = time.time()
    with shared_db(db_path) as conn:
        row = conn.execute("SELECT value_json, expires_at FROM kv_cache WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    if not allow_stale and float(row["expires_at"]) < now:
        return None
    try:
        return json.loads(row["value_json"])
    except Exception:
        return None


def _cache_set(key: str, value: Any, ttl_seconds: float, db_path: str | None = None) -> None:
    init_butler_schema(db_path)
    with shared_db(db_path) as conn:
        conn.execute(
            "INSERT INTO kv_cache(key, value_json, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, expires_at=excluded.expires_at",
            (key, json.dumps(value, ensure_ascii=False), time.time() + max(10.0, float(ttl_seconds))),
        )
        conn.commit()


def parse_time_spec(spec: str, now: datetime | None = None) -> float | None:
    """Parse '+15m', '+1h30', 'dans 20 min', '14:30', '14h30', 'demain 8h', or ISO datetime -> epoch."""
    s = (spec or "").strip().lower()
    if not s:
        return None
    ref = now or datetime.now()

    # Relative: "+15m", "+1h30", "dans 20 min", "2h"
    m_rel = re.search(r"(?:\+|dans\s*)?(?:(\d+)\s*h(?:eures?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?", s)
    if m_rel and (m_rel.group(1) or m_rel.group(2)) and (":" not in s) and ("demain" not in s) and (
        s.startswith("+") or s.startswith("dans") or re.fullmatch(r"\d+\s*[hm]\w*(?:\s*\d+\s*m\w*)?", s)
    ):
        hrs = int(m_rel.group(1) or 0)
        mins = int(m_rel.group(2) or 0)
        if hrs > 0 or mins > 0:
            return (ref + timedelta(hours=hrs, minutes=mins)).timestamp()

    # Absolute clock: "14:30", "14h30", "18h", "demain 8h15"
    m_clk = re.search(r"\b(\d{1,2})\s*(?:h|:)\s*(\d{2})?\b", s)
    if m_clk:
        hh = int(m_clk.group(1))
        mm = int(m_clk.group(2) or 0)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = ref.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if "demain" in s or target <= ref:
                target += timedelta(days=1)
            return target.timestamp()

    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def get_local_weather(city: str | None = None, *, timeout: float = 1.2, db_path: str | None = None) -> dict[str, Any]:
    """Free zero-key weather via Open-Meteo (city cached 6h, forecast cached 20min -> <2ms warm)."""
    resolved_city = (city or "").strip()
    lat: float | None = None
    lon: float | None = None

    if not resolved_city:
        # Check memory store for saved city ("ville" / "city")
        try:
            mem = search_memory("ville", category="preference", limit=1, db_path=db_path)
            if mem.get("memories"):
                resolved_city = str(mem["memories"][0]["value"]).strip()
        except Exception:
            pass

    if not resolved_city:
        geo = _cache_get("geo_city", db_path=db_path)
        if isinstance(geo, dict) and geo.get("city"):
            resolved_city = str(geo["city"])
            lat, lon = geo.get("lat"), geo.get("lon")
        else:
            try:
                r = requests.get("http://ip-api.com/json/?fields=status,city,lat,lon", timeout=min(0.8, timeout))
                if r.status_code == 200:
                    d = r.json()
                    if d.get("status") == "success" and d.get("city"):
                        resolved_city = str(d["city"])
                        lat, lon = float(d["lat"]), float(d["lon"])
                        _cache_set("geo_city", {"city": resolved_city, "lat": lat, "lon": lon}, 6 * 3600, db_path=db_path)
            except Exception:
                pass

    if not resolved_city:
        resolved_city = "Bruxelles"
        lat, lon = 50.8503, 4.3517

    cache_key = f"weather:{_norm(resolved_city)}"
    cached = _cache_get(cache_key, db_path=db_path)
    if isinstance(cached, dict):
        return cached

    if lat is None or lon is None:
        g_key = f"geocode:{_norm(resolved_city)}"
        gc = _cache_get(g_key, db_path=db_path)
        if isinstance(gc, dict) and "lat" in gc:
            lat, lon = float(gc["lat"]), float(gc["lon"])
        else:
            try:
                r = requests.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": resolved_city, "count": 1, "language": "fr"},
                    timeout=timeout,
                )
                if r.status_code == 200:
                    res = (r.json().get("results") or [])
                    if res:
                        lat, lon = float(res[0]["latitude"]), float(res[0]["longitude"])
                        resolved_city = str(res[0].get("name") or resolved_city)
                        _cache_set(g_key, {"lat": lat, "lon": lon}, 7 * 86400, db_path=db_path)
            except Exception:
                pass

    if lat is not None and lon is not None:
        try:
            r = requests.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,weather_code,wind_speed_10m",
                    "daily": "temperature_2m_max,temperature_2m_min",
                    "timezone": "auto",
                    "forecast_days": 1,
                },
                timeout=timeout,
            )
            if r.status_code == 200:
                d = r.json()
                cur = d.get("current") or {}
                daily = d.get("daily") or {}
                wcode = int(cur.get("weather_code", 0))
                out = {
                    "ok": True,
                    "city": resolved_city,
                    "temp_c": round(float(cur.get("temperature_2m", 0)), 1),
                    "condition": _WMO_FR.get(wcode, "variable"),
                    "min_c": round(float((daily.get("temperature_2m_min") or [0])[0]), 1),
                    "max_c": round(float((daily.get("temperature_2m_max") or [0])[0]), 1),
                }
                _cache_set(cache_key, out, 20 * 60, db_path=db_path)
                return out
        except Exception:
            pass

    stale = _cache_get(cache_key, allow_stale=True, db_path=db_path)
    if isinstance(stale, dict):
        return stale
    return {"ok": False, "city": resolved_city, "error": "Météo indisponible."}


# --- Persistent Tasks & Timed Reminders ---


def task_add(title: str, priority: str = "normal", due: str | None = None, db_path: str | None = None) -> dict[str, Any]:
    t = (title or "").strip()
    if not t:
        return {"ok": False, "verified": False, "error": "Titre de tâche vide."}
    init_butler_schema(db_path)
    prio = priority if priority in ("low", "normal", "high") else "normal"
    due_ts = parse_time_spec(due) if due else None
    now = time.time()
    with shared_db(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO tasks(title, norm_title, priority, due_at, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'open', ?, ?)",
            (t[:140], _norm(t), prio, due_ts, now, now),
        )
        tid = int(cur.lastrowid or 0)
        conn.commit()
    return {"ok": True, "verified": True, "action": "task_add", "id": tid, "title": t[:140], "priority": prio}


def task_list(status: str = "open", limit: int = 12, db_path: str | None = None) -> dict[str, Any]:
    init_butler_schema(db_path)
    st = status if status in ("open", "done", "all") else "open"
    lim = max(1, min(int(limit or 12), 30))
    with shared_db(db_path) as conn:
        if st == "all":
            rows = conn.execute(
                "SELECT id, title, priority, due_at, status FROM tasks ORDER BY status DESC, id DESC LIMIT ?", (lim,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, title, priority, due_at, status FROM tasks WHERE status = ? "
                "ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id ASC LIMIT ?",
                (st, lim),
            ).fetchall()
    items = [
        {
            "id": int(r["id"]),
            "title": r["title"],
            "priority": r["priority"],
            **({"due": datetime.fromtimestamp(r["due_at"]).strftime("%d/%m %H:%M")} if r["due_at"] else {}),
        }
        for r in rows
    ]
    return {"ok": True, "verified": True, "action": "task_list", "count": len(items), "tasks": items}


def task_done(task_id: int | None = None, title: str | None = None, db_path: str | None = None) -> dict[str, Any]:
    init_butler_schema(db_path)
    now = time.time()
    with shared_db(db_path) as conn:
        if task_id is not None:
            cur = conn.execute(
                "UPDATE tasks SET status='done', completed_at=?, updated_at=? WHERE id=? AND status='open'",
                (now, now, int(task_id)),
            )
            conn.commit()
            if cur.rowcount > 0:
                return {"ok": True, "verified": True, "action": "task_done", "id": int(task_id)}
        if title and title.strip():
            nt = _norm(title)
            rows = conn.execute("SELECT id, title, norm_title FROM tasks WHERE status='open'").fetchall()
            best: tuple[float, int, str] | None = None
            for r in rows:
                sc = max(fuzz.token_set_ratio(nt, r["norm_title"]), fuzz.partial_ratio(nt, r["norm_title"]))
                if sc >= 70.0 and (best is None or sc > best[0]):
                    best = (sc, int(r["id"]), str(r["title"]))
            if best is not None:
                conn.execute(
                    "UPDATE tasks SET status='done', completed_at=?, updated_at=? WHERE id=?",
                    (now, now, best[1]),
                )
                conn.commit()
                return {"ok": True, "verified": True, "action": "task_done", "id": best[1], "title": best[2]}
    return {"ok": False, "verified": False, "error": f"Tâche ouverte introuvable ({task_id or title})."}


def reminder_set(label: str, due: str, repeat: str = "none", db_path: str | None = None) -> dict[str, Any]:
    lbl = (label or "").strip()
    if not lbl:
        return {"ok": False, "verified": False, "error": "Libellé de rappel vide."}
    trig = parse_time_spec(due)
    if trig is None:
        return {"ok": False, "verified": False, "error": f"Heure/délai invalide : '{due}' (ex. '+15m', '18:30', 'demain 8h')."}
    init_butler_schema(db_path)
    rep = repeat if repeat in ("none", "daily", "weekdays", "weekly") else "none"
    with shared_db(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO reminders(label, trigger_at, repeat_rule, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (lbl[:120], trig, rep, time.time()),
        )
        rid = int(cur.lastrowid or 0)
        conn.commit()
    if _WATCHDOG_REF is not None:
        _WATCHDOG_REF.wake_now()
    when_str = datetime.fromtimestamp(trig).strftime("%d/%m à %H:%M")
    return {"ok": True, "verified": True, "action": "reminder_set", "id": rid, "label": lbl[:120], "at": when_str, "repeat": rep}


def reminder_list(limit: int = 10, db_path: str | None = None) -> dict[str, Any]:
    init_butler_schema(db_path)
    lim = max(1, min(int(limit or 10), 25))
    with shared_db(db_path) as conn:
        rows = conn.execute(
            "SELECT id, label, trigger_at, repeat_rule FROM reminders WHERE status='pending' ORDER BY trigger_at ASC LIMIT ?",
            (lim,),
        ).fetchall()
    items = [
        {
            "id": int(r["id"]),
            "label": r["label"],
            "at": datetime.fromtimestamp(r["trigger_at"]).strftime("%d/%m %H:%M"),
            **({"repeat": r["repeat_rule"]} if r["repeat_rule"] != "none" else {}),
        }
        for r in rows
    ]
    return {"ok": True, "verified": True, "action": "reminder_list", "count": len(items), "reminders": items}


def reminder_cancel(reminder_id: int | None = None, label: str | None = None, db_path: str | None = None) -> dict[str, Any]:
    init_butler_schema(db_path)
    with shared_db(db_path) as conn:
        if reminder_id is not None:
            cur = conn.execute("UPDATE reminders SET status='cancelled' WHERE id=? AND status='pending'", (int(reminder_id),))
            conn.commit()
            if cur.rowcount > 0:
                return {"ok": True, "verified": True, "action": "reminder_cancel", "id": int(reminder_id)}
        if label and label.strip():
            nl = _norm(label)
            rows = conn.execute("SELECT id, label FROM reminders WHERE status='pending'").fetchall()
            for r in rows:
                if nl in _norm(r["label"]) or fuzz.partial_ratio(nl, _norm(r["label"])) >= 75.0:
                    conn.execute("UPDATE reminders SET status='cancelled' WHERE id=?", (int(r["id"]),))
                    conn.commit()
                    return {"ok": True, "verified": True, "action": "reminder_cancel", "id": int(r["id"]), "label": r["label"]}
    return {"ok": False, "verified": False, "error": "Rappel actif introuvable."}


# --- Pomodoro & Smart Scenes ---


def pomodoro_action(
    action: str = "status",
    work_minutes: int = 25,
    break_minutes: int = 5,
    label: str = "Focus",
    bridge: Any | None = None,
    show_hud: bool = True,
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    now = time.time()
    with _POMO_LOCK:
        if act == "stop":
            _POMO_STATE["active"] = False
            _POMO_STATE["phase"] = "idle"
            return {"ok": True, "verified": True, "action": "pomodoro_stop"}
        if act == "start":
            wm = max(1, min(int(work_minutes or 25), 120))
            bm = max(1, min(int(break_minutes or 5), 30))
            _POMO_STATE.update(
                {
                    "active": True,
                    "phase": "work",
                    "label": (label or "Focus")[:40],
                    "ends_at": now + wm * 60,
                    "work_min": wm,
                    "break_min": bm,
                }
            )
            if _WATCHDOG_REF is not None:
                _WATCHDOG_REF.wake_now()
            if show_hud and bridge is not None and getattr(bridge, "hud", None):
                bridge.hud.show_card(
                    title=f"Pomodoro • {_POMO_STATE['label']}",
                    body=f"Session de concentration : {wm} min (pause {bm} min).",
                    ttl_seconds=8.0,
                )
            return {
                "ok": True,
                "verified": True,
                "action": "pomodoro_start",
                "phase": "work",
                "work_minutes": wm,
                "break_minutes": bm,
            }
        # status
        if not _POMO_STATE["active"]:
            return {"ok": True, "verified": True, "active": False, "phase": "idle"}
        rem = max(0, int(_POMO_STATE["ends_at"] - now))
        return {
            "ok": True,
            "verified": True,
            "active": True,
            "phase": _POMO_STATE["phase"],
            "label": _POMO_STATE["label"],
            "remaining_minutes": round(rem / 60.0, 1),
        }


def scene_save(name: str, config: dict[str, Any], db_path: str | None = None) -> dict[str, Any]:
    n = _norm(name)
    if not n or not isinstance(config, dict):
        return {"ok": False, "verified": False, "error": "Nom de scène et config JSON requis."}
    init_butler_schema(db_path)
    with shared_db(db_path) as conn:
        conn.execute(
            "INSERT INTO scenes(name, display_name, config_json, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET display_name=excluded.display_name, config_json=excluded.config_json, updated_at=excluded.updated_at",
            (n, name.strip()[:40], json.dumps(config, ensure_ascii=False), time.time()),
        )
        conn.commit()
    return {"ok": True, "verified": True, "action": "scene_save", "scene": name.strip()}


def scene_list(db_path: str | None = None) -> dict[str, Any]:
    init_butler_schema(db_path)
    names = {k: v["display_name"] for k, v in BUILTIN_SCENES.items()}
    with shared_db(db_path) as conn:
        for r in conn.execute("SELECT name, display_name FROM scenes").fetchall():
            names[str(r["name"])] = str(r["display_name"])
    return {"ok": True, "verified": True, "action": "scene_list", "scenes": list(names.values())}


def scene_run(
    name: str,
    *,
    bridge: Any | None = None,
    show_hud: bool = True,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Execute a 1-command multi-action scene (brightness, volume, theme, media, Pomodoro, apps, layout)."""
    key = _norm(name)
    if not key:
        return {"ok": False, "verified": False, "error": "Précise le nom de la scène (etude, focus, travail, nuit, detente)."}
    init_butler_schema(db_path)
    cfg: dict[str, Any] | None = None
    display = name
    with shared_db(db_path) as conn:
        row = conn.execute("SELECT display_name, config_json FROM scenes WHERE name = ?", (key,)).fetchone()
        if row is not None:
            display = str(row["display_name"])
            cfg = json.loads(row["config_json"])
    if cfg is None:
        for bk, bcfg in BUILTIN_SCENES.items():
            if bk == key or bk in key or key in bk:
                cfg = dict(bcfg)
                display = cfg.get("display_name", bk)
                break
    if cfg is None:
        return {"ok": False, "verified": False, "error": f"Scène '{name}' inconnue (disponibles : {', '.join(BUILTIN_SCENES)})."}

    applied: list[str] = []
    if "brightness" in cfg:
        r = brightness_control("set", level=int(cfg["brightness"]))
        if r.get("ok"):
            applied.append(f"Luminosité {r.get('brightness_after')}%")
    if cfg.get("mute") is True:
        r = audio_control("mute")
        if r.get("ok"):
            applied.append("Son muet")
    elif "volume" in cfg:
        r = audio_control("set", level=int(cfg["volume"]))
        if r.get("ok"):
            applied.append(f"Volume {r.get('volume_after')}%")
    if "theme" in cfg:
        r = theme_control(str(cfg["theme"]))
        if r.get("ok"):
            applied.append(f"Thème {r.get('theme_after')}")
    if "media" in cfg:
        media_control(str(cfg["media"]))
        applied.append(f"Média {cfg['media']}")
    if "pomodoro_min" in cfg:
        pomodoro_action(
            "start",
            work_minutes=int(cfg["pomodoro_min"]),
            break_minutes=int(cfg.get("break_min", 5)),
            label=display,
            bridge=bridge,
            show_hud=False,
        )
        applied.append(f"Pomodoro {cfg['pomodoro_min']}m")
    if bridge is not None:
        for app in (cfg.get("apps") or [])[:3]:
            bridge.navigator.find_and_launch_app(str(app))
            applied.append(f"App {app}")
        if show_hud and getattr(bridge, "hud", None):
            bridge.hud.show_card(title=f"Scène « {display} » activée", bullets=applied, ttl_seconds=10.0)

    return {"ok": True, "verified": bool(applied), "action": "scene_run", "scene": display, "applied": applied}


# --- Daily Briefing (<600ms Parallel 1-Shot) ---


def daily_briefing(
    *,
    city: str | None = None,
    show_hud: bool = True,
    bridge: Any | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Parallel 1-shot Butler briefing (date/time, weather, battery, tasks, reminders, timers, notifications, recent)."""
    now = datetime.now()
    days_fr = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    date_str = f"{days_fr[now.weekday()]} {now.strftime('%d/%m/%Y')}, {now.strftime('%H:%M')}"

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_weather = pool.submit(get_local_weather, city, timeout=0.9, db_path=db_path)
        f_tasks = pool.submit(task_list, "open", 5, db_path)
        f_rems = pool.submit(reminder_list, 5, db_path)
        f_notifs = pool.submit(ad_client.list_notifications, 4, 0.7) if ad_client.is_available() else None
        f_recent = pool.submit(bridge.navigator.get_recent_files, 4) if bridge is not None else None

        batt = psutil.sensors_battery()
        batt_str = f"{round(batt.percent)}% ({'secteur' if batt.power_plugged else 'batterie'})" if batt else "secteur"
        with _TIMERS_LOCK:
            timers_count = len(_ACTIVE_TIMERS)
        pomo = pomodoro_action("status")

        weather = f_weather.result()
        tasks_res = f_tasks.result()
        rems_res = f_rems.result()
        notifs_res = f_notifs.result() if f_notifs else {"notifications": []}
        recent_res = f_recent.result() if f_recent else {"files": []}

    bullets: list[str] = []
    if weather.get("ok"):
        bullets.append(f"Météo ({weather['city']}) : {weather['temp_c']}°C, {weather['condition']} ({weather['min_c']}°/{weather['max_c']}°)")
    bullets.append(f"PC : batterie {batt_str}" + (f" • {timers_count} minuteur(s)" if timers_count else ""))
    if pomo.get("active"):
        bullets.append(f"Pomodoro ({pomo['phase']}) : {pomo['remaining_minutes']} min restantes")
    if tasks_res.get("tasks"):
        bullets.append("Tâches : " + ", ".join(t["title"][:32] for t in tasks_res["tasks"][:3]))
    if rems_res.get("reminders"):
        bullets.append("Rappels : " + ", ".join(f"{r['at']} {r['label'][:24]}" for r in rems_res["reminders"][:3]))
    if notifs_res.get("notifications"):
        bullets.append(f"Notifications : {len(notifs_res['notifications'])} récente(s)")

    if show_hud and bridge is not None and getattr(bridge, "hud", None):
        bridge.hud.show_card(title="Briefing Jarvis", subtitle=date_str, bullets=bullets, ttl_seconds=22.0)

    return {
        "ok": True,
        "verified": True,
        "action": "briefing",
        "date_time": date_str,
        "weather": weather if weather.get("ok") else None,
        "battery": batt_str,
        "tasks": tasks_res.get("tasks", [])[:5],
        "reminders": rems_res.get("reminders", [])[:5],
        "pomodoro": pomo if pomo.get("active") else None,
        "recent_files": [f.get("name", "") for f in (recent_res.get("files") or [])[:4]],
    }


# --- Clipboard Butler ---


def clipboard_butler(
    subaction: str = "inspect",
    *,
    show_hud: bool = True,
    copy_result: bool = False,
    bridge: Any | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Zero-LLM inspect/extract_links/clean OR fast gemini-3.5-flash-lite summarize/translate/explain/extract_tasks."""
    raw = (pyperclip.paste() or "").strip()
    if not raw:
        return {"ok": False, "verified": False, "error": "Le presse-papiers est vide."}
    sub = (subaction or "inspect").strip().lower()

    if sub == "inspect":
        out_txt = raw[:500]
        if show_hud and bridge is not None and getattr(bridge, "hud", None):
            bridge.hud.show_card(title="Presse-papiers", body=out_txt, ttl_seconds=15.0)
        return {"ok": True, "verified": True, "length": len(raw), "preview": out_txt}

    if sub == "extract_links":
        links = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"'\)\]]+", raw)))[:15]
        if show_hud and bridge is not None and getattr(bridge, "hud", None) and links:
            bridge.hud.show_card(title="Liens du presse-papiers", bullets=links[:10], ttl_seconds=20.0)
        return {"ok": True, "verified": True, "count": len(links), "links": links}

    if sub == "clean":
        cleaned = re.sub(r"[ \t]+", " ", re.sub(r"\r\n?", "\n", raw)).strip()
        pyperclip.copy(cleaned)
        return {"ok": True, "verified": True, "action": "clean", "length": len(cleaned)}

    from tools.reasoning import deep_think_and_research

    prompts = {
        "summarize": f"Résume ce texte en 3 points très clairs en français :\n\n{raw[:3500]}",
        "translate": f"Traduis ce texte naturellement (vers le français s'il est dans une autre langue, sinon vers l'anglais) :\n\n{raw[:3500]}",
        "explain": f"Explique simplement et clairement ce texte/code en français :\n\n{raw[:3500]}",
        "extract_tasks": f"Extrait uniquement la liste des tâches à faire (1 ligne par tâche, sans puces ni intro) de ce texte :\n\n{raw[:3500]}",
    }
    q = prompts.get(sub)
    if not q:
        return {"ok": False, "verified": False, "error": f"Sous-action clipboard_butler inconnue : '{sub}'"}

    res = deep_think_and_research(question=q, include_screen=False, use_web_search=False, detail_level="concise", task_type="fast")
    ans = (res.get("answer") or "").strip()
    if not res.get("ok") or not ans:
        return res

    added_tasks: list[str] = []
    if sub == "extract_tasks":
        for line in ans.splitlines()[:8]:
            clean_t = re.sub(r"^[\-\*\d\.\)\s]+", "", line).strip()
            if len(clean_t) >= 3:
                task_add(clean_t, db_path=db_path)
                added_tasks.append(clean_t)

    if copy_result:
        try:
            pyperclip.copy(ans)
        except Exception:
            pass
    if show_hud and bridge is not None and getattr(bridge, "hud", None):
        bridge.hud.show_card(
            title=f"Presse-papiers • {sub}",
            body="" if added_tasks else ans,
            bullets=added_tasks or None,
            ttl_seconds=25.0,
        )
    return {
        "ok": True,
        "verified": True,
        "subaction": sub,
        "answer": ans,
        **({"tasks_added": added_tasks} if added_tasks else {}),
    }


# --- Proactive 0-Token Background Watchdog ---


class ButlerWatchdog:
    """Zero-LLM background thread firing Windows 11 Toast + HUD card on reminders, Pomodoro, & low battery."""

    def __init__(self, *, bridge: Any | None = None, enable_chimes: bool = True, db_path: str | None = None) -> None:
        self._bridge = bridge
        self._chimes = enable_chimes
        self._db_path = db_path
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_batt_alert: float = 0.0
        self._batt_critical_sent: bool = False

    def start(self) -> None:
        global _WATCHDOG_REF
        init_butler_schema(self._db_path)
        _WATCHDOG_REF = self
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="JarvisButlerWatchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def wake_now(self) -> None:
        self._wake.set()

    def _notify(self, title: str, body: str) -> None:
        print(f"\n[MAJORDOME] {title} — {body}", flush=True)
        threading.Thread(target=_show_windows_toast, args=(title, body), daemon=True).start()
        if self._bridge is not None and getattr(self._bridge, "hud", None):
            try:
                self._bridge.hud.show_card(title=title, body=body, ttl_seconds=14.0)
            except Exception:
                pass
        if self._chimes and winsound is not None:
            try:
                winsound.Beep(784, 120)
                winsound.Beep(1046, 160)
            except Exception:
                pass

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            next_sleep = 60.0

            # 1. Check due reminders
            try:
                with shared_db(self._db_path) as conn:
                    rows = conn.execute(
                        "SELECT id, label, trigger_at, repeat_rule FROM reminders WHERE status='pending' ORDER BY trigger_at ASC LIMIT 5"
                    ).fetchall()
                    for r in rows:
                        trig = float(r["trigger_at"])
                        if trig <= now:
                            rid, lbl, rep = int(r["id"]), str(r["label"]), str(r["repeat_rule"])
                            if rep == "daily":
                                conn.execute("UPDATE reminders SET trigger_at=?, fired_at=? WHERE id=?", (trig + 86400, now, rid))
                            elif rep == "weekly":
                                conn.execute("UPDATE reminders SET trigger_at=?, fired_at=? WHERE id=?", (trig + 7 * 86400, now, rid))
                            elif rep == "weekdays":
                                nxt = datetime.fromtimestamp(trig) + timedelta(days=1)
                                while nxt.weekday() >= 5:
                                    nxt += timedelta(days=1)
                                conn.execute("UPDATE reminders SET trigger_at=?, fired_at=? WHERE id=?", (nxt.timestamp(), now, rid))
                            else:
                                conn.execute("UPDATE reminders SET status='fired', fired_at=? WHERE id=?", (now, rid))
                            conn.commit()
                            self._notify("Rappel Jarvis", lbl)
                        else:
                            next_sleep = min(next_sleep, max(1.0, trig - now))
            except Exception:
                pass

            # 2. Check Pomodoro transition
            with _POMO_LOCK:
                if _POMO_STATE["active"]:
                    rem = float(_POMO_STATE["ends_at"]) - now
                    if rem <= 0:
                        if _POMO_STATE["phase"] == "work":
                            bm = int(_POMO_STATE["break_min"])
                            _POMO_STATE["phase"] = "break"
                            _POMO_STATE["ends_at"] = now + bm * 60
                            msg = f"Bravo ! Phase '{_POMO_STATE['label']}' terminée — pause de {bm} min."
                        else:
                            _POMO_STATE["active"] = False
                            _POMO_STATE["phase"] = "idle"
                            msg = "Pause terminée ! Prêt pour une nouvelle session."
                        self._notify("Pomodoro Jarvis", msg)
                    else:
                        next_sleep = min(next_sleep, max(1.0, rem))

            # 3. Proactive low-battery alert (debounced 25 min, resets on plug-in)
            try:
                batt = psutil.sensors_battery()
                if batt is not None:
                    if batt.power_plugged:
                        self._batt_critical_sent = False
                    elif batt.percent <= 20:
                        if (now - self._last_batt_alert) > 1500 or (batt.percent <= 10 and not self._batt_critical_sent):
                            self._last_batt_alert = now
                            if batt.percent <= 10:
                                self._batt_critical_sent = True
                            self._notify("Batterie faible", f"Il reste {round(batt.percent)}% de batterie — pense à brancher le PC.")
            except Exception:
                pass

            self._wake.wait(timeout=next_sleep)
            self._wake.clear()


def get_butler_prompt_pulse(db_path: str | None = None) -> str:
    """Tiny <=120-char summary injected on wake ONLY if non-empty (0 tokens when idle!)."""
    try:
        init_butler_schema(db_path)
        parts: list[str] = []
        t = task_list("open", 3, db_path)
        if t.get("count", 0) > 0:
            parts.append(f"Tâches: {t['count']}")
        r = reminder_list(1, db_path)
        if r.get("reminders"):
            r0 = r["reminders"][0]
            parts.append(f"Prochain rappel {r0['at']}: {r0['label'][:24]}")
        p = pomodoro_action("status")
        if p.get("active"):
            parts.append(f"Pomodoro ({p['phase']}): {p['remaining_minutes']}m")
        return " | ".join(parts)[:120]
    except Exception:
        return ""


def butler_action(
    action: str = "briefing",
    *,
    title: str | None = None,
    due: str | None = None,
    priority: str = "normal",
    repeat: str = "none",
    id: int | None = None,
    city: str | None = None,
    subaction: str = "inspect",
    scene_config: dict[str, Any] | None = None,
    work_minutes: int = 25,
    break_minutes: int = 5,
    show_hud: bool = True,
    copy_result: bool = False,
    bridge: Any | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Unified dispatcher for all Majordome actions."""
    act = (action or "briefing").strip().lower()
    if act == "briefing":
        return daily_briefing(city=city, show_hud=show_hud, bridge=bridge, db_path=db_path)
    if act == "task_add":
        return task_add(title=title or "", priority=priority, due=due, db_path=db_path)
    if act == "task_list":
        res = task_list(db_path=db_path)
        if show_hud and bridge is not None and getattr(bridge, "hud", None) and res.get("tasks"):
            bridge.hud.show_diagram(
                title="Liste de tâches",
                kind="checklist",
                items=[{"text": f"[{t['id']}] {t['title']}", "done": False} for t in res["tasks"]],
                ttl_seconds=20.0,
            )
        return res
    if act == "task_done":
        return task_done(task_id=id, title=title, db_path=db_path)
    if act == "reminder_set":
        return reminder_set(label=title or "", due=due or "", repeat=repeat, db_path=db_path)
    if act == "reminder_list":
        return reminder_list(db_path=db_path)
    if act == "reminder_cancel":
        return reminder_cancel(reminder_id=id, label=title, db_path=db_path)
    if act == "scene_run":
        return scene_run(name=title or "", bridge=bridge, show_hud=show_hud, db_path=db_path)
    if act == "scene_save":
        return scene_save(name=title or "", config=scene_config or {}, db_path=db_path)
    if act == "scene_list":
        return scene_list(db_path=db_path)
    if act == "pomodoro_start":
        return pomodoro_action("start", work_minutes=work_minutes, break_minutes=break_minutes, label=title or "Focus", bridge=bridge, show_hud=show_hud)
    if act == "pomodoro_stop":
        return pomodoro_action("stop", bridge=bridge, show_hud=show_hud)
    if act == "pomodoro_status":
        return pomodoro_action("status", bridge=bridge, show_hud=show_hud)
    if act == "clipboard_butler":
        return clipboard_butler(subaction=subaction, show_hud=show_hud, copy_result=copy_result, bridge=bridge, db_path=db_path)
    return {"ok": False, "verified": False, "error": f"Action majordome inconnue : '{act}'"}
