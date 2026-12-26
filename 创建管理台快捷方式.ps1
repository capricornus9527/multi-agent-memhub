[CmdletBinding()]
param([string]$Root, [switch]$Isolated)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$runtime = Join-Path $PSScriptRoot 'runtime\python.exe'
$manifest = Join-Path $PSScriptRoot 'MANIFEST.json'
if ((Test-Path -LiteralPath $runtime -PathType Leaf) -or (Test-Path -LiteralPath $manifest -PathType Leaf)) {
    $files = (Get-Content -LiteralPath $manifest -Raw -Encoding UTF8 | ConvertFrom-Json).files
    $program = @('MemoBridge.exe', 'MemHub.exe') | Where-Object { $files.$_ }
    if ($program -or (Test-Path -LiteralPath $runtime -PathType Leaf)) {
        if (@($program).Count -ne 1) { throw 'Cannot identify the desktop package. Check the installation and rebuild the shortcut.' }
        foreach ($name in $program, 'runtime/python.exe', 'hub.py') {
            $file = Get-Item -LiteralPath (Join-Path $PSScriptRoot $name)
            if ($file.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
                (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne $files.$name) {
                throw "Package mismatch: $name. Check the installation and rebuild the shortcut."
            }
        }
        $python = $runtime
    }
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Missing project interpreter: $python"
}
$options = @()
if ($PSBoundParameters.ContainsKey('Root')) {
    if ([string]::IsNullOrWhiteSpace($Root)) { throw 'Root must be an absolute path.' }
    $options += '--root', $Root
}
if ($Isolated) { $options += '--isolated' }
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'hub.py') @options launcher
if ($LASTEXITCODE -ne 0) { throw "MemoBridge launcher failed ($LASTEXITCODE)" }
