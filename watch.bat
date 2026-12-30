@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "PYTHON_BIN="
set "PYTHON_ARGS="

if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" (
    set "PYTHON_BIN=%VIRTUAL_ENV%\Scripts\python.exe"
)
if not defined PYTHON_BIN if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" (
    set "PYTHON_BIN=%SCRIPT_DIR%.venv\Scripts\python.exe"
)
if not defined PYTHON_BIN if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set "PYTHON_BIN=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
)
if not defined PYTHON_BIN if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    set "PYTHON_BIN=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
)
if not defined PYTHON_BIN if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
    set "PYTHON_BIN=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
)
if not defined PYTHON_BIN (
    py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON_BIN=py"
        set "PYTHON_ARGS=-3"
    )
)
if not defined PYTHON_BIN (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        "%%I" -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
        if not errorlevel 1 if not defined PYTHON_BIN set "PYTHON_BIN=%%I"
    )
)

if not defined PYTHON_BIN (
    echo [Error] Python 3.10+ was not found. Please install Python or activate a virtualenv.
    exit /b 1
)

if /i not "%PYTHON_BIN%"=="py" (
    for %%D in ("%PYTHON_BIN%") do set "PATH=%%~dpDScripts;%%~dpD;%PATH%"
)

if "%~1"=="" (
    echo Usage: watch.bat ^<twitch_channel_or_url^> [options]
    echo.
    echo Examples:
    echo   watch.bat shroud
    echo   watch.bat xqc --min 5
    echo   watch.bat tarik --min 10 --quality 720p60 --model base
    exit /b 1
)

set "PYTHONUNBUFFERED=1"
if defined PYTHON_ARGS (
    "%PYTHON_BIN%" %PYTHON_ARGS% "%SCRIPT_DIR%clip_watcher.py" %*
) else (
    "%PYTHON_BIN%" "%SCRIPT_DIR%clip_watcher.py" %*
)
exit /b %ERRORLEVEL%
