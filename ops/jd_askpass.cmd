@echo off
setlocal
if not defined JD_TUNNEL_TARGET exit /b 1
if not "%~1"=="%JD_TUNNEL_TARGET%'s password: " exit /b 1
if not "%SSH_ASKPASS%"==".\jd_askpass.cmd" exit /b 1
if not defined JD_TUNNEL_PYTHON exit /b 1
"%JD_TUNNEL_PYTHON%" -B "%~dp0jd_visual_access.py" ssh-askpass
