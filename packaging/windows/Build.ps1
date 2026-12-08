[CmdletBinding()]
param(
    [string] $Cache,
    [string] $Output
)

$ErrorActionPreference = 'Stop'
if (-not $Cache) { $Cache = [IO.Path]::GetFullPath("$PSScriptRoot/../../build/windows-input") }
if (-not $Output) { $Output = [IO.Path]::GetFullPath("$PSScriptRoot/../../dist") }
if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw 'Build requires Windows x64 PowerShell.'
}

$lock = Get-Content -LiteralPath "$PSScriptRoot/components.json" -Raw | ConvertFrom-Json
$cachePath = (New-Item -ItemType Directory -Force $Cache).FullName
$outputPath = (New-Item -ItemType Directory -Force $Output).FullName
$work = (New-Item -ItemType Directory (Join-Path $cachePath ([guid]::NewGuid().ToString()))).FullName
$curl = "$env:SystemRoot/System32/curl.exe"
$tar = "$env:SystemRoot/System32/tar.exe"

function Get-Component($component) {
    $file = Join-Path $cachePath $component.file
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        $download = Join-Path $work $component.file
        & $curl --fail --location --silent --show-error --retry 2 $component.url -o $download
        if ($LASTEXITCODE -ne 0) { throw "Download failed: $($component.file)" }
        if ((Get-FileHash -LiteralPath $download).Hash -ne $component.sha256) {
            throw "SHA-256 mismatch: $download"
        }
        Move-Item -LiteralPath $download -Destination $file
    }
    if ((Get-FileHash -LiteralPath $file).Hash -ne $component.sha256) {
        throw "SHA-256 mismatch: $file"
    }
    return $file
}

try {
    $runtime = Get-Component $lock.runtime
    foreach ($component in @($lock.build) + @($lock.wheels) + @($lock.notices)) {
        $null = Get-Component $component
    }
    & $tar -xf $runtime -C $work
    if ($LASTEXITCODE -ne 0) { throw 'Could not extract the locked Python runtime.' }
    & "$work/python/python.exe" -I -B "$PSScriptRoot/package.py" build $cachePath $work $outputPath
    if ($LASTEXITCODE -ne 0) { throw 'Windows package build failed.' }
}
finally {
    $resolved = (Resolve-Path -LiteralPath $work).Path
    if ((Split-Path -Parent $resolved) -eq $cachePath -and ((Split-Path -Leaf $resolved) -as [guid])) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
