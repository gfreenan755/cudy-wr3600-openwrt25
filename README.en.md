# OpenWrt for Cudy WR3600 V1/R77

[Russian version](README.ru.md)

This independent port targets the **Cudy WR3600 V1/R77** (Broadcom BCM6764).
The main firmware uses **OpenWrt 25.12.6 and Linux 6.12.112**. Ethernet,
Wi-Fi, internet access, and package installation have been tested on an R77.
The SSH installation, update, and factory restore procedures have also
been tested on the router.

## Install and maintain

Use the Windows [router status wizard](tools/router-status/README.md) over
a wired LAN connection. Installation starts from a working factory root
SSH login. The wizard identifies the board, firmware, boot slots, and flash
layout, then shows the actions available in that state.

**Start with Keep Factory.** This mode was tested on the R77 and leaves
about **19 MiB** of user storage in OpenWrt. The factory firmware stays
in slot 1, so you can switch back quickly with **Boot stock in slot 1**.

| Layout | Slot 1 | Slot 2 | How to update |
| --- | --- | --- | --- |
| **Keep Factory** | Factory firmware | OpenWrt | Boot stock and update slot 2 through the wizard |
| **Recovery + OpenWrt** | Wired SSH recovery | OpenWrt | Apply the release's sysupgrade TAR through the wizard |

Convert to **Recovery + OpenWrt** only if you need more user storage.
The wizard replaces factory firmware in slot 1 with recovery, expands
slot 2 and gives the remaining space to the overlay. A tested R77 reported
**70.7 MiB available** after conversion. The wizard can boot recovery over SSH to
update OpenWrt or restore both factory slots from that router's original
backup. UART/TFTP is available for emergency recovery.

[Installation, updates, and factory restore](INSTALL.en.md) ·
[Storage recovery](tools/recovery/README.md)

## Build

Use Debian under WSL2 to build OpenWrt 25.12. The build supports installed
firmware and diagnostic FIT images for testing in RAM.

[Build instructions](BUILDING.en.md) · [Firmware releases](../../releases)

## Source layout

| Path | Contents |
| --- | --- |
| `kernel/independent/` | R77 board files, kernel patches, OpenWrt target and packages |
| `port66/`, `bsp-6.6/compat/` | Hardware drivers and Broadcom Wi-Fi compatibility code |
| `tools/router-status/` | Windows SSH status and installation wizard |
| `tools/recovery/` | Storage recovery images and procedures |
| `tools/build/` | Firmware build and recovery packaging tools |

The project source is GPL-2.0-only. OpenWrt, Linux, and their packages
retain their respective licenses. The Broadcom Wi-Fi modules used by
the build are proprietary. [License](LICENSE) · [Build inputs](BUILDING.en.md)
