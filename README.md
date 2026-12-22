# Jarvis + UpDive — Grounded, Ultra-Fast Windows Voice & Desktop Assistant

Always-listening, low-latency, **anti-hallucination** hands-free voice assistant for Windows combining:
- **`openWakeWord`** (local offline ONNX wake-word detection — *"Hey Jarvis"*)
- **Persistent 16 kHz microphone stream** (always open, thread-safe audio buffers, laptop speaker echo gating)
- **Gemini 4 Live API (`gemini-4-live`)** — real-time bidirectional full-duplex audio + screen vision over WebSockets with **`ContextWindowCompression`** + **`SessionResumption`** (no 2-minute disconnects or context loss!)
- **Zero-Hallucination Execution Engine**:
  - Explicit **`BLOCKING`** tool declarations on every desktop/file tool so Gemini MUST wait for real execution receipts before answering
  - **Ground-Truth Post-Action Verification** (`active_window` before/after, `window_changed`, `screen_delta_pct`, and immediate fresh desktop screenshot pushed right after every action)
  - **Runtime Hallucination Guard** that intercepts action claims made with 0 real tool calls and injects an immediate corrective turn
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
- **When Windows starts**: a sleek dark popup asks whether to activate Jarvis (*« Hey Jarvis »*, *Mode Always-Live*, or *Non, plus tard*).
- **When you double-click `Desktop\Jarvis.exe`**: launches Jarvis immediately into the System Tray (right-click the cyan icon to switch modes, view `jarvis.log`, restart, or quit).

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
