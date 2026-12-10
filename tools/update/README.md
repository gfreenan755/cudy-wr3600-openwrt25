# Update or boot firmware on Cudy WR3600 V1/R77

Use the SSH wizard for normal updates. For Recovery + OpenWrt, select
**Update OpenWrt through recovery** and use the sysupgrade TAR from
`releases/v9-public-candidate-r2`. For Keep Factory, use **Boot stock to
update OpenWrt** and select the firmware bundle from the factory side.
[Update OpenWrt](../../INSTALL.en.md#update-openwrt)

## Boot into storage maintenance RAM

The emergency UART/TFTP procedure boots the `wr3600-storage-recovery.itb`
that the wizard saved in `.work/slot1-recovery/<router-fingerprint>/`.
[Recovery assets](../../BUILDING.en.md#prepare-recovery-assets) ·
[Boot storage recovery into RAM](../recovery/README.md#boot-storage-recovery-into-ram)

## Update slot 2

Use the standalone updater for offline slot-2 repair when needed. After
booting storage maintenance RAM, verify the SSH host fingerprint shown on
the UART console. From PowerShell in the repository root, run:

```powershell
.\tools\update\update-router.ps1 -UpdateFolder 'releases/v9-public-candidate-r2' -Check -PasswordAuth
```

The updater uses root SSH at `192.168.11.1:2222` and the matching bootfs and
rootfs in the specified folder. It verifies the checksums, volume capacity
and flash readback. The updater preserves the existing overlay and the boot
selection. Once it reports **Slot 2 verified**, boot and check slot 2.
[Boot a working installed slot once](../recovery/README.md#boot-a-working-installed-slot-once)

## SSH password login

Use `password.txt` from the directory containing the personalized FIT.
Verify the
host fingerprint before logging in. The UART shell can set a different
password for the current RAM session with `recovery-ssh-password`.

## Boot a test build in RAM

Build or obtain a read-only RAM FIT with its `SHA256SUMS`. From an
administrator PowerShell window in the repository root, choose the PC
adapter connected to a LAN port. This example uses the standard OpenWrt
25.12 wired diagnostic output:

```powershell
.\tools\update\boot-ram.ps1 -InterfaceAlias 'Ethernet 2' `
    -UpdateFolder '.work/openwrt-25.12.6-r77-wired' `
    -ImageName 'cudy-wr3600-openwrt-ram.itb'
```

Wait for `READY`. Interrupt autoboot over UART and enter the commands
printed by the launcher. Follow any additional notes for the selected RAM
profile. Reboot normally to return to the installed firmware.
[Build RAM diagnostics](../../BUILDING.en.md#ram-diagnostics)
