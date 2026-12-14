$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Missing project interpreter: $python"
}
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'hub.py') launcher
if ($LASTEXITCODE -ne 0) { throw "MemHub launcher failed ($LASTEXITCODE)" }
