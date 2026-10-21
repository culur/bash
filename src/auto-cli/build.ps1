# Auto-CLI Build Script for PowerShell
$ErrorActionPreference = "Stop"

Push-Location $PSScriptRoot
try {
    Write-Host "========================================================" -ForegroundColor Cyan
    Write-Host "  Auto-CLI Build Script (ac & acs)" -ForegroundColor Cyan
    Write-Host "========================================================" -ForegroundColor Cyan

    if (-not (Test-Path "bin")) {
        New-Item -ItemType Directory -Path "bin" | Out-Null
    }

    Write-Host "[1/2] Dang bien dich bin/ac.exe (Infinite Enter)..." -ForegroundColor Yellow
    go build -o bin/ac.exe ./cmd/ac
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[2/2] Dang bien dich bin/acs.exe (Auto-Stop & .env)..." -ForegroundColor Yellow
    go build -o bin/acs.exe ./cmd/acs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "`n[THANH CONG] Da tao xong ca 2 file thuc thi doc lap:" -ForegroundColor Green
    Write-Host "  - bin/ac.exe   (Auto-CLI: Lap Enter vo tan)" -ForegroundColor White
    Write-Host "  - bin/acs.exe  (Auto-CLI-Stop: Tu ngung khi xong, doc .env)" -ForegroundColor White
    Write-Host "`nBan co the them thu muc 'bin' vao PATH de dung truc tiep lenh 'ac' va 'acs'." -ForegroundColor Gray
    Write-Host "========================================================" -ForegroundColor Cyan
} finally {
    Pop-Location
}
