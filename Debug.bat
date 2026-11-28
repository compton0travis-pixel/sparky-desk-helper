@echo off
rem Same as Run.bat but keeps a console open so you can see errors.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m deskhelper
pause
