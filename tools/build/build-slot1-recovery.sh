#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Build the SDK-compatible slot 1 pair from the existing recovery FIT.
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
source="$repo/.work/storage-recovery-credentials"
[ -f "$source/wr3600-storage-recovery.itb" ] || source="$repo/tools/recovery"
source=${CUDY_RECOVERY_IMAGE_DIR:-"$source"}
template=
if [ "${1:-}" = --public-template ]; then
	template=$1
	shift
	[ -n "${1:-}" ] || { echo 'Specify a new output directory for the template' >&2; exit 1; }
fi
output=${1:-"$repo/.work/slot1-recovery"}
host_bin=${CUDY_OPENWRT_HOST_BIN:-/tmp/cudy-wr3600-port/openwrt-25.12.6/staging_dir/host/bin}

(cd "$source" && tr -d '\015' < SHA256SUMS | sha256sum -c)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fit="$work/bootfs1.itb"
if [ -x "$repo/.venv/Scripts/python.exe" ]; then
	windows_work=$(wslpath -w "$work")
	"$repo/.venv/Scripts/python.exe" "$(wslpath -w "$repo/tools/embed_slot1_recovery.py")" \
		"$(wslpath -w "$source/wr3600-storage-recovery.itb")" "$windows_work\bootfs1.itb" ${template:+"$template"}
else
	"$repo/.venv/bin/python" "$repo/tools/embed_slot1_recovery.py" "$source/wr3600-storage-recovery.itb" "$fit" ${template:+"$template"}
fi
config=/configurations/conf_lx_96764SV1
fdtput -c "$fit" "$config"
fdtput -t s "$fit" "$config" description 'Cudy R77 slot 1 storage recovery'
for component in kernel fdt; do
	value=$(fdtget -t s "$fit" /configurations/conf_cudy_r77 "$component")
	fdtput -t s "$fit" "$config" "$component" "$value"
done
fdtput -t s "$fit" /configurations default conf_lx_96764SV1

mkdir "$work/root"
printf 'Storage recovery uses the initramfs in the slot 1 FIT.\n' > "$work/root/README"
"$host_bin/mksquashfs4" "$work/root" "$work/rootfs1.squashfs" \
	-comp gzip -all-root -no-xattrs -noappend -processors 1 -no-progress
"$host_bin/unsquashfs4" -s "$work/rootfs1.squashfs" >/dev/null
test "$(wc -c < "$work/rootfs1.squashfs")" -le 126976
"$host_bin/mkimage" -l "$fit" >/dev/null
if [ -n "$template" ]; then
	mkdir "$output"
	cp "$fit" "$output/wr3600-storage-recovery-template.itb"
	cp "$work/rootfs1.squashfs" "$output/rootfs1.squashfs"
	(cd "$output" && sha256sum wr3600-storage-recovery-template.itb rootfs1.squashfs > SHA256SUMS)
	exit
fi
sha256sum "$source/wr3600-storage-recovery.itb" | cut -d ' ' -f1 > "$work/SOURCE_SHA256"
printf 'embedded-recovery-v1\n' > "$work/FORMAT"
(cd "$work" && sha256sum bootfs1.itb rootfs1.squashfs > SHA256SUMS)

mkdir "$output"
cp "$work/bootfs1.itb" "$work/rootfs1.squashfs" "$work/SOURCE_SHA256" "$work/SHA256SUMS" "$work/FORMAT" "$output"
printf 'Built and verified slot 1 recovery pair in %s\n' "$output"
