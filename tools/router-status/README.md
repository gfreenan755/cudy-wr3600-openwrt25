# WR3600 router status over SSH

Run the status wizard from the repository root in an interactive Windows
terminal with the workspace virtual environment. The password-based installer
menu uses Paramiko. Install it once in the virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pip install paramiko==5.1.0
```

Install the Windows OpenSSH Client for key-based logins and status-only checks.

```powershell
.\.venv\Scripts\python.exe .\tools\router-status\router_status.py
```

1. Select the numbered Windows adapter connected to the router. The list shows
   connected adapters with IPv4 addresses. Connect the PC to a router LAN port
   for a direct wired link.
2. Enter the router IPv4 address. At **SSH key file**, press Enter to use
   password login by default. You can enter a private key path or select an
   already authorized `.pub` file with the matching private key alongside
   it. On reconnect, the wizard shows the previous choice for that firmware
   as the default. Type `p` to switch back to password login.
3. Enter the SSH port and username. The defaults are `2222` and `root`.
   The wizard checks the Windows route and binds SSH to the IPv4 source
   address of the selected adapter. The default router address is
   `192.168.11.1`.
4. Compare the SSH host fingerprint with a trusted record before accepting it.
   Stock and OpenWrt can have different fingerprints at the same address.
   The SSH client prompts for the password without echoing it. Host-key
   acceptance applies to the current wizard session.

The report shows the model or board ID, available revision information,
firmware, kernel, running slot, committed slot, and UBI layout. If both boot
records disagree or the firmware layout cannot be identified, the report
shows that uncertainty. Root SSH gives the most complete report.
When the full recovery image runs from RAM, the report shows **Running slot
RAM** and identifies the UBI layout on flash separately.

If the route check selects another adapter, verify the router address, cable,
and the selected adapter's IPv4 configuration. The initial status check is
read-only. Run it in ordinary PowerShell over Ethernet.

## Install and maintain Recovery + OpenWrt

Select `releases/v9-public-candidate-r2` as the firmware bundle. The wizard
prepares a local recovery pair and a unique password for this router.
[Recovery assets](../../BUILDING.en.md#prepare-recovery-assets)

Select **Install Recovery + OpenWrt** on stock, or **Convert to Recovery +
OpenWrt** from Keep Factory. After the OpenWrt trial is confirmed, the
wizard installs recovery in slot 1 and expands the layout automatically.
In working OpenWrt select **Update OpenWrt through recovery** to apply a
sysupgrade archive, or **Restore factory stock** to restore both factory
slots. [Recovery + OpenWrt procedures](../recovery/README.md#install-recovery--openwrt)

## Use the Keep Factory installer menu

If the wizard detects stock running and committed in slot 1 on a factory
layout, choose **Install OpenWrt and keep factory firmware**. Select your
release bundle and a new backup folder. The wizard stages OpenWrt in slot 2
and keeps factory firmware in slot 1 as the trial fallback.

Password login is the default. During a fresh trial, open LuCI over wired
LAN at `http://192.168.11.1`. Under **System → Administration**, set the
OpenWrt root password. Under **SSH Access**, enable password authentication
and root login with a password on port `2222`. Save and apply, then reconnect
the wizard with the new OpenWrt password to verify the trial.

To use a key for the first login, answer **y** at the optional key prompt
and select your Ed25519 `.pub` file. Save the OpenWrt host fingerprint
printed during staging. The matching private key can be passed explicitly:

```powershell
.\.venv\Scripts\python.exe .\tools\router-status\router_status.py `
    --identity "$env:USERPROFILE\.ssh\cudy-r77-openwrt"
```

Verify the release and wired access, then choose **Confirm the OpenWrt trial
in slot 2**. The wizard briefly boots factory firmware to commit OpenWrt,
then reboots into slot 2.
[Fresh OpenWrt installation](../../INSTALL.en.md#install-from-factory-firmware)

After login, the wizard shows the options that fit the detected router state.
Enter `0` to exit. On stock, the wizard keeps the password in installer
memory for the status check, backups, and install commands. It reuses the SSH
connection and verifies the same host key before reauthenticating if the
connection drops between commands. An SSH failure during a command stops the
operation. The wizard uses verified host keys and cached passwords in memory
for reconnects during the current run.

To display the status and exit without opening the menu, run:

```powershell
.\.venv\Scripts\python.exe .\tools\router-status\router_status.py --status-only
```

With a supported OpenWrt release committed in slot 2, the menu offers **Boot stock**,
**Boot stock to update OpenWrt**, and **Convert to Recovery + OpenWrt**. After
each reboot, press Enter when the router is reachable. The wizard connects
using the last address and port for that firmware, or the default address
and port for a first connection. If the connection fails, press Enter to
retry or `q` to exit. If the firmware's SSH host key changed, choose `v` at
the retry prompt and verify the displayed fingerprint before accepting it.
Verify each firmware's SSH fingerprint separately.

When stock in slot 1 is running and committed, the menu can write an update
to slot 2, request a one-time trial, or commit a trial you have verified.
After `SLOT2_VERIFIED`, choose **1. Trial-boot the updated OpenWrt now** or
**0. Keep stock running**. The trial uses the same release and backup you
already selected. Once the trial boots and wired access works, reconnect in
the wizard and choose the commit action. Stock remains the normal boot
default until you commit. If you already staged an update and exited, choose
**Trial-boot slot 2** when you return.
Choose the release bundle when installing or updating. For trial, commit, and
conversion, the wizard reuses the saved release for that router. A fresh
installation can use `releases/v9-public-candidate-r2`. If slot 2 was installed from a different bundle, start the
wizard with `--release PATH` to select the matching release. The installer
checks the slot's image against the bundle before proceeding.

The wizard reuses a verified same-router backup and shows the chosen path.
Fresh installations require a new backup folder. If a later action needs a
backup and the wizard cannot find one, it asks for a path. A name such as
`wr3600-my-bkp1` goes under `backups`. Keep your original pre-install backup
for a full factory restore.

If you want to permanently remove OpenWrt, choose **Remove OpenWrt and restore
original factory firmware** from the stock-side menu. Select the same router's
pre-install backup. The wizard checks it first and then asks you to type
`RESTORE STOCK`. [Full restore procedure](../install/README.md#remove-openwrt-and-restore-stock-over-ssh)
For a compatible update, **keep** is the default overlay choice. For a major
OpenWrt upgrade that requires a clean overlay, choose **reset** and supply the overlay backup location. You can
optionally provision a public key or set up password login again in LuCI.
The wizard asks before writing, rebooting, or committing.

Long operations print a stage description. If a stage takes more than ten
seconds, `Processing:.` appears and gains one dot every ten seconds.
