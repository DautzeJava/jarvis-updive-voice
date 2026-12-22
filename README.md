# Jarvis + UpDive — Ultra-Fast Windows Voice & Desktop Assistant

Always-listening, low-latency hands-free voice assistant for Windows combining:
- **`openWakeWord`** (local offline ONNX wake-word detection — *"Hey Jarvis"*)
- **Persistent 16 kHz microphone stream** (always open with rolling pre-roll buffer, zero stream-reopen lag)
- **Gemini 4 Live API (`gemini-4-live`)** — real-time bidirectional full-duplex audio + screen vision over WebSockets (sub-second response latency, native 24 kHz voice output, instant barge-in)
- **[UpDive](https://github.com/DrCarmine/UpDive-Skydive-Antigravity) Desktop Bridge** — full Windows PC control (apps, windows, UI Automation tree, mouse/keyboard, glowing visual overlay & annotations), plus a built-in pure-Python fallback engine when UpDive is not installed
- **Hybrid Instant File & App Navigator (`file_navigator.py`)** — sub-50 ms accent-insensitive fuzzy search (`rapidfuzz`) over an asynchronous RAM + disk-cached index of your user folders, Start Menu apps, and Recent files, with automatic **Voidtools Everything (`es.exe`)** acceleration when installed. Direct OS opening (`os.startfile`) instead of slow File Explorer clicking!
- **Safety overrides** — press `Esc` or move the mouse to `(0, 0)` anytime to halt automation immediately

## Optional Super-Boost: Full-Disk Search via Voidtools Everything

Jarvis already indexes your Desktop, Documents, Downloads, Pictures, Videos, Music, OneDrive, and Start Menu in milliseconds out of the box. If you also want instant search across your entire `C:\` drive (NTFS MFT), install [Voidtools Everything](https://www.voidtools.com/) + `es.exe`:

```powershell
winget install voidtools.Everything voidtools.Everything.Cli
```

`file_navigator.py` automatically detects `es.exe` and merges full-disk results seamlessly.

## Prerequisites

- Windows 10/11
- [`uv`](https://docs.astral.sh/uv/) (manages Python 3.12 automatically)
- `GEMINI_API_KEY` set in your Windows environment variables
- *(Optional)* [UpDive](https://github.com/DrCarmine/UpDive-Skydive-Antigravity) installed at `%USERPROFILE%\UpDive` (or `UPDIVE_PATH`) for Windows UI Automation & visual overlay

## Installation

```powershell
git clone https://github.com/DautzeJava/jarvis-updive-voice.git
cd jarvis-updive-voice
uv sync --python 3.12
uv run --python 3.12 python voice_mode.py --download-only
```

## Usage

### Option 1 — Wake Word ("Hey Jarvis") + Always-Open Mic
Double-click **`start_voice_mode.bat`** (or run `uv run --python 3.12 python voice_mode.py`):
1. Say **"Hey Jarvis"** (or press `Ctrl+Alt+V`).
2. Speak immediately — Jarvis responds in real time in French and can see & control your PC.
3. Interrupt Jarvis mid-sentence just by talking (full-duplex barge-in).
4. Say **"mets-toi en veille"** / **"au revoir Jarvis"** to return to standby.

### Option 2 — Always-Live Continuous Recording (No Wake Word Needed)
Double-click **`start_always_live.bat`** (or run `uv run --python 3.12 python voice_mode.py --always-live`).

## CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--always-live` | `false` | Stay continuously in Gemini 4 Live full-duplex mode (no wake word required) |
| `--start-active` | `false` | Start directly in Live mode, return to wake-word standby on goodbye |
| `--wake-word` | `hey_jarvis` | `openWakeWord` model name or custom `.onnx` path |
| `--threshold` | `0.45` | Wake-word detection threshold (`0.0`–`1.0`) |
| `--voice` | `Kore` | Gemini Live prebuilt voice (`Kore`, `Puck`, `Fenrir`, `Aoede`, etc.) |
| `--fps` | `0.5` | Screen vision frame rate |
| `--no-screen` | `false` | Disable live screen vision frames |
| `--no-overlay` | `false` | Disable UpDive visual overlay IPC |
| `--list-mics` | — | List available input microphones |
| `--mic-index` | auto | Select a specific microphone device index |
