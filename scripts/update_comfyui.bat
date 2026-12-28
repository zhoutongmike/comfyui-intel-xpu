@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0python_embeded\python.exe"
set "UPDATER=%~dp0update_comfyui.py"

if not exist "%PYTHON%" (
    echo [ERROR] ComfyUI Portable Python was not found:
    echo         %PYTHON%
    pause
    exit /b 1
)

if not exist "%UPDATER%" (
    echo [ERROR] XPU updater was not found:
    echo         %UPDATER%
    pause
    exit /b 1
)

echo.
echo Updating ComfyUI source to the selected official release.
echo This operation does not install or update Python packages.
echo.

"%PYTHON%" -s "%UPDATER%" --portable-root "%~dp0." --version "0.50.0"
set "RESULT=%ERRORLEVEL%"

echo.
if "%RESULT%"=="0" (
    echo [SUCCESS] ComfyUI source update completed.
) else (
    echo [ERROR] ComfyUI source update failed. See the message above.
)

pause
exit /b %RESULT%
