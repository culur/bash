@echo off
setlocal

set "AUTO_CLI_DIR=%~dp0..\src\auto-cli"
set "EXE_PATH=%AUTO_CLI_DIR%\bin\acs.exe"

if not exist "%EXE_PATH%" (
  where go >nul 2>nul
  if errorlevel 1 (
    echo Error: Go toolchain not found. Install Go via mise first: mise use -g go >&2
    exit /b 1
  )
  if not exist "%AUTO_CLI_DIR%\bin" mkdir "%AUTO_CLI_DIR%\bin"
  pushd "%AUTO_CLI_DIR%"
  go build -o "bin\acs.exe" .\cmd\acs
  if errorlevel 1 (
    popd
    exit /b 1
  )
  popd
)

"%EXE_PATH%" %*
exit /b %ERRORLEVEL%
