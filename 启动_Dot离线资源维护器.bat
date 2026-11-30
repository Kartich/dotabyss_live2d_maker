@echo off
rem Launch the GUI without a console window: pythonw starts, cmd exits.
setlocal
set "LAUNCHER=%~dp0ui\launch_gui.pyw"
if not exist "%LAUNCHER%" (
  echo [ERROR] missing "%LAUNCHER%"
  pause
  exit /b 1
)

where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  start "" pythonw.exe "%LAUNCHER%"
  exit /b 0
)

set "PYW=%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"
if exist "%PYW%" (
  start "" "%PYW%" "%LAUNCHER%"
  exit /b 0
)

echo [WARN] pythonw.exe not found, falling back to console mode.
python "%LAUNCHER%"
