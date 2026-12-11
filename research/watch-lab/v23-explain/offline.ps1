$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv/Scripts/python.exe'
Push-Location -LiteralPath $PSScriptRoot
try {
    $before = Get-Content -Raw -LiteralPath 'manifest.json' | ConvertFrom-Json
    foreach ($file in @('core.py','audit.py','test_isolation.py','build.py')) {
        & $python -B $file
        if ($LASTEXITCODE -ne 0) { throw "$file failed" }
    }
    foreach ($file in @('audit.json','report.html')) {
        if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $before."v23-explain/$file") {throw "$file changed"}
    }
    Write-Output 'Reproduced offline.'
} finally {
    Pop-Location
}
