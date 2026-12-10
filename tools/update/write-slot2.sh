#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f 1; }
prefix_hash() { head -c "$2" "$1" | sha256sum | cut -d ' ' -f 1; }

[ "$#" = 4 ] || die 'Expected mode, rootfs hash, bootfs hash and required installed bootfs hash'
mode=$1
root_sha=$2
boot_sha=$3
required_boot_sha=$4
case "$mode" in check|apply|check-and-apply) ;; *) die 'Unknown update mode' ;; esac

work=${0%/*}
lock=/tmp/wr3600-update.lock
root=$work/rootfs.squashfs
boot=$work/bootfs.itb
ubi=/sys/class/ubi/ubi0
locked=0

[ "$(id -u)" = 0 ] || die 'Root required'
expect /etc/cudy-storage-mode ubi-maintenance-ram
expect /tmp/sysinfo/board_name cudy,wr3600-v1
grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline ||
	awk '$2 == "/" && $3 ~ /^(rootfs|ramfs|tmpfs)$/ { ok=1 } END { exit !ok }' /proc/mounts ||
	die 'Maintenance RAM boot required'
grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts || die 'Staging must be in RAM'
case "$work" in
	/tmp/wr3600-update.*) ;;
	/tmp/cudy-slot2-update-*) lock=/tmp/cudy-public-install.lock ;;
	*) die 'Invalid stage path' ;;
esac
[ "${work%/*}" = /tmp ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Expected root-owned, mode 700 staging'

cleanup() {
	if [ "$locked" = 1 ]; then rmdir "$lock"; fi
    if [ "$mode" = check ]; then return; fi
	rm -f "$root" "$boot" "$work/write-slot2.sh"
	rmdir "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir "$lock" || die 'Another slot-2 update is running'
locked=1

command -v ubiupdatevol >/dev/null || die 'Missing ubiupdatevol'
mtd=$(cat "$ubi/mtd_num")
expect "/sys/class/mtd/mtd$mtd/name" image
expect "$ubi/ro_mode" 0
if grep -Eq '^(ubi|/dev/(ubi|mtd))' /proc/mounts || ls /sys/class/block/ubiblock* >/dev/null 2>&1; then
	die 'Flash filesystems and UBI block mappings must be offline'
fi

volume_flags() {
	printf '%s:%s\n' "$(cat "${ubi}_$1/upd_marker")" "$(cat "${ubi}_$1/corrupted")"
}

verify_volume() {
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	[ -c "/dev/ubi0_$1" ] || die "Missing UBI device for $2"
}

verify_image() {
	[ -f "$2" ] && [ ! -L "$2" ] || die "Missing staged image: $2"
	[ "$(hash "$2")" = "$3" ] || die "Upload checksum mismatch: $2"
	bytes=$(wc -c < "$2")
	volume="${ubi}_$1"
	capacity=$(( $(cat "$volume/reserved_ebs") * $(cat "$volume/usable_eb_size") ))
	[ "$bytes" -gt 0 ] && [ "$bytes" -le "$capacity" ] || die "Image does not fit $(cat "$volume/name")"
	printf '%s\n' "$bytes"
}

matches_volume() {
	[ "$(volume_flags "$1")" = 0:0 ] || return 1
	if [ "$1" = 5 ] && [ "$(cat "${ubi}_5/data_bytes")" != "$2" ]; then return 1; fi
	[ "$(prefix_hash "/dev/ubi0_$1" "$2")" = "$3" ]
}

update_volume() {
	name=$(cat "${ubi}_$1/name")
	if matches_volume "$1" "$3" "$4"; then
		printf '%s already matches the update.\n' "$name"
		return
	fi
	printf 'Writing %s. Keep the router powered.\n' "$name"
	ubiupdatevol "/dev/ubi0_$1" "$2"
	matches_volume "$1" "$3" "$4" || die "$name readback failed"
	printf '%s readback verified.\n' "$name"
}

verify_volume 5 bootfs2 static
verify_volume 6 rootfs2 dynamic
root_bytes=$(verify_image 6 "$root" "$root_sha")
if [ "$boot_sha" = - ]; then
	[ "$(volume_flags 5)" = 0:0 ] && [ "$(hash /dev/ubi0_5)" = "$required_boot_sha" ] ||
		die 'The installed bootfs2 is incompatible with this rootfs-only update'
else
	boot_bytes=$(verify_image 5 "$boot" "$boot_sha")
fi

if [ "$mode" = check ]; then
	echo WR3600_SLOT2_PREFLIGHT_PASSED
	exit 0
fi

if [ "$mode" = check-and-apply ]; then
	printf 'WR3600 maintenance on mtd%s. Slot 2 before update (update marker:corrupted)\n' "$mtd"
	printf 'bootfs2 %s, rootfs2 %s\n' "$(volume_flags 5)" "$(volume_flags 6)"
	printf 'Bundle and slot checks passed.\n'
fi

update_volume 6 "$root" "$root_bytes" "$root_sha"
if [ "$boot_sha" != - ]; then update_volume 5 "$boot" "$boot_bytes" "$boot_sha"; fi
sync
printf 'WR3600_SLOT2_UPDATE_COMPLETE\n'
