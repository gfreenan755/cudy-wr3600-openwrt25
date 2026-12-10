# Storage recovery for Cudy WR3600 V1/R77

For the Recovery + OpenWrt layout, the supported slot 1 recovery is the
[slot-1 SSH recovery](#validated-slot-1-recovery). Use UART when the
router cannot boot a reachable firmware or you cannot choose a working
slot over SSH. For routine maintenance, use the wizard and the procedure
for your installed layout. [Update OpenWrt](../../INSTALL.en.md#update-openwrt)
If stock still boots and root SSH works, use the [SSH stock restore guide](../install/README.md#remove-openwrt-and-restore-stock-over-ssh)
to remove OpenWrt and restore the original factory slot 2.

Connect a board-compatible USB-to-TTL serial adapter with GND connected and
TX and RX crossed. Leave the adapter's VCC disconnected and power the router
normally. Open the serial console at **115200 baud, 8N1, no flow control**.
Restart the router and type lowercase `csp` to interrupt autoboot.

## Boot a working installed slot once

At the U-Boot `=>` prompt, use `sdk load_img 2` for installed OpenWrt or
`sdk load_img 1` for the slot-1 firmware, which is stock in Keep Factory
and recovery in Recovery + OpenWrt. Clear temporary boot arguments before
loading. The example selects slot 2.

```text
setenv bootargs
sdk load_img 2
printenv rootfs_opts
fdt print /chosen bootargs
```

Check that the selected root matches the slot and the arguments include
`ubi.mtd=image`.

| Slot | Root argument | UBI block argument |
| --- | --- | --- |
| 1 | `root=/dev/ubiblock0_4` | `ubi.block=0,4` |
| 2 | `root=/dev/ubiblock0_6` | `ubi.block=0,6` |

If the load succeeds and the arguments match, continue the prepared boot.

```text
bootm go
```

This is a one-time boot. Check the running firmware, root device, and wired
access before making the slot the power-on default.

### Make the verified slot the default

If you booted stock in slot 1, check `bcm_bootstate` reports
`Booted Partition: First`, then run this in the stock root shell.

```sh
bcm_bootstate +1 && bcm_bootstate
```

Reboot once it reports `committed 1`.

If you booted installed OpenWrt in slot 2, reconnect over SSH. In Recovery
+ OpenWrt, choose **Set working slot 2 as default** if slot 1 is still
committed. Use the existing recovery checkpoint. In Keep Factory, use
**Confirm the OpenWrt trial in slot 2** if stock is still committed.

## Boot storage recovery into RAM

Use this when the installed slots fail or when you need to repair an offline
slot. Use the personalized FIT the wizard created in
`.work/slot1-recovery/<router-fingerprint>/`. Connect the PC directly to a router
LAN port. From administrator PowerShell at the repository root, replace
`Ethernet 2` with the connected adapter. The TFTP helper verifies the local
FIT against `SHA256SUMS` and temporarily gives the PC `192.168.11.2/24`.
[Prepare recovery assets](../../BUILDING.en.md#prepare-recovery-assets)

Replace `ROUTER_FINGERPRINT` in the example with the folder for your router.

```powershell
.\tools\start_ram_boot_tftp.ps1 -InterfaceAlias 'Ethernet 2' `
    -ImageDirectory '.work/slot1-recovery/ROUTER_FINGERPRINT' -ImageName 'wr3600-storage-recovery.itb' `
    -PythonPath (Join-Path $PWD '.venv\Scripts\python.exe') -HoldNetworkSeconds 3600
```

Wait for `READY`. At the U-Boot prompt, paste the following settings. Leave
them temporary by skipping `saveenv`.

```text
setenv ipaddr 192.168.11.1
setenv serverip 192.168.11.2
setenv netmask 255.255.255.0
setenv autostart no
setenv bootargs console=ttyAMA0,115200 earlycon=pl011,0xff812000 rdinit=/init ubi.mtd=image loglevel=7 panic=5
tftpboot 0x04000000 wr3600-storage-recovery.itb && iminfo 0x04000000 && bootm 0x04000000#conf_cudy_r77
```

At the maintenance Linux UART shell, check the storage mode, volume layout,
and SSH host fingerprint.

```sh
cat /etc/cudy-storage-mode
ubinfo -a
dropbearkey -y -f /etc/dropbear/dropbear_ed25519_host_key | grep '^Fingerprint:'
```

Expect `ubi-maintenance-ram`. Keep the TFTP window open so the PC retains its
temporary address. Use the [maintenance slot-2 updater](../update/README.md#update-slot-2)
with a known-good matching bootfs and rootfs, such as `releases/v9-public-candidate-r2`. It
verifies both payloads and their readback and preserves the existing overlay
and boot selection. After `Slot 2 verified`, reboot to U-Boot, manually boot
slot 2 as above, and set it as the default after checking wired access.

If `ubinfo -a` shows missing or unexpected volumes, save the output and the
UART log before writing. Use the same router's saved factory volumes to
restore stock. [Restore stock from Recovery + OpenWrt](#restore-stock-from-recovery--openwrt)

## Validated slot 1 recovery

The installer uses the SDK-compatible pair in the router's subdirectory of
`.work/slot1-recovery`. Its
embedded initramfs provides password SSH over wired LAN. The recovery
boot and return to slot 2 were tested on R77 with the development pair.
A pair personalized from the public template still needs a hardware
test. [Prepare recovery assets](../../BUILDING.en.md#prepare-recovery-assets)

## Install Recovery + OpenWrt

The wizard prepares the local slot-1 pair automatically.
[Recovery assets](../../BUILDING.en.md#prepare-recovery-assets)

From stock, choose **Install Recovery + OpenWrt** and create the original
factory backup. The wizard installs OpenWrt in slot 2 for a one-time trial.
Verify wired access and confirm the trial. The wizard then stages recovery
in slot 1, boots it, backs up the factory volumes and overlay, expands the
layout, and returns to slot 2.

From Keep Factory, choose **Convert Keep Factory to Recovery + OpenWrt**
while in factory slot 1, or **Convert to Recovery + OpenWrt** while running
committed OpenWrt in slot 2. Use the original pre-install factory backup.
The stock-side route verifies the existing slot 2 through a trial before
replacing slot 1. The ordinary Keep Factory installer continues to retain
stock. If a staged setup was interrupted, choose **Finish Recovery +
OpenWrt setup** from working OpenWrt in slot 2.

## Test recovery boot from slot 1

In a completed Recovery + OpenWrt installation, choose **Boot recovery in
slot 1**. Wait until the router is reachable again, then reconnect and
verify **Storage recovery (RAM)** and **Committed slot 1**. Use **Return to
OpenWrt in slot 2** with the existing recovery checkpoint when finished.

If recovery does not reach SSH, boot slot 2 once over UART. Then reconnect
to OpenWrt and use **Set working slot 2 as default**.
[Boot a working installed slot once](#boot-a-working-installed-slot-once)

## Expand the recovery layout and update OpenWrt

The normal installation and conversion flow expands flash automatically.
It reserves 37 LEB for `bootfs2`, 129 LEB for `rootfs2`, and 8 unallocated
LEB. The user overlay receives the remaining space.

To update an installed system, choose **Update OpenWrt through recovery**
and select `cudy-wr3600-sysupgrade-wr3600-owrt-v9.tar` from the candidate
folder. After each reboot, press Enter when the router is reachable.
Press Enter to retry a failed connection, `q` to cancel, or `v` when the
wizard offers to verify a changed SSH host key. The wizard writes and
verifies only slot 2 and preserves the overlay. If an update stops in
recovery, reconnect and choose **Update OpenWrt in slot 2**.

Use the wizard for the TAR. The candidate's native `sysupgrade` blocks
the recovery layout, including upgrades initiated from LuCI.
[Package a future expanded-slot build](../../BUILDING.en.md#installed-firmware)

## Restore stock from Recovery + OpenWrt

Choose **Restore factory stock** from OpenWrt in slot 2, or **Restore factory
stock from backup** from RAM recovery. Select the original factory backup
with the offline volumes saved during migration. The wizard verifies the
backup and requires the phrase `RESTORE STOCK` before applying it.
It saves the current volumes, restores and reads back both factory slots
and factory data, then commits slot 1 and reboots into stock. The factory
address and SSH credentials are those from the restored configuration.
