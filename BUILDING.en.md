# Building OpenWrt for Cudy WR3600 V1/R77

[Russian version](BUILDING.ru.md)

The main build uses **OpenWrt 25.12.6 and Linux 6.12.112**. It supports
both installed firmware and RAM diagnostics. Use Debian under WSL2 and
run the build as a regular Linux user from the repository root. Keep the
OpenWrt checkout on the Linux filesystem. The build fetches pinned
OpenWrt and feed sources and builds its own toolchain.
[Source pins](kernel/independent/openwrt/versions-25.12.json) ·
[Build host prerequisites](docs/PUBLIC_GITHUB_REPO.md#2-prepare-the-build-host)

## Installed firmware

Prepare the three Wi-Fi reference modules in `.work/wifi-reference/`.
Follow the extraction and checksum steps in the public build guide. The
25.12 build uses the same reference modules and obtains per-router
calibration at runtime.

[Prepare the Wi-Fi reference modules](docs/PUBLIC_GITHUB_REPO.md#3-prepare-the-wi-fi-reference-modules)

From PowerShell, run the installed profile. The example uses the default
Debian distribution and the default OpenWrt build path.

```powershell
wsl --distribution Debian --exec env CUDY_INSTALLED=1 RAM_PROFILE=wifi RAM_WIFI_DRIVER=1 JOBS=4 bash tools/build_openwrt_25_ram.sh
```

The OpenWrt checkout defaults to `/tmp/cudy-wr3600-port/openwrt-25.12.6`.
The output defaults to `.work/openwrt-25.12.6-r77-installed/`. Set
`OWRT_WORK` to change the checkout and `OUT` to keep a build in a
separate output directory.

| Output | Use |
| --- | --- |
| `wr3600-owrt-v9-bootfs.itb` and `wr3600-owrt-v9-rootfs.squashfs` | Matched slot-2 images for initial installation and Keep Factory |
| `cudy-wr3600-sysupgrade-wr3600-owrt-v9.tar` | Slot-2 update through the wizard on Recovery + OpenWrt |
| `manifest.json`, `SHA256SUMS`, `build-info/` | Target, hashes, configuration, and validation details |

Check the output from WSL. The bundle records offline validation.
A new build also needs a hardware test.

```sh
(cd .work/openwrt-25.12.6-r77-installed && sha256sum -c SHA256SUMS)
```

Keep the default image limits for a bundle intended for stock or Keep
Factory. For a future bundle that needs the expanded slot, the packager's
`--recovery-layout` option allows 37 LEB for bootfs and 129 LEB for rootfs
instead of the initial 28 and 112 LEB. This option changes the packaging
limits. The installer provisions the flash layout.

After compiling the installed profile, run the packager in WSL using a new
output directory. Replace the first argument with your checkout if you set
`OWRT_WORK`.

```sh
mkdir -p .work/openwrt-25.12.6-r77-expanded
python3 tools/package_openwrt_25_installed.py \
    /tmp/cudy-wr3600-port/openwrt-25.12.6 \
    .work/openwrt-25.12.6-r77-expanded wr3600-owrt-v9 --recovery-layout
(cd .work/openwrt-25.12.6-r77-expanded && sha256sum -c SHA256SUMS)
```

Use the expanded-slot TAR through **Update OpenWrt through recovery** on
an already converted router. [Installation and update](INSTALL.en.md)

## Prepare recovery assets

The `v9-public-candidate-r2` bundle includes the SDK recovery template
and a ready-made `rootfs1.squashfs`. On Windows, the wizard prepares the
slot-1 pair automatically when you choose **Install Recovery + OpenWrt**
or convert from Keep Factory. It generates a unique random password for
that router, embeds its hash in a local copy of the FIT, and verifies the
pair before writing flash. This step uses the project's Windows Python
environment and requires no WSL tools.

The personalized files are in `.work/slot1-recovery/<router-fingerprint>/`.
Keep the folder private. It contains `password.txt`, the installed slot-1
pair and `wr3600-storage-recovery.itb` for emergency TFTP boot. Reusing the
folder for that router preserves its recovery password.
[Emergency recovery over UART/TFTP](tools/recovery/README.md#boot-storage-recovery-into-ram)

The release already includes `tar-arm` for overlay migration. When
assembling your own release bundle, build the utility before packaging to
include it and its checksum.

```powershell
wsl --distribution Debian --exec bash tools/build/build-overlay-tar.sh
```

## RAM diagnostics

Build a wired diagnostic FIT from PowerShell without the installed-profile
switch. The diagnostic uses the read-only NAND/UBI profile.

```powershell
wsl --distribution Debian --exec env JOBS=4 bash tools/build_openwrt_25_ram.sh
```

The default output is `.work/openwrt-25.12.6-r77-wired/`, including
`cudy-wr3600-openwrt-ram.itb` and `SHA256SUMS`. For Wi-Fi diagnostics,
use the RAM profiles described in the port notes. The RAM FIT boots over
UART/TFTP and leaves the installed firmware available after reboot.

[OpenWrt 25.12 RAM profiles](docs/WR3600_OPENWRT_25_RAM_PORT.md) ·
[Boot a test build in RAM](tools/update/README.md#boot-a-test-build-in-ram)

## Older builds

The OpenWrt 24.10.8 / Linux 6.6.144 build belongs to the previous firmware
series. The public bundle uses the 25.12 build described above.

The historical `tools/build_release.sh` assembler targets the original
OpenWrt 24.10.2 / Linux 6.6.93 release. Reproducing that release requires
the original patched kernel with `CONFIG_BCM96764_OUTER_COHERENCY` and the
prepared vendor and userspace inputs. Run its `--check` mode to inspect
the legacy prerequisites. [Original kernel source issue](https://github.com/nomorecoolnicknames/cudy-wr3600-openwrt/issues/2)
