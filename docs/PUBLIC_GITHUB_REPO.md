# Prepare the public WR3600 R77 repository

The current candidate is **OpenWrt 25.12.6 / Linux 6.12.112** for Cudy WR3600
V1/R77. One firmware bundle supports Keep Factory and Recovery + OpenWrt.
The candidate passed offline validation. The exact build and recovery
template still need an R77 hardware test.

## 1. Prepare the public contents

Use a fresh destination and retain the source paths used by the build and
installer. Include the current source, bilingual guides, and
`releases/v9-public-candidate-r2/`. Review the export against an allowlist
before copying. The latest candidate includes the bootfs and rootfs, a
sysupgrade TAR with the same pair, `tar-arm`, and the public recovery
template.

The source export excludes the development Git history, local work and
download directories, old releases, backups, logs, settings, and private
keys. In particular, omit `tools/recovery/wr3600-storage-recovery.itb` and
its checksum file, and `bsp-6.6/compat/shim_nvram_seed.h`. The current
development recovery image contains local SSH material. Use the template
from the candidate instead.

Use an English landing page that links to `README.en.md` and
`README.ru.md`. Keep shell scripts and patches in LF format for WSL.
[English overview](../README.en.md) ? [Russian overview](../README.ru.md)

## 2. Prepare the build host

Use Debian under WSL2 for firmware builds and Windows PowerShell for the
SSH wizard. In Debian, install the OpenWrt build-system prerequisites
plus `rsync`, `cpio`, `device-tree-compiler` and `squashfs-tools`.
The build checkout and toolchain live on the Linux filesystem.
[OpenWrt build-system setup](https://openwrt.org/docs/guide-developer/build-system/install-buildsystem)

Create the Windows virtual environment from the repository root.
Paramiko is used for password logins. Install Windows OpenSSH Client if
you use SSH key or status-only mode.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install paramiko==5.1.0
wsl --list --verbose
```

The OpenWrt checkout defaults to `/tmp/cudy-wr3600-port/openwrt-25.12.6`.
The build fetches pinned OpenWrt sources, packages and feeds.
[Source pins](../kernel/independent/openwrt/versions-25.12.json)

## 3. Prepare the Wi-Fi reference modules

Download **`rootfs.sq`** from the upstream **`v2026-09-17`** WR3600 release and save it in the new repo as `downloads/wifi-reference-rootfs-v2026-09-17.sq`. This is a build input. The output firmware is built from the pinned OpenWrt tree. The following commands verify the archive, extract the three required modules, and verify those modules against the build's pins. Run them in WSL from the new repo root. [Upstream reference release](https://github.com/nomorecoolnicknames/cudy-wr3600-openwrt/releases/tag/v2026-09-17)

```bash
set -euo pipefail
ref=downloads/wifi-reference-rootfs-v2026-09-17.sq
mkdir -p downloads .work/wifi-reference
printf '%s  %s\n' \
    0684a90947493c7733cecfd3f4f394fbd1fc0b50a88a00a51c1ccda2fa75b534 "$ref" | sha256sum -c -
for module in wlshared hnd wl; do
    unsquashfs -cat "$ref" "lib/modules/blobs/$module.ko" \
        > ".work/wifi-reference/$module.ko"
done
(
    cd .work/wifi-reference
    sha256sum -c <<'CHECKSUMS'
695dd825aa0ed22fa61430f75177e08bb737466e2da159dba702de0a7b971523  wlshared.ko
7e657377bf7bc9acbd509611dbf74b78dcb235169fc9d0bbb5484fdacb3288d6  hnd.ko
2f00b3a52787325d3c4148469871516e1f93b9fef74110d431257d1e2ff8f7b5  wl.ko
CHECKSUMS
)
```

Keep the reference image and extracted modules in the ignored local folders. Ask each builder to use the same upstream asset. The recorded Wi-Fi input hashes are in the [vendor preparation script](../tools/prepare_vendor_wifi.py).

## 4. Build and verify

Follow the installed firmware build instructions for OpenWrt 25.12. Use
the standard slot-2 limits for a bundle intended for initial installation
or Keep Factory. Recovery + OpenWrt expands flash after installation.
[Build the installed firmware](../BUILDING.en.md#installed-firmware)

To verify the candidate already in the public folder, run from WSL:

```sh
(cd releases/v9-public-candidate-r2 && sha256sum -c SHA256SUMS)
```

For Recovery + OpenWrt, the wizard personalizes the candidate's recovery
template and stages slot 1 on Windows. For an emergency TFTP boot, use the
resulting local FIT.
[Prepare recovery assets](../BUILDING.en.md#prepare-recovery-assets) ?
[Emergency UART/TFTP boot](../tools/recovery/README.md#boot-storage-recovery-into-ram)

## 5. Check the export before publishing

From the public folder, confirm that the wizard finds the candidate
automatically. Verify the fresh-stock and Keep Factory paths, the
Recovery + OpenWrt update from TAR, and restoration from a backup of the
same router. Test the exact candidate and its personalized recovery on
an R77.

Keep the firmware ZIP as the release attachment. Check the redistribution
terms for the bundled Broadcom modules before uploading the binaries.
Include the matching source and the candidate's checksums.
[Installation and maintenance](../INSTALL.en.md)
