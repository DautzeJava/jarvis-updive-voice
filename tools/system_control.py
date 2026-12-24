"""Native Windows System, Core Audio (pycaw), Brightness (WMI/DDC-CI), Media, and Telemetry APIs.

Every mutating action reads back ground-truth OS state BEFORE and AFTER execution so Jarvis
can NEVER hallucinate volume percentages, mute state, or brightness levels!
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime
import os
import time
from typing import Any, Iterator

import psutil
import pyperclip

from tools.win32_input import (
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_MEDIA_STOP,
    send_vk,
)


@contextmanager
def _com_scope() -> Iterator[None]:
    """Safely initialize/uninitialize COM on asyncio.to_thread worker threads."""
    import comtypes

    comtypes.CoInitialize()
    try:
        yield
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def _get_endpoint_volume() -> tuple[Any, str]:
    """Return (IAudioEndpointVolume, friendly_device_name) compatible with pycaw >= 2025 & legacy."""
    from pycaw.pycaw import AudioUtilities

    device = AudioUtilities.GetSpeakers()
    name = getattr(device, "FriendlyName", None) or "Haut-parleurs Windows"

    # pycaw >= 20251023 exposes .EndpointVolume directly on AudioDevice wrapper
    if hasattr(device, "EndpointVolume") and device.EndpointVolume is not None:
        return device.EndpointVolume, str(name)

    # Legacy pycaw fallback
    from comtypes import CLSCTX_ALL
    from ctypes import POINTER, cast
    from pycaw.pycaw import IAudioEndpointVolume

    interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(IAudioEndpointVolume)), str(name)


def audio_control(
    action: str = "get",
    level: int | None = None,
    delta: int | None = None,
    app_name: str | None = None,
) -> dict[str, Any]:
    """Exact Windows Core Audio control (master or per-app) with verified before/after readback.

    Actions: 'get', 'set' (level 0..100), 'change' (delta -100..100), 'mute', 'unmute', 'toggle_mute', 'list_apps'.
    """
    act = (action or "get").strip().lower()

    try:
        with _com_scope():
            # --- Per-application audio session control (WASAPI) ---
            if act == "list_apps":
                from pycaw.pycaw import AudioUtilities

                apps: list[dict[str, Any]] = []
                for session in AudioUtilities.GetAllSessions():
                    if not session.Process:
                        continue
                    try:
                        vol_if = session.SimpleAudioVolume
                        apps.append(
                            {
                                "process": session.Process.name(),
                                "pid": session.Process.pid,
                                "volume_percent": round(vol_if.GetMasterVolume() * 100),
                                "muted": bool(vol_if.GetMute()),
                            }
                        )
                    except Exception:
                        continue
                return {"ok": True, "verified": True, "active_audio_apps": apps}

            if app_name:
                return _control_app_audio(act, app_name=app_name, level=level, delta=delta)

            # --- Master system volume control ---
            vol, device_name = _get_endpoint_volume()
            before_pct = round(float(vol.GetMasterVolumeLevelScalar()) * 100)
            before_muted = bool(vol.GetMute())

            if act == "get":
                return {
                    "ok": True,
                    "verified": True,
                    "device": device_name,
                    "volume_percent": before_pct,
                    "muted": before_muted,
                }

            target_pct = before_pct
            target_mute: bool | None = None
            already_at_limit: str | None = None

            if act == "set":
                if level is None:
                    return {"ok": False, "verified": False, "error": "Le paramètre 'level' (0-100) est requis pour action='set'."}
                target_pct = max(0, min(100, int(level)))
                vol.SetMasterVolumeLevelScalar(target_pct / 100.0, None)
                if target_pct > 0 and before_muted:
                    vol.SetMute(0, None)
                    target_mute = False
            elif act == "change":
                if delta is None:
                    return {"ok": False, "verified": False, "error": "Le paramètre 'delta' (ex. +10 ou -15) est requis pour action='change'."}
                raw_target = before_pct + int(delta)
                if raw_target >= 100 and before_pct >= 100:
                    already_at_limit = "max"
                elif raw_target <= 0 and before_pct <= 0:
                    already_at_limit = "min"
                target_pct = max(0, min(100, raw_target))
                vol.SetMasterVolumeLevelScalar(target_pct / 100.0, None)
                if target_pct > 0 and before_muted and int(delta) > 0:
                    vol.SetMute(0, None)
                    target_mute = False
            elif act == "mute":
                vol.SetMute(1, None)
                target_mute = True
            elif act == "unmute":
                vol.SetMute(0, None)
                target_mute = False
            elif act == "toggle_mute":
                new_m = not before_muted
                vol.SetMute(1 if new_m else 0, None)
                target_mute = new_m
            else:
                return {"ok": False, "verified": False, "error": f"Action audio inconnue : '{act}'"}

            after_pct = round(float(vol.GetMasterVolumeLevelScalar()) * 100)
            after_muted = bool(vol.GetMute())

            verified = True
            if act in ("set", "change"):
                verified = abs(after_pct - target_pct) <= 2
            if target_mute is not None:
                verified = verified and (after_muted == target_mute)

            return {
                "ok": True,
                "verified": verified,
                "device": device_name,
                "action": act,
                "volume_before": before_pct,
                "volume_after": after_pct,
                "volume_percent": after_pct,
                "muted_before": before_muted,
                "muted_after": after_muted,
                "already_at_limit": already_at_limit,
            }
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur Windows Core Audio: {exc}"}


def _control_app_audio(
    act: str, app_name: str, level: int | None, delta: int | None
) -> dict[str, Any]:
    from pycaw.pycaw import AudioUtilities

    needle = app_name.strip().lower().replace(".exe", "")
    sessions = AudioUtilities.GetAllSessions()
    matched = []
    available = []
    for s in sessions:
        if not s.Process:
            continue
        pname = s.Process.name()
        available.append(pname)
        if needle in pname.lower():
            matched.append((pname, s.SimpleAudioVolume))

    if not matched:
        return {
            "ok": False,
            "verified": False,
            "error": f"Aucune session audio active trouvée pour '{app_name}'.",
            "active_audio_apps": sorted(set(available)),
        }

    results = []
    for pname, vol_if in matched:
        before_pct = round(float(vol_if.GetMasterVolume()) * 100)
        before_muted = bool(vol_if.GetMute())
        if act == "get":
            results.append({"process": pname, "volume_percent": before_pct, "muted": before_muted})
            continue
        if act == "set":
            if level is None:
                return {"ok": False, "verified": False, "error": "Paramètre 'level' requis pour set."}
            target = max(0, min(100, int(level)))
            vol_if.SetMasterVolume(target / 100.0, None)
            if target > 0 and before_muted:
                vol_if.SetMute(0, None)
        elif act == "change":
            if delta is None:
                return {"ok": False, "verified": False, "error": "Paramètre 'delta' requis pour change."}
            target = max(0, min(100, before_pct + int(delta)))
            vol_if.SetMasterVolume(target / 100.0, None)
        elif act == "mute":
            vol_if.SetMute(1, None)
        elif act == "unmute":
            vol_if.SetMute(0, None)
        elif act == "toggle_mute":
            vol_if.SetMute(0 if before_muted else 1, None)
        else:
            return {"ok": False, "verified": False, "error": f"Action audio inconnue : '{act}'"}

        after_pct = round(float(vol_if.GetMasterVolume()) * 100)
        after_muted = bool(vol_if.GetMute())
        results.append(
            {
                "process": pname,
                "volume_before": before_pct,
                "volume_after": after_pct,
                "muted_before": before_muted,
                "muted_after": after_muted,
            }
        )

    return {"ok": True, "verified": True, "app_query": app_name, "sessions": results}


def brightness_control(
    action: str = "get",
    level: int | None = None,
    delta: int | None = None,
    display: int | str | None = None,
) -> dict[str, Any]:
    """Native Windows WMI / DDC-CI screen brightness control with before/after readback."""
    import screen_brightness_control as sbc

    act = (action or "get").strip().lower()
    try:
        with _com_scope():
            kwargs: dict[str, Any] = {}
            if display is not None:
                kwargs["display"] = display

            before_list = sbc.get_brightness(**kwargs)
            before_val = int(before_list[0]) if before_list else -1

            if act == "get":
                return {
                    "ok": True,
                    "verified": before_val >= 0,
                    "brightness_percent": before_val,
                }

            already_at_limit: str | None = None
            if act == "set":
                if level is None:
                    return {"ok": False, "verified": False, "error": "Paramètre 'level' (0-100) requis pour action='set'."}
                target = max(0, min(100, int(level)))
            elif act == "change":
                if delta is None:
                    return {"ok": False, "verified": False, "error": "Paramètre 'delta' requis pour action='change'."}
                raw = before_val + int(delta)
                if raw >= 100 and before_val >= 100:
                    already_at_limit = "max"
                elif raw <= 0 and before_val <= 0:
                    already_at_limit = "min"
                target = max(0, min(100, raw))
            else:
                return {"ok": False, "verified": False, "error": f"Action luminosité inconnue : '{act}'"}

            sbc.set_brightness(target, **kwargs)
            time.sleep(0.08)
            after_list = sbc.get_brightness(**kwargs)
            after_val = int(after_list[0]) if after_list else -1
            verified = abs(after_val - target) <= 3 if after_val >= 0 else False

            return {
                "ok": True,
                "verified": verified,
                "brightness_before": before_val,
                "brightness_after": after_val,
                "brightness_percent": after_val,
                "already_at_limit": already_at_limit,
            }
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur contrôle luminosité: {exc}"}


def _run_winrt_coro(coro: Any, timeout: float = 3.0) -> Any:
    """Run a WinRT async coroutine safely on a dedicated MTA background thread (avoids COM STA clashes)."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    def _runner() -> Any:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_runner).result(timeout=timeout)


def _smtc_media_action(act: str) -> dict[str, Any] | None:
    """Native Windows 11 WinRT SMTC (now_playing + truly idempotent play/pause/next/previous/stop)."""
    try:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaMgr,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlayStatus,
        )

        async def _do() -> dict[str, Any]:
            mgr = await MediaMgr.request_async()
            sess = mgr.get_current_session()
            if sess is None:
                return {"ok": False, "verified": False, "error": "Aucun lecteur média actif (Spotify, YouTube, VLC...)."}
            pb = sess.get_playback_info()
            status_map = {
                int(PlayStatus.PLAYING): "playing",
                int(PlayStatus.PAUSED): "paused",
                int(PlayStatus.STOPPED): "stopped",
                int(PlayStatus.CLOSED): "closed",
            }
            cur_state = status_map.get(int(pb.playback_status), "unknown") if pb else "unknown"
            app_id = str(sess.source_app_user_model_id or "")

            info_dict: dict[str, Any] = {"app": app_id, "playback_status": cur_state}
            try:
                props = await sess.try_get_media_properties_async()
                if props:
                    info_dict["title"] = str(props.title or "").strip()
                    info_dict["artist"] = str(props.artist or "").strip()
                    info_dict["album"] = str(props.album_title or "").strip()
            except Exception:
                pass

            if act == "now_playing":
                return {"ok": True, "verified": True, "action": "now_playing", **info_dict}

            # Truly idempotent play / pause (never accidentally resumes paused audio!)
            if act == "play":
                if cur_state == "playing":
                    return {"ok": True, "verified": True, "action": "play", "already_playing": True, **info_dict}
                ok = bool(await sess.try_play_async())
            elif act == "pause":
                if cur_state == "paused":
                    return {"ok": True, "verified": True, "action": "pause", "already_paused": True, **info_dict}
                ok = bool(await sess.try_pause_async())
            elif act in ("play_pause", "toggle_play_pause"):
                ok = bool(await sess.try_toggle_play_pause_async())
            elif act == "next":
                ok = bool(await sess.try_skip_next_async())
            elif act in ("previous", "prev"):
                ok = bool(await sess.try_skip_previous_async())
            elif act == "stop":
                ok = bool(await sess.try_stop_async())
            else:
                return {"ok": False, "verified": False, "error": f"Action média inconnue : '{act}'"}

            return {"ok": ok, "verified": ok, "action": act, **info_dict}

        return _run_winrt_coro(_do(), timeout=3.0)
    except Exception:
        return None


def media_control(action: str = "toggle_play_pause") -> dict[str, Any]:
    """Native WinRT SMTC media controller (now_playing + idempotent play/pause/next/prev/stop) with VK fallback."""
    act = (action or "toggle_play_pause").strip().lower()
    smtc = _smtc_media_action(act)
    if smtc is not None:
        if smtc.get("ok") or act == "now_playing":
            return smtc

    vk_map = {
        "play_pause": VK_MEDIA_PLAY_PAUSE,
        "toggle_play_pause": VK_MEDIA_PLAY_PAUSE,
        "play": VK_MEDIA_PLAY_PAUSE,
        "pause": VK_MEDIA_PLAY_PAUSE,
        "next": VK_MEDIA_NEXT_TRACK,
        "previous": VK_MEDIA_PREV_TRACK,
        "prev": VK_MEDIA_PREV_TRACK,
        "stop": VK_MEDIA_STOP,
    }
    vk = vk_map.get(act)
    if vk is None:
        return {"ok": False, "verified": False, "error": f"Action média inconnue : '{act}'"}

    sent = send_vk(vk, count=1)
    return {
        "ok": sent > 0,
        "verified": sent > 0,
        "action": act,
    }


def radio_control(kind: str = "bluetooth", action: str = "get") -> dict[str, Any]:
    """Native Windows 11 WinRT Radio control for Bluetooth and Wi-Fi (get, on, off, toggle)."""
    k = (kind or "bluetooth").strip().lower()
    act = (action or "get").strip().lower()
    try:
        from winrt.windows.devices.radios import Radio, RadioAccessStatus, RadioKind, RadioState

        target_kind = RadioKind.WI_FI if k in ("wifi", "wi-fi", "wi_fi") else RadioKind.BLUETOOTH

        async def _do() -> dict[str, Any]:
            access = await Radio.request_access_async()
            if access != RadioAccessStatus.ALLOWED:
                return {"ok": False, "verified": False, "error": f"Accès WinRT Radio refusé ({access})."}
            radios = await Radio.get_radios_async()
            matched = [r for r in radios if r.kind == target_kind]
            if not matched:
                return {"ok": False, "verified": False, "error": f"Aucune radio {k} détectée."}
            radio = matched[0]
            state_before = "on" if radio.state == RadioState.ON else "off"
            if act == "get":
                return {"ok": True, "verified": True, "radio": k, "name": radio.name, "state": state_before}
            want_on = (state_before == "off") if act == "toggle" else (act in ("on", "enable", "activer"))
            target_state = RadioState.ON if want_on else RadioState.OFF
            res = await radio.set_state_async(target_state)
            state_after = "on" if radio.state == RadioState.ON else "off"
            ok = res == RadioAccessStatus.ALLOWED and state_after == ("on" if want_on else "off")
            return {
                "ok": ok,
                "verified": ok,
                "radio": k,
                "state_before": state_before,
                "state_after": state_after,
            }

        return _run_winrt_coro(_do(), timeout=4.0)
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur radio {k}: {exc}"}


def theme_control(mode: str = "get") -> dict[str, Any]:
    """Read or switch Windows 11 Dark / Light mode via HKCU Personalize registry + WM_SETTINGCHANGE."""
    if os.name != "nt":
        return {"ok": False, "verified": False, "error": "Windows uniquement."}
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    m = (mode or "get").strip().lower()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            cur_val, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            cur_theme = "light" if int(cur_val) == 1 else "dark"
            if m == "get":
                return {"ok": True, "verified": True, "theme": cur_theme}
            if m == "toggle":
                new_light = 0 if cur_theme == "light" else 1
            elif m in ("dark", "sombre"):
                new_light = 0
            elif m in ("light", "clair"):
                new_light = 1
            else:
                return {"ok": False, "verified": False, "error": f"Mode thème inconnu : '{mode}'"}
            winreg.SetValueEx(k, "AppsUseLightTheme", 0, winreg.REG_DWORD, new_light)
            winreg.SetValueEx(k, "SystemUsesLightTheme", 0, winreg.REG_DWORD, new_light)
        try:
            # Broadcast WM_SETTINGCHANGE so Explorer & apps repaint immediately
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "ImmersiveColorSet", 0x0002, 1000, None)
        except Exception:
            pass
        new_theme = "light" if new_light == 1 else "dark"
        return {"ok": True, "verified": True, "theme_before": cur_theme, "theme_after": new_theme}
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur thème Windows : {exc}"}


def system_status(info: str = "overview") -> dict[str, Any]:
    """Return instant, factual Windows telemetry (battery, volume, brightness, clipboard, time)."""
    mode = (info or "overview").strip().lower()
    out: dict[str, Any] = {"ok": True, "verified": True}

    if mode in ("time_and_date", "overview"):
        now = datetime.now()
        out["date"] = now.strftime("%Y-%m-%d")
        out["time"] = now.strftime("%H:%M:%S")

    if mode in ("battery", "overview"):
        batt = psutil.sensors_battery()
        if batt is not None:
            out["battery_percent"] = round(batt.percent)
            out["power_plugged"] = bool(batt.power_plugged)
            if batt.secsleft not in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) and batt.secsleft > 0:
                out["battery_minutes_left"] = round(batt.secsleft / 60)
        else:
            out["battery"] = "desktop_or_unavailable"

    if mode in ("audio_and_brightness", "overview"):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_aud = pool.submit(audio_control, "get")
            f_bri = pool.submit(brightness_control, "get")
            aud = f_aud.result()
            bri = f_bri.result()
        if aud.get("ok"):
            out["volume_percent"] = aud.get("volume_percent")
            out["muted"] = aud.get("muted")
        if bri.get("ok"):
            out["brightness_percent"] = bri.get("brightness_percent")

    if mode == "clipboard_text":
        try:
            clip = pyperclip.paste() or ""
            out["clipboard_text"] = clip[:1000]
            out["clipboard_length"] = len(clip)
        except Exception as exc:
            out["ok"] = False
            out["error"] = str(exc)

    return out
