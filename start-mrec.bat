@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [mrec] .venv not found. Follow README.md to create the virtual environment first.
  exit /b 1
)

".venv\Scripts\python.exe" -m mrec %*
