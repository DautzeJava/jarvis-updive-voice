"""Native PDF & Document Intelligence + Viewer Control (PyMuPDF + Win32 + COM IUIAutomation).

Capabilities:
1. Sub-20ms PDF inspection & accent-insensitive full-text/TOC search (PyMuPDF + thread-safe cache).
2. Direct open of ANY PDF at exact page N using Windows 11 AssocQueryStringW('.pdf')
   (resolves Opera GX, Edge, Chrome, Firefox, SumatraPDF, Acrobat — NEVER os.startfile with #page).
3. Direct jump-to-page inside an ALREADY-OPEN PDF viewer via COM IUIAutomation page-number Edit
   box + viewer-specific native shortcuts (SumatraPDF, Acrobat, Word) + verified #page=N / PageDown fallbacks.
4. AZERTY-safe zoom (VK_ADD / VK_SUBTRACT / VK_NUMPAD0) and Unicode Ctrl+F search.
"""

from __future__ import annotations

from collections import OrderedDict
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from typing import Any

import pymupdf
from rapidfuzz import fuzz

from file_navigator import normalize_text
from tools.win32_input import (
    VK_ADD,
    VK_CONTROL,
    VK_END,
    VK_ESCAPE,
    VK_F3,
    VK_HOME,
    VK_NEXT,
    VK_NUMPAD0,
    VK_PRIOR,
    VK_RETURN,
    VK_SHIFT,
    VK_SUBTRACT,
    capture_window_thumbnail_gray,
    compute_delta_pct,
    enumerate_windows,
    focus_window_safe,
    get_client_center_screen,
    get_foreground_window_info,
    get_window_info,
    send_chord,
    send_mouse_click,
    send_unicode_text,
    send_vk,
    send_wheel_smooth,
    WHEEL_DELTA,
)

PDF_VIEWER_PROCS = {
    "opera.exe",
    "msedge.exe",
    "chrome.exe",
    "brave.exe",
    "firefox.exe",
    "vivaldi.exe",
    "sumatrapdf.exe",
    "acrobat.exe",
    "acrord32.exe",
    "foxitpdfreader.exe",
    "winword.exe",
    "soffice.bin",
}

CHROMIUM_VIEWERS = {"opera.exe", "msedge.exe", "chrome.exe", "brave.exe", "vivaldi.exe"}

# UIA constants
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_EDIT_CONTROL_TYPE_ID = 50004
UIA_VALUE_PATTERN_ID = 10002
TREE_SCOPE_DESCENDANTS = 4


@dataclass(frozen=True, slots=True)
class CachedPdfIndex:
    path: str
    page_count: int
    toc: list[dict[str, Any]]
    raw_pages: list[str]
    norm_pages: list[str]
    is_scanned: bool


def _resolve_default_pdf_viewer() -> tuple[str | None, str]:
    """Resolve the true Windows 11 default PDF viewer executable via Shlwapi!AssocQueryStringW."""
    if os.name == "nt":
        try:
            # ASSOCSTR_EXECUTABLE = 2, ASSOCF_NONE = 0
            shlwapi = ctypes.windll.shlwapi
            size = ctypes.c_uint32(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            hr = shlwapi.AssocQueryStringW(0, 2, ".pdf", "open", buf, ctypes.byref(size))
            if hr == 0 and buf.value and Path(buf.value).is_file():
                exe = buf.value
                return exe, Path(exe).name.lower()
        except Exception:
            pass

        # Fallback: winreg ProgId lookup
        try:
            import winreg

            for subkey in (
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\UserChoiceLatest\ProgId",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\UserChoice",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                        prog_id, _ = winreg.QueryValueEx(k, "ProgId")
                    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as ck:
                        cmd_str, _ = winreg.QueryValueEx(ck, "")
                    parts = shlex.split(cmd_str, posix=False)
                    if parts:
                        exe = parts[0].strip('"')
                        if Path(exe).is_file():
                            return exe, Path(exe).name.lower()
                except OSError:
                    continue
        except Exception:
            pass

    # Known installed viewer fallbacks
    local_app = os.environ.get("LOCALAPPDATA", "")
    fallbacks = [
        Path(local_app) / "Programs" / "Opera GX" / "opera.exe",
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files\Mozilla Firefox\firefox.exe"),
        Path(local_app) / "SumatraPDF" / "SumatraPDF.exe",
        Path(r"C:\Program Files\SumatraPDF\SumatraPDF.exe"),
    ]
    for cand in fallbacks:
        if cand.is_file():
            return str(cand), cand.name.lower()
    return None, ""


def _resolve_local_path(raw: str | None) -> Path | None:
    """Safely expand `~` and Windows env vars so compacted paths like `~\\Desktop\\...` always resolve."""
    if not raw or not str(raw).strip():
        return None
    try:
        return Path(os.path.expandvars(str(raw).strip())).expanduser().resolve()
    except Exception:
        return None


class DocumentController:
    """Thread-safe universal document intelligence (PyMuPDF + Microsoft MarkItDown) & viewer controller."""

    def __init__(self, max_cached_pdfs: int = 12) -> None:
        self._cache_lock = threading.Lock()
        self._pdf_cache: OrderedDict[tuple[str, int, int], CachedPdfIndex] = OrderedDict()
        self._max_cached = max_cached_pdfs
        self._last_opened_pdf: str | None = None
        self._last_opened_page: int | None = None
        self._markitdown: Any | None = None

    def _get_pdf_index(self, pdf_path: str) -> CachedPdfIndex:
        p_obj = _resolve_local_path(pdf_path)
        if p_obj is None:
            raise FileNotFoundError(f"Chemin PDF invalide : {pdf_path}")
        resolved = str(p_obj)
        st = os.stat(resolved)
        cache_key = (resolved.lower(), st.st_mtime_ns, st.st_size)

        with self._cache_lock:
            cached = self._pdf_cache.get(cache_key)
            if cached is not None:
                self._pdf_cache.move_to_end(cache_key)
                return cached

        doc = pymupdf.open(resolved)
        try:
            page_count = len(doc)
            raw_toc = doc.get_toc(simple=True) or []
            toc = [
                {"level": int(lvl), "title": str(title).strip(), "page": int(pg)}
                for lvl, title, pg in raw_toc
                if title and pg >= 1
            ]
            raw_pages: list[str] = []
            norm_pages: list[str] = []
            total_chars = 0
            for i in range(page_count):
                txt = doc[i].get_text("text") or ""
                total_chars += len(txt.strip())
                raw_pages.append(txt)
                norm_pages.append(normalize_text(txt))
            is_scanned = page_count > 0 and total_chars < 25
        finally:
            doc.close()

        idx = CachedPdfIndex(
            path=resolved,
            page_count=page_count,
            toc=toc,
            raw_pages=raw_pages,
            norm_pages=norm_pages,
            is_scanned=is_scanned,
        )
        with self._cache_lock:
            self._pdf_cache[cache_key] = idx
            while len(self._pdf_cache) > self._max_cached:
                self._pdf_cache.popitem(last=False)
        return idx

    def inspect_pdf(self, pdf_path: str) -> dict[str, Any]:
        """Return page count, TOC outline, and scanned status in milliseconds."""
        t0 = time.perf_counter()
        p_obj = _resolve_local_path(pdf_path)
        if p_obj is None or not p_obj.is_file():
            return {"ok": False, "verified": False, "error": f"PDF introuvable : {pdf_path}"}
        try:
            idx = self._get_pdf_index(str(p_obj))
            return {
                "ok": True,
                "verified": True,
                "path": idx.path,
                "page_count": idx.page_count,
                "is_scanned": idx.is_scanned,
                "toc": idx.toc[:35],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"Impossible de lire le PDF : {exc}"}

    def read_pdf_page(self, pdf_path: str | None = None, page: int | None = None) -> dict[str, Any]:
        """Extract clean text from a PDF page (<5ms PyMuPDF) or universal document (.docx/.pptx/.xlsx/.md via MarkItDown)."""
        raw_target = pdf_path or self._last_opened_pdf
        p_obj = _resolve_local_path(raw_target)
        if p_obj is None or not p_obj.is_file():
            return {"ok": False, "verified": False, "error": "Aucun document ouvert ou chemin manquant."}

        # Universal non-PDF document reading via Microsoft MarkItDown / plain text!
        ext = p_obj.suffix.lower()
        if ext != ".pdf":
            return self.read_document(str(p_obj))

        try:
            idx = self._get_pdf_index(str(p_obj))
            if idx.page_count <= 0:
                return {"ok": False, "verified": False, "error": "PDF vide."}
            pg = int(page) if page is not None else (self._last_opened_page or 1)
            pg = max(1, min(pg, idx.page_count))
            text = re.sub(r"\s+", " ", idx.raw_pages[pg - 1]).strip()
            return {
                "ok": True,
                "verified": True,
                "path": idx.path,
                "page": pg,
                "page_count": idx.page_count,
                "is_scanned": idx.is_scanned,
                "text": text[:1800],
                "truncated": len(text) > 1800,
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"Erreur lecture page PDF : {exc}"}

    def read_document(self, path: str, max_chars: int = 1600) -> dict[str, Any]:
        """Convert Word (.docx), PowerPoint (.pptx), Excel (.xlsx), HTML, EPUB, ZIP, or text to clean Markdown locally."""
        p_obj = _resolve_local_path(path)
        if p_obj is None or not p_obj.is_file():
            return {"ok": False, "verified": False, "error": f"Document introuvable : {path}"}
        ext = p_obj.suffix.lower()
        if ext == ".pdf":
            return self.read_pdf_page(str(p_obj), page=1)
        if ext in (".txt", ".md", ".csv", ".json", ".py", ".tex", ".log", ".yaml", ".yml", ".xml"):
            try:
                content = p_obj.read_text(encoding="utf-8", errors="replace").strip()
                return {
                    "ok": True,
                    "verified": True,
                    "backend": "text",
                    "path": str(p_obj),
                    "text": content[:max_chars],
                    "truncated": len(content) > max_chars,
                }
            except Exception as exc:
                return {"ok": False, "verified": False, "error": str(exc)}
        try:
            if self._markitdown is None:
                from markitdown import MarkItDown

                self._markitdown = MarkItDown(enable_plugins=False)
            res = self._markitdown.convert(str(p_obj))
            md = re.sub(r"\n{3,}", "\n\n", (res.text_content or "").strip())
            return {
                "ok": bool(md),
                "verified": bool(md),
                "backend": "markitdown",
                "path": str(p_obj),
                "title": getattr(res, "title", None) or p_obj.name,
                "markdown": md[:max_chars],
                "truncated": len(md) > max_chars,
            }
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"Erreur lecture document ({ext}) : {exc}"}

    def search_pdf(self, pdf_path: str, query: str, max_results: int = 8) -> dict[str, Any]:
        """Accent-insensitive TOC + full-text search across a PDF to find exact page numbers (<20 ms)."""
        t0 = time.perf_counter()
        p_obj = _resolve_local_path(pdf_path)
        if p_obj is None or not p_obj.is_file():
            return {"ok": False, "verified": False, "error": f"PDF introuvable : {pdf_path}"}
        norm_q = normalize_text(query)
        if not norm_q:
            return {"ok": False, "verified": False, "error": "Requête de recherche PDF vide."}
        tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]

        try:
            idx = self._get_pdf_index(str(p_obj))
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"Erreur lecture PDF : {exc}"}

        if idx.is_scanned:
            return {
                "ok": False,
                "verified": False,
                "is_scanned": True,
                "page_count": idx.page_count,
                "error": "Ce PDF semble scanné (images uniquement, sans texte extractible).",
                "matches": [],
            }

        matches: list[dict[str, Any]] = []
        seen_pages: set[int] = set()

        # 1. Table of contents (chapters / sections) first — highest relevance!
        for item in idx.toc:
            norm_title = normalize_text(item["title"])
            if norm_q in norm_title or (tokens and all(t in norm_title for t in tokens)):
                score = 100.0 if norm_q in norm_title else 94.0
            else:
                score = fuzz.partial_ratio(norm_q, norm_title) * 0.90
            if score >= 78.0:
                pg = item["page"]
                seen_pages.add(pg)
                matches.append(
                    {
                        "page": pg,
                        "score": round(score, 1),
                        "source": "toc",
                        "snippet": item["title"],
                    }
                )

        # 2. Full-text page scan (accent-insensitive)
        for i, norm_txt in enumerate(idx.norm_pages):
            pg = i + 1
            if pg in seen_pages or not norm_txt:
                continue
            score = 0.0
            pos = norm_txt.find(norm_q)
            if pos >= 0:
                score = 96.0
            elif tokens and all(t in norm_txt for t in tokens):
                score = 88.0
                pos = norm_txt.find(tokens[0])
            elif len(tokens) >= 2:
                hit_count = sum(1 for t in tokens if t in norm_txt)
                if hit_count >= max(2, int(len(tokens) * 0.7)):
                    score = 72.0 + 10.0 * (hit_count / len(tokens))
                    pos = next((norm_txt.find(t) for t in tokens if t in norm_txt), 0)

            if score >= 72.0:
                raw = idx.raw_pages[i]
                # Extract readable context snippet
                snippet = re.sub(r"\s+", " ", raw).strip()
                if len(snippet) > 180:
                    approx = int((max(0, pos) / max(len(norm_txt), 1)) * len(snippet))
                    start = max(0, approx - 60)
                    snippet = snippet[start : start + 180].strip()
                matches.append(
                    {
                        "page": pg,
                        "score": round(score, 1),
                        "source": "text",
                        "snippet": snippet,
                    }
                )

        matches.sort(key=lambda m: (m["score"], -m["page"]), reverse=True)
        top = matches[: max(1, min(int(max_results), 15))]
        return {
            "ok": True,
            "verified": True,
            "path": idx.path,
            "page_count": idx.page_count,
            "query": query,
            "count": len(top),
            "best_page": top[0]["page"] if top else None,
            "matches": top,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def open_pdf(
        self,
        pdf_path: str,
        page: int | None = None,
        search_text: str | None = None,
    ) -> dict[str, Any]:
        """Open a PDF directly at page N (or focus existing browser tab if no specific page jump is needed)."""
        path_obj = _resolve_local_path(pdf_path)
        if path_obj is None or not path_obj.is_file():
            return {"ok": False, "verified": False, "error": f"PDF introuvable : {pdf_path}"}

        page_count: int | None = None
        matched_snippet: str | None = None
        explicit_page_jump = (page is not None) or bool(search_text)
        target_page = int(page) if page is not None else 1

        try:
            idx = self._get_pdf_index(str(path_obj))
            page_count = idx.page_count
            if search_text and page is None:
                sr = self.search_pdf(str(path_obj), search_text, max_results=3)
                if sr.get("ok") and sr.get("best_page"):
                    target_page = int(sr["best_page"])
                    matched_snippet = sr["matches"][0].get("snippet")
                elif sr.get("is_scanned"):
                    return sr
                else:
                    return {
                        "ok": False,
                        "verified": False,
                        "path": str(path_obj),
                        "page_count": page_count,
                        "error": f"Texte '{search_text}' introuvable dans ce PDF ({page_count} pages).",
                    }
            if page_count and page_count > 0:
                target_page = max(1, min(target_page, page_count))
        except Exception:
            target_page = max(1, target_page)

        # Anti-duplicate tab check: if no specific page jump was requested and PDF is already open in a browser tab, just switch to it!
        if not explicit_page_jump:
            try:
                from tools.browser_window import switch_browser_tab

                sw = switch_browser_tab(path_obj.stem)
                if sw.get("ok") and sw.get("verified"):
                    self._last_opened_pdf = str(path_obj)
                    return {
                        "ok": True,
                        "verified": True,
                        "reused_existing_tab": True,
                        "path": str(path_obj),
                        "page_count": page_count,
                        "tab_selected": sw.get("tab_selected"),
                    }
            except Exception:
                pass

        viewer_exe, viewer_name = _resolve_default_pdf_viewer()
        before_fg = get_foreground_window_info()

        try:
            creation = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if viewer_exe:
                if "sumatrapdf" in viewer_name:
                    cmd = [viewer_exe, "-reuse-instance", "-page", str(target_page), str(path_obj)]
                elif "acrobat" in viewer_name or "acrord" in viewer_name:
                    cmd = [viewer_exe, "/A", f"page={target_page}", str(path_obj)]
                else:
                    uri = f"{path_obj.as_uri()}#page={target_page}"
                    cmd = [viewer_exe, uri]
                subprocess.Popen(cmd, creationflags=creation)
            else:
                os.startfile(str(path_obj))  # type: ignore[attr-defined]
                viewer_name = "default_shell"
        except Exception as exc:
            return {"ok": False, "verified": False, "error": f"Échec ouverture PDF : {exc}"}

        self._last_opened_pdf = str(path_obj)
        self._last_opened_page = target_page

        # Poll for viewer window / PDF stem appearing in foreground (up to 2.2s)
        stem_lower = normalize_text(path_obj.stem)
        deadline = time.monotonic() + 2.2
        after_fg = before_fg
        window_verified = False
        while time.monotonic() < deadline:
            after_fg = get_foreground_window_info()
            proc_l = after_fg.get("process", "").lower()
            title_l = normalize_text(after_fg.get("title", ""))
            if (
                (stem_lower and stem_lower[:12] in title_l)
                or (viewer_name and proc_l == viewer_name and after_fg.get("title") != before_fg.get("title"))
                or (after_fg.get("hwnd") != before_fg.get("hwnd") and proc_l in PDF_VIEWER_PROCS)
            ):
                window_verified = True
                break
            time.sleep(0.06)

        if not window_verified and viewer_name:
            # Rescue minimized / background browser window explicitly
            for w in enumerate_windows(include_minimized=True):
                if w.get("process", "").lower() == viewer_name:
                    if focus_window_safe(int(w["hwnd"]), ensure_on_screen=True):
                        after_fg = get_foreground_window_info()
                        window_verified = stem_lower[:10] in normalize_text(after_fg.get("title", "")) or (
                            after_fg.get("process", "").lower() == viewer_name
                        )
                    break

        return {
            "ok": True,
            "verified": window_verified,
            "path": str(path_obj),
            "viewer": viewer_name,
            "page_opened": target_page,
            "page_count": page_count,
            "page_verified": bool(viewer_exe and window_verified),
            "matched_snippet": matched_snippet,
            "active_window": after_fg,
        }

    def _find_target_document_window(
        self, title_substring: str | None = None, hwnd: int | None = None
    ) -> dict[str, Any] | None:
        if hwnd:
            info = get_window_info(int(hwnd))
            if info.get("title"):
                return info
        if title_substring:
            needle = normalize_text(title_substring)
            for w in enumerate_windows(include_minimized=True):
                if needle in normalize_text(w["title"]) or needle in w["process"].lower():
                    return w
        fg = get_foreground_window_info()
        if fg.get("process", "").lower() in PDF_VIEWER_PROCS or ".pdf" in fg.get("title", "").lower():
            return fg
        # Pick top-most PDF/browser/document window in Z-order
        for w in enumerate_windows(include_minimized=False):
            if ".pdf" in w["title"].lower() or w["process"].lower() in PDF_VIEWER_PROCS:
                return w
        return fg if fg.get("hwnd") else None

    @staticmethod
    def _uia_find_page_edit_and_set(hwnd: int, target_page: int | None = None) -> dict[str, Any]:
        """Query COM IUIAutomation on a Chromium/PDF window to read or set the page-number Edit control."""
        if os.name != "nt":
            return {"found": False}
        ole32 = ctypes.windll.ole32
        hr_init = ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        try:
            from pywinauto.uia_defines import IUIA

            iuia = IUIA().iuia
            root = iuia.ElementFromHandle(hwnd)
            if not root:
                return {"found": False}

            cond = iuia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, UIA_EDIT_CONTROL_TYPE_ID)

            # Warm-up retry: Chromium builds its UIA tree lazily on first query
            edits = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
            if edits is None or edits.Length <= 1:
                time.sleep(0.16)
                edits = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
            if edits is None or edits.Length == 0:
                return {"found": False}

            from tools.win32_input import RECT

            wrect = RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(wrect))
            win_h = max(1, wrect.bottom - wrect.top)
            top_band = wrect.top + int(win_h * 0.28)

            address_url: str | None = None
            page_elem = None
            page_val_before: str | None = None

            reject_tokens = (
                "address",
                "adresse",
                "omnibox",
                "url",
                "search",
                "recherch",
                "find",
                "google",
                "opera",
                "bar",
            )
            accept_tokens = ("page number", "numero de page", "jump to page", "aller a la page")

            for i in range(edits.Length):
                el = edits.GetElement(i)
                try:
                    name_raw = el.CurrentName or ""
                    name_norm = normalize_text(name_raw)
                    auto_id = (el.CurrentAutomationId or "").lower()
                    val_str = ""
                    try:
                        pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
                        if pat:
                            from comtypes.gen.UIAutomationClient import IUIAutomationValuePattern

                            vpat = pat.QueryInterface(IUIAutomationValuePattern)
                            val_str = (vpat.CurrentValue or "").strip()
                    except Exception:
                        vpat = None

                    # Capture address bar URL if it's a file:// PDF (useful for #page=N fallback!)
                    if val_str.startswith(("file://", "http://", "https://")) and ".pdf" in val_str.lower():
                        address_url = val_str

                    if any(tok in name_norm for tok in reject_tokens) or any(tok in auto_id for tok in reject_tokens):
                        continue
                    if val_str.startswith(("http", "file:", "opera:", "edge:", "chrome:", "about:")):
                        continue

                    brect = el.CurrentBoundingRectangle
                    ew = brect.right - brect.left
                    eh = brect.bottom - brect.top

                    # STRICT check: NEVER match generic auto_id="input" or wide address/search bars!
                    is_numeric_val = bool(re.fullmatch(r"\d{1,5}", val_str))
                    is_small_toolbar_box = (18 <= ew <= 140) and (14 <= eh <= 52) and (brect.top <= top_band)
                    is_named_page = any(tok in name_norm for tok in accept_tokens) or auto_id in (
                        "pageselector",
                        "pagenumber",
                        "page-input",
                    )

                    if is_small_toolbar_box and (is_numeric_val or is_named_page):
                        page_elem = el
                        page_val_before = val_str
                        break
                except Exception:
                    continue

            if page_elem is None:
                return {"found": False, "address_url": address_url}

            if target_page is None:
                return {
                    "found": True,
                    "current_page": int(page_val_before) if (page_val_before and page_val_before.isdigit()) else page_val_before,
                    "address_url": address_url,
                }

            # Click exact center of the verified small PDF page input AND verify keyboard focus BEFORE typing!
            title_before = get_window_info(hwnd).get("title", "")
            page_str = str(target_page)
            try:
                brect = page_elem.CurrentBoundingRectangle
                cx = int((brect.left + brect.right) // 2)
                cy = int((brect.top + brect.bottom) // 2)
                if cx > 0 and cy > 0:
                    send_mouse_click(cx, cy, button="left", clicks=1)
                    time.sleep(0.05)
                page_elem.SetFocus()
                time.sleep(0.04)
            except Exception:
                pass

            # Safety gate: NEVER send Ctrl+A + Enter if the page input does NOT actually have keyboard focus!
            has_focus = False
            try:
                has_focus = bool(page_elem.CurrentHasKeyboardFocus)
            except Exception:
                has_focus = False
            if not has_focus:
                return {
                    "found": False,
                    "error": "Le champ page PDF n'a pas pu recevoir le focus clavier (évite la barre d'adresse).",
                    "address_url": address_url,
                }

            send_chord([VK_CONTROL, ord("A")])
            time.sleep(0.03)
            send_unicode_text(page_str)
            time.sleep(0.04)
            send_vk(VK_RETURN)
            time.sleep(0.20)

            # Verify BOTH exact page readback AND that the window did NOT navigate away (e.g. to Google Search!)
            title_after = get_window_info(hwnd).get("title", "")
            navigated_away = (
                (".pdf" in title_before.lower() and ".pdf" not in title_after.lower())
                or ("google" in title_after.lower() and "google" not in title_before.lower())
            )
            after_val = ""
            try:
                pat = page_elem.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
                if pat:
                    from comtypes.gen.UIAutomationClient import IUIAutomationValuePattern

                    vpat = pat.QueryInterface(IUIAutomationValuePattern)
                    after_val = (vpat.CurrentValue or "").strip()
            except Exception:
                pass

            verified = (after_val == page_str) and not navigated_away
            return {
                "found": True,
                "page_before": page_val_before,
                "page_after": after_val or None,
                "page_verified": verified,
                "navigated_away": navigated_away,
                "address_url": address_url,
            }
        except Exception as exc:
            return {"found": False, "error": str(exc)}
        finally:
            if hr_init in (0, 1):  # S_OK or S_FALSE
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass

    def document_action(
        self,
        action: str,
        page: int | None = None,
        steps: int = 1,
        query: str | None = None,
        window_title: str | None = None,
        pdf_path: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Control an already-open PDF/Word/browser document natively without blind clicking."""
        act = (action or "").strip().lower()

        # --- Pure document intelligence actions (work even without a window open!) ---
        if act in ("inspect_pdf", "search_pdf", "read_page", "read_document"):
            raw_pdf = pdf_path or self._last_opened_pdf
            if not raw_pdf:
                return {"ok": False, "verified": False, "error": "Précise le chemin du document (pdf_path) ou ouvre-le d'abord."}
            if act == "inspect_pdf":
                return self.inspect_pdf(raw_pdf)
            if act in ("read_page", "read_document"):
                return self.read_pdf_page(raw_pdf, page=page)
            if not query:
                return {"ok": False, "verified": False, "error": "Le paramètre 'query' est requis pour search_pdf."}
            return self.search_pdf(raw_pdf, query)

        # Resolve target document window
        win = self._find_target_document_window(title_substring=window_title)
        if not win or not win.get("hwnd"):
            return {"ok": False, "verified": False, "error": "Aucune fenêtre de document ou navigateur trouvée."}

        hwnd = int(win["hwnd"])
        proc = win.get("process", "").lower()
        title = win.get("title", "")

        focused = focus_window_safe(hwnd)
        if not focused:
            return {
                "ok": False,
                "verified": False,
                "error": f"Impossible de mettre au premier plan la fenêtre '{title}'.",
                "active_window": get_foreground_window_info(),
            }
        time.sleep(0.06)

        if act == "get_info":
            uia = self._uia_find_page_edit_and_set(hwnd, target_page=None)
            out: dict[str, Any] = {
                "ok": True,
                "verified": True,
                "window": win,
                "current_page": uia.get("current_page"),
                "address_url": uia.get("address_url"),
                "last_opened_pdf": self._last_opened_pdf,
            }
            if self._last_opened_pdf and Path(self._last_opened_pdf).is_file():
                try:
                    out["page_count"] = self._get_pdf_index(self._last_opened_pdf).page_count
                except Exception:
                    pass
            return out

        before_thumb = capture_window_thumbnail_gray(hwnd)

        if act == "goto_page":
            if page is None or int(page) < 1:
                return {"ok": False, "verified": False, "error": "Le paramètre 'page' (>= 1) est requis pour goto_page."}
            target_pg = int(page)

            # 1. Viewer-specific native shortcuts
            if "sumatrapdf" in proc:
                if self._last_opened_pdf and Path(self._last_opened_pdf).is_file():
                    return self.open_pdf(self._last_opened_pdf, page=target_pg)
                send_chord([VK_CONTROL, ord("G")])
                time.sleep(0.09)
                send_unicode_text(str(target_pg))
                send_vk(VK_RETURN)
            elif "acrobat" in proc or "acrord" in proc:
                send_chord([VK_CONTROL, VK_SHIFT, ord("N")])
                time.sleep(0.12)
                send_unicode_text(str(target_pg))
                send_vk(VK_RETURN)
            elif "winword" in proc:
                send_chord([VK_CONTROL, ord("G")])
                time.sleep(0.12)
                send_unicode_text(str(target_pg))
                send_vk(VK_RETURN)
                time.sleep(0.06)
                send_vk(VK_ESCAPE)
            else:
                # Chromium (Opera GX, Edge, Chrome, Brave) & Firefox:
                # PRIORITY 1 (100% deterministic, NEVER touches address bar / Google Search!):
                # If we know the local PDF path matching this document, jump directly via `#page=N`!
                known_pdf_obj = _resolve_local_path(pdf_path or self._last_opened_pdf)
                if known_pdf_obj and known_pdf_obj.is_file():
                    known_pdf = str(known_pdf_obj)
                    stem_match = (
                        bool(pdf_path)
                        or (normalize_text(known_pdf_obj.stem)[:10] in normalize_text(title))
                        or (window_title and normalize_text(known_pdf_obj.stem)[:10] in normalize_text(window_title))
                        or (".pdf" in title.lower())
                    )
                    if stem_match:
                        return self.open_pdf(known_pdf, page=target_pg)

                # PRIORITY 2: Strict COM IUIAutomation page box (ONLY accepted if page_verified==True & not navigated away!)
                uia = self._uia_find_page_edit_and_set(hwnd, target_page=target_pg)
                if uia.get("found") and uia.get("page_verified") and not uia.get("navigated_away"):
                    self._last_opened_page = target_pg
                    return {
                        "ok": True,
                        "verified": True,
                        "method": "uia_page_input",
                        "window": title,
                        "page_requested": target_pg,
                        "page_before": uia.get("page_before"),
                        "page_after": uia.get("page_after"),
                    }

                # PRIORITY 3: If UIA extracted a file:// PDF URL, open it directly at #page=N
                addr_url = str(uia.get("address_url") or "")
                if addr_url.lower().startswith("file://") and ".pdf" in addr_url.lower():
                    try:
                        import urllib.parse

                        local_p = urllib.parse.unquote(urllib.parse.urlparse(addr_url).path).lstrip("/")
                        if Path(local_p).is_file():
                            return self.open_pdf(local_p, page=target_pg)
                    except Exception:
                        pass

                # PRIORITY 4: Page 1 -> Home
                if target_pg == 1:
                    send_vk(VK_HOME)
                else:
                    return {
                        "ok": False,
                        "verified": False,
                        "window": title,
                        "error": (
                            f"Impossible de changer de page de manière fiable dans '{title}' "
                            "(le champ numéro de page n'a pas confirmé le changement). "
                            "Utilise open_file_or_folder(query_or_path=..., file_type='pdf', page=N) pour ouvrir directement la page."
                        ),
                    }

            time.sleep(0.22)
            after_thumb = capture_window_thumbnail_gray(hwnd)
            delta = compute_delta_pct(before_thumb, after_thumb)
            self._last_opened_page = target_pg
            return {
                "ok": True,
                "verified": delta >= 0.25,
                "method": "viewer_shortcut",
                "window": title,
                "page_requested": target_pg,
                "window_delta_pct": delta,
            }

        # --- Navigation & Zoom actions ---
        count = max(1, min(int(steps or 1), 20))
        if act == "next_page":
            send_vk(VK_NEXT, count=count, delay=0.06)
        elif act == "prev_page":
            send_vk(VK_PRIOR, count=count, delay=0.06)
        elif act == "first_page":
            send_vk(VK_HOME)
        elif act == "last_page":
            send_vk(VK_END)
        elif act == "zoom_in":
            for _ in range(count):
                send_chord([VK_CONTROL, VK_ADD])
                time.sleep(0.05)
        elif act == "zoom_out":
            for _ in range(count):
                send_chord([VK_CONTROL, VK_SUBTRACT])
                time.sleep(0.05)
        elif act == "zoom_reset":
            send_chord([VK_CONTROL, VK_NUMPAD0])
        elif act == "find_text":
            if not query:
                return {"ok": False, "verified": False, "error": "Le paramètre 'query' est requis pour find_text."}
            send_chord([VK_CONTROL, ord("F")])
            time.sleep(0.12)
            send_chord([VK_CONTROL, ord("A")])
            time.sleep(0.03)
            send_unicode_text(query)
            time.sleep(0.05)
            send_vk(VK_RETURN)
        elif act == "find_next":
            send_vk(VK_F3)
        elif act == "find_prev":
            send_chord([VK_SHIFT, VK_F3])
        elif act == "scroll_down":
            center = get_client_center_screen(hwnd)
            if center:
                ctypes.windll.user32.SetCursorPos(center[0], center[1])
            send_wheel_smooth(-count * 5 * WHEEL_DELTA, steps=8, stop_event=stop_event)
        elif act == "scroll_up":
            center = get_client_center_screen(hwnd)
            if center:
                ctypes.windll.user32.SetCursorPos(center[0], center[1])
            send_wheel_smooth(count * 5 * WHEEL_DELTA, steps=8, stop_event=stop_event)
        else:
            return {"ok": False, "verified": False, "error": f"Action document inconnue : '{act}'"}

        time.sleep(0.20)
        after_thumb = capture_window_thumbnail_gray(hwnd)
        delta = compute_delta_pct(before_thumb, after_thumb)
        verified = delta >= 0.15
        res: dict[str, Any] = {
            "ok": True,
            "verified": verified,
            "action": act,
            "window": title,
            "window_delta_pct": delta,
        }
        if not verified:
            res["note"] = (
                "Aucun changement visuel mesuré (peut-être déjà en début/fin de document ou à la limite de zoom)."
            )
        return res
