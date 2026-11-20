$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ScriptPath = Join-Path $ScriptDir "..\src\proxy\change-proxy.py"

# The Python child cannot change this sessions env; it writes set-commands here instead.
$SessionFile = Join-Path ([IO.Path]::GetTempPath()) "change-proxy-$PID-$(Get-Random).ps1"
$env:CHANGE_PROXY_SESSION_FILE = $SessionFile
$env:CHANGE_PROXY_SESSION_SHELL = "pwsh"

try {
    # Plain python first: uv run may try to sync the project over a broken proxy.
    if (Get-Command python -ErrorAction SilentlyContinue) {
        python "$ScriptPath" @args
    } elseif (Get-Command uv -ErrorAction SilentlyContinue) {
        uv run --no-project "$ScriptPath" @args
    } else {
        Write-Error "Neither uv nor python was found on your system."
        exit 1
    }
    $ExitCode = $LASTEXITCODE
} finally {
    Remove-Item Env:CHANGE_PROXY_SESSION_FILE, Env:CHANGE_PROXY_SESSION_SHELL -ErrorAction SilentlyContinue
}

if (Test-Path -LiteralPath $SessionFile) {
    . $SessionFile
    Remove-Item -LiteralPath $SessionFile -Force
}
exit $ExitCode
