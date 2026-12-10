#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Stage the recovery boot experiment while retaining the installed slot 2.
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
bytes=$2
checksum=$3
root_bytes=$4
root_sha=$5
work=${6:-}
ubi=/sys/class/ubi/ubi0
leb=126976
die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }

[ "$(id -u)" = 0 ] || die 'Root required'
expect /tmp/sysinfo/board_name cudy,wr3600-v1
expect /etc/cudy-storage-mode private-overlay
[ ! -e /tmp/cudy-overlay-maintenance ] || die 'Boot the regular installed OpenWrt slot 2'
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
expect "$ubi/eraseblock_size" "$leb"
slot2=$(cat /sys/class/block/ubiblock0_6/dev)
awk -v slot2="$slot2" '$4 == "/" && ($5 == "/" || $5 == "/rom") {
	for (i = 7; i < NF; i++) {
		if ($i == "-" && $(i + 1) == "squashfs") {
			if ($3 == slot2) running = 1
			else wrong = 1
			break
		}
	}
} END { exit !(running && !wrong) }' /proc/self/mountinfo ||
	die 'The installed OpenWrt must be running from slot 2'
if grep -Eq '^(/dev/(ubi0_|ubiblock0_)(3|4)|ubi0:(bootfs1|rootfs1)) ' /proc/mounts ||
   [ -e /sys/class/block/ubiblock0_3 ] || [ -e /sys/class/block/ubiblock0_4 ]; then
	die 'Slot 1 volumes must be offline and have no block mapping'
fi

for entry in '1 metadata1 static' '2 metadata2 static' '3 bootfs1 static' \
             '4 rootfs1 dynamic' '5 bootfs2 static' '6 rootfs2 dynamic' '16 owrt_data dynamic'; do
	set -- $entry
	[ -c "/dev/ubi0_$1" ] || die "Missing /dev/ubi0_$1"
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	expect "${ubi}_$1/upd_marker" 0
	expect "${ubi}_$1/corrupted" 0
	expect "${ubi}_$1/usable_eb_size" "$leb"
done
[ ! -e "${ubi}_19" ] || die 'A maintenance reboot is already queued'
factory_volumes=0
for entry in '10 data' '11 defaults' '15 rootfs_data'; do
	set -- $entry
	if [ -e "${ubi}_$1" ]; then
		expect "${ubi}_$1/name" "$2"
		expect "${ubi}_$1/type" dynamic
		expect "${ubi}_$1/upd_marker" 0
		expect "${ubi}_$1/corrupted" 0
		factory_volumes=$((factory_volumes + 1))
	fi
done
case "$factory_volumes" in
	0) rootfs1=112 ;;
	3) rootfs1=176 ;;
	*) die 'Incomplete factory data volumes' ;;
esac
old_boot=$(cat "${ubi}_3/reserved_ebs")
old_root=$(cat "${ubi}_4/reserved_ebs")
if [ "$old_root" != 1 ]; then
	[ "$old_root" = "$rootfs1" ] && [ "$old_boot" = 28 ] ||
		die 'Unexpected slot 1 geometry before staging recovery'
fi
for id in 1 2; do
	[ "$(dd if="/dev/ubi0_$id" bs=1 skip=12 count=11 2>/dev/null)" = COMMITTED=2 ] ||
		die 'Both boot records must select slot 2'
done
for tool in ubiupdatevol ubirsvol; do
	command -v "$tool" >/dev/null || die "Missing $tool"
done

case "$bytes:$root_bytes" in :*|*:|*[!0-9:]*) die 'Invalid recovery payload size' ;; esac
[ "$root_bytes" -gt 4 ] && [ "$root_bytes" -le "$leb" ] ||
	die 'The recovery SquashFS must fit in one eraseblock'
target=$(((bytes + leb - 1) / leb))
if [ "$target" -lt "$old_boot" ]; then target=$old_boot; fi
free=$(cat "$ubi/avail_eraseblocks")
remaining=$((free + old_root - 1 + old_boot - target))
[ "$target" -gt 28 ] && [ "$remaining" -ge 2 ] ||
	die 'Insufficient space or unexpected bootfs1 size for the recovery pilot'
case "$action" in
	inspect)
		printf 'OpenWrt slot 2 verified. Recovery bootfs1: %s LEB. Free after pilot: %s LEB.\n' "$target" "$remaining"
		if [ "$factory_volumes" -eq 3 ]; then echo 'Factory data volumes will be retained for this pilot.'; fi
		exit 0
		;;
	check|apply) ;;
	*) die 'Unknown recovery pilot action' ;;
esac
grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts || die 'Staging must be in RAM'
case "$work" in /tmp/cudy-recovery-trial-*) ;; *) die 'Invalid staging path' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Unsafe staging directory'
lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another flash operation is active'
trap 'rmdir "$lock"' EXIT

image="$work/recovery.itb"
root="$work/rootfs1.squashfs"
[ "$(wc -c < "$image")" -eq "$bytes" ] && [ "$(hash "$image")" = "$checksum" ] ||
	die 'Uploaded recovery FIT failed verification'
[ "$(wc -c < "$root")" -eq "$root_bytes" ] && [ "$(hash "$root")" = "$root_sha" ] &&
	[ "$(head -c 4 "$root")" = hsqs ] || die 'Uploaded recovery SquashFS failed verification'
sha256sum -c "$work/original.sha256" >&2
echo SLOT1_RECOVERY_PREFLIGHT_PASSED
[ "$action" = apply ] || exit 0

# The SDK validates rootfs1 before starting the FIT's RAM filesystem.
if [ "$old_root" != 1 ]; then ubirsvol /dev/ubi0 -n 4 -S 1; fi
ubiupdatevol /dev/ubi0_4 "$root"
expect "${ubi}_4/reserved_ebs" 1
expect "${ubi}_4/upd_marker" 0
expect "${ubi}_4/corrupted" 0
[ "$(head -c "$root_bytes" /dev/ubi0_4 | sha256sum | cut -d ' ' -f1)" = "$root_sha" ] ||
	die 'Recovery SquashFS readback failed'
if [ "$old_boot" != "$target" ]; then ubirsvol /dev/ubi0 -n 3 -S "$target"; fi
ubiupdatevol /dev/ubi0_3 "$image"
expect "${ubi}_3/reserved_ebs" "$target"
expect "${ubi}_3/data_bytes" "$bytes"
expect "${ubi}_3/upd_marker" 0
expect "${ubi}_3/corrupted" 0
[ "$(hash /dev/ubi0_3)" = "$checksum" ] || die 'Recovery FIT readback failed'
sync
awk '$2 ~ /\/ubi0_[1256]$/ {print}' "$work/original.sha256" | sha256sum -c - >&2
echo SLOT1_RECOVERY_STAGED
