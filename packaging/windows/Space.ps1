[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string] $Destination,
    [Parameter(Mandatory = $true)][string] $Temporary,
    [Parameter(Mandatory = $true)][long] $InstalledBytes,
    [Parameter(Mandatory = $true)][long] $TemporaryBytes,
    [Parameter(Mandatory = $true)][string] $LogFile
)

$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class EquaxisDisk {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool GetVolumePathName(string path, StringBuilder root, int length);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool GetVolumeNameForVolumeMountPoint(string root, StringBuilder name, int length);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool GetDiskFreeSpaceEx(string path, out ulong available, out ulong total, out ulong free);
}
'@

function Get-VolumeSpace([string] $Path) {
    $current = [IO.Path]::GetFullPath($Path)
    while (![IO.Directory]::Exists($current)) {
        $parent = [IO.Directory]::GetParent($current)
        if ($null -eq $parent) { throw "No existing volume for $Path" }
        $current = $parent.FullName
    }
    $buffer = [Text.StringBuilder]::new(32768)
    if (![EquaxisDisk]::GetVolumePathName($current, $buffer, $buffer.Capacity)) {
        throw "Cannot identify the Windows volume for $current"
    }
    $root = $buffer.ToString()
    $identity = $root
    if ([EquaxisDisk]::GetVolumeNameForVolumeMountPoint($root, $buffer, $buffer.Capacity)) {
        $identity = $buffer.ToString()
    }
    [uint64] $available = 0
    [uint64] $total = 0
    [uint64] $free = 0
    if (![EquaxisDisk]::GetDiskFreeSpaceEx($root, [ref] $available, [ref] $total, [ref] $free)) {
        throw "Cannot determine available space on $root"
    }
    return @{ Root = $root; Identity = $identity; Available = $available }
}

function Confirm-Space($Volume, [decimal] $Required) {
    if ($Volume.Available -lt $Required) {
        throw "Insufficient disk space on $($Volume.Root): required $Required, available $($Volume.Available) bytes."
    }
}

try {
    $target = Get-VolumeSpace $Destination
    $scratch = Get-VolumeSpace $Temporary
    if ($target.Identity -ieq $scratch.Identity) {
        Confirm-Space $target ([decimal] $InstalledBytes + $TemporaryBytes)
    }
    else {
        Confirm-Space $target $InstalledBytes
        Confirm-Space $scratch $TemporaryBytes
    }
}
catch {
    $folder = Split-Path -Parent $LogFile
    if ($folder) { New-Item -ItemType Directory -Force -Path $folder | Out-Null }
    $_.Exception.Message | Add-Content -LiteralPath $LogFile -Encoding UTF8
    throw
}
