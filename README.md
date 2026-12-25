# Live Subtitles

Listens to PC audio or a microphone and shows translated subtitles in a transparent,
click-through overlay. It is a Tauri + Vue shell with a local Python engine.
Translation uses the Claude API.

## Run

```bat
run_dev.bat
```

The first run creates `engine\.venv`, installs packages and compiles the Rust shell. The
first **Start listening** downloads the speech model (about 1.5 GB) into the Hugging Face
cache.

## Installer

```bat
build_installer.bat
```

The NSIS installer lands in `src-tauri\target\release\bundle\nsis`. It carries the app, the
engine's Python sources and `uv`, not the Python packages: NSIS caps installers at 2 GB
and the GPU libraries Whisper needs are 1.95 GB on their own. On first launch the app
creates its environment in `%LOCALAPPDATA%\LiveSubtitles\env` (about 2.2 GB), so the
target PC needs no Python. A failed setup writes `%LOCALAPPDATA%\LiveSubtitles\setup.log`.

## Language learning view

With "Show the original line under the translation" on, each subtitle carries the spoken
line beneath it, romanized under non-Latin scripts, and words that mean the same thing
share a color in both lines. Claude returns the translation, the phrase matching and the
romanization in one structured answer.

## Requirements

- Windows 10/11 x64, Python 3.12, Node.js 22, pnpm, Rust (MSVC)
- An NVIDIA GPU is strongly recommended; without one the engine falls back to the CPU
- Games must run borderless or windowed for the overlay to show on top

## How it works

| Path | Contents |
|---|---|
| `engine/` | Python engine on `127.0.0.1:48731`: audio capture, Whisper, translation, event stream |
| `src/` | Vue UI: `ControlPanel.vue` (main window) and `SubtitleOverlay.vue` (overlay) |
| `src-tauri/` | Rust shell: starts the engine, owns the overlay window |

Speech is recognized locally by Whisper on the GPU. The recognized text (never audio) goes
to Claude for translation, which needs an API key saved in Windows Credential Manager, or
`ANTHROPIC_API_KEY` / `ant auth login`. Without one the overlay shows the untranslated text.
Subtitles always use Claude Opus 5.5 in fast mode, which bills at twice the standard rate. Screen translation uses Claude Sonnet 5.6.

Settings are stored in `%APPDATA%\LiveSubtitles\settings.json`.

## Keeping it light

- Whisper only runs when voice detection hears speech; silence costs nothing.
- The engine runs at below-normal priority and frees its VRAM on Stop.
- The overlay WebView is created on first show, receives only subtitle events, and
  repaints only when its text changes (no animation, blur or polling).
- Turning off "Update subtitles while someone is still speaking" runs the model once per
  sentence instead of about once a second.
