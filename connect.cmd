@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Please install Python 3.10 or newer, then reopen this file.
  pause
  exit /b 1
)
if /i "%~1"=="--authorize" goto start
if exist "runtime\mcp-ensp.json" goto connect
python -B scripts\connect_lab.py --setup
if errorlevel 1 goto finish
python -B scripts\connect_lab.py --probe
if errorlevel 1 goto finish
:connect
python -B scripts\connect_lab.py
goto finish
:start
if /i "%~2"=="--task" goto task
if not "%~2"=="" goto topology
python -B scripts\connect_lab.py --authorize --auto-project
goto finish
:task
python -B scripts\connect_lab.py --authorize --auto-project --task "%~3"
goto finish
:topology
if exist "%~2\." goto workspace
python -B scripts\connect_lab.py --authorize --topology "%~2"
goto finish
:workspace
python -B scripts\connect_lab.py --authorize --workspace "%~2"
:finish
set "connector_result=%errorlevel%"
pause
exit /b %connector_result%
