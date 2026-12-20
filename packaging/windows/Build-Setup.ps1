[CmdletBinding()]
param(
    [string] $Cache,
    [string] $Output
)

$ErrorActionPreference = 'Stop'
if (-not $Output) { $Output = [IO.Path]::GetFullPath("$PSScriptRoot/../../dist") }
$build = (New-Item -ItemType Directory -Force "$PSScriptRoot/../../build").FullName
$outputPath = (New-Item -ItemType Directory -Force $Output).FullName
$work = (New-Item -ItemType Directory (Join-Path $build ([guid]::NewGuid().ToString()))).FullName
$toolDir = Join-Path $build 'inno-6.4.3'
$compiler = Join-Path $toolDir 'ISCC.exe'
$toolCache = (New-Item -ItemType Directory -Force "$build/inno-input").FullName
$toolSource = 'https://github.com/jrsoftware/issrc/releases/download/is-6_4_3/innosetup-6.4.3.exe'
$toolHash = 'f3c42116542c4cc57263c5ba6c4feabfc49fe771f2f98a79d2f7628b8762723b'

try {
    if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
        $tool = Join-Path $toolCache 'innosetup-6.4.3.exe'
        if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) {
            $download = Join-Path $work 'innosetup-6.4.3.exe'
            & "$env:SystemRoot/System32/curl.exe" --fail --location --silent --show-error --retry 2 $toolSource -o $download
            if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $download).Hash -ne $toolHash) {
                throw 'Inno Setup download failed SHA-256 verification.'
            }
            Move-Item -LiteralPath $download -Destination $tool
        }
        if ((Get-FileHash -LiteralPath $tool).Hash -ne $toolHash) { throw 'Inno Setup SHA-256 mismatch.' }
        $options = @('/PORTABLE=1', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/DIR="' + $toolDir + '"'))
        $process = Start-Process -FilePath $tool -ArgumentList $options -WindowStyle Hidden -Wait -PassThru
        if ($process.ExitCode -ne 0) { throw "Portable Inno Setup failed ($($process.ExitCode))." }
    }
    if ((Get-FileHash -LiteralPath $compiler).Hash -ne '8a430b74fd1ecef5651f514a62b5341b0c65e1a53ffe5ba33cc26cf57e67029f') {
        throw 'Portable ISCC.exe SHA-256 mismatch.'
    }

    & "$PSScriptRoot/Build.ps1" -Cache $Cache -Output $work
    $archives = @(Get-ChildItem -LiteralPath $work -File -Filter 'Equaxis-*-windows-x64.zip')
    if ($archives.Count -ne 1 -or
        $archives[0].Name -notmatch '^Equaxis-((\d+\.\d+\.\d+)(?:a(\d+))?)-windows-x64\.zip$') {
        throw 'No standalone package with a recognized Equaxis version.'
    }
    $version = $Matches[1]
    $revision = if ($Matches[3]) { $Matches[3] } else { '0' }
    $numericVersion = "$($Matches[2]).$revision"
    $payload = Join-Path $work 'payload.zip'
    Move-Item -LiteralPath $archives[0].FullName -Destination $payload

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($payload)
    try {
        $reader = [IO.StreamReader]::new($archive.GetEntry('manifest.json').Open())
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json }
        finally { $reader.Dispose() }
        $unpackedBytes = ($archive.Entries | Measure-Object -Property Length -Sum).Sum
    }
    finally { $archive.Dispose() }
    $payloadBytes = (Get-Item -LiteralPath $payload).Length
    $spaceScript = Join-Path $PSScriptRoot 'Space.ps1'
    $estimatedBytes = [long] $manifest.space.installed_bytes
    $temporaryBytes = [long] $manifest.space.temporary_bytes + $payloadBytes + $unpackedBytes
    # Inno includes both embedded files in the wizard's baseline size.
    $extraBytes = [Math]::Max(0, $estimatedBytes - $payloadBytes - (Get-Item -LiteralPath $spaceScript).Length)
    $licensePage = Join-Path $work 'equaxis-license.txt'
    $license = Get-Content -LiteralPath "$PSScriptRoot/../../LICENSE" -Raw -Encoding UTF8
    $exception = Get-Content -LiteralPath "$PSScriptRoot/../../LICENSE-EXCEPTION.txt" -Raw -Encoding UTF8
    $summary = Get-Content -LiteralPath "$PSScriptRoot/../../src/equaxis/resources/help/licenses.md" -Raw -Encoding UTF8
    $summary = ($summary -replace '(?m)^#{1,2} ', '') -replace '\r?\n', "`r`n"
    [IO.File]::WriteAllText($licensePage, ($summary.TrimEnd(), $exception.TrimEnd(), $license -join "`r`n`r`n"),
                            [Text.UTF8Encoding]::new($true))
    & $compiler "/O$work" "/DPayload=$payload" "/DAppVersion=$version" "/DNumericVersion=$numericVersion" "/DEquaxisLicense=$licensePage" `
        "/DInstalledBytes=$estimatedBytes" "/DTemporaryBytes=$temporaryBytes" "/DExtraBytes=$extraBytes" "$PSScriptRoot/Equaxis.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed ($LASTEXITCODE)." }

    $name = "Equaxis-$version-windows-x64-Setup.exe"
    $artifact = Join-Path $outputPath $name
    Copy-Item -LiteralPath (Join-Path $work $name) -Destination $artifact
    $hash = (Get-FileHash -LiteralPath $artifact).Hash.ToLowerInvariant()
    "$hash  $name" | Set-Content -LiteralPath "$artifact.sha256" -Encoding ASCII
    "$artifact ($((Get-Item -LiteralPath $artifact).Length) bytes)"
    "SHA-256 $hash"
}
finally {
    $resolved = (Resolve-Path -LiteralPath $work).Path
    if ((Split-Path -Parent $resolved) -eq $build -and ((Split-Path -Leaf $resolved) -as [guid])) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
