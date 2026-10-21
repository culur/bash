@echo off
setlocal

pushd "%~dp0"

echo ========================================================
echo   Auto-CLI Build Script (ac ^& acs)
echo ========================================================

if not exist "bin" (
    mkdir "bin"
)

echo [1/2] Dang bien dich bin\ac.exe (Infinite Enter)...
go build -o bin\ac.exe .\cmd\ac
if %ERRORLEVEL% NEQ 0 (
    echo [LOI] Khong the bien dich bin\ac.exe
    popd
    exit /b %ERRORLEVEL%
)

echo [2/2] Dang bien dich bin\acs.exe (Auto-Stop ^& .env)...
go build -o bin\acs.exe .\cmd\acs
if %ERRORLEVEL% NEQ 0 (
    echo [LOI] Khong the bien dich bin\acs.exe
    popd
    exit /b %ERRORLEVEL%
)

echo.
echo [THANH CONG] Da tao xong ca 2 file thuc thi doc lap:
echo   - bin\ac.exe   (Auto-CLI: Lap Enter vo tan)
echo   - bin\acs.exe  (Auto-CLI-Stop: Tu ngung khi xong, doc .env)
echo.
echo Ban co the them thu muc 'bin' vao PATH de dung truc tiep lenh 'ac' va 'acs'.
echo ========================================================

popd
