@echo off
setlocal
cd /d "%~dp0"
if /i "%~1"=="--remove" (
  python -B scripts\launch_lab.py --uninstall
) else if /i "%~1"=="--status" (
  python -B scripts\launch_lab.py --status
) else (
  python -B scripts\launch_lab.py --install
)
set "installer_result=%errorlevel%"
pause
exit /b %installer_result%
