# Jarvis + UpDive — Grounded, Ultra-Fast Windows Voice & Desktop Assistant

Always-listening, low-latency, **anti-hallucination** hands-free voice assistant for Windows combining:
- **`openWakeWord`** (local offline ONNX wake-word detection — *"Hey Jarvis"*)
- **Persistent 16 kHz microphone stream** (always open, thread-safe audio buffers, laptop speaker echo gating)
- **Gemini 4 Live API (`gemini-4-live`)** — real-time bidirectional full-duplex audio + screen vision over WebSockets with **`ContextWindowCompression`** + **`SessionResumption`** (no 2-minute disconnects or context loss!)
- **Zero-Hallucination Native-API-First Engine (`tools/` package)**:
  - Single-source-of-truth **`ToolRegistry`** (`tools/registry.py`) exposing **32 explicit `BLOCKING` native Windows & Web APIs** (zero overlap, zero blind clicking!)
  - **Perplexity + Firecrawl + Playwright Web Agents** (`tools/web_agents.py`): `perplexity_search` (Sonar API with Gemini Google Search fallback), `firecrawl_scrape` (Firecrawl Markdown/Map/Search with free local Playwright Chromium fallback), and `playwright_automate` (persistent headless/headed Chromium automation without touching your mouse!)
  - **Smart Token-Saving Screen Vision** (`voice_mode.py`): change-triggered screen delta filter only sends a JPEG when the screen changes (`>= 0.8%` delta), cutting idle video token usage by **~75–85%**!
  - **Calm Native French Voice (`fr-fr-assistant-2` + `fr-FR`)** with C-level gentle warmth/de-harshing DSP (`scipy.signal.lfilter`) and concise 1-sentence spoken style (selectable calm voices in Settings: `fr-fr-assistant-2`, `fr-fr-concierge-11`, `fr-fr-advisor-2`, `Algieba`, `Charon`, `Enceladus`)
  - **Deep Reasoning & Situational Awareness** (`tools/reasoning.py`): `deep_think_and_research` (`gemini-4-hydrogen` + high-res screen + live Google Search grounding), `get_workspace_context` (windows + off-screen flags + open browser tabs + PDF + telemetry), and `read_pdf_page` (<5 ms exact PyMuPDF text extraction)
  - **Unstoppable Win11 Focus, Phantom-Monitor Rescue & UIA Browser Tabs** (`tools/win32_input.py`, `tools/browser_window.py`): strictly typed x64 Win32 `HWND_TOPMOST`→`HWND_NOTOPMOST` + `SwitchToThisWindow`, automatic off-screen window rescue onto the primary monitor (`bring_to_primary`), and COM `IUIAutomation6` tab listing/switching (`list_tabs`, `switch_tab`)
  - **Semantic COM `IUIAutomation6` Button & Field Controller** (`tools/ui_control.py`): `click_ui_element`, `type_into_field`, `list_ui_controls` via `CacheRequest` (`ElementFromHandleBuildCache`) + native `InvokePattern`/`TogglePattern`/`SelectionItemPattern`/`ExpandCollapsePattern` in 10–70 ms
  - **Hardened Voice & Wake-Word Pipeline** (`voice_mode.py` + `config_manager.py`): Silero VAD (`vad_threshold=0.35`), custom multi-frame confirmation (`wake_patience=2`), complete VAD state reset + silence pre-warm, bulletproof post-standby cooldown (`3.0s`) + cleared resumption handles (zero self-reactivation after *"bye"*)
  - **Windows Core Audio (`pycaw`), Brightness (WMI), Media, PDFs & Region Screenshots** (`tools/system_control.py`, `tools/document_control.py`, `tools/productivity.py`): exact 0–100% master & per-app volume, WMI/DDC-CI brightness, `PyMuPDF` `#page=N` PDF navigation, clipboard, timers, and region screenshots (`left_sidebar`, `active_window`, `left_half`, `full`)
  - **Runtime `TurnActionGuard` + Native-First Policy** (`tools/guardrails.py`): catches zero-tool claims (past & present tense), read-only bypasses, domain mismatches, and failed-receipt contradictions across all domains
- **Modern Windows 11 `Jarvis.exe` Launcher, Animated Startup Popup & 4-Tab Settings Dashboard (`launcher/JarvisLauncher.cs`)** — ~96 KB native WinForms app with animated pulsing cyan orb, interactive Settings window (`%LOCALAPPDATA%\Jarvis\config.json` synced live with Python), live log viewer, startup shortcut toggle, and System Tray supervisor
- **[UpDive](https://github.com/DrCarmine/UpDive-Skydive-Antigravity) Desktop Bridge** — full Windows PC control (apps, windows, UI Automation tree, mouse/keyboard, glowing visual overlay & annotations), plus a hardened pure-Python fallback engine
- **Hybrid Instant File & App Navigator (`file_navigator.py`)** — sub-50 ms accent- & typo-tolerant `rapidfuzz` search over Windows Known Folders, Start Menu apps, Recent items, and automatic **Voidtools Everything (`es.exe`)** acceleration
- **Native Windows Executable & Startup Popup (`launcher/JarvisLauncher.cs` → `Jarvis.exe`)** — lightweight (~60 KB) native C# WinForms launcher with single-instance OS mutex, Win32 Job Object cleanup, System Tray mode switcher, and a sleek dark Windows 11 startup confirmation popup

## Prerequisites

- Windows 10/11
- [`uv`](https://docs.astral.sh/uv/) (manages Python 3.12 automatically)
- `GEMINI_API_KEY` set in your Windows environment variables
- *(Optional)* [UpDive](https://github.com/DrCarmine/UpDive-Skydive-Antigravity) at `%USERPROFILE%\UpDive` for Windows UI Automation & visual overlay
- *(Optional)* [Voidtools Everything](https://www.voidtools.com/) + `es.exe` (`winget install voidtools.Everything voidtools.Everything.Cli`) for full-disk NTFS search

## Installation

```powershell
git clone https://github.com/DautzeJava/jarvis-updive-voice.git
cd jarvis-updive-voice
uv sync --python 3.12
uv run --python 3.12 python voice_mode.py --download-only
```

### Build `Jarvis.exe` on Your Desktop & Enable Startup Popup

```powershell
powershell -ExecutionPolicy Bypass -File launcher\build_and_install.ps1
```

This compiles `Desktop\Jarvis.exe` (zero extra tools needed — uses Windows' built-in .NET C# compiler) and registers `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\JarvisStartup.lnk`:
- **When Windows starts**: launches Jarvis **silently and directly in standby mode** (no pop-up!) so you can immediately say *"Hey Jarvis"* / *"Ok Jarvis"* right after boot (you can re-enable the startup pop-up anytime in Settings).
- **When you double-click `Desktop\Jarvis.exe`**: launches Jarvis immediately into the System Tray (double-click the cyan icon to open the 4-tab Settings & Live Logs dashboard, including Perplexity & Firecrawl API keys).

## CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--always-live` | `false` | Stay continuously in Gemini 4 Live full-duplex mode |
| `--start-active` | `false` | Start directly in Live mode, return to wake-word standby on goodbye |
| `--wake-word` | `hey_jarvis` | `openWakeWord` model name or custom `.onnx` path |
| `--threshold` | `0.45` | Wake-word detection threshold (`0.0`–`1.0`) |
| `--voice` | `Kore` | Gemini Live prebuilt voice (`Kore`, `Puck`, `Fenrir`, `Aoede`, etc.) |
| `--fps` | `0.5` | Screen vision frame rate |
| `--no-screen` | `false` | Disable live screen vision frames |
| `--no-overlay` | `false` | Disable UpDive visual overlay IPC |
| `--no-echo-gate` | `false` | Disable laptop speaker echo gating (recommended with headphones) |
| `--list-mics` | — | List available input microphones |
| `--mic-index` | auto | Select a specific microphone device index |
