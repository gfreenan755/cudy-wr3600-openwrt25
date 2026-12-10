#Requires -Version 5.1
#Requires -RunAsAdministrator

[CmdletBinding()]
param(
    [string]$UpdateFolder,
    [string]$ImageName,
    [string]$InterfaceAlias = 'Ethernet 2',
    [ValidateRange(0, 3600)][int]$HoldNetworkSeconds = 1800
)

$ErrorActionPreference = 'Stop'
if (-not $UpdateFolder) {
    $UpdateFolder = (Read-Host 'RAM build folder').Trim().Trim('"')
}
if (-not $UpdateFolder) { throw 'Select a RAM build folder.' }
$bundle = Get-Item -LiteralPath $UpdateFolder
if ($bundle -isnot [System.IO.DirectoryInfo]) { throw 'Select a local RAM build folder.' }

$validationPath = Join-Path $bundle.FullName 'image-validation.json'
$validation = if (Test-Path -LiteralPath $validationPath -PathType Leaf) {
    Get-Content -LiteralPath $validationPath -Raw | ConvertFrom-Json
}

$images = @(Get-ChildItem -LiteralPath $bundle.FullName -File -Filter '*.itb' | Where-Object {
    $_.Name -match '^[A-Za-z0-9][A-Za-z0-9._-]*\.itb$' -and
    $_.Name -notmatch 'bootfs|recovery|maintenance|external-root|DO-NOT-FLASH' -and (
        $_.Name -match '(?:-ram|^cudy-wr3600-(?:openwrt-wifi|diagnostic))\.itb$' -or
        ($validation.installation -eq 'RAM only' -and $_.Name -eq $validation.image)
    )
} | Sort-Object Name)

if (-not $images.Count) { throw 'No self-contained RAM test FIT found in this folder.' }
if (-not $ImageName -and $images.Count -gt 1) {
    Write-Host 'Available RAM images'
    $images | ForEach-Object { Write-Host "  $($_.Name)" }
    $ImageName = (Read-Host 'Image filename').Trim()
    if (-not $ImageName) { throw 'Select a RAM image filename.' }
}
if ($ImageName) { $images = @($images | Where-Object Name -eq $ImageName) }
if ($images.Count -ne 1) { throw 'Select one of the RAM FIT filenames in this folder.' }
$image = $images[0].Name

if ($image -eq $validation.image -and (
    ($validation.installation -and $validation.installation -ne 'RAM only') -or
    ($validation.storage_mode -and $validation.storage_mode -notin 'none', 'read-only', 'read-only-ubi')
)) { throw 'The build metadata does not identify a read-only RAM test image.' }

$tools = Split-Path -Parent $PSScriptRoot
$repo = Split-Path -Parent $tools
$python = (Resolve-Path -LiteralPath (Join-Path $repo '.venv\Scripts\python.exe')).ProviderPath
$tftp = Join-Path $tools 'start_ram_boot_tftp.ps1'
$diagnostic = $image -eq 'cudy-wr3600-diagnostic.itb'
$address = if ($diagnostic) { '0x02000000' } else { '0x04000000' }

Write-Host 'Interrupt U-Boot with csp over UART. Wait for TFTP READY before running these commands.'
Write-Host 'setenv ipaddr 192.168.11.1'
Write-Host 'setenv serverip 192.168.11.2'
Write-Host 'setenv netmask 255.255.255.0'
Write-Host 'setenv autostart no'
if (-not $diagnostic -and ($image -ne $validation.image -or
    $validation.ram_boot_requires_explicit_bootargs -ne $false)) {
    Write-Host 'setenv bootargs console=ttyAMA0,115200 earlycon=pl011,0xff812000 rdinit=/init loglevel=7 panic=5'
}
Write-Host "tftpboot $address $image && iminfo $address && bootm $address#conf_cudy_r77"

& $tftp -InterfaceAlias $InterfaceAlias -ImageDirectory $bundle.FullName -ImageName $image `
    -HoldNetworkSeconds $HoldNetworkSeconds -PythonPath $python
