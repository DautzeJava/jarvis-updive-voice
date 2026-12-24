"""Zero-bloat Persistent Local Memory Store (SQLite FTS5 BM25 + RapidFuzz).

Persists user facts, preferences, folder/course aliases (e.g. "mon cours de physique" ->
"~/Desktop/UV/PHYS-H-1001"), URLs, and past corrections across Jarvis restarts in
%LOCALAPPDATA%\\Jarvis\\memory.db (<3ms queries, 0 cloud cost, French accent-insensitive).
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator
import unicodedata

from rapidfuzz import fuzz

_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None
_DB_PATH_USED: str = ""

VALID_CATEGORIES = ("alias", "preference", "fact", "correction")


def _norm(text: str) -> str:
    d = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in d if not unicodedata.combining(ch))
    return " ".join(s.lower().strip().split())


def get_memory_db_path(custom_path: str | None = None) -> Path:
    if custom_path:
        return Path(custom_path).expanduser()
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return base / "Jarvis" / "memory.db"


def close_connection() -> None:
    """Cleanly close the cached SQLite connection (useful for shutdown and temp test DBs)."""
    global _CONN, _DB_PATH_USED
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
            _CONN = None
            _DB_PATH_USED = ""


def _get_conn(custom_path: str | None = None) -> sqlite3.Connection:
    global _CONN, _DB_PATH_USED
    target = str(get_memory_db_path(custom_path))
    if _CONN is not None and _DB_PATH_USED == target:
        return _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            pass
        _CONN = None
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=3000;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            norm_key TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(category, norm_key)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
            key, value, category,
            content='memories',
            content_rowid='id',
            tokenize="unicode61 remove_diacritics 2"
        );
        CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, key, value, category)
            VALUES (new.id, new.key, new.value, new.category);
        END;
        CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, key, value, category)
            VALUES ('delete', old.id, old.key, old.value, old.category);
        END;
        CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, key, value, category)
            VALUES ('delete', old.id, old.key, old.value, old.category);
            INSERT INTO memories_fts(rowid, key, value, category)
            VALUES (new.id, new.key, new.value, new.category);
        END;
        """
    )
    conn.commit()
    _CONN = conn
    _DB_PATH_USED = target
    return conn


@contextmanager
def shared_db(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Thread-safe shared SQLite WAL connection reused by tools/butler.py."""
    with _LOCK:
        yield _get_conn(db_path)


def _fts_quote_query(query: str) -> str:
    """Safely quote tokens so hyphens like 'PHYS-H-1001' are never parsed as FTS5 NOT operators."""
    tokens = re.findall(r"[\w]+", _norm(query))
    clean = [t for t in tokens if len(t) >= 2 or t.isdigit()]
    if not clean:
        return ""
    return " OR ".join(f'"{t}"*' for t in clean[:10])


def save_memory(
    key: str,
    value: str,
    category: str = "fact",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Upsert a persistent memory item (alias, preference, fact, or correction)."""
    k = (key or "").strip()
    v = (value or "").strip()
    if not k or not v:
        return {"ok": False, "verified": False, "error": "Les champs 'key' et 'value' sont requis."}
    cat = (category or "fact").strip().lower()
    if cat not in VALID_CATEGORIES:
        cat = "fact"
    nk = _norm(k)
    now = time.time()
    with _LOCK:
        conn = _get_conn(db_path)
        conn.execute(
            """
            INSERT INTO memories(category, key, value, norm_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(category, norm_key) DO UPDATE SET
                key=excluded.key,
                value=excluded.value,
                updated_at=excluded.updated_at
            """,
            (cat, k[:120], v[:400], nk, now, now),
        )
        conn.commit()
    return {"ok": True, "verified": True, "action": "save", "category": cat, "key": k[:120], "value": v[:400]}


def search_memory(
    query: str,
    category: str | None = None,
    limit: int = 8,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Hybrid FTS5 BM25 + RapidFuzz search over persistent memories (<3ms)."""
    q = (query or "").strip()
    if not q:
        return list_memories(category=category, limit=limit, db_path=db_path)
    cat = (category or "").strip().lower() if category else None
    lim = max(1, min(int(limit or 8), 25))
    fts_q = _fts_quote_query(q)
    hits: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    with _LOCK:
        conn = _get_conn(db_path)
        if fts_q:
            try:
                sql = (
                    "SELECT m.id, m.category, m.key, m.value "
                    "FROM memories_fts f JOIN memories m ON m.id = f.rowid "
                    "WHERE memories_fts MATCH ? "
                )
                params: list[Any] = [fts_q]
                if cat in VALID_CATEGORIES:
                    sql += "AND m.category = ? "
                    params.append(cat)
                sql += "ORDER BY bm25(memories_fts) LIMIT ?"
                params.append(lim)
                for row in conn.execute(sql, params).fetchall():
                    seen_ids.add(int(row["id"]))
                    hits.append(
                        {"id": int(row["id"]), "category": row["category"], "key": row["key"], "value": row["value"]}
                    )
            except sqlite3.Error:
                pass

        # RapidFuzz fallback for typos / short French phrases
        if len(hits) < lim:
            nq = _norm(q)
            sql_all = "SELECT id, category, key, value, norm_key FROM memories"
            params_all: list[Any] = []
            if cat in VALID_CATEGORIES:
                sql_all += " WHERE category = ?"
                params_all.append(cat)
            rows = conn.execute(sql_all, params_all).fetchall()
            scored: list[tuple[float, dict[str, Any]]] = []
            for row in rows:
                rid = int(row["id"])
                if rid in seen_ids:
                    continue
                sc = max(
                    fuzz.partial_ratio(nq, row["norm_key"]),
                    fuzz.token_set_ratio(nq, _norm(f"{row['key']} {row['value']}")),
                )
                if sc >= 72.0:
                    scored.append(
                        (sc, {"id": rid, "category": row["category"], "key": row["key"], "value": row["value"]})
                    )
            scored.sort(key=lambda p: p[0], reverse=True)
            for _sc, item in scored[: lim - len(hits)]:
                hits.append(item)

    return {"ok": True, "verified": True, "action": "search", "count": len(hits), "memories": hits}


def list_memories(
    category: str | None = None,
    limit: int = 15,
    db_path: str | None = None,
) -> dict[str, Any]:
    cat = (category or "").strip().lower() if category else None
    lim = max(1, min(int(limit or 15), 40))
    with _LOCK:
        conn = _get_conn(db_path)
        if cat in VALID_CATEGORIES:
            rows = conn.execute(
                "SELECT id, category, key, value FROM memories WHERE category = ? ORDER BY updated_at DESC LIMIT ?",
                (cat, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, category, key, value FROM memories ORDER BY updated_at DESC LIMIT ?",
                (lim,),
            ).fetchall()
    items = [{"id": int(r["id"]), "category": r["category"], "key": r["key"], "value": r["value"]} for r in rows]
    return {"ok": True, "verified": True, "action": "list", "count": len(items), "memories": items}


def delete_memory(key_or_query: str, db_path: str | None = None) -> dict[str, Any]:
    q = (key_or_query or "").strip()
    if not q:
        return {"ok": False, "verified": False, "error": "Précise la clé à supprimer."}
    nq = _norm(q)
    with _LOCK:
        conn = _get_conn(db_path)
        cur = conn.execute("DELETE FROM memories WHERE norm_key = ?", (nq,))
        deleted = cur.rowcount
        if deleted == 0:
            cur = conn.execute("DELETE FROM memories WHERE norm_key LIKE ?", (f"%{nq}%",))
            deleted = cur.rowcount
        conn.commit()
    return {"ok": deleted > 0, "verified": deleted > 0, "action": "delete", "deleted_count": deleted}


def resolve_alias(query: str, db_path: str | None = None) -> str | None:
    """Instant alias lookup used by FastFileNavigator (e.g. 'cours de physique' -> path)."""
    nq = _norm(query)
    if not nq:
        return None
    try:
        with _LOCK:
            conn = _get_conn(db_path)
            rows = conn.execute("SELECT norm_key, value FROM memories WHERE category = 'alias'").fetchall()
        best: tuple[float, str] | None = None
        for r in rows:
            nk = r["norm_key"]
            if nk == nq:
                return str(r["value"])
            if nk in nq or nq in nk:
                sc = 92.0
            else:
                sc = float(fuzz.token_set_ratio(nq, nk))
            if sc >= 86.0 and (best is None or sc > best[0]):
                best = (sc, str(r["value"]))
        return best[1] if best else None
    except Exception:
        return None


def get_prompt_summary(max_items: int = 8, max_chars: int = 420, db_path: str | None = None) -> str:
    """Compact memory snippet (<110 tokens) injected into Jarvis's system instruction at wake."""
    try:
        res = list_memories(limit=max_items, db_path=db_path)
        items = res.get("memories") or []
        if not items:
            return ""
        parts = [f"[{it['category']}] {it['key']}: {it['value']}" for it in items]
        joined = " | ".join(parts)
        return joined[:max_chars]
    except Exception:
        return ""


def memory_action(
    action: str = "list",
    key: str | None = None,
    value: str | None = None,
    category: str = "fact",
    query: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Unified tool dispatcher for persistent local memory."""
    act = (action or "list").strip().lower()
    if act == "save":
        return save_memory(key=key or query or "", value=value or "", category=category)
    if act == "search":
        return search_memory(query=query or key or "", category=category if category in VALID_CATEGORIES else None, limit=limit)
    if act == "list":
        return list_memories(category=category if category in VALID_CATEGORIES else None, limit=limit)
    if act == "delete":
        return delete_memory(key_or_query=key or query or "")
    return {"ok": False, "verified": False, "error": f"Action mémoire inconnue : '{act}'"}
