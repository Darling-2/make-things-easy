#!/usr/bin/env pwsh
# agent-stack Windows native launcher (PowerShell).
# Picks the py launcher when available, otherwise python, and delegates to
# bin/agent-stack.py. Arguments and paths with spaces are passed verbatim.
$ErrorActionPreference = "Stop"

$launcher = Join-Path $PSScriptRoot "agent-stack.py"

if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $launcher @args
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python $launcher @args
} else {
    Write-Error "agent-stack: Python 3.10+ not found (install Python or the py launcher)."
    exit 127
}

exit $LASTEXITCODE
