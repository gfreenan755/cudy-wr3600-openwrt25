#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Stage this port's owned package recipes into the pinned OpenWrt checkout.
set -euo pipefail
R=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
P=$R/kernel/independent/openwrt
OWRT_WORK=${OWRT_WORK:-/tmp/cudy-wr3600-port/openwrt-24.10.8}
pins=$P/versions.json
if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
	pins=$P/versions-25.12.json
fi
expected_commit=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["openwrt"]["commit"])' "$pins")
[ "$(git -C "$OWRT_WORK" rev-parse HEAD)" = "$expected_commit" ] || {
	echo 'Refusing to stage into another OpenWrt revision' >&2; exit 1
}
python3 - "$P" <<'PY'
import json, re, sys
from pathlib import Path
root = Path(sys.argv[1])
pin = json.loads((root / 'versions.json').read_text())['applications']['zapret_manager']
recipe = (root / 'package' / pin['package'] / 'Makefile').read_text()
for key, expected in {'PKG_NAME': pin['package'], 'PKG_VERSION': pin['version'],
                      'PKG_SOURCE_VERSION': pin['commit'], 'PKG_HASH': pin['archive_sha256'],
                      'UPSTREAM_INSTALLER_SHA256': pin['installer_sha256'],
                      'UPSTREAM_SOURCE_EPOCH': str(pin['source_epoch'])}.items():
    match = re.search(r'^' + key + r':=(.*)$', recipe, re.M)
    if not match or match.group(1).strip() != expected:
        raise SystemExit('FAIL: package recipe pin mismatch: ' + key)
print('PASS: Zapret Manager package recipe matches all source pins')
PY
destination=$OWRT_WORK/package/cudy-wr3600
if [ -d "$destination" ] && [ ! -f "$destination/.cudy-package-stage" ]; then
	echo 'Existing local package directory is not owned by this staging script' >&2; exit 1
fi
mkdir -p "$destination"
touch "$destination/.cudy-package-stage"
packages=()
if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
	packages=(--include='/cudy-ethernet/***' --include='/cudy-radio-bus/***'
		--include='/luci-app-zapret-manager/***')
	if [ "${RAM_WIFI_DRIVER:-0}" = 1 ]; then
		packages+=(--include='/cudy-native-cfg80211/***' --include='/cudy-signed-regdb/***'
			--include='/cudy-wifi-compat/***' --include='/cudy-wifi-vendor/***')
	fi
	if [ -n "${CUDY_WIFI_BOOT_SETTINGS:-}" ] || [ "${CUDY_INSTALLED:-0}" = 1 ]; then
		packages+=(--include='/cudy-wifi-boot/***' --include='/cudy-wifi-tools/***')
	fi
	if [ "${CUDY_INSTALLED:-0}" = 1 ]; then
		packages+=(--include='/cudy-wifi-settings/***')
	fi
	packages+=(--filter='P /.cudy-package-stage' --delete-excluded --exclude='*')
fi
rsync -a --delete --exclude=.cudy-package-stage "${packages[@]}" "$P/package/" "$destination/"
if [ "${RAM_KERNEL_SERIES:-6.6}:${CUDY_INSTALLED:-0}" = 6.12:1 ]; then
	printf "\toption channel_5g '44'\n" >> "$destination/cudy-wifi-boot/files/cudy_wifi_boot"
fi
if [ -n "${CUDY_WIFI_BOOT_SETTINGS:-}" ]; then
	[ "${RAM_PROFILE:-lan}" = wifi ] || { echo 'Boot Wi-Fi requires the Wi-Fi profile' >&2; exit 1; }
	boot_options=()
	if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
		boot_options=(--initial-channels 1 "${RAM_WIFI_AP_5G_CHANNEL:-36}"
			--initial-5g-width "${RAM_WIFI_AP_5G_WIDTH:-20}")
	else
		python3 "$R/tools/make_luci_wifi_notice.py" \
			"$OWRT_WORK/feeds/luci/modules/luci-mod-network/htdocs/luci-static/resources/view/network/wireless.js"
	fi
	python3 "$R/tools/make_wifi_boot_config.py" "$CUDY_WIFI_BOOT_SETTINGS" \
		"$destination/cudy-wifi-boot/files/cudy_wifi_boot" "${boot_options[@]}"
fi
for file in enet6764.h sf2_gphy_link.h pmc6764.c sf2_6764.c sysport6764.c; do
	cp "$R/port66/enet66/$file" "$destination/cudy-ethernet/src/"
done
for file in enet66b.h serdes6764.c extsw6764.c merlin16_shortfin_ucode.h; do
	cp "$R/port66/enet66b/$file" "$destination/cudy-ethernet/src/"
done
cp "$R/port66/leds66/leds-bca-cled.c" "$destination/cudy-ethernet/src/"
if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
	radio=$destination/cudy-radio-bus/src
	mkdir -p "$radio/enet66"
	cp "$R/port66/enet66/enet6764.h" "$radio/enet66/"
	cp "$R/port66/vpcie66/"{vpcie66.c,vpcie66.h} "$radio/vpcie66/"
	cp "$R/port66/shim66/"{h30_irqgate.c,h30_ubus_all.c} "$radio/vpcie66/"
	[ "${RAM_WIFI_DRIVER:-0}" = 1 ] || exit 0
fi
wifi=$destination/cudy-wifi-compat/src
mkdir -p "$wifi/bsp-6.6/compat" "$wifi/port66/vpcie66" "$wifi/port66/shim66" "$wifi/port66/enet66"
for subtree in bsp-6.6/compat port66/vpcie66 port66/shim66; do
	rsync -a --chmod=D755,F644 --exclude='*.ko' --exclude='*.o' --exclude='*.mod' \
		--exclude='*.mod.c' --exclude='.*.cmd' --exclude=Module.symvers \
		--exclude=modules.order "$R/$subtree/" "$wifi/$subtree/"
done
if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
	printf 'obj-m += h30_rx_snapshot.o h30_bpm_live.o\nccflags-y += -I$(src)/../../bsp-6.6/compat\n' > "$wifi/port66/shim66/Kbuild"
fi
cp "$R/port66/enet66/enet6764.h" "$wifi/port66/enet66/"
mkdir -p "$wifi/probes"
cp "$R/kernel/independent/probes/wifi_layout.c" "$wifi/probes/"
printf 'obj-m += wifi_layout.o\n' > "$wifi/probes/Makefile"
if [ "${RAM_PROFILE:-lan}" = wifi ]; then
	mkdir -p "$destination/cudy-wifi-tools/src"
	cp "$R/tools/wl66ctl.c" "$destination/cudy-wifi-tools/src/"
	vendor=$destination/cudy-wifi-vendor/src
	mkdir -p "$vendor/reference"
	for module in wlshared hnd wl; do
		cp "$R/.work/wifi-reference/$module.ko" "$vendor/reference/"
	done
	for script in prepare_vendor_wifi.py check_vendor_wifi.py modvermagic.py module_header_fix.py; do
		cp "$R/tools/$script" "$vendor/"
	done
	if [ "${CUDY_PUBLIC_RELEASE:-0}" = 1 ] || [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then
		printf '%s\n' '#define CUDY_RUNTIME_NVRAM 1' > "$wifi/bsp-6.6/compat/shim_nvram_seed.h"
		printf '%s\n' '# Identity is provisioned on the target router.' > "$destination/cudy-wifi-compat/files/cudy-wifi-board"
	else
		python3 "$R/tools/make_wifi_board_config.py" "$R/settings/calibrations/factory-wifi" \
			"$destination/cudy-wifi-compat/files/cudy-wifi-board"
		python3 "$R/tools/make_wifi_nvram_seed.py" "$R/settings/calibrations/factory-wifi/96764SV1.nvm" \
			"$wifi/bsp-6.6/compat/shim_nvram_seed.h" \
			--sha256 985ae808d0b1e8e7907d93f0fbfb46e6aa867ff23ecb9cd09f5f671b2b10ced1
	fi
fi
python3 - "$R" "$OWRT_WORK" "$P/versions.json" <<'PY'
import hashlib, json, shutil, sys
from pathlib import Path
repo, checkout, pin_file = map(Path, sys.argv[1:])
pin = json.loads(pin_file.read_text())['applications']['zapret_manager']
archive_name = 'zapret-manager-' + pin['commit'] + '.tar.gz'
cached = repo / 'downloads' / archive_name
if cached.is_file():
    if hashlib.sha256(cached.read_bytes()).hexdigest() != pin['archive_sha256']:
        raise SystemExit('FAIL: cached application archive hash differs')
    output = checkout / 'dl' / archive_name
    output.parent.mkdir(exist_ok=True)
    if output.exists() and hashlib.sha256(output.read_bytes()).hexdigest() != pin['archive_sha256']:
        raise SystemExit('FAIL: existing OpenWrt download cache archive differs')
    if not output.exists():
        shutil.copyfile(cached, output)
    print('PASS: verified application source archive seeded into OpenWrt dl/')
report = {'checkout': str(checkout), 'packages': {pin['package']: pin},
          'status': 'local package recipes staged; integrated firmware not built'}
(repo / '.work' / 'openwrt-local-packages.json').write_text(json.dumps(report, indent=2) + '\n')
print('Local package staged: ' + pin['package'] + ' ' + pin['version'])
PY
