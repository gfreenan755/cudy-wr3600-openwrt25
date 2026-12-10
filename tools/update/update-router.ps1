#Requires -Version 5.1

[CmdletBinding()]
param(
    [string]$UpdateFolder,
    [string]$RouterAddress = '192.168.11.1',
    [ValidateRange(1, 65535)][int]$Port = 2222,
    [string]$KeyPath,
    [switch]$PasswordAuth,
    [switch]$Check
)

$ErrorActionPreference = 'Stop'
if (-not $UpdateFolder) {
    $UpdateFolder = (Read-Host 'Update folder').Trim().Trim('"')
}
$bundle = Get-Item -LiteralPath $UpdateFolder
if ($bundle -isnot [System.IO.DirectoryInfo]) { throw 'Select a local update folder.' }

$files = Get-ChildItem -LiteralPath $bundle.FullName -File
$roots = @($files | Where-Object { $_.Extension -eq '.squashfs' -and $_.Name -ne 'rootfs1.squashfs' })
$boots = @($files | Where-Object Name -Match '(^bootfs-release|(^|[-_])bootfs)\.(itb|idb)$')
if ($roots.Count -ne 1 -or $boots.Count -gt 1) {
    throw 'Expected one .squashfs and at most one bootfs .itb or .idb in the update folder.'
}
$root = $roots[0]
$boot = $null
if ($boots.Count -eq 1) { $boot = $boots[0] }

$requiredBootHash = '-'
if (-not $boot) {
    $manifestPath = Join-Path $bundle.FullName 'manifest.json'
    if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
        $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
        $requiredBootHash = $manifest.required_bootfs_sha256
    }
    if ($requiredBootHash -notmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'A rootfs-only update requires required_bootfs_sha256 in manifest.json.'
    }
    $requiredBootHash = $requiredBootHash.ToLowerInvariant()
}

$rootHash = (Get-FileHash -LiteralPath $root.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
$bootHash = '-'
$images = @{ $root.Name = $rootHash }
if ($boot) {
    $bootHash = (Get-FileHash -LiteralPath $boot.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $images[$boot.Name] = $bootHash
}

function Assert-ImageMagic ([System.IO.FileInfo]$Image, [string]$Magic) {
    $header = [byte[]]::new(4)
    $stream = $Image.OpenRead()
    try {
        if ($stream.Read($header, 0, $header.Length) -ne $header.Length -or
            [BitConverter]::ToString($header) -ne $Magic) {
            throw "Unexpected image format in $($Image.Name)."
        }
    }
    finally { $stream.Dispose() }
}

Assert-ImageMagic $root '68-73-71-73'
if ($boot) { Assert-ImageMagic $boot 'D0-0D-FE-ED' }

if ($Check) {
    $sums = Get-Content -LiteralPath (Join-Path $bundle.FullName 'SHA256SUMS')
    foreach ($name in $images.Keys) {
        $entry = '^([0-9a-fA-F]{64}) [ *](?:\./)?' + [regex]::Escape($name) + '$'
        $lines = @($sums | Where-Object { $_ -cmatch $entry })
        if ($lines.Count -ne 1 -or $lines[0].Substring(0, 64) -ne $images[$name]) {
            throw "Missing or mismatched SHA256SUMS entry for $name."
        }
    }
}

if ($RouterAddress -notmatch '\A[a-zA-Z0-9][a-zA-Z0-9.-]*\z') {
    throw 'Use an IPv4 address or hostname for the router.'
}
$authOptions = if ($PasswordAuth) {
    if ($PSBoundParameters.ContainsKey('KeyPath')) { throw 'Choose either -PasswordAuth or -KeyPath.' }
    @('-o', 'BatchMode=no', '-o', 'PubkeyAuthentication=no', '-o', 'PasswordAuthentication=yes',
        '-o', 'KbdInteractiveAuthentication=yes', '-o', 'PreferredAuthentications=password,keyboard-interactive')
} else {
    if (-not $PSBoundParameters.ContainsKey('KeyPath')) {
        $KeyPath = Join-Path $PSScriptRoot 'keys\id_ed25519'
        $legacyKey = Join-Path $env:USERPROFILE '.cudy-install\id_ed25519'
        if (-not (Test-Path -LiteralPath $KeyPath -PathType Leaf) -and
            (Test-Path -LiteralPath $legacyKey -PathType Leaf)) {
            $KeyPath = $legacyKey
        }
    }
    if (-not (Test-Path -LiteralPath $KeyPath -PathType Leaf)) {
        throw "SSH private key missing at '$KeyPath'. Pass -KeyPath for an authorized key, or see tools/update/README.md for password login."
    }
    @('-i', (Resolve-Path -LiteralPath $KeyPath).ProviderPath, '-o', 'IdentitiesOnly=yes')
}
$ssh = (Get-Command ssh.exe -CommandType Application | Select-Object -First 1).Source
$scp = (Get-Command scp.exe -CommandType Application | Select-Object -First 1).Source
$router = "root@$RouterAddress"
$stage = '/tmp/wr3600-update.' + [guid]::NewGuid().ToString('N')
$writer = Join-Path $PSScriptRoot 'write-slot2.sh'
$knownHosts = [System.IO.Path]::GetTempFileName()
$sshOptions = $authOptions + @('-o', "UserKnownHostsFile='$knownHosts'", '-o', 'GlobalKnownHostsFile=none',
    '-o', 'HostKeyAlgorithms=ssh-ed25519',
    '-o', 'StrictHostKeyChecking=ask', '-o', 'ConnectTimeout=10',
    '-o', 'ServerAliveInterval=15')

function Send-UpdateFile ([string]$Source, [string]$Name) {
    & $scp -O -P $Port @sshOptions $Source "${router}:${stage}/$Name"
    if ($LASTEXITCODE -ne 0) { throw "Upload failed for $Name." }
}

$staged = $false
$writerStarted = $false
try {
    Write-Host 'Compare the SSH fingerprint with the maintenance UART before accepting it.'
    Write-Host "Connecting to $router on port $Port for a slot-2 update."
    & $ssh -p $Port @sshOptions $router (
        "grep -qx ubi-maintenance-ram /etc/cudy-storage-mode && " +
        "grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts && mkdir -m 700 $stage"
    )
    if ($LASTEXITCODE -ne 0) {
        if ($PasswordAuth) { throw 'Staging failed. Verify the router is in maintenance RAM and root password login is enabled.' }
        throw 'Staging failed. Check SSH and boot the WR3600 maintenance RAM image.'
    }
    $staged = $true

    Send-UpdateFile $writer 'write-slot2.sh'
    Send-UpdateFile $root.FullName 'rootfs.squashfs'
    if ($boot) { Send-UpdateFile $boot.FullName 'bootfs.itb' }

    $mode = if ($Check) { 'check-and-apply' } else { 'apply' }
    $writerStarted = $true
    $complete = $false
    & $ssh -p $Port @sshOptions $router "sh $stage/write-slot2.sh $mode $rootHash $bootHash $requiredBootHash" |
        ForEach-Object {
            if ($_ -ceq 'WR3600_SLOT2_UPDATE_COMPLETE') { $complete = $true }
            else { Write-Host $_ }
        }
    if ($LASTEXITCODE -ne 0 -or -not $complete) {
        throw 'Slot-2 update did not report verified completion. Stay in maintenance RAM before retrying.'
    }
    Write-Host 'Slot 2 verified. Reboot the router when ready.'
}
finally {
    if ($staged -and -not $writerStarted) {
        & $ssh -p $Port @sshOptions $router (
            "rm -f $stage/write-slot2.sh $stage/rootfs.squashfs $stage/bootfs.itb && rmdir $stage"
        )
    }
    Remove-Item -LiteralPath $knownHosts -Force
}
