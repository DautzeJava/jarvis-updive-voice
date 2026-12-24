"""Central Tool Result Compactor & Token Budgeter (<= ~450 tokens per tool response)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_HOME_PREFIX = str(Path.home())

_DROP_RESULT_KEYS = frozenset({
    "tool",
    "domain",
    "elapsed_ms",
    "perplexity_key_configured",
    "device",
    "sources",
})

_LONG_TEXT_LIMITS = {
    "markdown": 1500,
    "text": 1600,
    "answer": 1400,
    "clipboard_text": 1000,
    "copied_text": 1000,
}


def shorten_home(val: Any) -> Any:
    if isinstance(val, str) and _HOME_PREFIX and val.startswith(_HOME_PREFIX):
        return "~" + val[len(_HOME_PREFIX):]
    return val


def compact_result(raw: dict[str, Any], max_json_chars: int = 1800) -> dict[str, Any]:
    """Strip noise and cap verbose tool JSON outputs while preserving all ground-truth verification fields."""
    out: dict[str, Any] = {}
    is_ambiguous = bool(raw.get("ambiguous"))
    for k, v in raw.items():
        if k in _DROP_RESULT_KEYS:
            continue
        if v is None or v == [] or v == "":
            continue
        if k == "score" and not is_ambiguous:
            continue
        if k == "active_window" and isinstance(v, dict):
            t = str(v.get("title") or "")[:55]
            p = str(v.get("process") or "")
            out[k] = f"{t} ({p})" if p else t
            continue
        if k in _LONG_TEXT_LIMITS and isinstance(v, str):
            lim = _LONG_TEXT_LIMITS[k]
            out[k] = v[:lim] + ("…" if len(v) > lim else "")
            continue
        if isinstance(v, str):
            out[k] = shorten_home(v)
        elif isinstance(v, list):
            capped = []
            for item in v[:20]:
                if isinstance(item, dict):
                    clean_item = {
                        ik: shorten_home(iv)
                        for ik, iv in item.items()
                        if iv is not None and iv != "" and ik not in ("score", "modified", "rect")
                    }
                    capped.append(clean_item)
                else:
                    capped.append(shorten_home(item))
            out[k] = capped
        else:
            out[k] = v

    # Progressive list tail trimming if serialized payload still exceeds token budget
    try:
        encoded = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > max_json_chars:
            for list_key in (
                "controls",
                "windows",
                "open_windows",
                "browser_tabs",
                "results",
                "items",
                "lines",
                "matches",
                "links",
                "citations",
                "memories",
                "notifications",
                "tasks",
                "reminders",
                "scenes",
                "local_hits",
            ):
                val = out.get(list_key)
                if isinstance(val, list) and len(val) > 5:
                    while (
                        len(val) > 5
                        and len(json.dumps(out, ensure_ascii=False, separators=(",", ":"))) > max_json_chars
                    ):
                        val.pop()
                    out["truncated"] = True
    except Exception:
        pass
    return out
