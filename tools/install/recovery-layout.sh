#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Finalize the Recovery + OpenWrt geometry from the RAM recovery in slot 1.
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
boot_sha=$2
root_sha=$3
root_bytes=$4
work=${5:-}
ubi=/sys/class/ubi/ubi0
leb=126976
die() { echo "STOP: $*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }
prefix_hash() { head -c "$2" "$1" | sha256sum | cut -d ' ' -f1; }

[ "$(id -u)" = 0 ] || die 'Root required'
expect /etc/cudy-storage-mode ubi-maintenance-ram
expect /tmp/sysinfo/board_name cudy,wr3600-v1
grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline ||
	awk '$2 == "/" && $3 ~ /^(rootfs|ramfs|tmpfs)$/ { ok=1 } END { exit !ok }' /proc/mounts ||
	die 'Boot recovery into RAM'
if grep -Eq '^(ubi[0-9_:]|/dev/(ubi|mtd))| (ubifs|squashfs) ' /proc/mounts; then
	die 'Flash filesystems must be offline'
fi
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
expect "$ubi/eraseblock_size" "$leb"
expect "${ubi}_4/reserved_ebs" 1
for id in 1 2; do
	[ "$(dd if="/dev/ubi0_$id" bs=1 skip=12 count=11 2>/dev/null)" = COMMITTED=1 ] ||
		die 'Both boot records must select recovery in slot 1'
done
for id in 3 4 5 6 16; do
	[ -c "/dev/ubi0_$id" ] || die "Missing /dev/ubi0_$id"
	# An interrupted slot-2 update can be repaired from recovery.
	case "$action:$id" in ready:5|ready:6) continue ;; esac
	expect "${ubi}_$id/upd_marker" 0
	expect "${ubi}_$id/corrupted" 0
done
expect "${ubi}_3/name" bootfs1
expect "${ubi}_4/name" rootfs1
expect "${ubi}_5/name" bootfs2
expect "${ubi}_6/name" rootfs2
expect "${ubi}_16/name" owrt_data
[ "$(hash /dev/ubi0_3)" = "$boot_sha" ] &&
	[ "$(prefix_hash /dev/ubi0_4 "$root_bytes")" = "$root_sha" ] ||
	die 'Slot 1 does not match the verified recovery pair'

old_boot=$(cat "${ubi}_3/reserved_ebs")
boot_target=$((($(cat "${ubi}_3/data_bytes") + leb - 1) / leb))
boot2=$(cat "${ubi}_5/reserved_ebs")
root2=$(cat "${ubi}_6/reserved_ebs")
old_overlay=$(cat "${ubi}_16/reserved_ebs")
[ "$old_boot" -ge "$boot_target" ] && [ "$boot_target" -gt 28 ] || die 'Unexpected recovery FIT size'
case "$boot2:$root2" in 28:112|37:112|28:129|37:129) ;; *) die 'Unexpected slot 2 geometry' ;; esac

factory=
available=$(cat "$ubi/avail_eraseblocks")
for pair in '10 data' '11 defaults' '15 rootfs_data'; do
	set -- $pair
	[ -e "${ubi}_$1" ] || continue
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" dynamic
	expect "${ubi}_$1/upd_marker" 0
	expect "${ubi}_$1/corrupted" 0
	available=$((available + $(cat "${ubi}_$1/reserved_ebs")))
	factory="$factory $1"
done
case "$action" in
	ready)
		[ -z "$factory" ] && [ "$boot2:$root2" = 37:129 ] &&
			[ "$available" -le 8 ] || die 'Finish the recovery storage layout first'
		# The SDK may map rootfs1 without mounting it. Release it for the RAM updater.
		if [ -e /sys/class/block/ubiblock0_4 ]; then ubiblock -r /dev/ubi0_4; fi
		;;
	inspect|check|apply)
		target_overlay=$((old_overlay + available + old_boot - boot_target - (37 - boot2) - (129 - root2) - 8))
		[ "$target_overlay" -ge "$old_overlay" ] || die 'Insufficient UBI space for the new layout'
		;;
	*) die 'Invalid recovery layout action' ;;
esac
if [ "$action" = ready ]; then echo RECOVERY_UPDATE_READY; exit 0; fi
if [ "$action" = inspect ]; then
	printf '%s %s %s%s\n' "$(hash /dev/mtd2ro)" "$old_overlay" "$target_overlay" "$factory"
	exit 0
fi
case "$work" in /tmp/cudy-recovery-layout-*) ;; *) die 'Invalid staging path' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Unsafe staging directory'
lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another flash operation is active'
trap 'rmdir "$lock"' EXIT

sha256sum -c "$work/original.sha256" >&2
for tool in ubirsvol ubirmvol ubiblock; do
	command -v "$tool" >/dev/null || die "Missing $tool"
done
echo RECOVERY_LAYOUT_PREFLIGHT_PASSED
[ "$action" = apply ] || exit 0

if [ -e /sys/class/block/ubiblock0_4 ]; then ubiblock -r /dev/ubi0_4; fi
for id in $factory; do ubirmvol /dev/ubi0 -n "$id"; done
if [ "$old_boot" -ne "$boot_target" ]; then ubirsvol /dev/ubi0 -n 3 -S "$boot_target"; fi
if [ "$boot2" -ne 37 ]; then ubirsvol /dev/ubi0 -n 5 -S 37; fi
if [ "$root2" -ne 129 ]; then ubirsvol /dev/ubi0 -n 6 -S 129; fi
expect "${ubi}_3/reserved_ebs" "$boot_target"
expect "${ubi}_5/reserved_ebs" 37
expect "${ubi}_6/reserved_ebs" 129
previous_root_sha=$(awk '$2 == "/dev/ubi0_6" { print $1 }' "$work/original.sha256")
[ "$(prefix_hash /dev/ubi0_6 "$((root2 * leb))")" = "$previous_root_sha" ] ||
	die 'The slot 2 rootfs changed while resizing'
awk '$2 ~ /\/ubi0_(1|2|3|4|5|16)$/ { print }' "$work/original.sha256" | sha256sum -c - >&2
sync
echo RECOVERY_SLOT_VOLUMES_EXPANDED
