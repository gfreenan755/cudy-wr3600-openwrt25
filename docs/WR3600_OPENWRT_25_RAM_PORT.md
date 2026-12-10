# WR3600 R77 OpenWrt 25.12 wired RAM port

The first port milestone is a wired diagnostic image for the **WR3600 V1/R77**.
It pins **OpenWrt 25.12.6 and Linux 6.12.112** in a separate WSL build
checkout. It carries the R77 board and Ethernet drivers, the outer-shareable
DMA changes, the read-only NAND/UBI diagnostic, and curl with HTTP/3 over
QUIC. An opt-in RAM profile stages the two Wi-Fi radio buses for manual
diagnostics.
[Source pins](../kernel/independent/openwrt/versions-25.12.json)

## Build from Windows

Use the existing Debian WSL build environment. The build downloads the pinned
OpenWrt source and its release-pinned packages and LuCI feeds, then builds its own
toolchain. Curl uses OpenSSL, ngtcp2, and nghttp3. The first run can take longer
than a rebuild of v8 because the 25.12 checkout starts with an empty cache.
The development workspace keeps the build tree separate from the 24.10
checkout. [Build host setup](PUBLIC_GITHUB_REPO.md#2-prepare-the-build-host)

```powershell
wsl --distribution Debian --exec env JOBS=4 bash tools/build_openwrt_25_ram.sh
```

By default the checkout is `/tmp/cudy-wr3600-port/openwrt-25.12.6`, and the
logs and image are in `.work/openwrt-25.12.6-r77-wired/`. Set `OUT` to a new
directory to keep a separate run. If you want SSH access during a later RAM
test, pass `RAM_SSH_PUBKEY` with the Linux path to one Ed25519 public key.
With that option omitted, use the local serial shell. Password SSH remains
disabled by default.

The build produces `cudy-wr3600-openwrt-ram.itb` and runs the artifact
validator. Look for `image-validation.json` and `SHA256SUMS`. These checks
cover the R77 FIT, its kernel and device tree, embedded read-only NAND
support, matching Ethernet modules, and curl's QUIC libraries.
`hardware_test: pending` remains
until the image is tried on a router.

## First hardware test

Use the [RAM TFTP procedure](../tools/update/README.md#boot-a-test-build-in-ram)
with `.work/openwrt-25.12.6-r77-wired` as the image directory. Load the FIT
over Ethernet, select `conf_cudy_r77`, and boot it in RAM. The diagnostic
uses `192.168.11.1` on LAN. Keep the existing firmware available for
comparison and recovery.

Check the serial boot, Ethernet link, and LAN DHCP first. Confirm the
kernel reports `6.12.112` and that the NAND driver logs
`CUDY_STORAGE_RO: master and partitions reject writes`. Check the MTD flags
before an explicit read-only UBI attach. WAN DHCP is disabled at boot for
the wired diagnostic and can be enabled for an isolated test. This image
does not provide an installed-image upgrade path.

With the router online, use `curl --version` to check for `HTTP3` in the
feature list. To test QUIC without a TCP fallback, set `URL` to the HTTPS
URL of a server that supports HTTP/3 and run `curl --http3-only -I "$URL"`.

## Zapret Manager and DNS over HTTPS

LuCI at `http://192.168.11.1/` includes the pinned Zapret Manager 5.083 panel
and HTTPS DNS Proxy. The proxy is disabled on first boot. Enable it through
LuCI after choosing a resolver. WAN remains a manual diagnostic step.
[HTTPS DNS Proxy documentation](https://docs.mossdef.org/https-dns-proxy/)

The image includes nftables, NFQUEUE, conntrack, TPROXY, TUN, IP tools, and
Lua 5.4 for compatible Steer and Zapret2 packages. Install the chosen
engine separately through Zapret Manager. Steer uses the
`arm_cortex-a7_neon-vfpv4` APK. Changes and packages installed after boot
are temporary in this RAM image. [Steer](https://github.com/splify2/steer)
[Zapret2](https://github.com/bol-van/zapret2)

## Wi-Fi radio bus bring-up

Select the experimental radio bus profile with the same build entry point.

```powershell
wsl --distribution Debian --exec env RAM_PROFILE=wifi JOBS=4 bash tools/build_openwrt_25_ram.sh
```

The default output directory is `.work/openwrt-25.12.6-r77-radio-bus/`.
Boot `cudy-wr3600-openwrt-wifi.itb` in RAM. The image is designed to
package the GPL radio bus, coherency, and IRQ gate modules for explicit
loading. It contains no per-router Wi-Fi calibration or MAC addresses.
The first hardware check is to boot, verify wired LAN, then run these
commands from the router shell.

```sh
K=/lib/modules/$(uname -r)
insmod "$K/h30_ubus_all.ko" port_mask=127 &&
    insmod "$K/vpcie66.ko" &&
    insmod "$K/h30_irqgate.ko"
dmesg | grep -E 'vpcie66|H30_UBUS_ALL|H30_IRQ armed'
```

Look for Broadcom PCI devices `603b` and `6038` and all 20 gated radio
IRQs. Save the kernel log and reboot to end the diagnostic.

## Wi-Fi driver probe

Build the separate R77 RAM profile with native cfg80211 and the Broadcom
modules. Prepare the pinned local vendor inputs as for v8.
[Wi-Fi reference inputs](PUBLIC_GITHUB_REPO.md#3-prepare-the-wi-fi-reference-modules)

```powershell
wsl --distribution Debian --exec env RAM_PROFILE=wifi RAM_WIFI_DRIVER=1 JOBS=4 bash tools/build_openwrt_25_ram.sh
```

The output is in `.work/openwrt-25.12.6-r77-wifi-driver/`. The build
measures the configured kernel ABI, checks the vendor TX queue layout and
PCI offsets, and audits required symbols against the kernel and shim.

Start from a fresh RAM boot on an R77 with the v8 public installer's
`cudy_device` calibration volume. After confirming the MTD write guard
in the kernel log, attach the `image` partition as UBI device 0 using its
MTD number. Check that `/sys/class/ubi/ubi0/ro_mode` reads `1`.
The loader verifies this read-only state, checks the calibration and MACs,
and copies the calibration to a RAM filesystem path before loading the shim.
Run each stage in order from the router shell and stop if one fails.

```sh
cudy-wifi-stage selftest
cudy-wifi-stage radios
cudy-wifi-stage vendor-base
cudy-wifi-stage probe
iw dev
```

The probe leaves the radio IRQs gated and rejects the vendor MLO callback
that depends on obsolete network-device internals. Save the kernel log
and the `/tmp/cudy-wifi-test/` diagnostics, then reboot. AP startup and
client association are later hardware tests.

## Installed-format candidate

Build the R77 kernel and SquashFS as a matched pair. The regular RAM
profiles keep the read-only NAND guard enabled.

```powershell
wsl --distribution Debian --exec env CUDY_INSTALLED=1 RAM_PROFILE=wifi RAM_WIFI_DRIVER=1 JOBS=4 bash tools/build_openwrt_25_ram.sh
```

The default output directory is `.work/openwrt-25.12.6-r77-installed/`.
The bootloader selects the root slot. The installed profile enables UBI
writes on the `image` partition and mounts its separate `owrt_data` UBIFS
overlay. The loader and `bdinfo` partitions retain their read-only flags.
The candidate reads factory calibration from `cudy_device` and uses the
bench-tested Archer TX and reduced-copy paths.

On a fresh overlay, connect over Ethernet and open **Network → Wi-Fi**
in LuCI. Set the operating country, network names, and WPA2 credentials
for both bands. Save and reboot to start Wi-Fi. After both APs are up,
the Wi-Fi page offers the same **Save & Apply** controls as the v8 public
candidate. Live apply still needs a 25.12 bench test. The default profile uses 20 MHz on
2.4 GHz and channel 44 at 80 MHz on 5 GHz. Choose channels available in
the operating country before saving. The image ships with Wi-Fi disabled
and has no embedded passwords or per-router calibration.

Use the **25.12 sysupgrade archive** through **Update OpenWrt through
recovery** on Recovery + OpenWrt. The wizard boots recovery in slot 1,
writes and verifies slot 2, preserves the overlay, and returns to OpenWrt.
Keep Factory updates slot 2 from stock using the matched bootfs and rootfs.
[Update OpenWrt](../INSTALL.en.md#update-openwrt) ·
[Convert from Keep Factory](../INSTALL.en.md#convert-from-keep-factory)

For the first move from 24.10, back up configuration and arrange a clean
OpenWrt overlay separately before testing the matched pair. Restore
network settings selectively so old opkg state and 6.6 modules cannot
shadow the new APK-based root filesystem. The development build's install,
update, and restore paths have been tested on R77. Test the exact public
candidate and its personalized recovery before publishing.
