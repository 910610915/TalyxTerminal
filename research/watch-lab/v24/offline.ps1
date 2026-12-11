$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv/Scripts/python.exe'
Push-Location -LiteralPath $PSScriptRoot
try {
    foreach ($file in @('run24.py','crash.py','diagnostics.py','test24.py','verify24.py','build.py')) {
        & $python -B $file
        if ($LASTEXITCODE -ne 0) { throw "$file failed" }
    }
} finally { Pop-Location }

