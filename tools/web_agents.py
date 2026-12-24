"""Web Intelligence & Browser Automation Module: Perplexity + Firecrawl + Playwright.

Combines three complementary web tools with graceful zero-key fallbacks:
1. perplexity_search: Direct Perplexity Sonar API (PERPLEXITY_API_KEY) for cited web answers;
   automatically falls back to Gemini Google Search grounding if no Perplexity key is set.
2. firecrawl_scrape: Direct Firecrawl v1 API (FIRECRAWL_API_KEY) for clean Markdown scraping,
   web search, and site mapping; automatically falls back to local Playwright headless Chromium
   + BeautifulSoup main-content extraction when no Firecrawl key is set (100% free!).
3. playwright_automate: Persistent, thread-safe Playwright Chromium session supporting
   goto, read_page, click (semantic role/text/CSS), fill (label/placeholder/CSS), press_key,
   screenshot, and close — without stealing the user's mouse or Opera GX focus!
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any

from bs4 import BeautifulSoup
import requests

from config_manager import load_config
from tools.reasoning import deep_think_and_research


_SECRET_LOCK = threading.Lock()
_SECRET_CACHE: dict[str, tuple[float, str]] = {}


def _resolve_secret(env_name: str, config_key: str) -> str:
    """Resolve an API key (thread-safe 30s cache) from process env, Jarvis config.json, or Windows Registry."""
    now = time.monotonic()
    with _SECRET_LOCK:
        hit = _SECRET_CACHE.get(env_name)
        if hit is not None and (now - hit[0]) < 30.0:
            return hit[1]

    found = (os.environ.get(env_name) or "").strip()
    if not found:
        try:
            cfg = load_config()
            found = (cfg.get(config_key) or "").strip()
        except Exception:
            pass
    if not found and os.name == "nt":
        try:
            import winreg

            for root, sub in (
                (winreg.HKEY_CURRENT_USER, "Environment"),
                (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
            ):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        rval, _ = winreg.QueryValueEx(k, env_name)
                        if rval and str(rval).strip():
                            found = str(rval).strip()
                            break
                except OSError:
                    continue
        except Exception:
            pass
    with _SECRET_LOCK:
        _SECRET_CACHE[env_name] = (now, found)
    return found


def _html_to_clean_markdown(html: str, max_chars: int = 4500) -> tuple[str, str, list[dict[str, str]]]:
    """Extract clean readable text, title, and top links from rendered HTML using BeautifulSoup."""
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""

    # Collect top clean links before stripping navigation
    links: list[dict[str, str]] = []
    seen_href: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if txt and href.startswith(("http://", "https://")) and href not in seen_href:
            seen_href.add(href)
            links.append({"text": txt[:80], "url": href})
            if len(links) >= 15:
                break

    for tag in soup(["script", "style", "noscript", "svg", "iframe", "header", "footer", "nav", "aside"]):
        tag.decompose()

    main = soup.find("main") or soup.find("article") or soup.body or soup
    raw_lines = [line.strip() for line in main.get_text("\n").splitlines()]
    clean_lines = [ln for ln in raw_lines if len(ln) >= 2]
    text = "\n".join(clean_lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return title, text[:max_chars], links


def _duckduckgo_web_search(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Fast, zero-key live web search via DuckDuckGo HTML endpoint."""
    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return []
        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[dict[str, str]] = []
        for card in soup.select("div.result")[: max_results * 2]:
            a = card.select_one("a.result__a")
            if not a:
                continue
            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            href = str(a.get("href") or "").strip()
            snip_el = card.select_one(".result__snippet")
            snippet = re.sub(r"\s+", " ", snip_el.get_text(" ", strip=True)) if snip_el else ""
            if title and href.startswith(("http://", "https://")):
                results.append({"title": title[:120], "url": href, "snippet": snippet[:350]})
                if len(results) >= max_results:
                    break
        return results
    except Exception:
        return []


# =============================================================================
# 1. Perplexity Sonar Search
# =============================================================================


def perplexity_search(
    query: str,
    mode: str = "fast",
    recency: str | None = None,
) -> dict[str, Any]:
    """Query Perplexity Sonar API for up-to-date cited answers (with free DuckDuckGo + Gemini fallback)."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "verified": False, "error": "Requête Perplexity vide."}

    api_key = _resolve_secret("PERPLEXITY_API_KEY", "perplexity_api_key")
    if not api_key:
        # Seamless zero-key fallback: real-time DuckDuckGo web results + Gemini synthesis!
        web_hits = _duckduckgo_web_search(q, max_results=5)
        citations = [h["url"] for h in web_hits]
        if web_hits:
            context_block = "\n".join(
                f"- {h['title']} ({h['url']}): {h['snippet']}" for h in web_hits
            )
            synth_prompt = (
                f"Question utilisateur : {q}\n\n"
                f"Résultats web en direct (DuckDuckGo) :\n{context_block}\n\n"
                "Réponds de manière factuelle et concise en te basant sur ces résultats web récents."
            )
            is_deep = (mode or "").strip().lower() == "deep"
            fb = deep_think_and_research(
                question=synth_prompt,
                include_screen=False,
                use_web_search=False,
                detail_level="detailed" if is_deep else "concise",
                task_type="reasoning" if is_deep else "fast",
            )
            if fb.get("ok"):
                fb["backend"] = "duckduckgo_gemini_fallback"
                fb["web_grounded"] = True
                fb["citations"] = citations[:4]
                return fb
            return {
                "ok": True,
                "verified": True,
                "backend": "duckduckgo_direct_fallback",
                "web_grounded": True,
                "answer": " ".join(f"{h['title']}: {h['snippet']}" for h in web_hits[:3])[:700],
                "citations": citations,
                "perplexity_key_configured": False,
            }

        fb = deep_think_and_research(
            question=q, include_screen=False, use_web_search=True, detail_level="concise", task_type="fast"
        )
        fb["backend"] = "gemini_fallback"
        fb["perplexity_key_configured"] = False
        return fb

    model = "sonar-pro" if (mode or "").strip().lower() == "deep" else "sonar"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Tu es le module de recherche Perplexity de l'assistant vocal Jarvis. "
                    "Réponds en français clair, factuel et concis (2 à 3 phrases courtes sans markdown) "
                    "pour une lecture orale naturelle."
                ),
            },
            {"role": "user", "content": q},
        ],
        "temperature": 0.2,
    }
    if recency and recency.lower() in ("hour", "day", "week", "month", "year"):
        payload["search_recency_filter"] = recency.lower()

    try:
        resp = requests.post(
            "https://api.perplexity.ai/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=20.0,
        )
        if resp.status_code != 200:
            return {
                "ok": False,
                "verified": False,
                "error": f"Perplexity HTTP {resp.status_code}: {resp.text[:250]}",
            }
        data = resp.json()
        choices = data.get("choices") or []
        answer = (choices[0].get("message", {}).get("content", "") if choices else "").strip()
        citations = data.get("citations") or []
        return {
            "ok": bool(answer),
            "verified": bool(answer),
            "backend": f"perplexity:{model}",
            "answer": answer,
            "citations": citations[:6],
        }
    except Exception as exc:
        return {"ok": False, "verified": False, "error": f"Erreur API Perplexity : {exc}"}


# =============================================================================
# 2. Dedicated Single-Thread Persistent Playwright Controller
# =============================================================================


class PlaywrightWorker:
    """Runs sync Playwright exclusively on its own dedicated thread (Playwright greenlet safety!)."""

    def __init__(self) -> None:
        self._cmd_q: queue.Queue[tuple[str, dict[str, Any], queue.Queue[dict[str, Any]]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._worker_loop, name="JarvisPlaywrightThread", daemon=True
                )
                self._thread.start()

    def call(self, action: str, args: dict[str, Any], timeout: float = 35.0) -> dict[str, Any]:
        self._ensure_thread()
        reply_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self._cmd_q.put((action, args, reply_q))
        try:
            return reply_q.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "verified": False, "error": f"Timeout Playwright ({timeout}s) sur '{action}'."}

    def _worker_loop(self) -> None:
        pw = None
        browser = None
        context = None
        page = None
        current_headless: bool | None = None

        def _ensure_page(headless: bool = True) -> Any:
            nonlocal pw, browser, context, page, current_headless
            from playwright.sync_api import sync_playwright

            if browser is not None and current_headless != headless:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None
                context = None
                page = None

            if pw is None:
                pw = sync_playwright().start()
            if browser is None:
                browser = pw.chromium.launch(headless=headless)
                current_headless = headless
                context = browser.new_context(
                    viewport={"width": 1366, "height": 860},
                    locale="fr-FR",
                )
                page = context.new_page()
            elif page is None or page.is_closed():
                page = context.new_page()
            return page

        def _page_snapshot(p: Any, max_chars: int = 1500) -> dict[str, Any]:
            html = p.content()
            title, text, links = _html_to_clean_markdown(html, max_chars=max_chars)
            return {
                "url": p.url,
                "title": title or p.title(),
                "text": text,
                "links": links[:5],
            }

        while True:
            action, args, reply_q = self._cmd_q.get()
            try:
                act = (action or "").strip().lower()
                headless = bool(args.get("headless", True))

                if act == "close":
                    if browser is not None:
                        try:
                            browser.close()
                        except Exception:
                            pass
                    if pw is not None:
                        try:
                            pw.stop()
                        except Exception:
                            pass
                    browser = context = page = pw = None
                    current_headless = None
                    reply_q.put({"ok": True, "verified": True, "action": "close"})
                    continue

                if act == "scrape_isolated":
                    # Isolated ephemeral page so firecrawl_scrape NEVER clobbers playwright_automate's persistent page!
                    url = str(args.get("url") or "").strip()
                    if not url:
                        reply_q.put({"ok": False, "verified": False, "error": "URL manquante."})
                        continue
                    if not url.startswith(("http://", "https://")):
                        url = "https://" + url
                    _ensure_page(headless=True)
                    temp_page = context.new_page()
                    try:
                        temp_page.goto(url, wait_until="domcontentloaded", timeout=20000)
                        time.sleep(0.25)
                        snap = _page_snapshot(temp_page, max_chars=int(args.get("max_chars", 1600)))
                        reply_q.put({"ok": True, "verified": True, "action": "scrape_isolated", **snap})
                    finally:
                        try:
                            temp_page.close()
                        except Exception:
                            pass
                    continue

                if act == "goto":
                    url = str(args.get("url") or "").strip()
                    if not url:
                        reply_q.put({"ok": False, "verified": False, "error": "URL manquante pour goto."})
                        continue
                    if not url.startswith(("http://", "https://")):
                        url = "https://" + url
                    p = _ensure_page(headless=headless)
                    p.goto(url, wait_until="domcontentloaded", timeout=20000)
                    wait_s = max(0.15, min(float(args.get("wait_seconds", 0.3)), 4.0))
                    time.sleep(wait_s)
                    snap = _page_snapshot(p, max_chars=int(args.get("max_chars", 1500)))
                    reply_q.put({"ok": True, "verified": True, "action": "goto", **snap})
                    continue

                if page is None or page.is_closed():
                    reply_q.put(
                        {
                            "ok": False,
                            "verified": False,
                            "error": "Aucune page Playwright ouverte : appelle d'abord playwright_automate(action='goto', url=...).",
                        }
                    )
                    continue

                if act == "read_page":
                    snap = _page_snapshot(page, max_chars=int(args.get("max_chars", 1600)))
                    reply_q.put({"ok": True, "verified": True, "action": "read_page", **snap})
                elif act == "click":
                    target = str(args.get("selector_or_text") or "").strip()
                    if not target:
                        reply_q.put({"ok": False, "verified": False, "error": "selector_or_text requis pour click."})
                        continue
                    clicked_by = ""
                    for strat_name, locator in (
                        ("role_button", page.get_by_role("button", name=re.compile(re.escape(target), re.I))),
                        ("role_link", page.get_by_role("link", name=re.compile(re.escape(target), re.I))),
                        ("text", page.get_by_text(target, exact=False)),
                        ("css", page.locator(target)),
                    ):
                        try:
                            if locator.count() > 0:
                                locator.first.click(timeout=5000)
                                clicked_by = strat_name
                                break
                        except Exception:
                            continue
                    if not clicked_by:
                        reply_q.put({"ok": False, "verified": False, "error": f"Élément web '{target}' introuvable sur {page.url}."})
                        continue
                    time.sleep(0.25)
                    snap = _page_snapshot(page, max_chars=1000)
                    reply_q.put({"ok": True, "verified": True, "action": "click", "method": clicked_by, **snap})
                elif act == "fill":
                    target = str(args.get("selector_or_text") or "").strip()
                    val = str(args.get("text") or "")
                    if not target:
                        reply_q.put({"ok": False, "verified": False, "error": "selector_or_text requis pour fill."})
                        continue
                    filled_by = ""
                    for strat_name, locator in (
                        ("label", page.get_by_label(target, exact=False)),
                        ("placeholder", page.get_by_placeholder(target, exact=False)),
                        ("role_textbox", page.get_by_role("textbox", name=re.compile(re.escape(target), re.I))),
                        ("css", page.locator(target)),
                    ):
                        try:
                            if locator.count() > 0:
                                locator.first.fill(val, timeout=5000)
                                filled_by = strat_name
                                break
                        except Exception:
                            continue
                    if not filled_by:
                        reply_q.put({"ok": False, "verified": False, "error": f"Champ web '{target}' introuvable sur {page.url}."})
                        continue
                    if args.get("submit"):
                        page.keyboard.press("Enter")
                        time.sleep(0.7)
                    reply_q.put(
                        {
                            "ok": True,
                            "verified": True,
                            "action": "fill",
                            "method": filled_by,
                            "url": page.url,
                            "title": page.title(),
                        }
                    )
                elif act == "press_key":
                    key = str(args.get("text") or args.get("selector_or_text") or "Enter")
                    page.keyboard.press(key)
                    time.sleep(0.35)
                    reply_q.put({"ok": True, "verified": True, "action": "press_key", "key": key, "url": page.url})
                elif act == "screenshot":
                    desktop = Path.home() / "Desktop"
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out_path = desktop / f"Capture_Web_{ts}.png"
                    page.screenshot(path=str(out_path), full_page=False)
                    reply_q.put(
                        {
                            "ok": True,
                            "verified": out_path.is_file(),
                            "action": "screenshot",
                            "path": str(out_path),
                            "url": page.url,
                        }
                    )
                else:
                    reply_q.put({"ok": False, "verified": False, "error": f"Action Playwright inconnue : '{act}'"})
            except Exception as exc:
                reply_q.put({"ok": False, "verified": False, "error": f"Erreur Playwright : {exc}"})


_PW_WORKER = PlaywrightWorker()


def playwright_automate(
    action: str,
    url: str | None = None,
    selector_or_text: str | None = None,
    text: str | None = None,
    submit: bool = False,
    headless: bool = True,
    wait_seconds: float = 0.8,
) -> dict[str, Any]:
    """Control a persistent Playwright Chromium browser (goto, read_page, click, fill, press_key, screenshot, close)."""
    return _PW_WORKER.call(
        action,
        {
            "url": url,
            "selector_or_text": selector_or_text,
            "text": text,
            "submit": submit,
            "headless": headless,
            "wait_seconds": wait_seconds,
        },
    )


# =============================================================================
# 3. Firecrawl Scrape / Search / Map (with Free Local Playwright Fallback!)
# =============================================================================


def firecrawl_scrape(
    url_or_query: str,
    mode: str = "scrape",
    max_chars: int = 1600,
) -> dict[str, Any]:
    """Extract clean Markdown from any URL (or search/map a site) via Firecrawl API or local Playwright fallback."""
    target = (url_or_query or "").strip()
    if not target:
        return {"ok": False, "verified": False, "error": "URL ou requête vide pour firecrawl_scrape."}

    m = (mode or "scrape").strip().lower()
    api_key = _resolve_secret("FIRECRAWL_API_KEY", "firecrawl_api_key")

    if api_key:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        try:
            if m == "scrape":
                url = target if target.startswith(("http://", "https://")) else "https://" + target
                r = requests.post(
                    "https://api.firecrawl.dev/v1/scrape",
                    headers=headers,
                    json={"url": url, "formats": ["markdown"], "onlyMainContent": True},
                    timeout=25.0,
                )
                if r.status_code == 200:
                    data = r.json().get("data") or {}
                    md = (data.get("markdown") or "").strip()
                    meta = data.get("metadata") or {}
                    return {
                        "ok": bool(md),
                        "verified": bool(md),
                        "backend": "firecrawl_api",
                        "url": url,
                        "title": meta.get("title", ""),
                        "markdown": md[:max_chars],
                        "truncated": len(md) > max_chars,
                    }
            elif m == "search":
                r = requests.post(
                    "https://api.firecrawl.dev/v1/search",
                    headers=headers,
                    json={"query": target, "limit": 5},
                    timeout=25.0,
                )
                if r.status_code == 200:
                    items = r.json().get("data") or []
                    return {
                        "ok": True,
                        "verified": True,
                        "backend": "firecrawl_api",
                        "count": len(items),
                        "results": [
                            {
                                "title": it.get("title", ""),
                                "url": it.get("url", ""),
                                "snippet": (it.get("description") or it.get("markdown") or "")[:400],
                            }
                            for it in items[:5]
                        ],
                    }
            elif m == "map":
                url = target if target.startswith(("http://", "https://")) else "https://" + target
                r = requests.post(
                    "https://api.firecrawl.dev/v1/map",
                    headers=headers,
                    json={"url": url, "limit": 25},
                    timeout=20.0,
                )
                if r.status_code == 200:
                    links = r.json().get("links") or []
                    return {
                        "ok": True,
                        "verified": True,
                        "backend": "firecrawl_api",
                        "count": len(links),
                        "links": links[:25],
                    }
        except Exception as exc:
            # Fall through cleanly to local Playwright extraction!
            print(f"[Firecrawl] API fallback to local Playwright: {exc}")

    # Free local fallback when FIRECRAWL_API_KEY is not set (isolated temp page — never clobbers playwright_automate!)
    if m in ("scrape", "map"):
        pw_res = _PW_WORKER.call("scrape_isolated", {"url": target, "max_chars": max_chars})
        if not pw_res.get("ok"):
            return pw_res
        if m == "map":
            return {
                "ok": True,
                "verified": True,
                "backend": "playwright_local_fallback",
                "url": pw_res.get("url"),
                "title": pw_res.get("title"),
                "links": pw_res.get("links", []),
            }
        return {
            "ok": True,
            "verified": True,
            "backend": "playwright_local_fallback",
            "url": pw_res.get("url"),
            "title": pw_res.get("title"),
            "markdown": pw_res.get("text", ""),
            "links": pw_res.get("links", [])[:6],
        }

    # mode == "search" without Firecrawl key -> live DuckDuckGo web search
    hits = _duckduckgo_web_search(target, max_results=5)
    if hits:
        return {
            "ok": True,
            "verified": True,
            "backend": "duckduckgo_local_fallback",
            "count": len(hits),
            "results": hits,
        }
    fb = deep_think_and_research(
        question=target, include_screen=False, use_web_search=False, detail_level="concise", task_type="fast"
    )
    fb["backend"] = "gemini_fallback"
    return fb


# =============================================================================
# 4. Parallel Multi-Source Swarm Research (Web + Local Memory + Local PDFs -> Helium)
# =============================================================================


def _fast_http_scrape(url: str, max_chars: int = 800, timeout: float = 1.8) -> tuple[str, str]:
    """Fast lightweight HTTP fetch + clean text extraction for parallel swarm fan-out."""
    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=timeout,
        )
        if r.status_code != 200 or "text/html" not in (r.headers.get("content-type") or "").lower():
            return "", ""
        title, text, _links = _html_to_clean_markdown(r.text, max_chars=max_chars)
        return title, text
    except Exception:
        return "", ""


def swarm_research(
    query: str,
    *,
    detail_level: str = "concise",
    navigator: Any | None = None,
    doc_controller: Any | None = None,
    bridge: Any | None = None,
    show_hud: bool = True,
) -> dict[str, Any]:
    """3-phase parallel multi-source research swarm:
    Phase 1: Parallel fan-out across DuckDuckGo + local SQLite memory + local PDFs
    Phase 2: Parallel HTTP scraping of top 3 distinct web sources (+ selective Playwright fallback)
    Phase 3: Single grounded synthesis via gemini-4-helium (+ optional instant HUD summary card)
    """
    from concurrent.futures import ThreadPoolExecutor
    import urllib.parse

    q = (query or "").strip()
    if not q:
        return {"ok": False, "verified": False, "error": "Requête swarm_research vide."}

    t0 = time.perf_counter()

    # Phase 1: Parallel discovery (Web + Local Memory + Local PDFs)
    def _local_pdf_probe() -> list[str]:
        if navigator is None or doc_controller is None:
            return []
        try:
            sr = navigator.search_files(q, file_type="pdf", limit=2)
            out_hits: list[str] = []
            for item in (sr.get("results") or [])[:2]:
                if float(item.get("score", 0)) >= 76.0:
                    pr = doc_controller.search_pdf(item["path"], q, max_results=2)
                    if pr.get("ok") and pr.get("matches"):
                        m0 = pr["matches"][0]
                        out_hits.append(f"[PDF {item['name']} p.{m0['page']}] {m0.get('snippet', '')[:200]}")
            return out_hits
        except Exception:
            return []

    def _local_mem_probe() -> list[str]:
        try:
            from tools.memory_store import search_memory

            mr = search_memory(q, limit=3)
            return [f"[Mémoire {m['category']}] {m['key']}: {m['value']}" for m in (mr.get("memories") or [])]
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_web = pool.submit(_duckduckgo_web_search, q, 6)
        f_mem = pool.submit(_local_mem_probe)
        f_pdf = pool.submit(_local_pdf_probe)
        web_hits = f_web.result()
        mem_hits = f_mem.result()
        pdf_hits = f_pdf.result()

    # Phase 2: Parallel scrape of top 3 distinct domains
    distinct_urls: list[dict[str, str]] = []
    seen_domains: set[str] = set()
    for h in web_hits:
        dom = urllib.parse.urlparse(h["url"]).netloc.lower().replace("www.", "")
        if dom and dom not in seen_domains:
            seen_domains.add(dom)
            distinct_urls.append(h)
        if len(distinct_urls) >= 3:
            break

    scraped_blocks: list[str] = []
    citations: list[str] = []
    if distinct_urls:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [(h, pool.submit(_fast_http_scrape, h["url"], 750, 1.8)) for h in distinct_urls]
            for h, fut in futs:
                title, body = fut.result()
                citations.append(h["url"])
                if len(body) >= 180:
                    scraped_blocks.append(f"Source ({title or h['title']} — {h['url']}):\n{body}")
                elif h.get("snippet"):
                    scraped_blocks.append(f"Source ({h['title']} — {h['url']}): {h['snippet']}")

    # Selective Playwright fallback if ALL HTTP scrapes returned thin snippets (JS-only SPA sites)
    if distinct_urls and not any("\n" in b for b in scraped_blocks) and (time.perf_counter() - t0) < 3.0:
        pw_res = _PW_WORKER.call("scrape_isolated", {"url": distinct_urls[0]["url"], "max_chars": 900}, timeout=6.0)
        if pw_res.get("ok") and pw_res.get("text"):
            scraped_blocks.insert(0, f"Source JS ({pw_res.get('title')} — {distinct_urls[0]['url']}):\n{pw_res['text']}")

    local_hits = mem_hits + pdf_hits
    context_sections: list[str] = []
    if local_hits:
        context_sections.append("SOURCES LOCALES PC :\n" + "\n".join(local_hits[:4]))
    if scraped_blocks:
        context_sections.append("SOURCES WEB PARALLÈLES :\n" + "\n\n".join(scraped_blocks[:3]))

    if not context_sections:
        return {"ok": False, "verified": False, "error": "Aucune source web ou locale trouvée pour cette recherche."}

    # Phase 3: Single grounded synthesis via gemini-4-helium!
    synth_prompt = (
        f"Question utilisateur : {q}\n\n"
        + "\n\n".join(context_sections)[:2800]
        + "\n\nSynthétise une réponse factuelle, claire et structurée en français à partir de ces sources."
    )
    res = deep_think_and_research(
        question=synth_prompt,
        include_screen=False,
        use_web_search=False,
        detail_level=detail_level,
        task_type="reasoning",
    )
    ans = (res.get("answer") or "").strip()
    if not res.get("ok") or not ans:
        ans = " ".join(b[:240] for b in scraped_blocks[:2])[:700]

    if show_hud and bridge is not None and getattr(bridge, "hud", None) and ans:
        bridge.hud.show_card(
            title=f"Recherche Swarm • {q[:34]}",
            body=ans,
            bullets=[urllib.parse.urlparse(u).netloc for u in citations[:3]],
            ttl_seconds=28.0,
        )

    return {
        "ok": bool(ans),
        "verified": bool(ans),
        "backend": "swarm_research",
        "model": res.get("model"),
        "answer": ans,
        "citations": citations[:4],
        "local_hits": local_hits[:3],
        "sources_scraped": len(scraped_blocks),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
