# Install and update OpenWrt on Cudy WR3600 V1/R77

[Russian version](INSTALL.ru.md)

**Start with Keep Factory.** This mode was tested on the R77. OpenWrt runs
in slot 2 and has about **19 MiB** of user storage. Factory firmware stays
in slot 1 for a quick return through **Boot stock in slot 1**.

Convert to **Recovery + OpenWrt** only if you need more user storage.
This replaces factory firmware in slot 1 with an SSH recovery environment
and expands the OpenWrt overlay. Returning to factory firmware then
requires the original backup for that router.

## Before you start

- Connect the PC to a router LAN port with an Ethernet cable. A factory
  installation requires a working root SSH login to the factory firmware, 
  instructions on how to obtain it can be found in `tools/cudy-ssh-root`.
  The usual endpoint is `192.168.10.1:2222`. Use the router's actual address
  and port.
- Extract the candidate ZIP into `releases/` and select
  `releases/v9-public-candidate-r2` in the wizard. Both modes use the same
  bootfs and rootfs. The bundle includes the ARM archive tool.
- For Recovery + OpenWrt, the wizard prepares the local slot-1 pair and
  a unique recovery password automatically on Windows.
  [Recovery assets](BUILDING.en.md#prepare-recovery-assets)
- Keep the original factory backup and the files the wizard adds during
  conversion off the router. A full factory restore uses these files
  from the same device.

From PowerShell in the repository root, create the virtual environment and
install Paramiko if needed.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install paramiko==5.1.0
```

Start the wizard and select the connected Ethernet adapter. Password
login is the default. For key login, install the Windows OpenSSH Client
and select the private key or the corresponding `.pub` file with the
private key alongside it.

```powershell
.\.venv\Scripts\python.exe .\tools\router-status\router_status.py
```

Verify the SSH host fingerprint for each firmware on first connection.
After a reboot, press Enter when the router is reachable. Press Enter to
retry a failed connection or `q` to cancel. If the saved host key has changed,
choose `v` and verify the new fingerprint before accepting it.
[Wizard reference](tools/router-status/README.md)

## Install from factory firmware

1. Confirm that the wizard shows `Factory` and that **Running slot** and
   **Committed slot** both show `1`. Select **Install OpenWrt and keep
   factory firmware**.
2. Select the bundle and a new factory backup folder. Skip the optional
   Ed25519 `.pub` prompt to use password login. If you add a key, save the
   OpenWrt host fingerprint printed during staging and use the matching
   private key.
3. During the OpenWrt trial, open LuCI over wired LAN at `http://192.168.11.1`.
   For password login, set the root password in **System → Administration**.
   Under **SSH Access**, enable SSH on port `2222`, password authentication,
   and root login with a password. Save the settings and connect to OpenWrt
   in the wizard. Wi-Fi starts disabled. Configure the country, networks,
   and passwords in **Network → Wireless**.
4. Verify wired access, then select **Confirm the OpenWrt trial in slot 2**.
   The wizard briefly boots factory firmware to commit slot 2 and then
   returns to OpenWrt.
5. Check that **Storage layout** reads `Keep Factory` and that both slot
   fields show `2`. You can now use OpenWrt or boot factory firmware from
   the wizard.

If a restarted wizard offers **Commit a verified slot-2 trial** in the
factory menu, use it after verifying the trial.

If you already know you need the extra storage, **Install Recovery + OpenWrt**
starts the conversion from factory firmware. After confirming the trial,
follow the wizard until **Storage layout** reads `OpenWrt + Recovery` and
both slot fields show `2`.

## Convert from Keep Factory

Use this procedure if you need more user storage. From working OpenWrt
with slot 2 committed, select **Convert to Recovery +
OpenWrt**. From factory firmware in slot 1, select **Convert Keep Factory
to Recovery + OpenWrt**. The second path trial-boots the existing slot 2
first. Use the original factory backup and the exact bundle currently
installed. Type `INSTALL RECOVERY` when prompted.

If recovery setup was interrupted and OpenWrt is reachable in slot 2,
select **Finish Recovery + OpenWrt setup** when available. For recovery
login, use the `password.txt` path printed by the wizard for your router.
[Conversion procedure](tools/recovery/README.md#install-recovery--openwrt)

## Update OpenWrt

With **Recovery + OpenWrt**, select **Update OpenWrt through recovery**
and choose the R77 `cudy-wr3600-sysupgrade-*.tar` archive. The wizard boots
recovery, writes and verifies slot 2, preserves the user overlay, and
returns to OpenWrt. If the update stops while the router is in recovery,
reconnect and select **Update OpenWrt in slot 2**.

Apply the TAR through the wizard. Native `sysupgrade` and LuCI TAR
installation are unsupported on this layout. Earlier firmware could
direct a native upgrade to the other slot, which now holds recovery.

With **Keep Factory**, select **Boot stock to update OpenWrt** and update
slot 2 from factory firmware. When moving from OpenWrt 24.10 to 25.12,
back up your settings and choose to reset the old overlay.
[Keep Factory updates](tools/install/README.md#update-keep-factory-over-ssh)

## Restore factory firmware

With **Recovery + OpenWrt**, select **Restore factory stock**. Choose this
router's original factory backup including the offline volume copies made
during conversion. After verification, type `RESTORE STOCK`. The wizard
saves the current OpenWrt volumes to the PC, restores and verifies both
factory slots and data volumes, commits slot 1, and reboots. Use the SSH
address and password from the restored factory configuration.

With **Keep Factory**, select **Boot stock in slot 1** to start factory
firmware. To remove OpenWrt and restore the original contents of slot 2,
select **Remove OpenWrt and restore original factory firmware** in the
factory menu.

[Restore from Recovery + OpenWrt](tools/recovery/README.md#restore-stock-from-recovery--openwrt) ·
[Restore from Keep Factory](tools/install/README.md#remove-openwrt-and-restore-stock-over-ssh) ·
[Emergency recovery boot over UART/TFTP](tools/recovery/README.md#boot-storage-recovery-into-ram)
