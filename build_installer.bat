@echo off
cd /d "%~dp0"
if not exist engine\.venv\Scripts\python.exe py -3.12 -m venv engine\.venv
if not exist engine\.venv\Scripts\uv.exe engine\.venv\Scripts\python.exe -m pip install -r engine\requirements.txt uv
if not exist node_modules call pnpm install
call pnpm build
echo.
echo Installer: src-tauri\target\release\bundle\nsis
