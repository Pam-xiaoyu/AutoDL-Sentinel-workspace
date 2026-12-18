@echo off
rem AutoDL Sentinel + training workbench launcher (desktop shortcut points here).
rem If the service is already listening: just open the browser.
rem Otherwise: start it minimized via PowerShell and wait for the port.
setlocal EnableExtensions
cd /d "%~dp0"

set "URLPORT=8765"

call :is_up
if not errorlevel 1 goto :open

echo [Sentinel] Service not running, starting it...
rem Tell launch.py not to open its own browser tab; we open it below once the port is up.
powershell -NoProfile -Command "$env:AUTODLSENTINEL_NO_BROWSER='1'; Start-Process -FilePath 'cmd.exe' -ArgumentList '/c','call','%~dp0start.bat' -WorkingDirectory '%~dp0' -WindowStyle Minimized" >nul 2>nul

set /a TRIES=0
:wait
call :is_up
if not errorlevel 1 goto :open
set /a TRIES+=1
if %TRIES% GEQ 120 goto :fail
ping -n 1 -w 500 127.0.0.1 >nul
goto :wait

:open
start "" "http://127.0.0.1:%URLPORT%/"
exit /b 0

:fail
echo [Sentinel] Service did not start in time. Run start.bat to see the error.
start "" cmd /c call "%~dp0start.bat"
pause
exit /b 1

:is_up
powershell -NoProfile -Command "try{$c=New-Object Net.Sockets.TcpClient('127.0.0.1',%URLPORT%);$c.Close();exit 0}catch{exit 1}" >nul 2>nul
if errorlevel 1 exit /b 1
exit /b 0
