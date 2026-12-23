# Install a PowerShell launcher in an existing user directory on PATH.
param([Parameter(Mandatory)][string]$Directory)
$ErrorActionPreference = 'Stop'
$target = Join-Path (Resolve-Path -LiteralPath $Directory).Path 'cpp-cert.ps1'
if (Get-Command cpp-cert -ErrorAction SilentlyContinue) {
    throw 'The command cpp-cert already exists.'
}
$python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
$scriptPath = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'cpp_cert.py')).Path
$line = "& '" + $python.Replace("'", "''") + "' -X utf8 '" + $scriptPath.Replace("'", "''") + "' @args"
$bytes = [Text.Encoding]::UTF8.GetBytes([char]0xFEFF + $line + "`r`nexit `$LASTEXITCODE`r`n")
$stream = [IO.File]::Open($target, [IO.FileMode]::CreateNew)
try {
    $stream.Write($bytes, 0, $bytes.Length)
} finally {
    $stream.Dispose()
}
Write-Output $target
