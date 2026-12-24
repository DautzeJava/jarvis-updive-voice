"""Ultra-fast, hardened Windows file, folder, and application navigator for Jarvis.

Combines three complementary layers for sub-50ms voice navigation:
1. Voidtools Everything CLI ('es.exe') when installed — full-disk NTFS MFT search in < 20 ms.
2. Persistent in-RAM + atomically cached index of Windows Known Folders (resolved via
   SHGetKnownFolderPath for OneDrive compatibility), Start Menu shortcuts (excluding
   uninstallers/readmes), and Windows Recent Items.
3. Accent-insensitive, typo-tolerant RapidFuzz ranking that preserves numeric tokens
   ("TD 1", "chapitre 2"), validates file existence before opening, and detects ambiguous
   matches honestly instead of guessing.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import unicodedata
import urllib.parse

from rapidfuzz import fuzz, process

SKIP_DIRS = {
    ".git",
    ".svn",
    ".hg",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "$recycle.bin",
    "system volume information",
    "appdata",
    "site-packages",
    ".cache",
}

NOISE_APP_TOKENS = ("uninstall", "desinstaller", "readme", "lisez-moi", "help", "aide", "manual", "website", "license")

FILE_TYPE_GROUPS: dict[str, set[str]] = {
    "pdf": {".pdf"},
    "doc": {".doc", ".docx", ".odt", ".rtf", ".txt", ".md"},
    "word": {".doc", ".docx", ".odt", ".rtf"},
    "excel": {".xls", ".xlsx", ".csv", ".ods"},
    "sheet": {".xls", ".xlsx", ".csv", ".ods"},
    "ppt": {".ppt", ".pptx", ".odp"},
    "powerpoint": {".ppt", ".pptx", ".odp"},
    "slides": {".ppt", ".pptx", ".odp", ".pdf"},
    "image": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"},
    "photo": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"},
    "video": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg"},
    "code": {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".cpp", ".h",
        ".cs", ".rs", ".go", ".html", ".css", ".json", ".yaml", ".yml",
    },
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "app": {".lnk", ".exe", ".appref-ms", ".url"},
}

BUILTIN_APP_ALIASES: dict[str, str] = {
    "calculatrice": "calc.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "bloc-notes": "notepad.exe",
    "bloc notes": "notepad.exe",
    "notepad": "notepad.exe",
    "explorateur": "explorer.exe",
    "fichiers": "explorer.exe",
    "explorer": "explorer.exe",
    "parametres": "ms-settings:",
    "settings": "ms-settings:",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "paint": "mspaint.exe",
    "gestionnaire des taches": "taskmgr.exe",
    "task manager": "taskmgr.exe",
    "capture": "ms-screenclip:",
}

SEARCH_SITES: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "wikipedia": "https://fr.wikipedia.org/w/index.php?search={q}",
    "github": "https://github.com/search?q={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "maps": "https://www.google.com/maps/search/{q}",
    "scholar": "https://scholar.google.com/scholar?q={q}",
    "amazon": "https://www.amazon.fr/s?k={q}",
}

# Windows Known Folder GUIDs (resolves OneDrive-redirected Desktop/Documents/Pictures accurately)
_KNOWN_FOLDER_GUIDS: dict[str, str] = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
}


def _get_known_folder(name: str, fallback: Path) -> Path:
    """Query Win32 SHGetKnownFolderPath for accurate OneDrive-aware user folder paths."""
    guid_str = _KNOWN_FOLDER_GUIDS.get(name)
    if not guid_str or os.name != "nt":
        return fallback
    try:
        from uuid import UUID

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = UUID(guid_str)
        g = GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        path_ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(path_ptr))
        if hr == 0 and path_ptr.value:
            val = Path(path_ptr.value)
            ctypes.windll.ole32.CoTaskMemFree(path_ptr)
            if val.is_dir():
                return val
    except Exception:
        pass
    return fallback


def normalize_text(text: str) -> str:
    """Lowercase, strip French/Unicode accents, and replace separators with spaces."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[-_./\\]+", " ", ascii_ish.lower())
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _format_mtime(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _path_is_under(path_lower: str, folder_lower: str) -> bool:
    """Exact directory boundary check (avoids Desktop\\UV matching Desktop\\UV_backup)."""
    trimmed = folder_lower.rstrip("\\/")
    return path_lower == trimmed or path_lower.startswith(trimmed + os.sep)


@dataclass(slots=True)
class IndexedEntry:
    path: str
    name: str
    norm_name: str
    norm_rel: str
    ext: str
    is_dir: bool
    mtime: float
    is_app: bool = False


class FastFileNavigator:
    """Hybrid instant file, folder, and app navigator for Windows."""

    def __init__(
        self,
        max_depth: int = 6,
        max_entries_per_root: int = 12000,
        refresh_interval: float = 180.0,
    ) -> None:
        self.max_depth = max_depth
        self.max_entries_per_root = max_entries_per_root
        self.refresh_interval = refresh_interval

        self._lock = threading.RLock()
        self._rebuild_lock = threading.Lock()
        self._entries: list[IndexedEntry] = []
        self._apps: list[IndexedEntry] = []
        self._last_indexed: float = 0.0
        self._ready = threading.Event()
        self._es_exe: str | None = self._detect_everything_cli()
        self._cache_path = (
            Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
            / "jarvis-updive-voice"
            / "index_cache.json"
        )

        self._load_cache()
        self._bg_thread = threading.Thread(
            target=self._background_refresh_loop, name="JarvisFileIndexer", daemon=True
        )
        self._bg_thread.start()

    @staticmethod
    def _detect_everything_cli() -> str | None:
        es = shutil.which("es") or shutil.which("es.exe")
        if es:
            return es
        candidates = [
            Path(r"C:\Program Files\Everything\es.exe"),
            Path(r"C:\Program Files (x86)\Everything\es.exe"),
            Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "es.exe",
        ]
        for path in candidates:
            if path.is_file():
                return str(path)
        return None

    @staticmethod
    def _known_folder_shortcuts() -> dict[str, Path]:
        home = Path.home()
        desktop = _get_known_folder("desktop", home / "Desktop")
        documents = _get_known_folder("documents", home / "Documents")
        downloads = _get_known_folder("downloads", home / "Downloads")
        pictures = _get_known_folder("pictures", home / "Pictures")
        videos = _get_known_folder("videos", home / "Videos")
        music = _get_known_folder("music", home / "Music")

        shortcuts: dict[str, Path] = {
            "home": home,
            "maison": home,
            "utilisateur": home,
            "desktop": desktop,
            "bureau": desktop,
            "documents": documents,
            "docs": documents,
            "downloads": downloads,
            "telechargements": downloads,
            "pictures": pictures,
            "images": pictures,
            "photos": pictures,
            "videos": videos,
            "music": music,
            "musique": music,
        }
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            recent = Path(appdata) / "Microsoft" / "Windows" / "Recent"
            if recent.is_dir():
                shortcuts["recent"] = recent
                shortcuts["recents"] = recent

        onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
        if onedrive and Path(onedrive).is_dir():
            shortcuts["onedrive"] = Path(onedrive)

        # Auto-register top-level Desktop folders as instant shortcuts (e.g. "uv" -> Desktop\UV)
        if desktop.is_dir():
            try:
                for entry in os.scandir(desktop):
                    if entry.is_dir(follow_symlinks=False):
                        norm = normalize_text(entry.name)
                        if norm and norm not in shortcuts:
                            shortcuts[norm] = Path(entry.path)
            except OSError:
                pass
        return shortcuts

    def _user_search_roots(self) -> list[Path]:
        home = Path.home()
        raw_roots = [
            _get_known_folder("desktop", home / "Desktop"),
            _get_known_folder("documents", home / "Documents"),
            _get_known_folder("downloads", home / "Downloads"),
            _get_known_folder("pictures", home / "Pictures"),
            _get_known_folder("videos", home / "Videos"),
            _get_known_folder("music", home / "Music"),
        ]
        onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
        if onedrive:
            raw_roots.append(Path(onedrive))

        roots: list[Path] = []
        seen: set[str] = set()
        for r in raw_roots:
            try:
                resolved = str(r.resolve()).lower()
            except OSError:
                continue
            if r.is_dir() and resolved not in seen:
                seen.add(resolved)
                roots.append(r)
        return roots

    def _app_search_roots(self) -> list[tuple[Path, int, set[str]]]:
        """Return (root, max_depth, allowed_extensions) for Start Menu & Desktop app shortcuts."""
        roots: list[tuple[Path, int, set[str]]] = []
        program_data = os.environ.get("ProgramData", r"C:\ProgramData")
        appdata = os.environ.get("APPDATA", "")

        candidates: list[tuple[Path, int, set[str]]] = [
            (Path(program_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs", 4, {".lnk", ".url", ".appref-ms"}),
            (_get_known_folder("desktop", Path.home() / "Desktop"), 1, {".lnk", ".url", ".appref-ms", ".exe"}),
            (Path(r"C:\Users\Public\Desktop"), 1, {".lnk", ".url", ".appref-ms"}),
        ]
        if appdata:
            candidates.insert(
                1,
                (Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs", 4, {".lnk", ".url", ".appref-ms"}),
            )
        for path, depth, exts in candidates:
            if path.is_dir():
                roots.append((path, depth, exts))
        return roots

    def _load_cache(self) -> None:
        if not self._cache_path.is_file():
            return
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            entries = [
                IndexedEntry(
                    path=e["p"],
                    name=e["n"],
                    norm_name=e["nn"],
                    norm_rel=e["nr"],
                    ext=e["x"],
                    is_dir=bool(e["d"]),
                    mtime=float(e["m"]),
                    is_app=False,
                )
                for e in data.get("entries", [])
            ]
            apps = [
                IndexedEntry(
                    path=e["p"],
                    name=e["n"],
                    norm_name=e["nn"],
                    norm_rel=e["nr"],
                    ext=e["x"],
                    is_dir=False,
                    mtime=float(e["m"]),
                    is_app=True,
                )
                for e in data.get("apps", [])
            ]
            with self._lock:
                self._entries = entries
                self._apps = apps
                self._last_indexed = float(data.get("ts", 0.0))
            if entries or apps:
                self._ready.set()
        except Exception:
            pass

    def _save_cache(self, entries: list[IndexedEntry], apps: list[IndexedEntry]) -> None:
        """Atomically persist index cache via temp file + os.replace."""
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "ts": time.time(),
                "entries": [
                    {
                        "p": e.path,
                        "n": e.name,
                        "nn": e.norm_name,
                        "nr": e.norm_rel,
                        "x": e.ext,
                        "d": e.is_dir,
                        "m": e.mtime,
                    }
                    for e in entries
                ],
                "apps": [
                    {
                        "p": e.path,
                        "n": e.name,
                        "nn": e.norm_name,
                        "nr": e.norm_rel,
                        "x": e.ext,
                        "m": e.mtime,
                    }
                    for e in apps
                ],
            }
            fd, tmp_name = tempfile.mkstemp(
                prefix="idx_", suffix=".tmp", dir=str(self._cache_path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                os.replace(tmp_name, str(self._cache_path))
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        except Exception:
            pass

    def _scan_dir_tree(
        self,
        root: Path,
        out: list[IndexedEntry],
        max_depth: int,
        limit: int,
        only_apps: bool = False,
        allowed_exts: set[str] | None = None,
    ) -> None:
        stack: list[tuple[Path, int]] = [(root, 0)]
        root_str = str(root)
        added = 0
        while stack and added < limit:
            current, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        if added >= limit:
                            break
                        name = entry.name
                        lower_name = name.lower()
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue

                        if is_dir:
                            if lower_name in SKIP_DIRS or lower_name.startswith("."):
                                continue
                            if not only_apps:
                                try:
                                    mtime = entry.stat(follow_symlinks=False).st_mtime
                                except OSError:
                                    mtime = 0.0
                                rel = entry.path[len(root_str) :].lstrip("\\/")
                                out.append(
                                    IndexedEntry(
                                        path=entry.path,
                                        name=name,
                                        norm_name=normalize_text(name),
                                        norm_rel=normalize_text(rel),
                                        ext="",
                                        is_dir=True,
                                        mtime=mtime,
                                        is_app=False,
                                    )
                                )
                                added += 1
                            if depth < max_depth:
                                stack.append((Path(entry.path), depth + 1))
                        else:
                            ext = os.path.splitext(lower_name)[1]
                            if allowed_exts is not None and ext not in allowed_exts:
                                continue
                            if lower_name in {"desktop.ini", "thumbs.db"} or lower_name.startswith("~$"):
                                continue
                            if only_apps:
                                stem = os.path.splitext(name)[0]
                                norm_stem = normalize_text(stem)
                                if not norm_stem or any(bad in norm_stem for bad in NOISE_APP_TOKENS):
                                    continue
                            else:
                                stem = name
                                norm_stem = normalize_text(name)
                            try:
                                mtime = entry.stat(follow_symlinks=False).st_mtime
                            except OSError:
                                mtime = 0.0
                            rel = entry.path[len(root_str) :].lstrip("\\/")
                            out.append(
                                IndexedEntry(
                                    path=entry.path,
                                    name=stem,
                                    norm_name=norm_stem,
                                    norm_rel=normalize_text(rel),
                                    ext=ext,
                                    is_dir=False,
                                    mtime=mtime,
                                    is_app=only_apps,
                                )
                            )
                            added += 1
            except OSError:
                continue

    def rebuild_index(self) -> dict[str, Any]:
        """Thread-safe rebuild of the in-memory file & app index (with per-root quotas)."""
        with self._rebuild_lock:
            t0 = time.monotonic()
            entries: list[IndexedEntry] = []
            apps: list[IndexedEntry] = []

            for root in self._user_search_roots():
                self._scan_dir_tree(
                    root,
                    entries,
                    max_depth=self.max_depth,
                    limit=self.max_entries_per_root,
                    only_apps=False,
                )

            for app_root, depth, exts in self._app_search_roots():
                self._scan_dir_tree(
                    app_root,
                    apps,
                    max_depth=depth,
                    limit=2500,
                    only_apps=True,
                    allowed_exts=exts,
                )

            dedup_apps: list[IndexedEntry] = []
            seen_apps: set[str] = set()
            for app in apps:
                if app.norm_name and app.norm_name not in seen_apps:
                    seen_apps.add(app.norm_name)
                    dedup_apps.append(app)

            with self._lock:
                self._entries = entries
                self._apps = dedup_apps
                self._last_indexed = time.time()
            self._ready.set()
            self._save_cache(entries, dedup_apps)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": True,
                "files_indexed": len(entries),
                "apps_indexed": len(dedup_apps),
                "everything_cli": bool(self._es_exe),
                "elapsed_ms": elapsed_ms,
            }

    def _background_refresh_loop(self) -> None:
        while True:
            try:
                self.rebuild_index()
            except Exception:
                self._ready.set()
            time.sleep(self.refresh_interval)

    def ensure_ready(self, timeout: float = 3.0) -> None:
        self._ready.wait(timeout=timeout)

    def resolve_folder_path(self, folder: str | None) -> Path | None:
        if not folder:
            return None
        candidate = Path(os.path.expandvars(folder)).expanduser()
        if candidate.is_dir():
            return candidate
        # CRITICAL: Never silently fuzzy-match an ancestor folder when given an existing file (e.g. .zip) or explicit path!
        if candidate.exists() or candidate.is_absolute() or (":\\" in folder) or (":/" in folder):
            return None

        # Check persistent local memory aliases first (e.g. "mon cours de physique" -> UV/PHYS-H-1001)
        try:
            from tools.memory_store import resolve_alias

            aliased = resolve_alias(folder)
            if aliased:
                ap = Path(os.path.expandvars(aliased)).expanduser()
                if ap.is_dir():
                    return ap
        except Exception:
            pass

        shortcuts = self._known_folder_shortcuts()
        norm = normalize_text(folder)
        if norm in shortcuts and shortcuts[norm].is_dir():
            return shortcuts[norm]

        best_shortcut: tuple[float, Path] | None = None
        for key, path in shortcuts.items():
            if not path.is_dir():
                continue
            score = fuzz.WRatio(norm, key)
            if score >= 82 and (best_shortcut is None or score > best_shortcut[0]):
                best_shortcut = (score, path)
        if best_shortcut:
            return best_shortcut[1]

        self.ensure_ready(timeout=2.0)
        with self._lock:
            dirs = [e for e in self._entries if e.is_dir]
        best_dir: tuple[float, Path] | None = None
        for d in dirs:
            score = fuzz.WRatio(norm, d.norm_name)
            if score >= 84 and (best_dir is None or score > best_dir[0]):
                best_dir = (score, Path(d.path))
        return best_dir[1] if best_dir else None

    def _query_everything(
        self,
        query: str,
        file_type: str | None = None,
        folder_path: Path | None = None,
        limit: int = 25,
    ) -> list[IndexedEntry]:
        if not self._es_exe:
            return []
        terms: list[str] = [tok for tok in normalize_text(query).split() if tok]
        if not terms:
            return []
        if file_type:
            ft = normalize_text(file_type)
            if ft in {"folder", "dossier", "dir", "directory", "repertoire"}:
                terms.append("folder:")
            elif ft in {"file", "fichier"}:
                terms.append("file:")
            elif ft in FILE_TYPE_GROUPS:
                exts = ";".join(e.lstrip(".") for e in FILE_TYPE_GROUPS[ft])
                terms.append(f"ext:{exts}")
            else:
                terms.append(f"ext:{ft.lstrip('.')}")

        cmd = [self._es_exe, "-n", str(limit), "-sort-date-modified-descending"]
        if folder_path:
            cmd.extend(["-path", str(folder_path)])
        cmd.extend(terms)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                return []
            results: list[IndexedEntry] = []
            for line in proc.stdout.splitlines():
                p = line.strip()
                if not p:
                    continue
                path_obj = Path(p)
                if not path_obj.exists():
                    continue
                is_dir = path_obj.is_dir()
                ext = "" if is_dir else path_obj.suffix.lower()
                try:
                    mtime = path_obj.stat().st_mtime
                except OSError:
                    mtime = 0.0
                results.append(
                    IndexedEntry(
                        path=p,
                        name=path_obj.name,
                        norm_name=normalize_text(path_obj.name),
                        norm_rel=normalize_text(p),
                        ext=ext,
                        is_dir=is_dir,
                        mtime=mtime,
                    )
                )
            return results
        except Exception:
            return []

    @staticmethod
    def _matches_file_type(entry: IndexedEntry, file_type: str | None) -> bool:
        if not file_type:
            return True
        ft = normalize_text(file_type)
        if ft in {"folder", "dossier", "dir", "directory", "repertoire"}:
            return entry.is_dir
        if ft in {"file", "fichier"}:
            return not entry.is_dir
        if ft in FILE_TYPE_GROUPS:
            return entry.ext in FILE_TYPE_GROUPS[ft]
        wanted_ext = f".{ft.lstrip('.')}"
        return entry.ext == wanted_ext

    def _score_entry(self, norm_query: str, tokens: list[str], entry: IndexedEntry) -> float:
        name = entry.norm_name
        rel = entry.norm_rel
        if not name:
            return 0.0

        if norm_query == name:
            base = 100.0
        elif norm_query in name:
            coverage = len(norm_query) / max(len(name), 1)
            base = 90.0 + min(7.0, coverage * 7.0)
        elif tokens and all(tok in name for tok in tokens):
            base = 89.0
        else:
            name_score = max(
                fuzz.token_set_ratio(norm_query, name) * 0.88,
                fuzz.WRatio(norm_query, name) * 0.86,
            )
            if len(name) < max(3, int(len(norm_query) * 0.55)):
                name_score = fuzz.ratio(norm_query, name) * 0.85
            rel_score = 0.0
            if tokens and all(tok in rel for tok in tokens):
                rel_score = 74.0
            elif norm_query in rel:
                rel_score = 72.0
            base = max(name_score, rel_score)

        age_days = max(0.0, (time.time() - entry.mtime) / 86400.0) if entry.mtime > 0 else 365.0
        recency_bonus = max(0.0, 3.0 - min(age_days, 14.0) * (3.0 / 14.0))
        return round(min(103.0, base + recency_bonus), 1)

    def search_files(
        self,
        query: str,
        file_type: str | None = None,
        folder: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Instant fuzzy search across indexed Windows files, folders, and Everything CLI."""
        self.ensure_ready(timeout=2.5)
        norm_q = normalize_text(query)
        if not norm_q:
            return {"ok": False, "error": "Requête de recherche vide.", "results": []}

        # Strip spoken French filler words, convert written French numbers ("deux"->"2"), & expand chapter forms
        _FR_NUMS = {
            "un": "1", "une": "1", "deux": "2", "trois": "3", "quatre": "4", "cinq": "5",
            "six": "6", "sept": "7", "huit": "8", "neuf": "9", "dix": "10",
            "onze": "11", "douze": "12", "treize": "13", "quatorze": "14", "quinze": "15",
            "seize": "16", "dix-sept": "17", "dix-huit": "18", "dix-neuf": "19", "vingt": "20",
        }
        _STOP = {
            "mon", "ma", "mes", "le", "la", "les", "de", "du", "des", "un", "une",
            "sur", "dans", "avec", "pour", "cours", "fichier", "document", "dossier",
            "pdf", "tout", "court", "slide", "slides",
        }
        raw_tokens = [t for t in norm_q.split() if len(t) >= 2 or t.isdigit()]
        # Convert French number words when following chapitre/chap/ch/td/tp/partie
        conv_tokens: list[str] = []
        for idx_t, t in enumerate(raw_tokens):
            if idx_t > 0 and raw_tokens[idx_t - 1] in ("chapitre", "chap", "ch", "td", "tp", "partie", "page") and t in _FR_NUMS:
                conv_tokens.append(_FR_NUMS[t])
            else:
                conv_tokens.append(t)
        tokens = [t for t in conv_tokens if t not in _STOP] or conv_tokens

        # Check persistent local memory aliases for folder scope boost
        if not folder:
            try:
                from tools.memory_store import resolve_alias

                aliased = resolve_alias(query)
                if aliased:
                    ap = Path(os.path.expandvars(aliased)).expanduser()
                    if ap.is_dir():
                        folder = str(ap)
            except Exception:
                pass

        # Build synonym groups for each meaningful token ("chapitre 2" or "ch2" -> ch02/chap2/chapitre 2)
        token_groups: list[tuple[str, ...]] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("chapitre", "chap", "ch") and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                num = tokens[i + 1]
                num2 = num.zfill(2)
                token_groups.append((f"ch{num2}", f"ch{num}", f"chap{num2}", f"chap{num}", f"chapitre {num}", f"chap {num}"))
                i += 2
                continue
            m_ch = re.fullmatch(r"(?:ch|chap|chapitre)(\d{1,2})", tok)
            if m_ch:
                num = str(int(m_ch.group(1)))
                num2 = num.zfill(2)
                token_groups.append((f"ch{num2}", f"ch{num}", f"chap{num2}", f"chap{num}", f"chapitre {num}", f"chap {num}"))
                i += 1
                continue
            if tok == "physique":
                token_groups.append(("physique", "phys"))
            elif tok == "mathematiques" or tok == "maths":
                token_groups.append(("math", "maths", "mathematique"))
            elif tok == "informatique":
                token_groups.append(("info", "informatique"))
            elif tok == "chimie":
                token_groups.append(("chimie", "chim"))
            else:
                token_groups.append((tok,))
            i += 1

        def _matches_all_groups(rel_text: str) -> bool:
            return bool(token_groups) and all(any(alt in rel_text for alt in grp) for grp in token_groups)

        def _group_coverage(rel_text: str) -> float:
            if not token_groups:
                return 0.0
            hits = sum(1 for grp in token_groups if any(alt in rel_text for alt in grp))
            return hits / float(len(token_groups))

        folder_path: Path | None = None
        if folder:
            folder_path = self.resolve_folder_path(folder)
            if folder_path is None:
                return {
                    "ok": False,
                    "error": f"Dossier filtre introuvable : '{folder}'.",
                    "results": [],
                }
        folder_prefix = str(folder_path).lower() if folder_path else None

        candidates: list[IndexedEntry] = []
        seen_paths: set[str] = set()

        # Layer 1: Voidtools Everything CLI (full-disk instant MFT)
        for item in self._query_everything(" ".join(tokens), file_type=file_type, folder_path=folder_path, limit=30):
            key = item.path.lower()
            if key not in seen_paths:
                seen_paths.add(key)
                candidates.append(item)

        # Layer 2: In-memory RAM index with smart synonym-group matching + partial path fallback + RapidFuzz
        with self._lock:
            snapshot = list(self._entries)

        filtered: list[IndexedEntry] = []
        fast_hits: list[IndexedEntry] = []
        partial_hits: list[tuple[float, IndexedEntry]] = []
        for item in snapshot:
            if folder_prefix and not _path_is_under(item.path.lower(), folder_prefix):
                continue
            if not self._matches_file_type(item, file_type):
                continue
            key = item.path.lower()
            if key in seen_paths:
                continue
            if norm_q in item.norm_name or _matches_all_groups(item.norm_rel):
                seen_paths.add(key)
                fast_hits.append(item)
            else:
                cov = _group_coverage(item.norm_rel)
                if len(token_groups) >= 2 and cov >= 0.65:
                    partial_hits.append((cov, item))
                else:
                    filtered.append(item)

        candidates.extend(fast_hits)
        if len(candidates) < 15 and partial_hits:
            partial_hits.sort(key=lambda pair: (-pair[0], -pair[1].mtime))
            for _cov, item in partial_hits[:20]:
                key = item.path.lower()
                if key not in seen_paths:
                    seen_paths.add(key)
                    candidates.append(item)

        if len(candidates) < 25 and filtered:
            cleaned_q = " ".join(tokens)
            min_len = max(3, int(len(cleaned_q) * 0.45))
            fuzzy_pool = [e for e in filtered if len(e.norm_name) >= min_len]
            name_list = [e.norm_name for e in fuzzy_pool]
            fuzzy_hits = process.extract(
                cleaned_q,
                name_list,
                scorer=fuzz.partial_ratio,
                score_cutoff=75.0,
                limit=40,
            )
            for _matched, _raw_score, idx in fuzzy_hits:
                item = fuzzy_pool[idx]
                key = item.path.lower()
                if key not in seen_paths:
                    seen_paths.add(key)
                    candidates.append(item)

        # Small tie-breaker boost (+4.5) for files recently opened in Windows Recent Items!
        recent_stems: set[str] = set()
        try:
            appdata = os.environ.get("APPDATA", "")
            rdir = Path(appdata) / "Microsoft" / "Windows" / "Recent" if appdata else None
            if rdir and rdir.is_dir():
                for ent in os.scandir(rdir):
                    if ent.name.lower().endswith(".lnk"):
                        recent_stems.add(ent.name[:-4].lower())
        except Exception:
            pass

        scored: list[tuple[float, IndexedEntry]] = []
        cleaned_q = " ".join(tokens)
        for item in candidates:
            score = self._score_entry(cleaned_q, tokens, item)
            if _matches_all_groups(item.norm_rel):
                score = max(score, 86.0 if not item.is_dir else 80.0)
            elif len(token_groups) >= 2:
                cov = _group_coverage(item.norm_rel)
                if cov >= 0.65:
                    score = max(score, round(60.0 + cov * 22.0, 1))
            if not item.is_dir and (item.name.lower() in recent_stems or Path(item.name).stem.lower() in recent_stems):
                score = round(min(105.0, score + 4.5), 1)
            if score >= 55.0:
                scored.append((score, item))

        scored.sort(key=lambda pair: (pair[0], pair[1].mtime), reverse=True)
        # Filter out stale cached entries that no longer exist on disk
        existing_top: list[tuple[float, IndexedEntry]] = []
        max_out = max(1, min(int(limit), 20))
        for score, entry in scored:
            if os.path.exists(entry.path):
                existing_top.append((score, entry))
                if len(existing_top) >= max_out:
                    break

        return {
            "ok": True,
            "query": query,
            "folder_filter": str(folder_path) if folder_path else None,
            "backend": "everything+index" if self._es_exe else "ram_index",
            "count": len(existing_top),
            "results": [
                {
                    "name": entry.name,
                    "path": entry.path,
                    "kind": "folder" if entry.is_dir else "file",
                    "ext": entry.ext,
                    "modified": _format_mtime(entry.mtime),
                    "score": score,
                }
                for score, entry in existing_top
            ],
        }

    def open_file_or_folder(
        self,
        query_or_path: str,
        file_type: str | None = None,
        folder: str | None = None,
        reveal_in_explorer: bool = False,
    ) -> dict[str, Any]:
        """Directly open an exact path, folder shortcut, or confident fuzzy search match."""
        # 1. Absolute / explicit path check (never accidentally match relative files in CWD when folder is set)
        expanded = Path(os.path.expandvars(query_or_path)).expanduser()
        if expanded.is_absolute() and expanded.exists():
            return self._open_path(expanded, reveal_in_explorer=reveal_in_explorer)

        # 2. Known folder shortcut check (only when no explicit parent folder filter is specified)
        if not folder and file_type in (None, "", "folder", "dossier"):
            shortcuts = self._known_folder_shortcuts()
            norm = normalize_text(query_or_path)
            if norm in shortcuts and shortcuts[norm].exists():
                return self._open_path(shortcuts[norm], reveal_in_explorer=reveal_in_explorer)

        # 3. Fuzzy search + strict ambiguity check
        search = self.search_files(query=query_or_path, file_type=file_type, folder=folder, limit=5)
        if not search.get("ok"):
            return search
        results = search.get("results", [])
        if not results:
            return {
                "ok": False,
                "error": f"Aucun fichier ou dossier trouvé pour '{query_or_path}'.",
                "results": [],
            }

        best = results[0]
        second_score = results[1]["score"] if len(results) > 1 else 0.0
        clear_winner = (
            len(results) == 1
            or (best["score"] - second_score >= 4.0)
            or (best["score"] >= 100.0 and second_score < 98.0)
        )
        if best["score"] >= 72.0 and clear_winner:
            opened = self._open_path(Path(best["path"]), reveal_in_explorer=reveal_in_explorer)
            opened["matched_name"] = best["name"]
            opened["score"] = best["score"]
            if len(results) > 1:
                opened["other_candidates"] = [r["name"] for r in results[1:4]]
            return opened

        return {
            "ok": False,
            "ambiguous": True,
            "message": (
                "Plusieurs fichiers proches correspondent ; cite brièvement les 2-3 meilleurs "
                "et demande à l'utilisateur lequel ouvrir puis rappelle open_file_or_folder avec le chemin exact."
            ),
            "candidates": results,
        }

    @staticmethod
    def _open_path(path: Path, reveal_in_explorer: bool = False) -> dict[str, Any]:
        if not path.exists():
            return {"ok": False, "error": f"Chemin introuvable : {path}", "path": str(path)}
        try:
            if reveal_in_explorer:
                subprocess.Popen(["explorer.exe", "/select,", str(path)])
                return {"ok": True, "action": "revealed_in_explorer", "path": str(path)}
            os.startfile(str(path))  # type: ignore[attr-defined]
            return {
                "ok": True,
                "action": "opened",
                "kind": "folder" if path.is_dir() else "file",
                "path": str(path),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "path": str(path)}

    def list_directory(self, path_or_shortcut: str = "desktop", limit: int = 25) -> dict[str, Any]:
        # If target is an existing .zip archive, list its internal entries cleanly instead of failing or faking an ancestor!
        raw_cand = Path(os.path.expandvars(path_or_shortcut)).expanduser() if path_or_shortcut else None
        if raw_cand and raw_cand.is_file() and raw_cand.suffix.lower() == ".zip":
            from tools.productivity import archive_action

            return archive_action("list", archive_path=str(raw_cand))

        target = self.resolve_folder_path(path_or_shortcut)
        if not target or not target.is_dir():
            return {"ok": False, "verified": False, "error": f"Dossier introuvable : '{path_or_shortcut}'."}

        items: list[tuple[bool, float, str]] = []
        try:
            with os.scandir(target) as it:
                for entry in it:
                    if entry.name.lower() in {"desktop.ini", "thumbs.db"} or entry.name.startswith("~$"):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    items.append((is_dir, mtime, entry.name + ("/" if is_dir else "")))
        except OSError as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

        items.sort(key=lambda x: (not x[0], -x[1]))
        cap = max(1, min(int(limit or 25), 50))
        return {
            "ok": True,
            "verified": True,
            "folder": str(target),
            "total": len(items),
            "items": [name for _d, _m, name in items[:cap]],
        }

    def get_recent_files(self, limit: int = 10, file_type: str | None = None) -> dict[str, Any]:
        """Return recently modified user files combined with Windows Recent Items."""
        self.ensure_ready(timeout=2.5)
        with self._lock:
            files = [e for e in self._entries if not e.is_dir and self._matches_file_type(e, file_type)]

        # Also include Windows Recent folder entries if no incompatible file_type filter excludes them
        appdata = os.environ.get("APPDATA", "")
        recent_dir = Path(appdata) / "Microsoft" / "Windows" / "Recent" if appdata else None
        if recent_dir and recent_dir.is_dir():
            try:
                for entry in os.scandir(recent_dir):
                    if not entry.name.lower().endswith(".lnk"):
                        continue
                    target_name = entry.name[:-4]
                    ext = os.path.splitext(target_name.lower())[1]
                    if not ext:
                        continue
                    fake = IndexedEntry(
                        path=entry.path,
                        name=target_name,
                        norm_name=normalize_text(target_name),
                        norm_rel=normalize_text(target_name),
                        ext=ext,
                        is_dir=False,
                        mtime=entry.stat(follow_symlinks=False).st_mtime,
                    )
                    if self._matches_file_type(fake, file_type):
                        files.append(fake)
            except OSError:
                pass

        files.sort(key=lambda e: e.mtime, reverse=True)
        seen: set[str] = set()
        top: list[dict[str, Any]] = []
        max_out = max(1, min(int(limit), 25))
        for e in files:
            key = e.name.lower()
            if key in seen or not os.path.exists(e.path):
                continue
            seen.add(key)
            top.append(
                {
                    "name": e.name,
                    "path": e.path,
                    "ext": e.ext,
                    "modified": _format_mtime(e.mtime),
                }
            )
            if len(top) >= max_out:
                break
        return {"ok": True, "count": len(top), "results": top}

    def find_and_launch_app(self, app_name: str) -> dict[str, Any]:
        """Fuzzy-find an installed Windows app (aliases, Start Menu shortcuts, PATH) and launch it."""
        norm = normalize_text(app_name)
        if not norm:
            return {"ok": False, "error": "Nom d'application vide."}

        # 1. Instant built-in Windows aliases (verified via PATH/URI — never fake success!)
        if norm in BUILTIN_APP_ALIASES:
            cmd = BUILTIN_APP_ALIASES[norm]
            if cmd.endswith(":"):
                try:
                    os.startfile(cmd)  # type: ignore[attr-defined]
                    return {"ok": True, "launched": cmd, "matched": norm}
                except Exception as exc:
                    return {"ok": False, "error": str(exc), "matched": norm}
            resolved_exe = shutil.which(cmd)
            if resolved_exe:
                try:
                    subprocess.Popen([resolved_exe])
                    return {"ok": True, "launched": resolved_exe, "matched": norm}
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}

        # 2. Fuzzy search Start Menu & Desktop shortcuts (favor exact / tighter matches)
        self.ensure_ready(timeout=2.5)
        with self._lock:
            apps = list(self._apps)

        best: tuple[float, IndexedEntry] | None = None
        for app in apps:
            if norm == app.norm_name:
                score = 100.0
            elif norm in app.norm_name:
                coverage = len(norm) / max(len(app.norm_name), 1)
                score = 91.0 + min(7.0, coverage * 7.0)
            else:
                score = max(
                    fuzz.WRatio(norm, app.norm_name) * 0.90,
                    fuzz.token_set_ratio(norm, app.norm_name) * 0.88,
                )
            if best is None or score > best[0]:
                best = (score, app)

        if best and best[0] >= 68.0 and os.path.exists(best[1].path):
            chosen = best[1]
            try:
                os.startfile(chosen.path)  # type: ignore[attr-defined]
                return {
                    "ok": True,
                    "launched": chosen.name,
                    "path": chosen.path,
                    "score": round(best[0], 1),
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc), "path": chosen.path}

        # 3. Direct executable on PATH (strictly verified — no shell=True false positives!)
        exe = shutil.which(app_name) or shutil.which(f"{app_name}.exe")
        if exe:
            try:
                subprocess.Popen([exe])
                return {"ok": True, "launched": exe}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        # 4. Registered App Path / URI via os.startfile
        try:
            os.startfile(app_name)  # type: ignore[attr-defined]
            return {"ok": True, "launched": app_name}
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Application '{app_name}' introuvable ({exc}).",
            }

    @staticmethod
    def web_search(query: str, site: str | None = None) -> dict[str, Any]:
        encoded = urllib.parse.quote_plus(query.strip())
        site_key = normalize_text(site or "google")
        template = SEARCH_SITES.get(site_key, SEARCH_SITES["google"])
        url = template.format(q=encoded)
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return {"ok": True, "site": site_key, "url": url}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": url}
