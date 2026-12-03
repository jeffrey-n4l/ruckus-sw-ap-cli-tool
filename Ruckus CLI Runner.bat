@echo off
setlocal
rem Double-click to start the Ruckus CLI Runner GUI on Windows.
rem Keep this file in the project folder, next to src\ and requirements.txt.

cd /d "%~dp0"

rem Find Python 3.10+ with Tk: the "py" launcher first, then python / python3.
rem (The Microsoft Store "python" placeholder fails this check and is skipped.)
set "PY="
for %%C in ("py -3" "python" "python3") do (
  if not defined PY (
    %%~C -c "import sys, tkinter; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "PY=%%~C"
  )
)

if not defined PY (
  echo Could not find Python 3.10 or newer with Tk.
  echo Install Python from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

rem Install the two packages the first time, if they're missing.
%PY% -c "import paramiko, openpyxl" >nul 2>&1
if errorlevel 1 (
  echo Installing required packages: paramiko, openpyxl ...
  %PY% -m pip install --user -r requirements.txt
  if errorlevel 1 (
    echo.
    echo Package install failed. Run this in a Command Prompt, then try again:
    echo   %PY% -m pip install -r "%CD%\requirements.txt"
    echo.
    pause
    exit /b 1
  )
)

echo Starting Ruckus CLI Runner - keep this window open while you use the app.
%PY% src\ruckus_cli_runner.py
if errorlevel 1 (
  echo.
  echo The app exited with an error. See the messages above.
  pause
  exit /b 1
)
endlocal
