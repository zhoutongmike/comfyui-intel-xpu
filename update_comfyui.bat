@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0python_embeded\python.exe"
set "UPDATER=%~dp0scripts\update_portable.py"
set "MANIFEST=%~dp0compatibility\xpu-runtime.json"

if not exist "%PYTHON%" (
    echo [ERROR] ComfyUI Portable Python was not found:
    echo         %PYTHON%
    pause
    exit /b 1
)

if not exist "%UPDATER%" (
    echo [ERROR] Transactional updater was not found:
    echo         %UPDATER%
    pause
    exit /b 1
)

if not exist "%MANIFEST%" (
    echo [ERROR] XPU runtime compatibility manifest was not found:
    echo         %MANIFEST%
    pause
    exit /b 1
)

set "TARGET_VERSION=%~1"
if "%TARGET_VERSION%"=="" (
    echo.
    set /p TARGET_VERSION=Enter the official ComfyUI release version (for example 0.51.0): 
)

if "%TARGET_VERSION%"=="" (
    echo [ERROR] A target ComfyUI version is required.
    pause
    exit /b 1
)

echo.
echo Transactional ComfyUI Portable update
echo Target release: v%TARGET_VERSION%
echo.
echo The updater will stage and verify target and rollback wheels first.
echo It will stop before changing the environment if exact rollback is unavailable.
echo.

"%PYTHON%" -s "%UPDATER%" --portable-root "%~dp0." --version "%TARGET_VERSION%" --manifest "%MANIFEST%"
set "RESULT=%ERRORLEVEL%"

echo.
if "%RESULT%"=="0" (
    echo [SUCCESS] ComfyUI source and dependency update verified.
) else (
    echo [ERROR] Update failed or was safely blocked. Review the details above.
)

pause
exit /b %RESULT%
