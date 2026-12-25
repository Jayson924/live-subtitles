@echo off
cd /d "%~dp0"
call :ensure_environment
call pnpm dev
exit /b

:ensure_environment
if not exist engine\.venv\Scripts\python.exe py -3.12 -m venv engine\.venv
rem uv is bundled into the installer, so the build expects it inside the venv.
if not exist engine\.venv\Scripts\uv.exe engine\.venv\Scripts\python.exe -m pip install -r engine\requirements.txt uv
if not exist node_modules call pnpm install
exit /b
