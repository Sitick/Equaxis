[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string] $Destination,
    [string] $LogFile = (Join-Path $env:LOCALAPPDATA ("Equaxis/logs/deployment-{0}.log" -f [guid]::NewGuid())),
    [ValidateSet('Install', 'Prepare', 'Commit', 'Rollback')][string] $Mode = 'Install',
    [string] $Workspace,
    [string] $PreviousVersion,
    [switch] $AllowDowngrade,
    [string] $SetupAppId,
    [string] $SetupProgId,
    [string] $SetupRegistration,
    [string] $SetupExtension,
    [string] $StartMenuShortcut,
    [string] $DesktopShortcut
)

$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw 'Equaxis requires Windows x64 PowerShell.'
}
$Destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination).TrimEnd('\')
$dataRoot = (Join-Path $env:LOCALAPPDATA 'Equaxis') + '\'
$targetRoot = $Destination + '\'
if ($targetRoot -eq [IO.Path]::GetPathRoot($targetRoot) -or
    $targetRoot.StartsWith($dataRoot, [StringComparison]::OrdinalIgnoreCase) -or
    $dataRoot.StartsWith($targetRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Select an installation directory outside the Equaxis user data directory.'
}
if (($Mode -eq 'Install' -and $Workspace) -or ($Mode -ne 'Install' -and !$Workspace)) {
    throw 'A deployment workspace is supplied only by the installer.'
}
$tempRoot = [IO.Path]::GetFullPath($env:TEMP).TrimEnd('\')
if (!$Workspace) { $Workspace = Join-Path $tempRoot ("equaxis-deploy-" + [guid]::NewGuid()) }
$Workspace = [IO.Path]::GetFullPath($Workspace).TrimEnd('\')
if (!(($Workspace + '\').StartsWith($tempRoot + '\', [StringComparison]::OrdinalIgnoreCase)) -or
    ($Workspace + '\').StartsWith($targetRoot, [StringComparison]::OrdinalIgnoreCase) -or
    $targetRoot.StartsWith(($Workspace + '\'), [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The temporary workspace must be under Windows TEMP and outside the installation directory.'
}
$runtime = Join-Path $Workspace 'python/python.exe'
$optionsFile = Join-Path $Workspace 'options.json'
$log = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogFile)
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null

function Read-PackageManifest {
    $manifest = Get-Content -LiteralPath "$PSScriptRoot/manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($file in $manifest.files.PSObject.Properties) {
        if ($file.Name -notmatch '^(?:[\p{L}\p{N}_+-][\p{L}\p{N}\p{M}_.+ -]*/)*[\p{L}\p{N}_+-][\p{L}\p{N}\p{M}_.+ -]*$') {
            throw "Invalid package path: $($file.Name)"
        }
        $source = Join-Path $PSScriptRoot $file.Name
        if ((Get-FileHash -LiteralPath $source).Hash -ne $file.Value) {
            throw "SHA-256 mismatch: $source"
        }
    }
    if ($manifest.runtime -notmatch '^cpython-[0-9.+]+-x86_64-pc-windows-msvc-install_only_stripped\.tar\.gz$' -or
        $manifest.runtime -notin $manifest.files.PSObject.Properties.Name) {
        throw 'Invalid Python runtime in manifest.'
    }
    return $manifest
}

function Get-SetupRegistration {
    if (!$SetupAppId) { return }
    $prog = "Software\Classes\$SetupProgId"
    $extension = "Software\Classes\$SetupExtension"
    $capabilities = "Software\$SetupRegistration\Capabilities"
    return @{
        uninstall_key = "Software\Microsoft\Windows\CurrentVersion\Uninstall\${SetupAppId}_is1"
        values = @(
            @($prog, ''), @("$prog\DefaultIcon", ''), @("$prog\shell\open\command", ''),
            @($extension, ''), @("$extension\OpenWithProgids", $SetupProgId),
            @($capabilities, 'ApplicationName'), @($capabilities, 'ApplicationDescription'),
            @("$capabilities\FileAssociations", $SetupExtension),
            @('Software\RegisteredApplications', $SetupRegistration)
        )
        shortcuts = @($StartMenuShortcut, $DesktopShortcut)
    }
}

$originalEncoding = [Console]::OutputEncoding
$originalTemp = $env:TEMP
$originalTmp = $env:TMP
$ownWorkspace = $false
try {
    if ($Mode -in 'Install', 'Prepare') {
        $progress = 'EQAXIS_PROGRESS python'
        $progress | Add-Content -LiteralPath $log -Encoding UTF8
        Write-Output $progress
        $manifest = Read-PackageManifest
        "Equaxis $($manifest.version) deployment to $Destination" | Add-Content -LiteralPath $log -Encoding UTF8
        & "$PSScriptRoot/Space.ps1" -Destination $Destination -Temporary $Workspace `
            -InstalledBytes $manifest.space.installed_bytes -TemporaryBytes $manifest.space.temporary_bytes -LogFile $log
        if (!(Test-Path -LiteralPath $Workspace)) {
            New-Item -ItemType Directory -Path $Workspace | Out-Null
            $ownWorkspace = $Mode -eq 'Install'
            & "$env:SystemRoot/System32/tar.exe" -xf (Join-Path $PSScriptRoot $manifest.runtime) -C $Workspace
            if ($LASTEXITCODE -ne 0) { throw 'Could not extract the temporary Python runtime.' }
        }
        $options = @{
            token = [guid]::NewGuid().ToString()
            registered_version = $PreviousVersion
            allow_downgrade = [bool] $AllowDowngrade
            registration = Get-SetupRegistration
        }
        $options | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $optionsFile -Encoding UTF8
    }
    if (!(Test-Path -LiteralPath $runtime -PathType Leaf)) { throw 'Missing temporary Python runtime.' }
    $env:TEMP = $Workspace
    $env:TMP = $Workspace
    # Redirect both native streams without PowerShell 5 turning stderr into a terminating error.
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $ErrorActionPreference = 'Continue'
    & $runtime -X utf8 -I -B "$PSScriptRoot/deployment.py" $Mode $Destination $optionsFile 2>&1 |
        ForEach-Object {
            "$_" | Add-Content -LiteralPath $log -Encoding UTF8 -ErrorAction Stop
            "$_"
        }
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) { throw "Equaxis deployment failed during $Mode." }
}
catch {
    $ErrorActionPreference = 'Stop'
    $_.Exception.Message | Add-Content -LiteralPath $log -Encoding UTF8
    throw "Equaxis deployment failed. See $log."
}
finally {
    [Console]::OutputEncoding = $originalEncoding
    $env:TEMP = $originalTemp
    $env:TMP = $originalTmp
    if ($ownWorkspace) {
        $resolved = (Resolve-Path -LiteralPath $Workspace).Path
        if ((Split-Path -Parent $resolved) -eq $tempRoot -and
            (Split-Path -Leaf $resolved) -match '^equaxis-deploy-[0-9a-f-]{36}$') {
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
}
