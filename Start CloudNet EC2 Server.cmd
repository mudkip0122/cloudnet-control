@echo off
setlocal DisableDelayedExpansion
set "SSH_KEY=%USERPROFILE%\.ssh\sheep_jae0_key.pem"
set "SSH_OPTIONS=-o BatchMode=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=32.236.13.91"
set "SSH_HOST=ubuntu@13.238.97.144"
set "SERVICE=cloudnet-control-launcher.service"

if not exist "%SSH_KEY%" (
    echo Missing SSH key: "%SSH_KEY%"
    pause
    exit /b 1
)
call :start

:menu
echo.
choice /c ASRQ /n /m "[A] Start   [S] Stop   [R] Restart   [Q] Close this window: "
if "%errorlevel%"=="1" goto start_from_menu
if "%errorlevel%"=="2" goto stop
if "%errorlevel%"=="3" goto restart
exit /b 0

:start_from_menu
call :start
goto menu

:stop
choice /c YN /n /m "Stop the server and disconnect the GUI and Agents? [Y/N]: "
if not "%errorlevel%"=="1" goto menu
ssh %SSH_OPTIONS% -i "%SSH_KEY%" %SSH_HOST% "sudo -n systemctl stop %SERVICE% && systemctl show --property=ActiveState --value %SERVICE% | grep -x inactive"
if errorlevel 1 (
    echo Could not verify that the server service stopped.
    goto menu
)
echo Server service stopped. The EC2 instance is still running.
goto menu

:restart
choice /c YN /n /m "Restart the server and interrupt GUI and Agent connections? [Y/N]: "
if not "%errorlevel%"=="1" goto menu
ssh %SSH_OPTIONS% -i "%SSH_KEY%" %SSH_HOST% "sudo -n systemctl restart %SERVICE% && systemctl is-active %SERVICE%"
if errorlevel 1 echo Could not verify that the server service restarted.
goto menu

:start
ssh %SSH_OPTIONS% -i "%SSH_KEY%" %SSH_HOST% "if ! systemctl is-active --quiet %SERVICE%; then sudo -n systemctl start %SERVICE% || exit 1; fi; systemctl is-active %SERVICE%"
if errorlevel 1 echo Could not verify that the server service is active.
exit /b
