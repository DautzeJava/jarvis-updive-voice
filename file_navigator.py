"""Ultra-fast Windows file, folder, and application navigator for Jarvis.

Combines three complementary search layers for sub-50ms voice navigation:
1. Voidtools Everything CLI ('es.exe') when installed — full-disk NTFS MFT search in < 20 ms.
2. Persistent in-RAM + disk-cached index of user directories (Desktop, Documents, Downloads,
   Pictures, Videos, Music, OneDrive), Start Menu shortcuts, and Windows Recent Items,
   crawled asynchronously with C-level os.scandir and refreshed in the background.
3. Accent-insensitive, punctuation-tolerant fuzzy ranking powered by RapidFuzz so natural
   spoken French/English queries (e.g. "cours d'algebre", "pdf chimie", "opera") resolve
   reliably without fragile Explorer clicking.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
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
    "code": {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".cpp", ".h", ".cs", ".rs", ".go", ".html", ".css", ".json", ".yaml", ".yml"},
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
        max_entries: int = 35000,
        refresh_interval: float = 180.0,
    ) -> None:
        self.max_depth = max_depth
        self.max_entries = max_entries
        self.refresh_interval = refresh_interval

        self._lock = threading.RLock()
        self._entries: list[IndexedEntry] = []
        self._apps: list[IndexedEntry] = []
        self._last_indexed: float = 0.0
        self._ready = threading.Event()
        self._es_exe: str | None = self._detect_everything_cli()
        self._cache_path = (
            Path(os.environ.get("LOCALAPPDATA", Path.home()))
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
        """Check if Voidtools Everything CLI (es.exe) is installed and reachable."""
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
        shortcuts: dict[str, Path] = {
            "home": home,
            "maison": home,
            "utilisateur": home,
            "desktop": home / "Desktop",
            "bureau": home / "Desktop",
            "documents": home / "Documents",
            "docs": home / "Documents",
            "downloads": home / "Downloads",
            "telechargements": home / "Downloads",
            "pictures": home / "Pictures",
            "images": home / "Pictures",
            "photos": home / "Pictures",
            "videos": home / "Videos",
            "music": home / "Music",
            "musique": home / "Music",
            "recent": Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Recent",
            "recents": Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Recent",
        }
        # Support OneDrive redirected folders if they exist
        onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
        if onedrive and Path(onedrive).is_dir():
            od = Path(onedrive)
            shortcuts["onedrive"] = od
            for key, sub in (("desktop", "Desktop"), ("bureau", "Desktop"), ("documents", "Documents"), ("pictures", "Pictures")):
                cand = od / sub
                if cand.is_dir() and not shortcuts[key].is_dir():
                    shortcuts[key] = cand

        # Auto-register top-level folders on Desktop as instant shortcuts (e.g. "uv" -> Desktop\UV)
        desktop = shortcuts["desktop"]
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
            home / "Desktop",
            home / "Documents",
            home / "Downloads",
            home / "Pictures",
            home / "Videos",
            home / "Music",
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

    def _app_search_roots(self) -> list[Path]:
        candidates = [
            Path(os.environ.get("ProgramData", r"C:\ProgramData"))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs",
            Path(os.environ.get("APPDATA", ""))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs",
            Path.home() / "Desktop",
            Path(r"C:\Users\Public\Desktop"),
        ]
        return [p for p in candidates if p.is_dir()]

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
                    is_app=bool(e.get("a", False)),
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
            self._cache_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass

    def _scan_dir_tree(
        self,
        root: Path,
        out: list[IndexedEntry],
        max_depth: int,
        limit: int,
        only_apps: bool = False,
    ) -> None:
        stack: list[tuple[Path, int]] = [(root, 0)]
        root_str = str(root)
        while stack and len(out) < limit:
            current, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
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
                            if depth < max_depth:
                                stack.append((Path(entry.path), depth + 1))
                        else:
                            ext = os.path.splitext(lower_name)[1]
                            if only_apps and ext not in {".lnk", ".url", ".appref-ms", ".exe"}:
                                continue
                            if lower_name in {"desktop.ini", "thumbs.db"} or lower_name.startswith("~$"):
                                continue
                            try:
                                mtime = entry.stat(follow_symlinks=False).st_mtime
                            except OSError:
                                mtime = 0.0
                            stem = os.path.splitext(name)[0] if only_apps else name
                            rel = entry.path[len(root_str) :].lstrip("\\/")
                            out.append(
                                IndexedEntry(
                                    path=entry.path,
                                    name=stem if only_apps else name,
                                    norm_name=normalize_text(stem),
                                    norm_rel=normalize_text(rel),
                                    ext=ext,
                                    is_dir=False,
                                    mtime=mtime,
                                    is_app=only_apps,
                                )
                            )
            except OSError:
                continue

    def rebuild_index(self) -> dict[str, Any]:
        """Synchronously rebuild the in-memory file & app index."""
        t0 = time.monotonic()
        entries: list[IndexedEntry] = []
        apps: list[IndexedEntry] = []

        for root in self._user_search_roots():
            self._scan_dir_tree(root, entries, self.max_depth, self.max_entries, only_apps=False)

        for app_root in self._app_search_roots():
            self._scan_dir_tree(app_root, apps, max_depth=4, limit=2500, only_apps=True)

        # Deduplicate apps by normalized name (keep first)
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
        shortcuts = self._known_folder_shortcuts()
        norm = normalize_text(folder)
        if norm in shortcuts and shortcuts[norm].is_dir():
            return shortcuts[norm]
        # Fuzzy match against known folder shortcuts + indexed directories
        best_shortcut: tuple[float, Path] | None = None
        for key, path in shortcuts.items():
            if not path.is_dir():
                continue
            score = fuzz.WRatio(norm, key)
            if score >= 80 and (best_shortcut is None or score > best_shortcut[0]):
                best_shortcut = (score, path)
        if best_shortcut:
            return best_shortcut[1]

        self.ensure_ready(timeout=2.0)
        with self._lock:
            dirs = [e for e in self._entries if e.is_dir]
        best_dir: tuple[float, Path] | None = None
        for d in dirs:
            score = fuzz.WRatio(norm, d.norm_name)
            if score >= 82 and (best_dir is None or score > best_dir[0]):
                best_dir = (score, Path(d.path))
        return best_dir[1] if best_dir else None

    def _query_everything(
        self, query: str, file_type: str | None = None, folder_path: Path | None = None, limit: int = 25
    ) -> list[IndexedEntry]:
        if not self._es_exe:
            return []
        terms = [query]
        if folder_path:
            terms.append(f'path:"{folder_path}"')
        if file_type:
            ft = file_type.lower().lstrip(".")
            if ft in {"folder", "dossier", "dir", "directory"}:
                terms.append("folder:")
            elif ft in FILE_TYPE_GROUPS:
                exts = ";".join(e.lstrip(".") for e in FILE_TYPE_GROUPS[ft])
                terms.append(f"ext:{exts}")
            else:
                terms.append(f"ext:{ft}")

        cmd = [self._es_exe, "-n", str(limit), "-sort-date-modified-descending", *terms]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.5,
                check=False,
            )
            if proc.returncode != 0:
                return []
            results: list[IndexedEntry] = []
            for line in proc.stdout.splitlines():
                p = line.strip()
                if not p:
                    continue
                path_obj = Path(p)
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

        # Prioritize direct filename / folder-name hits clearly above parent-path-only hits
        if norm_query == name:
            base = 100.0
        elif norm_query in name:
            # Prefer tighter matches where the query covers more of the filename
            coverage = len(norm_query) / max(len(name), 1)
            base = 90.0 + min(7.0, coverage * 7.0)
        elif tokens and all(tok in name for tok in tokens):
            base = 89.0
        else:
            name_score = max(
                fuzz.token_set_ratio(norm_query, name) * 0.88,
                fuzz.WRatio(norm_query, name) * 0.86,
            )
            # Prevent tiny 1-3 character names (e.g. 're', 'gb') from scoring high via partial_ratio
            if len(name) < max(3, int(len(norm_query) * 0.55)):
                name_score = fuzz.ratio(norm_query, name) * 0.85
            rel_score = 0.0
            if tokens and all(tok in rel for tok in tokens):
                rel_score = 74.0
            elif norm_query in rel:
                rel_score = 72.0
            base = max(name_score, rel_score)

        # Mild recency boost (last 14 days -> up to +3 points)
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
            return {"ok": False, "error": "Empty search query", "results": []}

        tokens = [t for t in norm_q.split() if len(t) >= 2]
        folder_path = self.resolve_folder_path(folder) if folder else None
        folder_prefix = str(folder_path).lower() if folder_path else None

        candidates: list[IndexedEntry] = []
        seen_paths: set[str] = set()

        # Layer 1: Voidtools Everything CLI (full-disk instant MFT)
        for item in self._query_everything(query, file_type=file_type, folder_path=folder_path, limit=30):
            key = item.path.lower()
            if key not in seen_paths:
                seen_paths.add(key)
                candidates.append(item)

        # Layer 2: In-memory RAM index with ultra-fast token/C++ RapidFuzz pre-filter
        with self._lock:
            snapshot = list(self._entries)

        filtered: list[IndexedEntry] = []
        fast_hits: list[IndexedEntry] = []
        for item in snapshot:
            if folder_prefix and not item.path.lower().startswith(folder_prefix):
                continue
            if not self._matches_file_type(item, file_type):
                continue
            key = item.path.lower()
            if key in seen_paths:
                continue
            if norm_q in item.norm_name or (tokens and all(t in item.norm_rel for t in tokens)):
                seen_paths.add(key)
                fast_hits.append(item)
            else:
                filtered.append(item)

        candidates.extend(fast_hits)

        # Use C++ RapidFuzz batch extraction only if we need typo-tolerant fallback candidates
        if len(candidates) < 25 and filtered:
            min_len = max(3, int(len(norm_q) * 0.55))
            fuzzy_pool = [e for e in filtered if len(e.norm_name) >= min_len]
            name_list = [e.norm_name for e in fuzzy_pool]
            fuzzy_hits = process.extract(
                norm_q,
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

        scored: list[tuple[float, IndexedEntry]] = []
        for item in candidates:
            score = self._score_entry(norm_q, tokens, item)
            if score >= 55.0:
                scored.append((score, item))

        scored.sort(key=lambda pair: (pair[0], pair[1].mtime), reverse=True)
        top = scored[: max(1, min(int(limit), 20))]

        return {
            "ok": True,
            "query": query,
            "folder_filter": str(folder_path) if folder_path else None,
            "backend": "everything+index" if self._es_exe else "ram_index",
            "count": len(top),
            "results": [
                {
                    "name": entry.name,
                    "path": entry.path,
                    "kind": "folder" if entry.is_dir else "file",
                    "ext": entry.ext,
                    "modified": _format_mtime(entry.mtime),
                    "score": score,
                }
                for score, entry in top
            ],
        }

    def open_file_or_folder(
        self,
        query_or_path: str,
        file_type: str | None = None,
        folder: str | None = None,
        reveal_in_explorer: bool = False,
    ) -> dict[str, Any]:
        """Directly open an exact path, folder shortcut, or best fuzzy search match."""
        # 1. Exact path check
        direct = Path(os.path.expandvars(query_or_path)).expanduser()
        if direct.exists():
            return self._open_path(direct, reveal_in_explorer=reveal_in_explorer)

        # 2. Known folder shortcut check (e.g. "bureau", "downloads", "uv")
        if file_type in (None, "", "folder", "dossier"):
            shortcuts = self._known_folder_shortcuts()
            norm = normalize_text(query_or_path)
            if norm in shortcuts and shortcuts[norm].exists():
                return self._open_path(shortcuts[norm], reveal_in_explorer=reveal_in_explorer)

        # 3. Fuzzy search + smart auto-open
        search = self.search_files(query=query_or_path, file_type=file_type, folder=folder, limit=5)
        results = search.get("results", [])
        if not results:
            return {
                "ok": False,
                "error": f"Aucun fichier ou dossier trouvé pour '{query_or_path}'.",
                "results": [],
            }

        best = results[0]
        second_score = results[1]["score"] if len(results) > 1 else 0.0
        # Open immediately if top match is clearly confident or significantly ahead of #2
        if best["score"] >= 72.0 and (len(results) == 1 or best["score"] - second_score >= 4.0 or best["score"] >= 90.0):
            opened = self._open_path(Path(best["path"]), reveal_in_explorer=reveal_in_explorer)
            opened["matched_name"] = best["name"]
            opened["score"] = best["score"]
            if len(results) > 1:
                opened["other_candidates"] = [r["name"] for r in results[1:4]]
            return opened

        # Ambiguous: return candidates so Jarvis can ask the user which one to open
        return {
            "ok": False,
            "ambiguous": True,
            "message": "Plusieurs fichiers correspondent ; demande à l'utilisateur lequel ouvrir puis rappelle open_file_or_folder avec le chemin exact.",
            "candidates": results,
        }

    @staticmethod
    def _open_path(path: Path, reveal_in_explorer: bool = False) -> dict[str, Any]:
        try:
            if reveal_in_explorer and path.is_file():
                subprocess.Popen(["explorer.exe", f"/select,{path}"])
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

    def list_directory(self, path_or_shortcut: str = "desktop", limit: int = 30) -> dict[str, Any]:
        """List folders and files inside a directory or shortcut name (sorted by folders + recency)."""
        target = self.resolve_folder_path(path_or_shortcut)
        if not target or not target.is_dir():
            return {"ok": False, "error": f"Dossier introuvable : '{path_or_shortcut}'."}

        items: list[dict[str, Any]] = []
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
                    items.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            "kind": "folder" if is_dir else "file",
                            "modified": _format_mtime(mtime),
                            "_mtime": mtime,
                            "_is_dir": is_dir,
                        }
                    )
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

        items.sort(key=lambda x: (not x["_is_dir"], -x["_mtime"]))
        trimmed = [
            {k: v for k, v in item.items() if not k.startswith("_")}
            for item in items[: max(1, min(int(limit), 60))]
        ]
        return {
            "ok": True,
            "folder": str(target),
            "total": len(items),
            "items": trimmed,
        }

    def get_recent_files(self, limit: int = 10, file_type: str | None = None) -> dict[str, Any]:
        """Return recently modified files across user folders and Windows Recent Items."""
        self.ensure_ready(timeout=2.5)
        with self._lock:
            files = [e for e in self._entries if not e.is_dir and self._matches_file_type(e, file_type)]

        files.sort(key=lambda e: e.mtime, reverse=True)
        top = files[: max(1, min(int(limit), 25))]
        return {
            "ok": True,
            "count": len(top),
            "results": [
                {
                    "name": e.name,
                    "path": e.path,
                    "ext": e.ext,
                    "modified": _format_mtime(e.mtime),
                }
                for e in top
            ],
        }

    def find_and_launch_app(self, app_name: str) -> dict[str, Any]:
        """Fuzzy-find an installed Windows application (Start Menu, aliases, PATH) and launch it."""
        norm = normalize_text(app_name)
        if not norm:
            return {"ok": False, "error": "Empty application name."}

        # 1. Instant built-in Windows aliases
        if norm in BUILTIN_APP_ALIASES:
            cmd = BUILTIN_APP_ALIASES[norm]
            try:
                os.startfile(cmd)  # type: ignore[attr-defined]
                return {"ok": True, "launched": cmd, "matched": norm}
            except Exception:
                subprocess.Popen(cmd, shell=True)
                return {"ok": True, "launched": cmd, "matched": norm}

        # 2. Fuzzy search Start Menu & Desktop shortcuts
        self.ensure_ready(timeout=2.5)
        with self._lock:
            apps = list(self._apps)

        best: tuple[float, IndexedEntry] | None = None
        for app in apps:
            score = max(
                fuzz.WRatio(norm, app.norm_name),
                fuzz.token_set_ratio(norm, app.norm_name) * 0.96,
            )
            if norm in app.norm_name:
                score = max(score, 94.0)
            if best is None or score > best[0]:
                best = (score, app)

        if best and best[0] >= 65.0:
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

        # 3. Direct executable / PATH fallback
        exe = shutil.which(app_name) or shutil.which(f"{app_name}.exe")
        if exe:
            subprocess.Popen([exe])
            return {"ok": True, "launched": exe}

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
        """Open a fast web search directly in the default browser."""
        encoded = urllib.parse.quote_plus(query.strip())
        site_key = normalize_text(site or "google")
        template = SEARCH_SITES.get(site_key, SEARCH_SITES["google"])
        url = template.format(q=encoded)
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return {"ok": True, "site": site_key, "url": url}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": url}
