"""In-process local Windows 11 WinRT OCR engine (`Windows.Media.Ocr`) for zero-video-token UI reading & clicking.

Inspired by `typesafe-computer-use`'s deterministic OCR-first philosophy:
- Reads any visible screen text (scanned PDFs, canvas apps, games, custom Electron/Qt widgets)
  in ~80-250ms locally with ZERO image tokens sent to Gemini.
- Uses zero-copy `mss.MSS().grab()` BGRA buffers directly into WinRT `SoftwareBitmap`
  (automatically downscales >1920px HiDPI captures 0.5x and rescales word bounding boxes back
  to exact physical desktop coordinates!).
- Performs accent-insensitive multi-word sliding-window RapidFuzz matching over OCR word boxes.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import threading
import time
from typing import Any
import unicodedata

import mss
import numpy as np
from rapidfuzz import fuzz

from tools.win32_input import (
    capture_window_thumbnail_gray,
    compute_delta_pct,
    enumerate_windows,
    focus_window_safe,
    get_foreground_window_info,
    send_mouse_click,
)

_OCR_LOCK = threading.Lock()
_OCR_ENGINE: Any | None = None
_OCR_LANG_USED: str = ""
_OCR_AVAILABLE: bool | None = None
_OCR_LOOP: asyncio.AbstractEventLoop | None = None
_OCR_THREAD: threading.Thread | None = None


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.lower().strip().split())


def _ensure_ocr_loop() -> asyncio.AbstractEventLoop:
    global _OCR_LOOP, _OCR_THREAD
    with _OCR_LOCK:
        if _OCR_LOOP is not None and _OCR_THREAD is not None and _OCR_THREAD.is_alive():
            return _OCR_LOOP
        ready = threading.Event()
        loop_holder: list[asyncio.AbstractEventLoop] = []

        def _runner() -> None:
            lp = asyncio.new_event_loop()
            asyncio.set_event_loop(lp)
            loop_holder.append(lp)
            ready.set()
            lp.run_forever()

        t = threading.Thread(target=_runner, name="JarvisWinRtOcrLoop", daemon=True)
        t.start()
        ready.wait(timeout=3.0)
        _OCR_LOOP = loop_holder[0]
        _OCR_THREAD = t
        return _OCR_LOOP


def _get_ocr_engine(lang: str | None = None) -> tuple[Any | None, str]:
    global _OCR_ENGINE, _OCR_LANG_USED, _OCR_AVAILABLE
    with _OCR_LOCK:
        if _OCR_ENGINE is not None and (not lang or lang.lower() == _OCR_LANG_USED.lower()):
            return _OCR_ENGINE, _OCR_LANG_USED
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine

            eng = None
            used = ""
            for tag in ([lang] if lang else []) + ["fr-FR", "en-US"]:
                try:
                    l_obj = Language(tag)
                    if OcrEngine.is_language_supported(l_obj):
                        eng = OcrEngine.try_create_from_language(l_obj)
                        if eng is not None:
                            used = tag
                            break
                except Exception:
                    continue
            if eng is None:
                eng = OcrEngine.try_create_from_user_profile_languages()
                used = "user_profile"
            _OCR_ENGINE = eng
            _OCR_LANG_USED = used
            _OCR_AVAILABLE = eng is not None
            return eng, used
        except Exception:
            _OCR_AVAILABLE = False
            return None, ""


def is_ocr_available() -> bool:
    if _OCR_AVAILABLE is not None:
        return _OCR_AVAILABLE
    eng, _ = _get_ocr_engine()
    return eng is not None


def _get_capture_box(
    window_title: str | None = None,
    hwnd: int | None = None,
    region: str = "active_window",
) -> tuple[dict[str, int], dict[str, Any]]:
    """Determine physical screen capture rectangle clamped to the virtual desktop."""
    target_hwnd = hwnd
    fg = get_foreground_window_info()

    if window_title and not target_hwnd:
        ql = window_title.strip().lower()
        for w in enumerate_windows(include_minimized=True):
            if ql in (w.get("title") or "").lower() or ql in (w.get("process") or "").lower():
                target_hwnd = int(w["hwnd"])
                focus_window_safe(target_hwnd)
                fg = get_foreground_window_info()
                break

    if not target_hwnd and region == "active_window":
        target_hwnd = int(fg.get("hwnd") or 0)

    with mss.MSS() as sct:
        virt = sct.monitors[0]
        primary = sct.monitors[1] if len(sct.monitors) > 1 else virt

    v_left, v_top = int(virt["left"]), int(virt["top"])
    v_right, v_bottom = v_left + int(virt["width"]), v_top + int(virt["height"])

    if region == "full" or not target_hwnd:
        box = {
            "left": int(primary["left"]),
            "top": int(primary["top"]),
            "width": int(primary["width"]),
            "height": int(primary["height"]),
        }
        return box, fg

    rect = wintypes.RECT()
    if ctypes.windll.user32.GetWindowRect(wintypes.HWND(target_hwnd), ctypes.byref(rect)):
        l = max(v_left, int(rect.left))
        t = max(v_top, int(rect.top))
        r = min(v_right, int(rect.right))
        b = min(v_bottom, int(rect.bottom))
        if (r - l) >= 80 and (b - t) >= 60:
            return {"left": l, "top": t, "width": r - l, "height": b - t}, fg

    return {
        "left": int(primary["left"]),
        "top": int(primary["top"]),
        "width": int(primary["width"]),
        "height": int(primary["height"]),
    }, fg


async def _recognize_bgra_async(eng: Any, bgra_bytes: bytes, width: int, height: int) -> list[dict[str, Any]]:
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    writer = DataWriter()
    writer.write_bytes(bgra_bytes)
    buf = writer.detach_buffer()
    sbmp = SoftwareBitmap.create_copy_from_buffer(
        buf,
        BitmapPixelFormat.BGRA8,
        width,
        height,
        BitmapAlphaMode.PREMULTIPLIED,
    )
    res = await eng.recognize_async(sbmp)

    lines_out: list[dict[str, Any]] = []
    for ln in res.lines:
        words_out: list[dict[str, Any]] = []
        min_x = 10**9
        min_y = 10**9
        max_x = -1
        max_y = -1
        for wd in ln.words:
            r = wd.bounding_rect
            wx, wy, ww, wh = float(r.x), float(r.y), float(r.width), float(r.height)
            min_x = min(min_x, wx)
            min_y = min(min_y, wy)
            max_x = max(max_x, wx + ww)
            max_y = max(max_y, wy + wh)
            words_out.append({"text": str(wd.text), "x": wx, "y": wy, "w": ww, "h": wh})
        if words_out:
            lines_out.append(
                {
                    "text": str(ln.text),
                    "rect": [min_x, min_y, max_x, max_y],
                    "words": words_out,
                }
            )
    return lines_out


def ocr_capture_lines(
    window_title: str | None = None,
    hwnd: int | None = None,
    region: str = "active_window",
    lang: str | None = None,
) -> dict[str, Any]:
    """Capture screen/window and return all OCR lines + physical desktop word bounding boxes."""
    t0 = time.perf_counter()
    eng, lang_used = _get_ocr_engine(lang)
    if eng is None:
        return {
            "ok": False,
            "verified": False,
            "error": "Moteur Windows WinRT OCR indisponible sur ce PC.",
        }

    box, fg = _get_capture_box(window_title=window_title, hwnd=hwnd, region=region)
    with mss.MSS() as sct:
        shot = sct.grab(box)
        w, h = shot.size
        raw_bgra = shot.bgra

    # Downscale 0.5x on HiDPI (>1920px wide) via zero-copy numpy stride for ~2.5x faster OCR (~100ms)!
    scale = 1.0
    if w > 1920 or h > 1200:
        arr = np.frombuffer(raw_bgra, dtype=np.uint8).reshape(h, w, 4)
        sub = np.ascontiguousarray(arr[::2, ::2, :])
        h2, w2 = sub.shape[0], sub.shape[1]
        bgra_bytes = sub.tobytes()
        scale = 2.0
    else:
        w2, h2 = w, h
        bgra_bytes = bytes(raw_bgra)

    loop = _ensure_ocr_loop()
    fut = asyncio.run_coroutine_threadsafe(_recognize_bgra_async(eng, bgra_bytes, w2, h2), loop)
    try:
        raw_lines = fut.result(timeout=4.0)
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Échec WinRT OCR : {exc}"}

    ox, oy = box["left"], box["top"]
    lines: list[dict[str, Any]] = []
    for ln in raw_lines:
        l0, t0r, r0, b0 = ln["rect"]
        phys_rect = [
            int(round(ox + l0 * scale)),
            int(round(oy + t0r * scale)),
            int(round(ox + r0 * scale)),
            int(round(oy + b0 * scale)),
        ]
        phys_words = [
            {
                "text": wd["text"],
                "rect": [
                    int(round(ox + wd["x"] * scale)),
                    int(round(oy + wd["y"] * scale)),
                    int(round(ox + (wd["x"] + wd["w"]) * scale)),
                    int(round(oy + (wd["y"] + wd["h"]) * scale)),
                ],
            }
            for wd in ln["words"]
        ]
        lines.append(
            {
                "text": ln["text"],
                "rect": phys_rect,
                "center": [(phys_rect[0] + phys_rect[2]) // 2, (phys_rect[1] + phys_rect[3]) // 2],
                "words": phys_words,
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "verified": True,
        "backend": "winrt_ocr",
        "language": lang_used,
        "window": fg.get("title", ""),
        "elapsed_ms": elapsed_ms,
        "lines": lines,
    }


def _match_text_in_lines(query: str, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Multi-word sliding-window RapidFuzz match returning exact physical word-span boxes."""
    nq = _normalize_text(query)
    if not nq:
        return []
    q_tokens = nq.split()
    q_len = len(q_tokens)

    matches: list[dict[str, Any]] = []
    for ln in lines:
        words = ln.get("words") or []
        norm_words = [_normalize_text(w["text"]) for w in words]

        # 1. Sliding window over consecutive words in this line (handles multi-word phrases accurately!)
        best_line_score = 0.0
        best_span: dict[str, Any] | None = None

        if words:
            min_w = max(1, q_len - 1)
            max_w = min(len(words), q_len + 2)
            for span_size in range(min_w, max_w + 1):
                for i in range(0, len(words) - span_size + 1):
                    cand_str = " ".join(w for w in norm_words[i : i + span_size] if w)
                    if not cand_str:
                        continue
                    if cand_str == nq:
                        sc = 100.0
                    elif nq in cand_str and len(nq) >= 3:
                        sc = 94.0 - min(8.0, (len(cand_str) - len(nq)) * 0.4)
                    else:
                        sc = float(fuzz.ratio(nq, cand_str))
                    if sc > best_line_score:
                        best_line_score = sc
                        span_words = words[i : i + span_size]
                        x1 = min(w["rect"][0] for w in span_words)
                        y1 = min(w["rect"][1] for w in span_words)
                        x2 = max(w["rect"][2] for w in span_words)
                        y2 = max(w["rect"][3] for w in span_words)
                        best_span = {
                            "text": " ".join(w["text"] for w in span_words),
                            "score": round(sc, 1),
                            "rect": [x1, y1, x2, y2],
                            "center": [(x1 + x2) // 2, (y1 + y2) // 2],
                        }

        # 2. Full-line substring check fallback
        full_norm = _normalize_text(ln.get("text", ""))
        if nq in full_norm and best_line_score < 88.0:
            best_line_score = 88.0
            best_span = {
                "text": ln["text"],
                "score": 88.0,
                "rect": ln["rect"],
                "center": ln["center"],
            }

        if best_span and best_line_score >= 70.0:
            matches.append(best_span)

    matches.sort(key=lambda m: (-m["score"], m["rect"][1], m["rect"][0]))
    return matches


def find_screen_text(
    query: str | None = None,
    window_title: str | None = None,
    region: str = "active_window",
    lang: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Read visible text on screen/window via local Windows 11 WinRT OCR (0 video tokens)."""
    cap = ocr_capture_lines(window_title=window_title, region=region, lang=lang)
    if not cap.get("ok"):
        return cap

    lines = cap["lines"]
    cap_limit = max(1, min(int(limit or 20), 40))

    if query and query.strip():
        hits = _match_text_in_lines(query, lines)[:cap_limit]
        return {
            "ok": True,
            "verified": True,
            "backend": "winrt_ocr",
            "window": cap["window"],
            "query": query,
            "count": len(hits),
            "matches": [{"text": h["text"][:80], "center": h["center"]} for h in hits],
            "elapsed_ms": cap["elapsed_ms"],
        }

    compact_lines = [
        {"text": ln["text"][:90], "center": ln["center"]}
        for ln in lines
        if len((ln.get("text") or "").strip()) >= 2
    ][:cap_limit]
    return {
        "ok": True,
        "verified": True,
        "backend": "winrt_ocr",
        "window": cap["window"],
        "count": len(compact_lines),
        "lines": compact_lines,
        "elapsed_ms": cap["elapsed_ms"],
    }


def click_screen_text(
    text: str,
    action: str = "click",
    window_title: str | None = None,
    region: str = "active_window",
    occurrence: int = 1,
    lang: str | None = None,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Locate visible text on screen via local WinRT OCR and click its exact center (0 video tokens)."""
    q = (text or "").strip()
    if not q:
        return {"ok": False, "verified": False, "error": "Texte cible vide pour click_screen_text."}

    cap = ocr_capture_lines(window_title=window_title, region=region, lang=lang)
    if not cap.get("ok"):
        return cap

    matches = _match_text_in_lines(q, cap["lines"])
    if not matches and region == "active_window":
        # Auto-expand to full screen if active window didn't contain the label
        cap = ocr_capture_lines(window_title=None, region="full", lang=lang)
        if cap.get("ok"):
            matches = _match_text_in_lines(q, cap["lines"])

    if not matches:
        sample = [ln["text"][:45] for ln in cap.get("lines", [])[:10]]
        return {
            "ok": False,
            "verified": False,
            "backend": "winrt_ocr",
            "error": f"Texte '{q}' introuvable à l'écran via OCR.",
            "visible_sample": sample,
        }

    idx = max(0, min(int(occurrence or 1) - 1, len(matches) - 1))
    chosen = matches[idx]
    cx, cy = int(chosen["center"][0]), int(chosen["center"][1])

    fg_before = get_foreground_window_info()
    thumb_before = capture_window_thumbnail_gray(fg_before.get("hwnd") or None)

    act = (action or "click").strip().lower()
    if act == "double_click":
        send_mouse_click(cx, cy, button="left", clicks=2)
    elif act == "right_click":
        send_mouse_click(cx, cy, button="right", clicks=1)
    else:
        send_mouse_click(cx, cy, button="left", clicks=1)

    time.sleep(0.10)
    fg_after = get_foreground_window_info()
    win_changed = (
        fg_after.get("hwnd") != fg_before.get("hwnd")
        or fg_after.get("title") != fg_before.get("title")
    )
    delta = 0.0
    if not win_changed:
        thumb_after = capture_window_thumbnail_gray(fg_after.get("hwnd") or None)
        delta = compute_delta_pct(thumb_before, thumb_after)

    return {
        "ok": True,
        "verified": bool(win_changed or delta >= 0.12),
        "backend": "winrt_ocr",
        "action": act,
        "matched_text": chosen["text"],
        "clicked_at": [cx, cy],
        "window_changed": win_changed,
        "window_delta_pct": delta,
        "elapsed_ms": cap["elapsed_ms"],
    }
