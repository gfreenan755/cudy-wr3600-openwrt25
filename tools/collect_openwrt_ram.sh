#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
set -euo pipefail
R=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OWRT_WORK=${OWRT_WORK:-/tmp/cudy-wr3600-port/openwrt-24.10.8}
RAM_PROFILE=${RAM_PROFILE:-lan}
RAM_STORAGE=${RAM_STORAGE:-none}
case "$RAM_STORAGE" in none|read-only|read-only-ubi) ;; *) echo 'Unknown storage mode' >&2; exit 1 ;; esac
case "$RAM_PROFILE" in
lan) OUT=${OUT:-$R/.work/openwrt-ram1} ;;
wifi) OUT=${OUT:-$R/.work/openwrt-wifi7} ;;
*) echo 'Unknown RAM profile' >&2; exit 1 ;;
esac
mkdir -p "$OUT"
python3 - "$OWRT_WORK" "$OUT" "$R" "$RAM_PROFILE" "${RAM_KERNEL_SERIES:-6.6}" <<'PY'
from pathlib import Path
import hashlib
import json
import shutil
import sys
r, out, repo = map(Path, sys.argv[1:4])
profile = sys.argv[4]
series = sys.argv[5]
pins = repo / 'kernel/independent/openwrt' / ('versions-25.12.json' if series == '6.12' else 'versions.json')
versions = json.loads(pins.read_text())
def one(pattern):
    matches = list(r.glob(pattern))
    if len(matches) != 1:
        raise SystemExit(f'Expected one artifact for {pattern}: {matches}')
    return matches[0]
kbuild = one('build_dir/target-*/linux-bcm6764_generic')
linux = kbuild / ('linux-' + versions['linux']['version'])
mapping = {
    one('bin/targets/bcm6764/generic/*-initramfs.itb'): 'cudy-wr3600-openwrt-' + ('wifi' if profile == 'wifi' else 'ram') + '.itb',
    kbuild / 'Image-initramfs': 'Image',
    kbuild / 'vmlinux-initramfs.elf': 'vmlinux-initramfs',
    linux / 'arch/arm/boot/dts/broadcom/bcm96764-cudy.dtb': 'bcm96764-cudy.dtb',
    linux / '.config': 'kernel.config',
    linux / 'usr/initramfs_inc_data': 'initramfs.cpio.gz',
    r / '.config': 'openwrt.config',
    one('build_dir/target-*/Zapret-Manager-*/zapret-assets.json'): 'zapret-assets.json',
}
for src, name in mapping.items():
    if not src.is_file():
        raise SystemExit('Missing artifact: ' + str(src))
    shutil.copyfile(src, out / name)
if 'CONFIG_BCM6764_OUTER_SHAREABLE=y' in (linux / '.config').read_text().splitlines():
    shutil.copyfile(linux / 'arch/arm/mm/proc-v7.o', out / 'arm-proc-v7.o')
if profile == 'wifi' and series == '6.6':
    shutil.copyfile(kbuild / 'cudy-wifi-compat/native-layout.json', out / 'native-layout.json')
    factory = repo / 'settings/calibrations/factory-wifi'
    source = json.loads((factory / 'manifest.json').read_text())
    vendor_selected = 'CONFIG_PACKAGE_kmod-cudy-wifi-vendor=y' in (r / '.config').read_text().splitlines()
    if vendor_selected:
        shutil.copyfile(kbuild / 'cudy-wifi-vendor/out/manifest.json', out / 'vendor-manifest.json')
        shutil.copyfile(kbuild / 'cudy-wifi-vendor/out/import-audit.json', out / 'vendor-import-audit.json')
    provenance = {'profile': profile, 'vendor_modules_in_image': vendor_selected,
                  'calibration': [item for item in source['files'] if item['file'] in
                                 ('96764SV1.nvm', 'board-identity.txt', 'unit-base-mac.txt')],
                  'calibration_usage': 'manufacturing seed compiled into bcm_shim; per-unit MACs supplied separately',
                  'radio_startup': 'manual selftest, radio bus, vendor support and probe stages; no AP or automatic IRQ release'}
    if 'CONFIG_PACKAGE_cudy-wifi-boot=y' in (r / '.config').read_text().splitlines():
        provenance['radio_startup'] = 'optional once-per-boot startup service; embedded private profile; live stop/restart/reload rejected'
        provenance['boot_profile_sha256'] = hashlib.sha256(
            (r / 'package/cudy-wr3600/cudy-wifi-boot/files/cudy_wifi_boot').read_bytes()).hexdigest()
    (out / 'wifi-inputs.json').write_text(json.dumps(provenance, indent=2) + '\n')
if series == '6.12' and 'CONFIG_PACKAGE_kmod-cudy-wifi-vendor=y' in (r / '.config').read_text().splitlines():
    shutil.copyfile(kbuild / 'cudy-wifi-compat/native-layout.json', out / 'native-layout.json')
    for name in ('manifest.json', 'import-audit.json'):
        shutil.copyfile(kbuild / 'cudy-wifi-vendor/out' / name, out / ('vendor-' + name))
shutil.copyfile(pins, out / 'source-pins.json')
if (r / 'feeds.conf').is_file():
    shutil.copyfile(r / 'feeds.conf', out / 'feeds.conf')
for pattern in ('*.manifest', '*.buildinfo', 'profiles.json'):
    for src in (r / 'bin/targets/bcm6764/generic').glob(pattern):
        shutil.copyfile(src, out / src.name)
packages = out / 'packages'
packages.mkdir(exist_ok=True)
for src in (r / 'bin/targets/bcm6764/generic/packages').glob('*.apk' if series == '6.12' else '*.ipk'):
    if src.name.startswith(('kernel_', 'kmod-')):
        shutil.copyfile(src, packages / src.name)
manager_pattern = 'luci-app-zapret-manager-*.apk' if series == '6.12' else 'luci-app-zapret-manager_*.ipk'
for src in r.glob('bin/packages/*/base/' + manager_pattern):
    shutil.copyfile(src, packages / src.name)
print('Collected RAM image, matching kernel modules and validation inputs in ' + str(out))
PY
extra_checks=()
if [ "${RAM_INSTALLED_COMPANION:-0}" = 1 ]; then extra_checks+=(--installed-companion); fi
if [ "${RAM_KERNEL_SERIES:-6.6}" = 6.12 ]; then extra_checks+=(--openwrt-25); fi
python3 "$R/tools/check_openwrt_ram.py" "$OUT" --profile "$RAM_PROFILE" --storage "$RAM_STORAGE" "${extra_checks[@]}" | tee "$OUT/image-checks.txt"
