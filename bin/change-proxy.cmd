@echo off
setlocal
rem The Python child cannot change this sessions env; it writes set-commands here instead.
set "CHANGE_PROXY_SESSION_FILE=%TEMP%\change-proxy-%RANDOM%%RANDOM%.cmd"
set "CHANGE_PROXY_SESSION_SHELL=cmd"
set "CP_RC=1"

rem Plain python first: uv run may try to sync the project over a broken proxy.
where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
  python "%~dp0..\src\proxy\change-proxy.py" %*
  goto :done
)
where uv >nul 2>nul
if %ERRORLEVEL% equ 0 (
  uv run --no-project "%~dp0..\src\proxy\change-proxy.py" %*
  goto :done
)
echo Error: Neither uv nor python was found on your system. >&2
exit /b 1

:done
set "CP_RC=%ERRORLEVEL%"
endlocal & set "_CP_FILE=%CHANGE_PROXY_SESSION_FILE%" & set "_CP_RC=%CP_RC%"
if exist "%_CP_FILE%" call "%_CP_FILE%"
if exist "%_CP_FILE%" del "%_CP_FILE%"
set "_CP_FILE=" & set "_CP_RC=" & exit /b %_CP_RC%
