@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title Desk Helper setup
echo.
echo ===== Desk Helper setup =====
echo (Safe to run again any time. Nothing outside this folder is changed.)
echo.

rem ---- 1. Python ----
set PY=
py -3.12 -c "import sys" >nul 2>&1 && set PY=py -3.12
if not defined PY ( py -3 -c "import sys" >nul 2>&1 && set PY=py -3 )
if not defined PY ( python -c "import sys" >nul 2>&1 && set PY=python )
if not defined PY (
  echo Python 3 was not found. Install Python 3.12 from python.org ^(tick "Add python to PATH"^), then run Setup.bat again.
  goto :fail
)
echo [1/5] Python found: %PY%
if not exist ".venv\Scripts\python.exe" (
  %PY% -m venv .venv
  if errorlevel 1 ( echo Could not create the virtual environment. & goto :fail )
)
".venv\Scripts\python.exe" -c "import tkinter" >nul 2>&1
if errorlevel 1 (
  echo This Python has no tkinter. Reinstall Python from python.org with the "tcl/tk" option ticked.
  goto :fail
)

rem ---- 2. Python packages ----
echo [2/5] Installing packages ^(needs internet this one time^)...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 ( echo Could not install Pillow. Check your internet connection. & goto :fail )
copy /y DEPS_VERSION ".venv\deps_stamp.txt" >nul 2>&1
for /f "usebackq tokens=*" %%P in ("requirements-optional.txt") do (
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q %%P
  if errorlevel 1 echo (Optional extra %%P did not install. The app still works without it.)
)

rem ---- 3. ffmpeg ----
echo [3/5] Looking for ffmpeg...
set HAVEFF=
if exist "bin\ffmpeg.exe" if exist "bin\ffprobe.exe" set HAVEFF=1
if not defined HAVEFF ( where ffmpeg >nul 2>&1 && where ffprobe >nul 2>&1 && set HAVEFF=1 )
if not defined HAVEFF (
  for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*") do for /d %%E in ("%%D\*") do if exist "%%E\bin\ffmpeg.exe" set HAVEFF=1
)
if defined HAVEFF (
  echo     ffmpeg found.
) else (
  echo     Not found. Downloading a static ffmpeg build into this folder ^(about 90 MB^)...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile 'ffmpeg_dl.zip'; Expand-Archive 'ffmpeg_dl.zip' -DestinationPath 'ffmpeg_tmp' -Force; New-Item -ItemType Directory -Force 'bin' | Out-Null; Get-ChildItem 'ffmpeg_tmp' -Recurse -Include ffmpeg.exe,ffprobe.exe | Copy-Item -Destination 'bin' -Force; Remove-Item 'ffmpeg_dl.zip','ffmpeg_tmp' -Recurse -Force"
  if exist "bin\ffmpeg.exe" ( echo     ffmpeg installed into bin\ ) else ( echo     ffmpeg download failed. Put ffmpeg.exe and ffprobe.exe into the bin folder by hand. )
)

rem ---- 4. Local AI model (optional) ----
echo [4/5] Local AI helper ^(optional; the common requests work without it^)...
where ollama >nul 2>&1
if errorlevel 1 (
  echo     Ollama isn't installed, so the AI helper is skipped. Rules-only mode works fine.
) else (
  ollama list >nul 2>&1
  if errorlevel 1 (
    start "" /B ollama serve >nul 2>&1
    timeout /t 5 /nobreak >nul
  )
  ollama list 2>nul | findstr /i /c:"qwen2.5:3b-instruct" >nul
  if errorlevel 1 (
    choice /C YN /M "    Download the small AI model qwen2.5:3b-instruct (about 1.9 GB)"
    if not errorlevel 2 ollama pull qwen2.5:3b-instruct
  ) else (
    echo     Model already there.
  )
)

rem ---- 5. Dictation (optional) ----
echo [5/5] Offline dictation ^(optional; hold F9 or the Mic button to talk^)...
".venv\Scripts\python.exe" -c "import faster_whisper, sounddevice" >nul 2>&1
if errorlevel 1 (
  choice /C YN /M "    Install dictation (about 250 MB incl. the speech model)"
  if not errorlevel 2 (
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements-dictation.txt
    if errorlevel 1 ( echo     Dictation packages failed to install; typing still works. ) else (
      ".venv\Scripts\python.exe" -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='models/whisper'); print('    speech model ready')"
    )
  )
) else (
  echo     Dictation already installed.
)

echo.
echo ===== Done. Start Sparky with Run.bat =====
pause
exit /b 0

:fail
echo.
echo Setup stopped. Fix the problem above and run Setup.bat again.
pause
exit /b 1
