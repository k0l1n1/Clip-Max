@echo off
setlocal
if not defined PYTHON (
    where python >nul 2>nul
    if errorlevel 1 (set "PYTHON=py") else (set "PYTHON=python")
)
"%PYTHON%" -u "%~dp0clip_watcher.py" %*
exit /b %errorlevel%
