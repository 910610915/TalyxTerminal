$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv/Scripts/python.exe'
Push-Location -LiteralPath $PSScriptRoot
try {
    & $python -B test23.py -v
    if ($LASTEXITCODE -ne 0) { throw 'Input validation failed' }
    $hashes = Get-Content -Raw -LiteralPath 'sha256.json' | ConvertFrom-Json
    foreach ($file in @('replay23.py','forward.py','render23.py','test23.py')) {
        & $python -B $file
        if ($LASTEXITCODE -ne 0) { throw "$file failed" }
    }
    foreach ($file in @('result.json','forward.json','report.html')) {
        if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hashes."v23/$file") {throw "$file differs from reference"}
    }
    Write-Output 'Offline replay identical to reference.'
} finally {
    Pop-Location
}
