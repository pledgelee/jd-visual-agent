@echo off
setlocal
cd /d "%~dp0" || exit /b 2
set "PYEXE=%LOCALAPPDATA%\JDVisualV1\python.exe"
if not exist "%PYEXE%" set "PYEXE=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
set "JD_TUNNEL_PYTHON=%PYEXE%"
set "SSH_ASKPASS=.\jd_askpass.cmd"
set "SSH_ASKPASS_REQUIRE=force"
set "RETRIES=0"
echo Keep this window open. Close it to disconnect.
echo PostgreSQL 127.0.0.1:25432   MinIO API http://127.0.0.1:29000
:connect
"%PYEXE%" -B jd_visual_access.py check-ports
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto failed
"%PYEXE%" -B jd_visual_access.py verify-host
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto failed
set "JD_TUNNEL_TARGET="
for /f "delims=" %%T in ('""%PYEXE%" -B jd_visual_access.py tunnel-target"') do set "JD_TUNNEL_TARGET=%%T"
if not defined JD_TUNNEL_TARGET (
  set "RC=2"
  goto failed
)
"%SystemRoot%\System32\OpenSSH\ssh.exe" -F none -N -T ^
  -o "UserKnownHostsFile=\"%LOCALAPPDATA%\JDVisualV1\known_hosts\"" ^
  -o GlobalKnownHostsFile=none -o StrictHostKeyChecking=yes ^
  -o HostKeyAlgorithms=ssh-ed25519 -o UpdateHostKeys=no ^
  -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1 ^
  -o ExitOnForwardFailure=yes -o ConnectTimeout=12 ^
  -o ServerAliveInterval=20 -o ServerAliveCountMax=3 ^
  -o PermitLocalCommand=yes -o "LocalCommand=echo [Ready] MinIO http://127.0.0.1:29001/login" ^
  -L 127.0.0.1:25432:127.0.0.1:25432 ^
  -L 127.0.0.1:29000:127.0.0.1:29000 ^
  -L 127.0.0.1:29001:127.0.0.1:29001 "%JD_TUNNEL_TARGET%"
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" exit /b 0
if not "%RC%"=="255" if not "%RC%"=="1" if not "%RC%"=="-1" goto failed
if %RETRIES% GEQ 3 goto failed
set /a RETRIES+=1 >nul
echo [Disconnected] Exit %RC%. Reconnecting in 2 seconds ^(%RETRIES%/3^)...
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 2"
goto connect

:failed
echo [Stopped] This window is no longer forwarding. Exit code %RC%. Check the message above.
pause
exit /b %RC%
