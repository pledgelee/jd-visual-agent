@echo off
setlocal
set "PYEXE=%LOCALAPPDATA%\JDVisualV1\python.exe"
if not exist "%PYEXE%" set "PYEXE=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
"%PYEXE%" -B "%~dp0jd_visual_access.py" credentials
if errorlevel 1 pause
