@echo off
if /i "%~1"=="--task" goto task
"%~dp0connect.cmd" --authorize "%~1"
exit /b %errorlevel%
:task
"%~dp0connect.cmd" --authorize --task "%~2"
