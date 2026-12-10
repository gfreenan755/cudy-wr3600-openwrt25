#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# WR3600 R77 Linux 6.12 RAM diagnostics with read-only NAND/UBI.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
R=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
P=$R/kernel/independent/openwrt
pins=$P/versions-25.12.json
mapfile -t pin < <(python3 - "$pins" <<'PY'
import json
import sys

with open(sys.argv[1]) as source:
    data = json.load(source)
for key in ('version', 'repository', 'tag', 'commit'):
    print(data['openwrt'][key])
for key in ('version', 'sha256'):
    print(data['linux'][key])
PY
)
[ "${#pin[@]}" -eq 6 ] || { echo 'Invalid OpenWrt 25.12 pins' >&2; exit 1; }
export OWRT_WORK=${OWRT_WORK:-/tmp/cudy-wr3600-port/openwrt-25.12.6}
export RAM_PROFILE=${RAM_PROFILE:-lan} RAM_STORAGE=read-only-ubi RAM_KERNEL_SERIES=6.12
export CUDY_WIFI_BOOT_SETTINGS=${CUDY_WIFI_BOOT_SETTINGS:-}
export RAM_WIFI_DRIVER=${RAM_WIFI_DRIVER:-0}
export CUDY_INSTALLED=${CUDY_INSTALLED:-0}
JOBS=${JOBS:-4}
case "$CUDY_INSTALLED:$RAM_WIFI_DRIVER:$RAM_PROFILE" in
0:0:lan) OUT=${OUT:-$R/.work/openwrt-25.12.6-r77-wired}; BUILD_CODE=cudy-ram25 ;;
0:0:wifi) OUT=${OUT:-$R/.work/openwrt-25.12.6-r77-radio-bus}; BUILD_CODE=cudy-wifi612 ;;
0:1:wifi) OUT=${OUT:-$R/.work/openwrt-25.12.6-r77-wifi-driver}; BUILD_CODE=cudy-wifi613 ;;
1:1:wifi) OUT=${OUT:-$R/.work/openwrt-25.12.6-r77-installed}; BUILD_CODE=wr3600-owrt-v9 ;;
*) echo 'Invalid profile selection. Installed builds require RAM_PROFILE=wifi and RAM_WIFI_DRIVER=1' >&2; exit 1 ;;
esac
if [ -n "$CUDY_WIFI_BOOT_SETTINGS" ]; then
	[ "$CUDY_INSTALLED:$RAM_WIFI_DRIVER:$RAM_PROFILE" = 0:1:wifi ] || {
		echo 'AP startup requires the 25.12 Wi-Fi driver RAM profile' >&2
		exit 1
	}
	BUILD_CODE=cudy-wifi614
	if [ "$OUT" = "$R/.work/openwrt-25.12.6-r77-wifi-driver" ]; then
		OUT=$R/.work/openwrt-25.12.6-r77-wifi-ap
	fi
fi
export OUT

if [ "$(id -u)" -eq 0 ]; then
	echo 'Run the OpenWrt RAM build as a regular Linux user' >&2
	exit 1
fi
mkdir -p "$OUT" "${OWRT_WORK%/*}"
exec 9> "$OWRT_WORK.cudy-build.lock"
flock -n 9 || { echo 'The OpenWrt 25.12 checkout is building already' >&2; exit 1; }
if [ ! -e "$OWRT_WORK" ]; then
	git clone --depth 1 --branch "${pin[2]}" "${pin[1]}" "$OWRT_WORK"
fi
[ "$(git -C "$OWRT_WORK" rev-parse HEAD)" = "${pin[3]}" ] || {
	echo 'OpenWrt 25.12 checkout does not match the pinned commit' >&2
	exit 1
}
grep -Fx "LINUX_VERSION-6.12 = .${pin[4]##*.}" "$OWRT_WORK/target/linux/generic/kernel-6.12"
grep -Fx "LINUX_KERNEL_HASH-${pin[4]} = ${pin[5]}" "$OWRT_WORK/target/linux/generic/kernel-6.12"

bash "$R/tools/stage_openwrt_target.sh" > "$OUT/stage.log" 2>&1
cd "$OWRT_WORK"
: > "$OUT/feeds.log"
for feed in packages luci; do
	feed_commit=$(git show HEAD:feeds.conf.default | sed -n "s/^src-git $feed .*\^\([0-9a-f]\{40\}\)$/\1/p")
	[ -n "$feed_commit" ] || { echo "Missing OpenWrt $feed feed pin" >&2; exit 1; }
	if [ "$(git -C "feeds/$feed" rev-parse HEAD 2>/dev/null || true)" != "$feed_commit" ] ||
		[ ! -s "feeds/$feed.index" ]; then
		echo "Fetching the release-pinned $feed feed; log is in $OUT/feeds.log"
		./scripts/feeds update "$feed" >> "$OUT/feeds.log" 2>&1
	fi
	[ "$(git -C "feeds/$feed" rev-parse HEAD)" = "$feed_commit" ] || {
		echo "OpenWrt $feed feed does not match the release pin" >&2
		exit 1
	}
done
./scripts/feeds install -p packages curl https-dns-proxy jq unzip coreutils gzip conntrack libnetfilter-queue lua5.4 >> "$OUT/feeds.log" 2>&1
./scripts/feeds install -p luci luci luci-app-https-dns-proxy >> "$OUT/feeds.log" 2>&1

sed -e 's/CONFIG_VERSION_NUMBER="24.10.8"/CONFIG_VERSION_NUMBER="25.12.6"/' \
	-e "s/CONFIG_VERSION_CODE=\"cudy-ram1\"/CONFIG_VERSION_CODE=\"$BUILD_CODE\"/" \
	"$P/ram.config" > "$OWRT_WORK/.config"
printf '%s\n' CONFIG_PACKAGE_ubi-utils=y CONFIG_PACKAGE_ethtool=y \
	CONFIG_PACKAGE_curl=y CONFIG_LIBCURL_OPENSSL=y CONFIG_LIBCURL_HTTP3=y >> .config
service_selection=(
	CONFIG_PACKAGE_luci=y CONFIG_PACKAGE_luci-app-zapret-manager=y
	CONFIG_PACKAGE_https-dns-proxy=y CONFIG_PACKAGE_luci-app-https-dns-proxy=y
	CONFIG_PACKAGE_conntrack=y CONFIG_PACKAGE_kmod-nf-conntrack-netlink=y CONFIG_PACKAGE_lua5.4=y
	CONFIG_PACKAGE_kmod-nft-queue=y CONFIG_PACKAGE_kmod-nfnetlink-queue=y
	CONFIG_PACKAGE_kmod-nft-tproxy=y CONFIG_PACKAGE_kmod-nft-socket=y
	CONFIG_PACKAGE_kmod-tun=y CONFIG_PACKAGE_kmod-inet-diag=y
)
printf '%s\n' "${service_selection[@]}" >> .config
radio_selection=()
if [ "$RAM_PROFILE" = wifi ]; then
	radio_selection=(CONFIG_PACKAGE_kmod-cudy-radio-bus=y)
	if [ "$RAM_WIFI_DRIVER" = 1 ]; then
		radio_selection+=(CONFIG_PACKAGE_kmod-cudy-native-cfg80211=y
			CONFIG_PACKAGE_kmod-cudy-wifi-compat=y CONFIG_PACKAGE_kmod-cudy-wifi-vendor=y
			CONFIG_PACKAGE_iw=y)
	fi
	if [ -n "$CUDY_WIFI_BOOT_SETTINGS" ] || [ "$CUDY_INSTALLED" = 1 ]; then
		radio_selection+=(CONFIG_PACKAGE_cudy-wifi-boot=y CONFIG_PACKAGE_wpad-basic-mbedtls=y
			CONFIG_PACKAGE_wifi-scripts=y)
	fi
	if [ "$CUDY_INSTALLED" = 1 ]; then
		radio_selection+=(CONFIG_PACKAGE_cudy-wifi-settings=y)
	fi
	printf '%s\n' "${radio_selection[@]}" >> .config
fi
root_selection=(CONFIG_TARGET_ROOTFS_INITRAMFS=y)
if [ "$CUDY_INSTALLED" = 1 ]; then
	sed -i '/^CONFIG_TARGET_ROOTFS_INITRAMFS=y$/d; /^# CONFIG_TARGET_ROOTFS_SQUASHFS is not set$/d;
		s/^CONFIG_VERSION_PRODUCT=.*/CONFIG_VERSION_PRODUCT="WR3600 V1"/' .config
	root_selection=(CONFIG_TARGET_ROOTFS_SQUASHFS=y)
	printf '%s\n' '# CONFIG_TARGET_ROOTFS_INITRAMFS is not set' "${root_selection[@]}" >> .config
fi
make defconfig > "$OUT/configure.log" 2>&1
for option in CONFIG_TARGET_bcm6764_generic_DEVICE_cudy_wr3600-v1=y \
	"${root_selection[@]}" CONFIG_PACKAGE_kmod-cudy-ethernet=y \
	CONFIG_USE_APK=y CONFIG_PACKAGE_ubi-utils=y CONFIG_PACKAGE_curl=y \
	CONFIG_LIBCURL_OPENSSL=y CONFIG_LIBCURL_HTTP3=y \
	CONFIG_PACKAGE_libngtcp2=y CONFIG_PACKAGE_libnghttp3=y \
	"${service_selection[@]}" "${radio_selection[@]}"; do
	grep -Fx "$option" .config || { echo "Missing OpenWrt selection: $option" >&2; exit 1; }
done

echo "Downloading pinned sources; logs are in $OUT"
make -j"$JOBS" download V=s > "$OUT/download.log" 2>&1
echo 'Preparing the Linux 6.12 kernel configuration'
(yes '' || true) | make kernel_oldconfig CONFIG_TARGET=target V=s > "$OUT/kernel-oldconfig.log" 2>&1
echo "Building $BUILD_CODE"
make -j"$JOBS" V=s > "$OUT/build.log" 2>&1
if [ "$CUDY_INSTALLED" = 1 ]; then
	python3 "$R/tools/package_openwrt_25_installed.py" "$OWRT_WORK" "$OUT" "$BUILD_CODE"
else
	bash "$R/tools/collect_openwrt_ram.sh"
fi
