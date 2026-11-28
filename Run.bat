@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" call Setup.bat
rem After updating in place (new zip extracted over this folder): install any new packages once, quietly.
if exist ".venv\Scripts\python.exe" if exist "DEPS_VERSION" (
  fc "DEPS_VERSION" ".venv\deps_stamp.txt" >nul 2>&1
  if errorlevel 1 (
    echo Updating Desk Helper packages ^(one time^)...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt && copy /y "DEPS_VERSION" ".venv\deps_stamp.txt" >nul
  )
)
if exist ".venv\Scripts\pythonw.exe" start "" ".venv\Scripts\pythonw.exe" -m deskhelper
