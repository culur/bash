$AutoCliDir = Join-Path $PSScriptRoot "..\src\auto-cli"
$BinDir = Join-Path $AutoCliDir "bin"
$ExePath = Join-Path $BinDir "acs.exe"

if (-not (Test-Path $ExePath)) {
    if (-not (Get-Command go -ErrorAction SilentlyContinue)) {
        Write-Error "Go toolchain not found. Install Go via mise first: mise use -g go"
        exit 1
    }
    if (-not (Test-Path $BinDir)) {
        New-Item -ItemType Directory -Path $BinDir | Out-Null
    }
    Push-Location $AutoCliDir
    try {
        go build -o "bin\acs.exe" .\cmd\acs
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    } finally {
        Pop-Location
    }
}

& $ExePath @args
exit $LASTEXITCODE
