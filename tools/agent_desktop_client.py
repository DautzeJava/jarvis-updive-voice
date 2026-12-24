"""Fast native Rust client for vercel-labs/agent-desktop CLI on Windows.

Provides headless accessibility-tree snapshots with qualified refs (`@<snapshot_id>:eN`)
and direct semantic actions (click, double-click, right-click, focus, type, set-value,
toggle, select, scroll) without moving the mouse cursor or stealing focus by default.
Falls back cleanly (is_available() == False) when the binary is not installed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any

_BIN_LOCK = threading.Lock()
_BIN_CACHE: tuple[float, Path | None] = (0.0, None)

_WIN_CACHE_LOCK = threading.Lock()
_WIN_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def get_binary_path(force_refresh: bool = False) -> Path | None:
    """Locate agent-desktop.exe (env override -> repo/bin -> %LOCALAPPDATA%\\Jarvis\\bin -> PATH)."""
    global _BIN_CACHE
    now = time.monotonic()
    with _BIN_LOCK:
        if not force_refresh and (now - _BIN_CACHE[0]) < 60.0 and (_BIN_CACHE[1] is not None or _BIN_CACHE[0] > 0.0):
            if _BIN_CACHE[1] is None or _BIN_CACHE[1].is_file():
                return _BIN_CACHE[1]

        candidates: list[Path] = []
        env_path = (os.environ.get("AGENT_DESKTOP_PATH") or "").strip()
        if env_path:
            candidates.append(Path(env_path).expanduser())

        repo_bin = Path(__file__).resolve().parent.parent / "bin" / "agent-desktop.exe"
        candidates.append(repo_bin)

        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Jarvis" / "bin" / "agent-desktop.exe")

        which_bin = shutil.which("agent-desktop")
        if which_bin:
            candidates.append(Path(which_bin))

        found: Path | None = None
        for cand in candidates:
            try:
                if cand.is_file():
                    found = cand.resolve()
                    break
            except OSError:
                continue

        _BIN_CACHE = (now, found)
        return found


def is_available(force_refresh: bool = False) -> bool:
    return get_binary_path(force_refresh=force_refresh) is not None


def run_command(
    args: list[str],
    *,
    stdin_text: str | None = None,
    headed: bool = False,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Execute one agent-desktop command and parse its single JSON envelope."""
    exe = get_binary_path()
    if exe is None:
        return {"ok": False, "error": {"code": "NOT_INSTALLED", "message": "agent-desktop binary not found"}}

    cmd = [str(exe)]
    if headed:
        cmd.append("--headed")
    cmd.extend(args)

    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "TIMEOUT", "message": f"agent-desktop timeout ({timeout}s)"}}
    except Exception as exc:
        return {"ok": False, "error": {"code": "SPAWN_FAILED", "message": str(exc)}}

    stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    if not stdout:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return {
            "ok": False,
            "error": {"code": "EMPTY_OUTPUT", "message": stderr[:240] or f"exit={proc.returncode}"},
        }

    # Parse last valid JSON line in case verbose diagnostics were emitted
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    return {"ok": False, "error": {"code": "INVALID_JSON", "message": stdout[:240]}}


def list_windows_cached(max_age: float = 2.0, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Fast cached list-windows (~40ms cold, <0.1ms warm)."""
    global _WIN_CACHE
    now = time.monotonic()
    with _WIN_CACHE_LOCK:
        if not force_refresh and _WIN_CACHE[1] and (now - _WIN_CACHE[0]) < max_age:
            return list(_WIN_CACHE[1])

    res = run_command(["list-windows"], timeout=2.0)
    data = res.get("data") if res.get("ok") else None
    wins = data if isinstance(data, list) else []
    with _WIN_CACHE_LOCK:
        _WIN_CACHE = (time.monotonic(), wins)
    return list(wins)


def resolve_window_id(
    hwnd: int | None = None,
    pid: int | None = None,
    title: str = "",
    process_name: str = "",
) -> str | None:
    """Map a Win32 hwnd/pid/title to agent-desktop's `w-<id>` handle."""
    if not is_available():
        return None
    wins = list_windows_cached()
    if not wins:
        wins = list_windows_cached(force_refresh=True)
    if not wins:
        return None

    # Exact Windows handle match: agent-desktop Windows IDs are `w-<hwnd>`
    if hwnd:
        expected_id = f"w-{int(hwnd)}"
        for w in wins:
            if str(w.get("id", "")) == expected_id:
                return expected_id

    tl = (title or "").strip().lower()
    pl = (process_name or "").strip().lower()

    # Exact pid + title match
    if pid:
        pid_matches = [w for w in wins if int(w.get("pid") or 0) == int(pid)]
        if len(pid_matches) == 1:
            return str(pid_matches[0]["id"])
        if tl and pid_matches:
            for w in pid_matches:
                if tl in str(w.get("title") or "").lower():
                    return str(w["id"])
        if pid_matches:
            for w in pid_matches:
                if w.get("is_focused"):
                    return str(w["id"])
            return str(pid_matches[0]["id"])

    # Title or focused fallback
    if tl:
        for w in wins:
            if tl in str(w.get("title") or "").lower():
                return str(w["id"])
    if pl:
        for w in wins:
            if pl in str(w.get("app_name") or "").lower():
                return str(w["id"])

    for w in wins:
        if w.get("is_focused"):
            return str(w["id"])
    return None


def _flatten_tree(node: dict[str, Any], out: list[dict[str, Any]], max_items: int = 80) -> None:
    """Depth-first extraction of interactive ref nodes from an agent-desktop JSON tree."""
    if len(out) >= max_items or not isinstance(node, dict):
        return

    qref = node.get("ref_id")
    role = str(node.get("role") or "").strip()
    name = str(node.get("name") or "").strip()
    value = str(node.get("value") or "").strip()
    bounds = node.get("bounds")
    avail = node.get("available_actions") or []

    # Skip noisy root/document wrappers that have no readable label
    is_meaningful = bool(qref) and (
        bool(name) or role.lower() in ("textfield", "textbox", "edit", "combobox", "searchfield", "textarea")
    )
    if is_meaningful and role.lower() not in ("document", "window", "application", "pane", "group"):
        center: list[int] | None = None
        rect: list[int] | None = None
        if isinstance(bounds, dict):
            try:
                bx = int(round(float(bounds.get("x", 0))))
                by = int(round(float(bounds.get("y", 0))))
                bw = int(round(float(bounds.get("width", 0))))
                bh = int(round(float(bounds.get("height", 0))))
                if bw > 0 and bh > 0:
                    rect = [bx, by, bx + bw, by + bh]
                    center = [bx + bw // 2, by + bh // 2]
            except Exception:
                pass
        out.append(
            {
                "qualified_ref": str(qref),
                "name": (name or value or role)[:100],
                "type": role,
                "value": value[:80] if value else "",
                "center": center,
                "rect": rect,
                "actions": [str(a) for a in avail[:5]],
            }
        )

    children = node.get("children")
    if isinstance(children, list):
        for child in children:
            if len(out) >= max_items:
                break
            _flatten_tree(child, out, max_items=max_items)


def snapshot_window(
    window_id: str | None = None,
    app: str | None = None,
    *,
    interactive: bool = True,
    max_depth: int = 8,
    max_items: int = 60,
    timeout: float = 2.2,
) -> dict[str, Any]:
    """Capture interactive UI elements via agent-desktop Rust CLI in compact JSON."""
    args = ["snapshot"]
    if window_id:
        args.extend(["--window-id", window_id])
    elif app:
        args.extend(["--app", app])
    if interactive:
        args.append("-i")
    args.extend(["--compact", "--include-bounds", "--max-depth", str(max_depth)])

    res = run_command(args, timeout=timeout)
    if not res.get("ok"):
        return res

    data = res.get("data") or {}
    tree = data.get("tree") or {}
    flat: list[dict[str, Any]] = []
    _flatten_tree(tree, flat, max_items=max_items)
    return {
        "ok": True,
        "snapshot_id": data.get("snapshot_id"),
        "app": data.get("app"),
        "ref_count": data.get("ref_count", len(flat)),
        "complete": bool(data.get("complete", False)),
        "controls": flat,
    }


def act_on_ref(
    action: str,
    qualified_ref: str,
    *,
    text: str | None = None,
    clear_first: bool = True,
    headed: bool = False,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Execute a ref action via agent-desktop (headless first, automatic --headed retry on POLICY_DENIED)."""
    act = (action or "click").strip().lower()
    use_headed = headed or act in ("double_click", "right_click", "focus")

    def _build_args() -> tuple[list[str], str | None]:
        if act in ("invoke", "click"):
            return ["click", qualified_ref], None
        if act == "double_click":
            return ["double-click", qualified_ref], None
        if act == "right_click":
            return ["right-click", qualified_ref], None
        if act == "focus":
            return ["focus", qualified_ref], None
        if act == "toggle":
            return ["toggle", qualified_ref], None
        if act == "check":
            return ["check", qualified_ref], None
        if act == "uncheck":
            return ["uncheck", qualified_ref], None
        if act == "expand":
            return ["expand", qualified_ref], None
        if act == "collapse":
            return ["collapse", qualified_ref], None
        if act == "select":
            return ["select", qualified_ref], None
        if act == "set_value":
            return ["set-value", qualified_ref, "--stdin"], text or ""
        if act == "type":
            if clear_first:
                return ["set-value", qualified_ref, "--stdin"], text or ""
            return ["type", qualified_ref, "--stdin"], text or ""
        return ["click", qualified_ref], None

    cmd_args, stdin_val = _build_args()
    res = run_command(cmd_args, stdin_text=stdin_val, headed=use_headed, timeout=timeout)

    # If headless semantic delivery was denied by policy (e.g. Electron input), retry once with --headed
    err = res.get("error") if isinstance(res.get("error"), dict) else {}
    err_code = str(err.get("code") or "")
    if not res.get("ok") and not use_headed and err_code in ("POLICY_DENIED", "NOT_SUPPORTED", "ACTION_FAILED"):
        if act == "type" and cmd_args[0] == "set-value":
            # Fallback from set-value to headed type
            res = run_command(["type", qualified_ref, "--stdin"], stdin_text=text or "", headed=True, timeout=timeout)
        else:
            res = run_command(cmd_args, stdin_text=stdin_val, headed=True, timeout=timeout)
    return res


def find_elements(
    *,
    name: str | None = None,
    role: str | None = None,
    window_id: str | None = None,
    app: str | None = None,
    first: bool = True,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Targeted `agent-desktop find` without dumping the entire UI tree (~70-90% fewer tokens!)."""
    args = ["find"]
    if window_id:
        args.extend(["--window-id", window_id])
    elif app:
        args.extend(["--app", app])
    if role:
        args.extend(["--role", role])
    if name:
        args.extend(["--name", name])
    if first:
        args.append("--first")
    return run_command(args, timeout=timeout)


def run_batch(
    commands: list[dict[str, Any]],
    *,
    stop_on_error: bool = True,
    headed: bool = False,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Execute a multi-step UI batch in a single Rust spawn (UFO2 speculative multi-action pattern)."""
    if not commands:
        return {"ok": False, "error": {"code": "EMPTY_BATCH", "message": "Liste d'actions batch vide."}}
    args = ["batch", json.dumps(commands, ensure_ascii=False)]
    if stop_on_error:
        args.append("--stop-on-error")
    return run_command(args, headed=headed, timeout=timeout)


def list_notifications(limit: int = 10, timeout: float = 2.0) -> dict[str, Any]:
    """Read Windows 11 Notification Center entries natively via agent-desktop."""
    res = run_command(["list-notifications"], timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "verified": False, "error": str(res.get("error") or "Impossible de lire les notifications.")}
    data = res.get("data")
    items = data if isinstance(data, list) else []
    compact = [
        {
            "app": str(it.get("app") or it.get("app_name") or "")[:40],
            "title": str(it.get("title") or "")[:70],
            "body": str(it.get("body") or it.get("text") or "")[:120],
        }
        for it in items[: max(1, min(int(limit or 10), 20))]
        if isinstance(it, dict)
    ]
    return {"ok": True, "verified": True, "count": len(compact), "notifications": compact}
