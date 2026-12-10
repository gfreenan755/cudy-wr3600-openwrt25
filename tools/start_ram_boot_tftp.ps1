#Requires -RunAsAdministrator

param(
    [string]$InterfaceAlias = 'Ethernet 2',
    [string]$ServerAddress = '192.168.11.2',
    [string]$RouterAddress = '192.168.11.1',
    [string]$ImageDirectory = '.work\wr3600-wifi44-skb-control-profile',
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9._-]*\.itb$')][string]$ImageName = 'cudy-wr3600-openwrt-wifi.itb',
    [ValidateRange(0, 3600)][int]$HoldNetworkSeconds = 0,
    [string]$PythonPath
)
$ErrorActionPreference = 'Stop'
$repoPath = Split-Path -Parent $PSScriptRoot
$imageRoot = if ([System.IO.Path]::IsPathRooted($ImageDirectory)) { $ImageDirectory } else { Join-Path $repoPath $ImageDirectory }
$imagePath = Join-Path $imageRoot $ImageName
$sumPath = Join-Path $imageRoot 'SHA256SUMS'
if ($PythonPath) {
    $PythonPath = (Resolve-Path -LiteralPath $PythonPath).ProviderPath
} else {
    $PythonPath = (Get-Command python).Source
}
$adapter = Get-NetAdapter -Name $InterfaceAlias
$interface = Get-NetIPInterface -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4
$addresses = @(Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4)
$subnetPrefix = $ServerAddress.Substring(0, $ServerAddress.LastIndexOf('.') + 1)
$otherAddresses = @($addresses | Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne $ServerAddress })
# The factory router may still have a DHCP lease on the confirmed target NIC.
# Permit that lease in the same /24; never replace another manual address.
if ($otherAddresses.Count -and (
    [int]$interface.Dhcp -ne 1 -or
    @($otherAddresses | Where-Object {
        [string]$_.PrefixOrigin -ne 'Dhcp' -or $_.PrefixLength -ne 24 -or
        -not $_.IPAddress.StartsWith($subnetPrefix)
    }).Count
)) {
    throw 'Target adapter has an unrelated or manually configured IPv4 address; inspect before changing it.'
}
$sumPattern = '^[0-9a-fA-F]{64}  ' + [regex]::Escape($ImageName) + '$'
$sumLine = @(Get-Content -LiteralPath $sumPath | Where-Object { $_ -match $sumPattern })
if ($sumLine.Count -ne 1) { throw 'One verified image checksum is required.' }
$expectedHash = ($sumLine -split '\s+')[0]
if ((Get-FileHash -LiteralPath $imagePath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedHash) {
    throw 'RAM image checksum mismatch.'
}
$ruleName = 'CudyWR3600-RAM-TFTP-' + [guid]::NewGuid().ToString('N')
$restoreDhcp = [int]$interface.Dhcp -eq 1
$addedAddress = $false
$statePath = Join-Path $repoPath '.work\ram-boot-network.json'
$stopPath = Join-Path $repoPath ('.work\' + $ruleName + '.stop')
@{
    InterfaceAlias = $InterfaceAlias
    InterfaceIndex = $adapter.InterfaceIndex
    InterfaceGuid = $adapter.InterfaceGuid.ToString()
    ServerAddress = $ServerAddress
    RouterAddress = $RouterAddress
    RestoreDhcp = $restoreDhcp
    OriginalAddresses = @($addresses | Select-Object IPAddress, PrefixLength, PrefixOrigin)
    ImagePath = $imagePath
    StopFile = $stopPath
    FirewallRule = $ruleName
} | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
try {
    if (-not @($addresses | Where-Object IPAddress -eq $ServerAddress).Count) {
        Set-NetIPInterface -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 -Dhcp Disabled -PolicyStore ActiveStore
        New-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -IPAddress $ServerAddress -PrefixLength 24 -PolicyStore ActiveStore | Out-Null
        $addedAddress = $true
    }
    # A retained test address can also be Tentative while the USB link returns.
    # Wait for DAD on existing addresses as well as newly assigned ones.
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        $address = Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -IPAddress $ServerAddress
        if ([string]$address.AddressState -eq 'Preferred') { break }
        Start-Sleep -Milliseconds 200
    }
    if ([string]$address.AddressState -ne 'Preferred') { throw 'Temporary IPv4 address did not become usable.' }
    New-NetFirewallRule -Name $ruleName -DisplayName 'Cudy WR3600 temporary RAM-boot TFTP' `
        -Direction Inbound -Action Allow -Protocol UDP -LocalAddress $ServerAddress `
        -LocalPort 69 -RemoteAddress $RouterAddress -InterfaceAlias $InterfaceAlias `
        -Program $pythonPath -Profile Any | Out-Null
    Write-Output ('Temporary TFTP network: PC {0}, router {1}, interface {2}' -f $ServerAddress, $RouterAddress, $InterfaceAlias)
    & $pythonPath -u (Join-Path $PSScriptRoot 'serve_ram_boot.py') --bind $ServerAddress --client $RouterAddress --file $imagePath --sha256 $expectedHash
    if ($LASTEXITCODE -ne 0) { throw ('TFTP server exited with code ' + $LASTEXITCODE) }
    if ($ImageName -eq 'wr3600-storage-recovery.itb') {
        $credentialDirectory = Join-Path $repoPath '.work\storage-recovery-credentials'
        $localPassword = Join-Path $imageRoot 'password.txt'
        $passwordFile = Join-Path $credentialDirectory 'password.txt'
        $credentialImageHash = Join-Path $credentialDirectory 'image.sha256'
        if (Test-Path -LiteralPath $localPassword -PathType Leaf) {
            Write-Output ("For recovery SSH, use root and the password saved in {0}" -f $localPassword)
        } elseif ((Test-Path -LiteralPath $passwordFile -PathType Leaf) -and
            (Test-Path -LiteralPath $credentialImageHash -PathType Leaf) -and
            (Get-Content -LiteralPath $credentialImageHash -Raw).Trim() -eq $expectedHash) {
            Write-Output ("For recovery SSH, use root and the password saved in {0}" -f $passwordFile)
        }
    }
    Remove-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
    if ($HoldNetworkSeconds -gt 0) {
        Write-Output ('Transfer complete; holding the temporary Ethernet address for LAN tests for {0} seconds.' -f $HoldNetworkSeconds)
        $holdDeadline = [DateTime]::UtcNow.AddSeconds($HoldNetworkSeconds)
        while ([DateTime]::UtcNow -lt $holdDeadline -and -not (Test-Path -LiteralPath $stopPath)) { Start-Sleep -Seconds 1 }
    }
}
finally {
    Remove-Item -LiteralPath $stopPath -ErrorAction SilentlyContinue
    Remove-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
    if ($addedAddress) {
        Remove-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -IPAddress $ServerAddress -PolicyStore ActiveStore -Confirm:$false -ErrorAction SilentlyContinue
    }
    if ($restoreDhcp) {
        Set-NetIPInterface -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 -Dhcp Enabled -PolicyStore ActiveStore
    }
    Write-Output 'Temporary TFTP rule removed; original Ethernet DHCP mode restored.'
}
