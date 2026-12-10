# Install OpenWrt on Cudy WR3600 V1/R77

## Public WR3600 V1/R77 install

Start with a working factory root SSH login over wired LAN. Extract
`v9-public-candidate-r2.zip` into `releases/` and select
`releases/v9-public-candidate-r2` in the wizard. Both modes use the same
bootfs and rootfs. For Recovery + OpenWrt, the wizard automatically
prepares the local slot-1 pair and a unique password on Windows.
[Full installation guide](../../INSTALL.en.md#before-you-start) ·
[Prepare recovery assets](../../BUILDING.en.md#prepare-recovery-assets)

### Install v9 directly from stock

Use a normal PowerShell window at the repository root:

```powershell
.\.venv\Scripts\python.exe .\tools\router-status\router_status.py
```

With factory firmware running and committed in slot 1, select **Install
Recovery + OpenWrt** or **Install OpenWrt and keep factory firmware**.
Create a new factory backup and verify the trial before committing slot 2.
In Recovery + OpenWrt, the wizard then boots recovery and expands flash.
[Stock installation and first SSH login](../../INSTALL.en.md#install-from-factory-firmware)

## Update Keep Factory over SSH

From installed OpenWrt, select **Boot stock to update OpenWrt**. On the
factory side, select **Update OpenWrt in slot 2 from stock**. Supply the
new bootfs/rootfs bundle and the original backup. Keep the existing overlay
for a compatible update. When moving from 24.10 to 25.12, save settings
and choose to reset the overlay. Trial-boot the update, check wired access,
and confirm the trial in the wizard.
[Wizard reference](../router-status/README.md#use-the-keep-factory-installer-menu)

## Convert Keep Factory to Recovery + OpenWrt

Use **Convert to Recovery + OpenWrt** from committed OpenWrt or **Convert
Keep Factory to Recovery + OpenWrt** from slot 1 stock. Use the original
factory backup and the release that matches slot 2.
[Conversion guide](../../INSTALL.en.md#convert-from-keep-factory)

## Remove OpenWrt and restore stock over SSH

With Keep Factory, boot stock in slot 1. Select **Remove OpenWrt and restore
original factory firmware**. Choose the same router's original factory
backup and enter `RESTORE STOCK` after verification.

With Recovery + OpenWrt, select **Restore factory stock** from OpenWrt.
The wizard switches to recovery and restores both factory slots and data.
[Factory restore from Recovery + OpenWrt](../recovery/README.md#restore-stock-from-recovery--openwrt)
