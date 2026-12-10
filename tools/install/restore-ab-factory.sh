#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
board=$2
work=${3:-}
ubi=/sys/class/ubi/ubi0
leb=126976
die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }
volume() {
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	expect "${ubi}_$1/usable_eb_size" "$leb"
	[ -c "/dev/ubi0_$1" ] || die "Missing /dev/ubi0_$1"
}
healthy() {
	expect "${ubi}_$1/upd_marker" 0
	expect "${ubi}_$1/corrupted" 0
}

[ "$(id -u)" = 0 ] || die 'Root required'
expect /tmp/sysinfo/board_name cudy,wr3600-v1
expect /etc/cudy-storage-mode ubi-maintenance-ram
grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline ||
	awk '$2 == "/" && $3 ~ /^(rootfs|ramfs|tmpfs)$/ { ok=1 } END { exit !ok }' /proc/mounts ||
	die 'Boot the full RAM recovery image'
if grep -Eq '^(ubi[0-9_:]|/dev/(ubi|mtd))| (ubifs|squashfs) ' /proc/mounts; then
	die 'Flash filesystems must be offline'
fi
recovery_layout=0
if [ "$(cat "${ubi}_4/reserved_ebs")" = 1 ]; then
	expect "${ubi}_5/reserved_ebs" 37
	expect "${ubi}_6/reserved_ebs" 129
	recovery_layout=1
	if [ -e /sys/class/block/ubiblock0_4 ]; then ubiblock -r /dev/ubi0_4; fi
fi
if ls /sys/class/block/ubiblock* >/dev/null 2>&1; then die 'UBI block mappings must be offline'; fi
expect /sys/class/mtd/mtd0/size 134217728
expect /sys/class/mtd/mtd0/erasesize 131072
expect /sys/class/mtd/mtd2/name bdinfo
expect /sys/class/mtd/mtd3/name image
[ "$(hash /dev/mtd2ro)" = "$board" ] || die 'Factory backup belongs to a different router'
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
expect "$ubi/eraseblock_size" "$leb"
for tool in ubiupdatevol ubimkvol ubirmvol ubirsvol; do
	command -v "$tool" >/dev/null || die "Missing $tool"
done
for pair in '1 metadata1' '2 metadata2' '7 uboot1' '8 uboot2'; do
	set -- $pair
	volume "$1" "$2" static
	healthy "$1"
done
commit=$(dd if=/dev/ubi0_1 bs=1 skip=12 count=11 2>/dev/null)
case "$commit" in COMMITTED=1|COMMITTED=2) ;; *) die 'Invalid boot record' ;; esac
[ "$(dd if=/dev/ubi0_2 bs=1 skip=12 count=11 2>/dev/null)" = "$commit" ] || die 'Boot records disagree'

for path in "${ubi}_"*; do
	case "${path##*_}" in
		1|2|3|4|5|6|7|8|16|17|18) ;;
		*) die "Unexpected UBI volume: ${path##*_}" ;;
	esac
done
available=$(cat "$ubi/avail_eraseblocks")
snapshot_ids='1 2 3 4 5 6 16'
for entry in '16 owrt_data dynamic' '17 cudy_device static' '18 cudy_access static'; do
	set -- $entry
	if [ "$1" != 16 ] && [ ! -e "${ubi}_$1" ]; then continue; fi
	volume "$@"
	healthy "$1"
	available=$((available + $(cat "${ubi}_$1/reserved_ebs")))
	if [ "$1" != 16 ]; then snapshot_ids="$snapshot_ids $1"; fi
done
for entry in '3 bootfs1 static' '4 rootfs1 dynamic' '5 bootfs2 static' '6 rootfs2 dynamic'; do
	set -- $entry
	volume "$@"
	healthy "$1"
	if [ "$3" = dynamic ]; then
		available=$((available + $(cat "${ubi}_$1/reserved_ebs")))
	fi
done

case "$action" in
	inspect) printf '%s\n%s\n' "$available" "$snapshot_ids"; exit 0 ;;
	check|apply) ;;
	*) die 'Unknown stock restore action' ;;
esac
grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts || die 'Staging must be in RAM'
case "$work" in /tmp/cudy-factory-*) ;; *) die 'Invalid staging path' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Unsafe staging directory'
lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another flash operation is active'
trap 'rmdir "$lock"' EXIT

free=$(cat "$ubi/avail_eraseblocks")
for id in 16 17 18; do
	if [ -e "${ubi}_$id" ]; then free=$((free + $(cat "${ubi}_$id/reserved_ebs"))); fi
done
seen=
while read -r id name kind blocks bytes checksum extra; do
	case "$id:$name:$kind" in
		3:bootfs1:static|4:rootfs1:dynamic|5:bootfs2:static|6:rootfs2:dynamic|10:data:dynamic|11:defaults:dynamic|15:rootfs_data:dynamic) ;;
		*) die 'Invalid factory volume plan' ;;
	esac
	case " $seen " in *" $id "*) die 'Duplicate factory volume' ;; esac
	seen="$seen $id"
	case "$blocks:$bytes" in *[!0-9:]*|:*|*:) die 'Invalid factory volume dimensions' ;; esac
	[ "$blocks" -gt 0 ] && [ "$blocks" -le 1024 ] &&
		[ "$bytes" -gt 0 ] && [ "$bytes" -le "$((blocks * leb))" ] &&
		[ -z "$extra" ] || die 'Invalid factory volume dimensions'
	[ "$(wc -c < "$work/ubi0_$id.bin")" -eq "$bytes" ] &&
		[ "$(hash "$work/ubi0_$id.bin")" = "$checksum" ] || die "Upload mismatch for $name"
	if [ "$kind" = static ]; then
		current=$(cat "${ubi}_$id/reserved_ebs")
		if [ "$recovery_layout" = 1 ]; then
			[ "$current" -ge "$blocks" ] || die "Unexpected capacity for $name"
			free=$((free + current - blocks))
		else
			expect "${ubi}_$id/reserved_ebs" "$blocks"
		fi
	else
		[ "$bytes" -eq "$((blocks * leb))" ] || die "Invalid dynamic payload size for $name"
		if [ -e "${ubi}_$id" ]; then free=$((free + $(cat "${ubi}_$id/reserved_ebs"))); fi
		free=$((free - blocks))
		[ "$free" -ge 0 ] || die "Factory volume $name will not fit"
	fi
done < "$work/volumes"
[ "$seen" = ' 4 3 6 5 10 11 15' ] || die 'Incomplete or unordered factory volume plan'
(cd "$work" && sha256sum -c metadata.sha256) >&2
for id in 1 2; do
	record="$work/metadata$id.bin"
	[ "$(wc -c < "$record")" -eq 1280 ] &&
		[ "$(dd if="$record" bs=1 skip=12 count=11 2>/dev/null)" = COMMITTED=1 ] ||
		die "Invalid factory slot 1 record for metadata$id"
	expect "${ubi}_$id/reserved_ebs" 1
	expect "${ubi}_$id/data_bytes" 1280
done
# Bind both checks to the exact flash state backed up on the PC.
sha256sum -c "$work/openwrt.sha256" >&2
echo FACTORY_RESTORE_PREFLIGHT_PASSED
[ "$action" = apply ] || exit 0

sha256sum /dev/ubi0_1 /dev/ubi0_2 /dev/ubi0_7 /dev/ubi0_8 > "$work/retained.sha256"
for id in 16 17 18; do
	[ ! -e "${ubi}_$id" ] || ubirmvol /dev/ubi0 -n "$id"
done
while read -r id name kind blocks bytes checksum; do
	echo "Restoring $name"
	if [ ! -e "${ubi}_$id" ]; then
		ubimkvol /dev/ubi0 -n "$id" -N "$name" -S "$blocks" -t "$kind"
	elif [ "$(cat "${ubi}_$id/reserved_ebs")" -ne "$blocks" ]; then
		if [ "$kind" = static ]; then ubiupdatevol -t "/dev/ubi0_$id"; fi
		ubirsvol /dev/ubi0 -n "$id" -S "$blocks"
	fi
	ubiupdatevol "/dev/ubi0_$id" "$work/ubi0_$id.bin"
	volume "$id" "$name" "$kind"
	healthy "$id"
	expect "${ubi}_$id/reserved_ebs" "$blocks"
	expect "${ubi}_$id/data_bytes" "$bytes"
	[ "$(hash "/dev/ubi0_$id")" = "$checksum" ] || die "Readback mismatch for $name"
done < "$work/volumes"
sync
sha256sum -c "$work/retained.sha256" >&2
echo FACTORY_VOLUMES_RESTORED

# Either boot record points to verified stock after the volume readback.
for id in 2 1; do
	record="$work/metadata$id.bin"
	device="/dev/ubi0_$id"
	expected=$(hash "$record")
	if [ "$(hash "$device")" != "$expected" ]; then
		ubiupdatevol "$device" "$record"
	fi
	healthy "$id"
	expect "${ubi}_$id/data_bytes" 1280
	[ "$(hash "$device")" = "$expected" ] || die "Readback mismatch for metadata$id"
done
sync
echo FACTORY_SLOT1_COMMITTED
