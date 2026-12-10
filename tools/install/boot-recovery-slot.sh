#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

target=$1
work=$2
root2_bytes=$3
root2_sha=$4
root_bytes=${5:-}
root_sha=${6:-}
ubi=/sys/class/ubi/ubi0
die() { echo "STOP: $*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }

[ "$(id -u)" = 0 ] || die 'Root required'
expect /tmp/sysinfo/board_name cudy,wr3600-v1
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
expect "${ubi}_4/reserved_ebs" 1
case "$target:$(cat /etc/cudy-storage-mode)" in
	1:private-overlay|2:private-overlay)
		[ ! -e /tmp/cudy-overlay-maintenance ] || die 'Boot the installed OpenWrt first'
		device=$(cat /sys/class/block/ubiblock0_6/dev)
		awk -v dev="$device" '$3 == dev && $4 == "/" && ($5 == "/" || $5 == "/rom") &&
			/ - squashfs / { found=1 } END { exit !found }' /proc/self/mountinfo ||
			die 'OpenWrt must be running from slot 2'
		;;
	2:ubi-maintenance-ram)
		grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline ||
			awk '$2 == "/" && $3 ~ /^(rootfs|ramfs|tmpfs)$/ { ram = 1 } END { exit !ram }' /proc/mounts ||
			die 'Boot the full RAM recovery image'
		if grep -Eq '^(ubi[0-9_:]|/dev/(ubi|mtd))| (ubifs|squashfs) ' /proc/mounts; then
			die 'Flash filesystems must be offline in recovery'
		fi
		;;
	*) die 'Unexpected storage mode for this boot switch' ;;
esac
previous=$((3 - target))
for entry in '1 metadata1 static' '2 metadata2 static' '3 bootfs1 static' \
             '4 rootfs1 dynamic' '5 bootfs2 static' '6 rootfs2 dynamic' '16 owrt_data dynamic'; do
	set -- $entry
	[ -c "/dev/ubi0_$1" ] || die "Missing /dev/ubi0_$1"
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	case "$target:$1" in
		2:3|2:4) ;;
		*)
			expect "${ubi}_$1/upd_marker" 0
			expect "${ubi}_$1/corrupted" 0
			;;
	esac
done
for id in 1 2; do
	expect "${ubi}_$id/data_bytes" 1280
	[ "$(dd if="/dev/ubi0_$id" bs=1 skip=12 count=11 2>/dev/null)" = "COMMITTED=$previous" ] ||
		die "Both boot records must select slot $previous"
done
case "$work" in /tmp/cudy-recovery-boot-*) ;; *) die 'Invalid staging path' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Unsafe staging directory'
lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another flash operation is active'
trap 'rmdir "$lock"' EXIT

sha256sum -c "$work/images.sha256" >&2
case "$root2_bytes" in ''|*[!0-9]*) die 'Invalid slot 2 checkpoint rootfs size' ;; esac
[ "$root2_bytes" -gt 4 ] && [ "$root2_bytes" -le "$(cat "${ubi}_6/data_bytes")" ] &&
	[ "$(head -c "$root2_bytes" /dev/ubi0_6 | sha256sum | cut -d ' ' -f1)" = "$root2_sha" ] ||
	die 'The slot 2 rootfs does not match the checkpoint'
if [ "$target" = 1 ]; then
	case "$root_bytes" in ''|*[!0-9]*) die 'Invalid recovery SquashFS size' ;; esac
	[ "$root_bytes" -gt 4 ] && [ "$root_bytes" -le 126976 ] &&
		[ "$(head -c "$root_bytes" /dev/ubi0_4 | sha256sum | cut -d ' ' -f1)" = "$root_sha" ] ||
		die 'The recovery SquashFS has not been staged'
fi
(cd "$work" && sha256sum -c boot.sha256) >&2
for id in 1 2; do
	record="$work/metadata$id.bin"
	[ "$(wc -c < "$record")" -eq 1280 ] &&
		[ "$(dd if="$record" bs=1 skip=12 count=11 2>/dev/null)" = "COMMITTED=$target" ] ||
		die "Invalid staged boot record for metadata$id"
done
for id in 2 1; do
	record="$work/metadata$id.bin"
	ubiupdatevol "/dev/ubi0_$id" "$record"
	expect "${ubi}_$id/upd_marker" 0
	expect "${ubi}_$id/corrupted" 0
	[ "$(hash "/dev/ubi0_$id")" = "$(hash "$record")" ] || die "Readback mismatch for metadata$id"
done
sync
echo "RECOVERY_PILOT_BOOT_SLOT_$target"
