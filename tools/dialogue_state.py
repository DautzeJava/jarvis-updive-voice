"""Rolling Short-Term Working Memory & Dialogue State Tracker (DST) for Jarvis.

Eliminates contextual amnesia across turns, Gemini Live sliding-window compressions,
reconnects, short standby pauses (<=45 min), and stateless sub-model calls (Helium/Flash-Lite).

Zero extra LLM calls (<0.5 ms pure Python + SQLite kv_cache persistence):
- Tracks the last 8 (user, jarvis, tools) turns cleanly.
- Extracts & preserves active topic/subject (e.g. 'cours de physique électrostatique'),
  active mode (e.g. 'quiz QCM'), active document/course, and last HUD card shown.
- Detects French elliptical follow-ups ('une autre', 'encore', 'la suivante', 'continue',
  'et le quiz ?', 'repars sur mon cours') and catches amnesia when Jarvis forgets the topic.
- Formats a compact <=140-token memory anchor injected on wake, after server compression
  drops, and into `deep_think_and_research` / `swarm_research` calls.
"""

from __future__ import annotations

from collections import deque
import json
import re
import threading
import time
from typing import Any

from tools.memory_store import shared_db

_STATE_TTL_SECONDS = 45 * 60  # Keep working memory across short standby pauses (45 min)

ELLIPTICAL_FOLLOWUP_RE = re.compile(
    r"^\s*(?:"
    r"(?:donne[- ]moi |fais[- ]moi |mets[- ]moi |pose[- ]moi |encore )?(?:une autre|un autre|la suivante|le suivant|suivante?|autre question|nouvelle question|encore(?: une)?)"
    r"|continue(?:z)?|poursuis|et (?:le |la )?(?:quiz|qcm|suite|question)"
    r"|comme avant|pareil|la même chose|repars sur (?:mon cours|ça|le même)"
    r"|explique(?:[- ]moi)? (?:mieux|plus|ça|davantage)|détaille|approfondis"
    r")\b",
    flags=re.IGNORECASE,
)

AMNESIA_ASK_SUBJECT_RE = re.compile(
    r"(?:quel sujet|sur quel (?:sujet|thème|domaine|cours)|souhaitez[- ]vous explorer un sujet|de quel (?:sujet|cours) parlez[- ]vous|précise(?:z|r)? le sujet)",
    flags=re.IGNORECASE,
)

QUIZ_INTENT_RE = re.compile(r"\b(quiz|quizz|qcm|question(?:naire)?|interro(?:ge)?|teste[- ]moi)\b", flags=re.IGNORECASE)

TOPIC_EXTRACT_RES = [
    re.compile(
        r"\b(?:sur|à propos de|concernant|rapport avec)\s+(?:mon cours d[e']\s*|le cours d[e']\s*|la |le |l'|les )?([a-zà-ÿ0-9][a-zà-ÿ0-9\s'’\-]{3,48})",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:quiz|quizz|qcm|cours)\s+(?:de |d'|en |sur )([a-zà-ÿ0-9][a-zà-ÿ0-9\s'’\-]{3,44})",
        flags=re.IGNORECASE,
    ),
]

_STOP_TOPIC_TAIL = re.compile(
    r"\b(?:s[' ]?il te pla[îi]t|stp|merci|c[' ]?est possible|là|pour moi|à l[' ]?écran|directement)\b.*$",
    flags=re.IGNORECASE,
)

_GENERIC_TOPICS = frozenset({
    "ça", "cela", "mon cours", "le cours", "ce document", "le document", "un sujet",
    "autre chose", "une question", "ce truc", "quelque chose", "la page",
})


def _clean_topic(raw: str) -> str:
    s = _STOP_TOPIC_TAIL.sub("", (raw or "").strip())
    s = re.sub(r"[\.\?\!,;:]+$", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) < 4 or s.lower() in _GENERIC_TOPICS:
        return ""
    return s[:56]


class DialogueStateTracker:
    """Thread-safe short-term working memory & Dialogue State Tracker persisted in SQLite kv_cache."""

    def __init__(self, *, max_turns: int = 8, db_path: str | None = None) -> None:
        self._lock = threading.Lock()
        self._max_turns = max(4, int(max_turns))
        self._db_path = db_path
        self._turns: deque[dict[str, Any]] = deque(maxlen=self._max_turns)
        self.active_topic: str = ""
        self.active_mode: str = ""  # e.g. "quiz", "study", "research", ""
        self.active_document: str = ""
        self.last_hud_title: str = ""
        self.quiz_questions_asked: list[str] = []
        self.updated_at: float = 0.0
        self._load_persisted()

    def _ensure_kv_table(self, conn: Any) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS kv_cache ("
            "k TEXT PRIMARY KEY, value_json TEXT NOT NULL, expires_at REAL NOT NULL)"
        )

    def _load_persisted(self) -> None:
        try:
            with shared_db(self._db_path) as conn:
                self._ensure_kv_table(conn)
                row = conn.execute(
                    "SELECT value_json, expires_at FROM kv_cache WHERE k = 'dialogue_state_v1'"
                ).fetchone()
                if row is None or float(row["expires_at"]) < time.time():
                    return
                data = json.loads(row["value_json"])
                if not isinstance(data, dict):
                    return
                self.active_topic = str(data.get("active_topic") or "")
                self.active_mode = str(data.get("active_mode") or "")
                self.active_document = str(data.get("active_document") or "")
                self.last_hud_title = str(data.get("last_hud_title") or "")
                self.quiz_questions_asked = list(data.get("quiz_questions_asked") or [])[-6:]
                self.updated_at = float(data.get("updated_at") or 0.0)
                for t in list(data.get("turns") or [])[-self._max_turns :]:
                    if isinstance(t, dict):
                        self._turns.append(t)
        except Exception:
            pass

    def _save_persisted(self) -> None:
        try:
            payload = {
                "active_topic": self.active_topic,
                "active_mode": self.active_mode,
                "active_document": self.active_document,
                "last_hud_title": self.last_hud_title,
                "quiz_questions_asked": self.quiz_questions_asked[-6:],
                "updated_at": self.updated_at,
                "turns": list(self._turns),
            }
            with shared_db(self._db_path) as conn:
                self._ensure_kv_table(conn)
                conn.execute(
                    "INSERT INTO kv_cache(k, value_json, expires_at) VALUES ('dialogue_state_v1', ?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET value_json=excluded.value_json, expires_at=excluded.expires_at",
                    (json.dumps(payload, ensure_ascii=False), time.time() + _STATE_TTL_SECONDS),
                )
                conn.commit()
        except Exception:
            pass

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self.active_topic = ""
            self.active_mode = ""
            self.active_document = ""
            self.last_hud_title = ""
            self.quiz_questions_asked.clear()
            self.updated_at = 0.0
            self._save_persisted()

    def is_fresh(self, max_age_seconds: float = _STATE_TTL_SECONDS) -> bool:
        with self._lock:
            return bool(self.updated_at) and ((time.time() - self.updated_at) <= max_age_seconds)

    def record_tool_event(self, tool_name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        """Track documents opened and HUD cards displayed so working memory knows exact visual/file state."""
        if not result.get("ok"):
            return
        with self._lock:
            if tool_name == "hud_display" and str(args.get("action") or "").lower() in ("card", "web_image", "mermaid", "plot"):
                title = str(args.get("title") or "").strip()
                if title:
                    self.last_hud_title = title[:64]
                if QUIZ_INTENT_RE.search(title + " " + str(args.get("subtitle") or "")):
                    self.active_mode = "quiz"
                    body_q = str(args.get("body") or "").strip().splitlines()[0][:90] if args.get("body") else ""
                    if body_q and body_q not in self.quiz_questions_asked:
                        self.quiz_questions_asked.append(body_q)
                        self.quiz_questions_asked = self.quiz_questions_asked[-6:]
            elif tool_name in ("file_action", "document_action"):
                matched = str(result.get("matched_name") or result.get("file_name") or result.get("pdf_name") or "").strip()
                if matched:
                    self.active_document = matched[:64]

    def record_turn(
        self,
        user_text: str,
        assistant_text: str,
        *,
        tools_used: list[str] | None = None,
    ) -> None:
        """Record a completed conversational exchange and update active topic/mode slots."""
        u = " ".join((user_text or "").split()).strip()
        a = " ".join((assistant_text or "").split()).strip()
        if not u and not a:
            return
        with self._lock:
            # Extract explicit topic from user utterance (never overwrite a specific topic with an elliptical follow-up!)
            if u and not ELLIPTICAL_FOLLOWUP_RE.search(u):
                for pat in TOPIC_EXTRACT_RES:
                    m = pat.search(u)
                    if m:
                        cand = _clean_topic(m.group(1))
                        if cand:
                            self.active_topic = cand
                            break
                if QUIZ_INTENT_RE.search(u):
                    self.active_mode = "quiz"
                elif re.search(r"\b(arrête le quiz|stop le quiz|finis le quiz|autre sujet|changeons de sujet)\b", u, flags=re.IGNORECASE):
                    self.active_mode = ""

            self._turns.append(
                {
                    "u": u[:180],
                    "a": a[:200],
                    "t": list(dict.fromkeys(tools_used or []))[:4],
                }
            )
            self.updated_at = time.time()
            self._save_persisted()

    def is_elliptical_followup(self, user_text: str) -> bool:
        return bool(ELLIPTICAL_FOLLOWUP_RE.search((user_text or "").strip()))

    def check_amnesia_response(self, user_text: str, assistant_text: str) -> str | None:
        """Catch when Jarvis asks 'quel sujet ?' despite having an active topic in working memory!"""
        with self._lock:
            topic = self.active_topic
            mode = self.active_mode
        if not topic:
            return None
        if not AMNESIA_ASK_SUBJECT_RE.search(assistant_text or ""):
            return None
        if self.is_elliptical_followup(user_text) or QUIZ_INTENT_RE.search(user_text or ""):
            quiz_hint = (
                " En mode QUIZ : affiche UNE nouvelle question (différente des précédentes) sur hud_display SANS donner la réponse avant que l'utilisateur réponde !"
                if mode == "quiz"
                else ""
            )
            return (
                f"[MÉMOIRE CONTEXTUELLE] Tu viens de demander le sujet alors que le sujet actif implicite est « {topic} »"
                f"{' (mode quiz QCM)' if mode == 'quiz' else ''}. "
                f"Ne redemande PAS le sujet : enchaîne immédiatement sur « {topic} » !{quiz_hint}"
            )
        return None

    def build_prompt_context(self, *, max_turns: int = 5, max_chars: int = 620) -> str:
        """Compact <=150-token working memory block for system prompt, compression recovery & sub-models."""
        with self._lock:
            if not self._turns and not self.active_topic:
                return ""
            if self.updated_at and (time.time() - self.updated_at) > _STATE_TTL_SECONDS:
                return ""
            lines: list[str] = []
            meta: list[str] = []
            if self.active_topic:
                meta.append(f"Sujet actif : {self.active_topic}")
            if self.active_mode == "quiz":
                meta.append("Mode actif : QUIZ/QCM (NE DONNE JAMAIS LA RÉPONSE avant que l'utilisateur réponde !)")
            if self.active_document:
                meta.append(f"Document actif : {self.active_document}")
            if self.last_hud_title:
                meta.append(f"Dernier HUD : {self.last_hud_title}")
            if meta:
                lines.append(" | ".join(meta))
            for turn in list(self._turns)[-max_turns:]:
                u = turn.get("u", "")
                a = turn.get("a", "")
                if u:
                    lines.append(f"Toi: {u[:95]}")
                if a:
                    lines.append(f"Jarvis: {a[:105]}")
            out = "\n".join(lines).strip()
            return out[:max_chars]

    def build_compression_anchor(self) -> str:
        """Short silent re-injection anchor sent automatically after Gemini Live sliding-window compression."""
        ctx = self.build_prompt_context(max_turns=5, max_chars=520)
        if not ctx:
            return ""
        extra = ""
        with self._lock:
            if self.active_mode == "quiz" and self.quiz_questions_asked:
                extra = "\nQuestions déjà posées (ne pas répéter) : " + " ; ".join(q[:48] for q in self.quiz_questions_asked[-3:])
        return (
            "[RAPPEL MÉMOIRE DE TRAVAIL — ne réponds pas à ce message, conserve simplement ce contexte]\n"
            f"{ctx}{extra}"
        )


# Singleton shared across voice_mode, registry, reasoning, and guardrails
_GLOBAL_DST = DialogueStateTracker()


def get_dialogue_state() -> DialogueStateTracker:
    return _GLOBAL_DST
