@echo off
cd /d "%~dp0"
if exist .venv\Scripts\python.exe goto deps
py -3 -m venv .venv || goto fail
:deps
if exist .venv\installed.txt goto run
.venv\Scripts\python.exe -m pip install -r requirements.txt || goto fail
echo OK > .venv\installed.txt
:run
.venv\Scripts\python.exe main.py || goto fail
exit /b
:fail
echo Check Python and the messages above. First installation requires internet.
pause
