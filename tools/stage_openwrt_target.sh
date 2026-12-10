#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
set -euo pipefail
R=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
P=$R/kernel/independent
OWRT_WORK=${OWRT_WORK:-/tmp/cudy-wr3600-port/openwrt-24.10.8}
RAM_PROFILE=${RAM_PROFILE:-lan}
case "$RAM_PROFILE" in lan|wifi) ;; *) echo 'Unknown RAM profile' >&2; exit 1 ;; esac
RAM_STORAGE=${RAM_STORAGE:-none}
case "$RAM_STORAGE" in none|read-only|read-only-ubi) ;; *) echo 'Unknown storage mode' >&2; exit 1 ;; esac
[ "$RAM_STORAGE" = none ] || [ "$RAM_PROFILE" = lan ] || [ "$RAM_STORAGE" = read-only-ubi ] || {
	echo 'Combined Wi-Fi/storage testing requires the explicit read-only UBI profile' >&2; exit 1;
}
export RAM_KERNEL_SERIES=${RAM_KERNEL_SERIES:-6.6}
case "$RAM_KERNEL_SERIES" in
6.6) pins=$P/openwrt/versions.json ;;
6.12)
	pins=$P/openwrt/versions-25.12.json
	[ "$RAM_STORAGE" = read-only-ubi ] || {
		echo 'The Linux 6.12 profiles require read-only UBI' >&2; exit 1;
	}
	;;
*) echo 'Unknown RAM kernel series' >&2; exit 1 ;;
esac
expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["openwrt"]["commit"])' "$pins")
[ "$(git -C "$OWRT_WORK" rev-parse HEAD)" = "$expected" ] || { echo 'OpenWrt source revision mismatch' >&2; exit 1; }
if [ "$RAM_KERNEL_SERIES" = 6.6 ]; then
	feed_patch=$P/openwrt/disable-unpublished-core-feed.patch
	if ! git -C "$OWRT_WORK" apply --reverse --check "$feed_patch" 2>/dev/null; then
		git -C "$OWRT_WORK" apply "$feed_patch"
	fi
	python3 "$R/tools/stage_cudy_fstools.py" "$OWRT_WORK"
elif [ "${CUDY_INSTALLED:-0}" != 1 ]; then
	python3 "$R/tools/stage_cudy_fstools.py" "$OWRT_WORK" --restore
fi
target=$OWRT_WORK/target/linux/bcm6764
if [ -d "$target" ] && [ ! -f "$target/.cudy-target-stage" ]; then
	echo 'Target directory already exists and is not owned by this port' >&2; exit 1
fi
mkdir -p "$target"
touch "$target/.cudy-target-stage"
rsync -a --chmod=D755,F644 --delete --exclude=.cudy-target-stage "$P/openwrt/target/" "$target/"
config="$target/config-$RAM_KERNEL_SERIES"
patches="$target/patches-$RAM_KERNEL_SERIES"
mkdir -p "$patches" "$target/files/arch/arm/mach-bcm" "$target/files/arch/arm/boot/dts/broadcom"
if [ "$RAM_KERNEL_SERIES" = 6.12 ]; then
	# Reuse the board options and keep unsupported datapath experiments out of the first boot.
	cp "$target/config-6.6" "$config"
	sed -i 's/^KERNEL_PATCHVER:=6\.6$/KERNEL_PATCHVER:=6.12/' "$target/Makefile"
	cp "$target/patches-6.6"/117-bcm6764-thermal.patch "$patches/"
	if [ "$RAM_PROFILE" = wifi ]; then
		# Expose PCI options before OpenWrt runs kernel_oldconfig.
		printf '%s\n' CONFIG_PCI=y CONFIG_PCI_DOMAINS=y CONFIG_PCI_DOMAINS_GENERIC=y \
			CONFIG_PCI_MSI=y '# CONFIG_PCIE_BRCMSTB is not set' >> "$config"
		if [ "${RAM_WIFI_DRIVER:-0}" = 1 ]; then
			cat "$P/openwrt/wifi-kernel.config" >> "$config"
			cp "$P/openwrt/wifi-patches-6.12/"*.patch "$patches/"
			cp "$P/openwrt/wifi-patches/120-host-libcrypto-static.patch" "$patches/"
		fi
	fi
	cat > "$target/base-files/etc/uci-defaults/05-cudy-doh" <<'DOH'
#!/bin/sh
/etc/init.d/https-dns-proxy disable
DOH
fi
cp "$P/0001-cudy-wr3600-board.patch" "$patches/100-cudy-wr3600-board.patch"
cp "$P/0004-bcm6764-outer-shareable.patch" "$patches/105-bcm6764-outer-shareable.patch"
cp "$R/kernel/port/66-patched/arch/arm/mach-bcm/bcm96764.c" "$target/files/arch/arm/mach-bcm/"
patch --batch -d "$target/files" -p1 < "$P/0003-bcm6764-ccb-before-smp.patch"
dt=$target/files/arch/arm/boot/dts/broadcom
cp "$P/bcm96764-cudy.dts" "$dt/bcm96764-cudy-base.dtsi"
cp "$P/bcm96764-cudy-ethernet.dts" "$dt/bcm96764-cudy-ethernet.dtsi"
cp "$P/bcm96764-cudy-leds.dtsi" "$dt/"
cat > "$dt/bcm96764-cudy.dts" <<'DTS'
#include "bcm96764-cudy-ethernet.dtsi"
#include "bcm96764-cudy-leds.dtsi"
/ {
	model = "Cudy WR3600 V1/R77 (OpenWrt RAM test)";
	compatible = "cudy,wr3600-v1", "brcm,bcm96764", "brcm,bcmbca";
	chosen {
		bootargs = "console=ttyAMA0,115200 earlycon=pl011,0xff812000 rdinit=/init loglevel=7 panic=5";
	};

	/* R77 factory brcm-therm resource, translated to the root bus. */
	thermal-sensor@8106037c {
		compatible = "brcm,bcm6764-thermal";
		reg = <0x8106037c 0x4>;
		reg-names = "bac_cpu_therm_temp";
	};
};
DTS
default_archer_tx=
case "$RAM_PROFILE:$RAM_KERNEL_SERIES:${RAM_WIFI_DRIVER:-0}:${CUDY_INSTALLED:-0}" in
wifi:6.6:*) default_archer_tx=1 ;;
wifi:6.12:1:0) default_archer_tx=0 ;;
wifi:6.12:1:1) default_archer_tx=1 ;;
esac
if [ -n "$default_archer_tx" ]; then
	if [ "${RAM_ARCHER_TX:-$default_archer_tx}" = 1 ]; then
		touch "$target/base-files/etc/cudy-archer-tx"
	fi
	if [ "${RAM_SKB_FAST_PATH:-${CUDY_INSTALLED:-0}}" = 1 ]; then
		touch "$target/base-files/etc/cudy-skb-fast-path"
	fi
fi
if [ "$RAM_PROFILE:$RAM_KERNEL_SERIES" = wifi:6.6 ]; then
	if [ "${RAM_PARALLEL_PREP:-0}" = 1 ]; then
		touch "$target/base-files/etc/cudy-parallel-prep"
	fi
	if [ "${RAM_LAN_PROFILE:-0}" = 1 ]; then
		touch "$target/base-files/etc/cudy-lan-profile"
	fi
	cat "$P/openwrt/wifi-kernel.config" >> "$config"
	cp "$P/0002-cfg80211-custom-regulatory-rtnl.patch" "$patches/110-cudy-native-cfg80211-rtnl.patch"
	cp "$P/openwrt/wifi-patches/"*.patch "$patches/"
fi
if [ "$RAM_PROFILE" = wifi ]; then
	cp "$P/bcm96764-cudy-wifi.dtsi" "$dt/"
	printf '\n#include "bcm96764-cudy-wifi.dtsi"\n' >> "$dt/bcm96764-cudy.dts"
fi
if [ "$RAM_STORAGE" != none ]; then
	if [ "$RAM_STORAGE" = read-only-ubi ]; then
		sed '/^# CONFIG_MTD_UBI is not set$/d' "$P/openwrt/storage-ro.config" >> "$config"
		cat "$P/openwrt/storage-ro-ubi.config" >> "$config"
		# Advertise the actual NAND hardware so the standard UBI utilities
		# pass their NAND_SUPPORT dependency. Initramfs remains selected.
		sed -i 's/^FEATURES:=fpu ramdisk$/FEATURES:=fpu ramdisk nand/' "$target/Makefile"
		mkdir -p "$target/base-files/etc/config"
		printf '# Disabled in the read-only storage diagnostic; no device sections.\n' > "$target/base-files/etc/config/ubihealthd"
		cat > "$target/base-files/etc/uci-defaults/zz-cudy-storage-ro" <<'RO'
#!/bin/sh
# Configuration is in initramfs; do not start automatic flash maintenance.
/etc/init.d/ubihealthd disable
exit 0
RO
	else
		cat "$P/openwrt/storage-ro.config" >> "$config"
	fi
	if [ "$RAM_KERNEL_SERIES" = 6.6 ]; then
		cp "$P/0005-bcm6764-storage-readonly.patch" "$patches/115-cudy-storage-readonly.patch"
	fi
	cp "$P/bcm96764-cudy-storage-ro.dtsi" "$dt/"
	printf '\n#include "bcm96764-cudy-storage-ro.dtsi"\n' >> "$dt/bcm96764-cudy.dts"
	printf '%s\n' "$RAM_STORAGE" > "$target/base-files/etc/cudy-storage-mode"
fi
if [ "$RAM_KERNEL_SERIES" = 6.12 ] && [ "${CUDY_INSTALLED:-0}" = 1 ]; then
	python3 "$R/tools/stage_cudy_fstools.py" "$OWRT_WORK"
	sed -i -E '/^(# )?CONFIG_(CMDLINE(_FORCE|_EXTEND|_FROM_BOOTLOADER)?|UBIFS_FS)(=| is not set$)/d' "$config"
	cat >> "$config" <<'CONFIG'
CONFIG_CMDLINE="console=ttyAMA0,115200 earlycon=pl011,0xff812000 loglevel=7 panic=5"
CONFIG_CMDLINE_FROM_BOOTLOADER=y
# CONFIG_CMDLINE_EXTEND is not set
# CONFIG_CMDLINE_FORCE is not set
CONFIG_UBIFS_FS=y
CONFIG_UBIFS_FS_LZO=y
CONFIG_UBIFS_FS_ZLIB=y
# CONFIG_UBIFS_FS_AUTHENTICATION is not set
CONFIG
	sed -i 's/(OpenWrt RAM test)/(OpenWrt installed)/; s/ rdinit=\/init//' "$dt/bcm96764-cudy.dts"
	sed -i '/cudy,read-only-diagnostic;/d; /partition@240000 {/,/^\s*};/ { /read-only;/d; }' "$dt/bcm96764-cudy-storage-ro.dtsi"
	cp "$P/openwrt/installed-25-image.mk" "$target/image/Makefile"
	cp -a "$P/openwrt/installed-25/." "$target/base-files/"
	mkdir -p "$target/base-files/etc/init.d"
	sed 's|^\([[:space:]]*\)mount_root done$|\1[ -e /tmp/cudy-overlay-maintenance ] \|\| mount_root done|' \
		"$OWRT_WORK/package/base-files/files/etc/init.d/done" > "$target/base-files/etc/init.d/done"
	python3 - "$target/base-files" "$OWRT_WORK/package/base-files/files/lib/upgrade/do_stage2" <<'PY'
from pathlib import Path
import struct
import sys
import zlib

root, upstream = map(Path, sys.argv[1:])
metadata = root / 'usr/share/cudy'
metadata.mkdir(parents=True, exist_ok=True)
for slot in (1, 2):
    record = f'COMMITTED={slot}\0VALID=1,2\0SEQ=1,2\0\0'.encode().ljust(252, b'\0')
    blob = struct.pack('<III', 256, 256, zlib.crc32(record)) + record
    (metadata / f'meta-committed{slot}.bin').write_bytes(blob.ljust(1280, b'\0'))
stage2 = upstream.read_text()
call = '\tplatform_do_upgrade "$IMAGE"\n'
assert stage2.count(call) == 1, 'Unexpected OpenWrt sysupgrade stage 2'
stage2 = stage2.replace(call, '\tplatform_do_upgrade "$IMAGE" || {\n'
                        '\t\tv "Upgrade failed. Rebooting."\n\t\tsync\n\t\treboot -f\n\t\texit 1\n\t}\n')
target = root / 'lib/upgrade/do_stage2'
target.write_text(stage2)
target.chmod(0o755)
PY
	install -m0755 "$R/tools/build/public-ssh-init" "$target/base-files/etc/init.d/cudy-ssh-handoff"
	touch "$target/base-files/etc/cudy-public-release"
	touch "$target/base-files/etc/cudy-wifi-initial-setup"
	printf '%s\n' private-overlay > "$target/base-files/etc/cudy-storage-mode"
	sed -i "/^add_list dhcp.lan.dhcp_option=/d; s/\(network.wan6\?\.auto=\)'0'/\1'1'/" \
		"$target/base-files/etc/uci-defaults/99-cudy-ram"
fi
find "$target/base-files/etc/board.d" "$target/base-files/etc/hotplug.d" "$target/base-files/etc/init.d" "$target/base-files/etc/uci-defaults" -type f -exec chmod 0755 {} +
key=${RAM_SSH_PUBKEY:-}
if [ "$RAM_KERNEL_SERIES" = 6.6 ] && [ -z "$key" ]; then
	key=$R/.work/ram-authorized-keys
fi
if [ "${CUDY_INSTALLED:-0}" = 1 ] || { [ "${CUDY_PUBLIC_RELEASE:-0}" = 1 ] && [ "$RAM_KERNEL_SERIES" = 6.6 ]; }; then
	touch "$target/base-files/etc/cudy-public-release"
elif [ -f "$key" ]; then
	grep -q '^ssh-ed25519 ' "$key" || { echo 'Expected an Ed25519 public key' >&2; exit 1; }
	mkdir -p "$target/base-files/etc/dropbear"
	cp "$key" "$target/base-files/etc/dropbear/authorized_keys"
	chmod 0700 "$target/base-files/etc/dropbear"
	chmod 0600 "$target/base-files/etc/dropbear/authorized_keys"
elif [ "$RAM_KERNEL_SERIES" = 6.6 ] || [ -n "$key" ]; then
	echo 'RAM test SSH public key is missing' >&2; exit 1
fi
OWRT_WORK="$OWRT_WORK" bash "$R/tools/stage_openwrt_packages.sh"
# Invalidate only generated metadata so the new target/package are discovered.
rm -f "$OWRT_WORK/tmp/.targetinfo" "$OWRT_WORK/tmp/.config-target.in" \
	"$OWRT_WORK/tmp/.packageinfo" "$OWRT_WORK/tmp/.config-package.in"
echo "WR3600 RAM target staged: $target"
