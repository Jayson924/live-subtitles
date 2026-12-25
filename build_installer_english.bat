@echo off
cd /d "%~dp0"
if not exist engine\.venv\Scripts\python.exe py -3.12 -m venv engine\.venv
if not exist engine\.venv\Scripts\uv.exe engine\.venv\Scripts\python.exe -m pip install -r engine\requirements.txt uv
if not exist node_modules call pnpm install
set LIVE_SUBTITLES_LOCK_TARGET=en
call pnpm build --config src-tauri\tauri.english.conf.json
echo.
echo Installer: src-tauri\target\release\bundle\nsis
