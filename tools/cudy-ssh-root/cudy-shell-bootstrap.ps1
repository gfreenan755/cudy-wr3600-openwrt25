& {
    $ErrorActionPreference = "Stop"

    $SshPublicKeyFile = Join-Path $HOME ".ssh\cudy_wr3600e.pub"
    $Desktop = [Environment]::GetFolderPath("Desktop")
    $OvpnFile = Join-Path $Desktop "cudy-shell-bootstrap.ovpn"

    if (-not (Test-Path $SshPublicKeyFile)) {
        throw "SSH public key not found: $SshPublicKeyFile"
    }

    $KeyParts = (Get-Content $SshPublicKeyFile -Raw).Trim() -split '\s+'

    if ($KeyParts.Count -lt 2) {
        throw "Invalid SSH public key"
    }

    $PublicKey = ($KeyParts | Select-Object -First 2) -join " "

    $bytes = New-Object byte[] 256
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()

    try {
        $rng.GetBytes($bytes)
    }
    finally {
        $rng.Dispose()
    }

    $hex = -join ($bytes | ForEach-Object {
        $_.ToString("x2")
    })

    $StaticLines = @(
        "-----BEGIN OpenVPN Static key V1-----"
    )

    for ($i = 0; $i -lt $hex.Length; $i += 32) {
        $StaticLines += $hex.Substring($i, 32)
    }

    $StaticLines += "-----END OpenVPN Static key V1-----"

    $OvpnLines = @(
        'dev tun'
        'proto udp'
        'remote 127.0.0.1 9'
        'ifconfig 10.254.246.1 10.254.246.2'
        'nobind'
        'persist-key'
        'persist-tun'
        'cipher AES-256-CBC'
        'auth SHA256'
        'verb 3'
        ('setenv "kk" "{0}"' -f $PublicKey)
        'setenv "user_up" "umask 077&&echo $kk >/etc/dropbear/authorized_keys&&(test -s /etc/dropbear/h||/usr/bin/dropbearkey -t ed25519 -f /etc/dropbear/h)&&/usr/sbin/dropbear -r /etc/dropbear/h -s -j -k -p 192.168.10.1:2222&&logger -t cs OK&&true"'
        '<secret>'
    )

    $OvpnLines += $StaticLines
    $OvpnLines += '</secret>'

    [System.IO.File]::WriteAllLines(
        $OvpnFile,
        $OvpnLines,
        (New-Object System.Text.UTF8Encoding($false))
    )

    Write-Host ""
    Write-Host "Created:"
    Write-Host $OvpnFile
}