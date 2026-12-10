#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
mode=$2
boot_hash=$3
boot_bytes=$4
root_hash=$5
root_bytes=$6
device_hash=$7
work=$8
from_keep_factory=${9:-0}
factory_boot_lebs=${10:-0} factory_root_lebs=${11:-0}
ubi=/sys/class/ubi/ubi0
leb=126976
die() { echo "STOP: $*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }
prefix_hash() { head -c "$2" "$1" | sha256sum | cut -d ' ' -f1; }
volume() {
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	expect "${ubi}_$1/usable_eb_size" "$leb"
	[ -c "/dev/ubi0_$1" ] || die "Missing $2"
}
healthy() {
	expect "${ubi}_$1/upd_marker" 0
	expect "${ubi}_$1/corrupted" 0
}
matches() {
	[ "$(prefix_hash "/dev/ubi0_$1" "$2")" = "$3" ] || die "Readback failed for volume $1"
	healthy "$1"
}
capacity() {
	[ "$(cat "${ubi}_$1/reserved_ebs")" -ge "$((($2 + leb - 1) / leb))" ] ||
		die "Image exceeds capacity of volume $1"
}
write_image() {
	capacity "$1" "$3"
	if [ "$(cat "${ubi}_$1/upd_marker")" = 0 ] &&
	   [ "$(cat "${ubi}_$1/corrupted")" = 0 ] &&
	   { [ "$(cat "${ubi}_$1/type")" = dynamic ] ||
	     [ "$(cat "${ubi}_$1/data_bytes")" = "$3" ]; } &&
	   [ "$(prefix_hash "/dev/ubi0_$1" "$3")" = "$4" ]; then
		return
	fi
	ubiupdatevol "/dev/ubi0_$1" "$2"
	matches "$1" "$3" "$4"
}
check_slot2() {
	matches 5 "$boot_bytes" "$boot_hash"
	expect "${ubi}_5/data_bytes" "$boot_bytes"
	matches 6 "$root_bytes" "$root_hash"
}
check_device() {
	[ "$device_hash" != - ] || return 0
	volume 17 cudy_device static
	healthy 17
	[ "$(hash /dev/ubi0_17)" = "$device_hash" ] || die 'Factory device data mismatch'
}
check_backup() {
	( cd / && sha256sum -c "$1" >/dev/null ) || die 'Factory backup does not match the live device'
}

check_named_factory_backup() {
	local sums=$1 name expected path device actual
	for name in loader bdinfo bootfs1 rootfs1 uboot1 uboot2; do
		expected=$(awk -v name="$name" '$2 == name {print $1}' "$sums")
		[ "${#expected}" -eq 64 ] || die "Missing or ambiguous backup checksum for $name"
		device=
		for path in /sys/class/mtd/mtd[0-9]*; do
			case "$path" in *ro) continue ;; esac
			[ -r "$path/name" ] && [ "$(cat "$path/name")" = "$name" ] || continue
			[ -z "$device" ] || die "Ambiguous live factory partition $name"
			device="/dev/${path##*/}ro"
		done
		[ -n "$device" ] && [ -c "$device" ] || die "Missing read-only factory partition $name"
		actual=$(sha256sum "$device") || die "Could not read factory partition $name"
		[ "${actual%% *}" = "$expected" ] || die "Factory partition $name does not match the backup"
	done
}

check_overlay() {
	volume 16 owrt_data dynamic
	healthy 16
	[ ! -e /sys/class/block/ubiblock0_16 ] &&
		! grep -Eq '^(/dev/(ubi0_16|ubiblock0_16)|ubi0_16|ubi0:(16|owrt_data)) ' /proc/mounts ||
		die 'OpenWrt overlay must be offline'
}

provision_reset_access() {
	[ "$(wc -c < "$work/owner.pub")" -eq 81 ] &&
		grep -Eq '^ssh-ed25519 [A-Za-z0-9+/]{68}$' "$work/owner.pub" || die 'Invalid OpenWrt SSH key'
	command -v dropbearkey >/dev/null || die 'Missing stock dropbearkey'
	if [ ! -e "${ubi}_18" ]; then
		ubimkvol /dev/ubi0 -n 18 -N cudy_access -S 1 -t static
	fi
	volume 18 cudy_access static
	healthy 18
	if [ "$(cat "${ubi}_18/data_bytes")" -eq 0 ]; then
		dropbearkey -t ed25519 -f "$work/host.key" >/dev/null 2>&1 || die 'Could not generate an OpenWrt host key'
		cat "$work/owner.pub" "$work/host.key" > "$work/access.bin"
		write_image 18 "$work/access.bin" "$(wc -c < "$work/access.bin")" "$(hash "$work/access.bin")"
	fi
	[ "$(cat "${ubi}_18/data_bytes")" -gt 81 ] && [ "$(cat "${ubi}_18/data_bytes")" -lt 4096 ] ||
		die 'Invalid existing OpenWrt SSH handoff'
	[ "$(head -c 81 /dev/ubi0_18 | sha256sum | cut -d ' ' -f1)" = "$(hash "$work/owner.pub")" ] ||
		die 'An SSH handoff already exists for a different key'
	tail -c +82 /dev/ubi0_18 > "$work/host.key"
	fingerprint=$(dropbearkey -y -f "$work/host.key" | grep '^Fingerprint:') || die 'Invalid OpenWrt host key'
	printf 'New OpenWrt SSH host %s\n' "$fingerprint"
}

check_conversion_boot() {
	local slot2_dev
	expect /tmp/sysinfo/board_name cudy,wr3600-v1
	case "$(cat /etc/cudy-storage-mode)" in
	ubi-maintenance-ram)
		grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline || die 'Maintenance RAM boot required'
		;;
	private-overlay)
		# The kernel can report an alias for the mounted root or use a different root= spelling.
		slot2_dev=$(cat /sys/class/block/ubiblock0_6/dev 2>/dev/null) ||
			die 'Slot 2 block device is unavailable'
		awk -v dev="$slot2_dev" 'dev != "" && $3 == dev && $4 == "/" && ($5 == "/rom" || $5 == "/") {
			for (i = 7; i < NF; i++) {
				if ($i == "-") {
					if ($(i + 1) == "squashfs") found = 1
					break
				}
			}
		} END { exit !found }' /proc/self/mountinfo ||
			die "Boot the installed OpenWrt image from slot 2 (expected SquashFS device $slot2_dev at /rom or /)"
		[ -f /rom/etc/cudy-public-release ] || die 'Public OpenWrt image required'
		;;
	*) die 'Boot public OpenWrt slot 2 or storage maintenance RAM' ;;
	esac
	if grep -Eq '^(/dev/(ubi0_|ubiblock0_)(3|4|10|11|15)|ubi0?(:|_)(3|4|10|11|15|bootfs1|rootfs1|data|defaults|rootfs_data)) ' /proc/mounts; then
		die 'The factory volumes must be unmounted'
	fi
	for index in 3 4 10 11 15; do
		[ ! -e "/sys/class/block/ubiblock0_$index" ] ||
			die "Remove the factory block mapping for volume $index"
	done
}

check_live_keep_factory() {
	expect /etc/cudy-storage-mode private-overlay
	volume 16 owrt_data dynamic
	healthy 16
	awk '$2 == "/overlay" && $3 == "ubifs" &&
	     ($1 == "/dev/ubi0_16" || $1 == "ubi0:owrt_data" || $1 == "ubi0:16" || $1 == "ubi0_16") {
	         found = 1
	     } END { exit !found }' /proc/mounts || die 'Expected the running Keep Factory overlay'
	for index in 1 2; do
		volume "$index" "metadata$index" static
		healthy "$index"
		[ "$(dd if="/dev/ubi0_$index" bs=1 skip=12 count=11 2>/dev/null)" = 'COMMITTED=2' ] ||
			die 'Commit slot 2 before replacing stock. A trial boot is insufficient.'
	done
}

verify_factory_volume() {
	local id=$1 expected
	expected=$(awk -v dev="/dev/ubi0_$id" '$2 == dev {print $1}' "$work/offline.sha256")
	[ -n "$expected" ] && [ "$(hash "/dev/ubi0_$id")" = "$expected" ] ||
		die "Factory volume $id changed since backup"
}

remove_openwrt_volumes() {
	for index in 18 17 16; do
		[ ! -e "${ubi}_$index" ] || ubirmvol /dev/ubi0 -n "$index"
	done
}

[ "$(id -u)" -eq 0 ] || die 'Root required'
expect /sys/class/mtd/mtd0/size 134217728
expect /sys/class/mtd/mtd0/erasesize 131072
expect /sys/class/mtd/mtd2/name bdinfo
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/eraseblock_size" "$leb"
expect "$ubi/ro_mode" 0
volume 5 bootfs2 static
volume 6 rootfs2 dynamic

if [ "$action" = boot-stock-slot1 ]; then
	[ "$mode" = keep-factory ] || die 'Expected factory firmware'
	expect /proc/sys/kernel/osrelease 4.19.294
	grep -Eq '(^| )root=/dev/ubiblock0_6( |$)' /proc/cmdline || die 'Boot factory slot 2 first'
	[ "$(nvram kget boardrev)" = 0x1104 ] || die 'Expected WR3600 R77 factory board identity'
	state=$(bcm_bootstate 2>&1)
	printf '%s\n' "$state" | grep -q 'Booted Partition: Second' || die 'Expected factory slot 2'
	printf '%s\n' "$state" | grep -Eq 'committed 2([[:space:]]|$)' || die 'Expected factory slot 2 committed'
	for pair in '3 bootfs1 static' '4 rootfs1 dynamic' '10 data dynamic' '11 defaults dynamic' '15 rootfs_data dynamic'; do
		set -- $pair
		volume "$@"
		healthy "$1"
	done
	for index in 16 17 18 19; do
		[ ! -e "${ubi}_$index" ] || die 'Expected the original factory UBI layout'
	done
	lock=/tmp/cudy-public-install.lock
	mkdir "$lock" || die 'Another flash operation is active'
	trap 'rmdir "$lock"' EXIT
	check_named_factory_backup "$work/factory.sha256"
	bcm_bootstate +1
	bcm_bootstate 2>&1 | grep -Eq 'committed 1([[:space:]]|$)' || die 'Factory slot 1 commit could not be verified'
	sync
	echo FACTORY_SLOT1_COMMITTED
	exit 0
fi

if [ "$action" = convert ] || [ "$action" = capture ]; then
	[ "$mode" = openwrt-ab ] || die 'Conversion is for OpenWrt A/B'
	check_conversion_boot
	if [ "$from_keep_factory" = 1 ]; then check_live_keep_factory; fi
else
	expect /proc/sys/kernel/osrelease 4.19.294
	grep -Eq '(^| )root=/dev/ubiblock0_4( |$)' /proc/cmdline || die 'Boot original factory slot 1'
	state=$(bcm_bootstate 2>&1)
	printf '%s\n' "$state" | grep -q 'Booted Partition: First' || die 'Expected factory slot 1'
	if [ "$action" != commit ]; then
		printf '%s\n' "$state" | grep -q 'committed 1 ' || die 'Expected factory slot 1 committed'
	fi
	if grep -Eq '^(/dev/(ubi0_(5|6)|ubiblock0_(5|6))|ubi0:(bootfs2|rootfs2)) ' /proc/mounts ||
	   [ -e /sys/class/block/ubiblock0_5 ] || [ -e /sys/class/block/ubiblock0_6 ]; then
		die 'Slot 2 must be offline'
	fi
fi

case "$action" in
preflight)
	volume 3 bootfs1 static
	volume 4 rootfs1 dynamic
	[ "$(nvram kget boardrev)" = 0x1104 ] ||
		die 'Expected WR3600 R77 factory board identity'
	capacity 5 "$boot_bytes"
	capacity 6 "$root_bytes"
	if [ -e "${ubi}_16" ]; then
		[ "$mode" = keep-factory ] || die 'A/B requires the original factory layout'
		volume 16 owrt_data dynamic
	fi
	exit 0
	;;
check-overlay)
	[ "$mode" = keep-factory ] || die 'Overlay reset requires Keep Factory'
	check_overlay
	exit 0
	;;
capture)
	check_slot2
	check_device
	for pair in '3 bootfs1 static' '4 rootfs1 dynamic' '10 data dynamic' \
	            '11 defaults dynamic' '15 rootfs_data dynamic'; do
		set -- $pair
		volume "$@"
		healthy "$1"
	done
	if [ "$from_keep_factory" = 1 ]; then sha256sum /dev/ubi0_1 /dev/ubi0_2; fi
	exit 0
	;;
esac

grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts || die 'Staging must be in RAM'
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Unsafe staging directory'
lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another install is running'
trap 'rmdir "$lock"' EXIT

case "$action" in
stage|update)
	check_backup "$work/factory.sha256"
	[ "$(hash "$work/boot.itb")" = "$boot_hash" ] &&
		[ "$(hash "$work/root.sq")" = "$root_hash" ] || die 'Upload hash mismatch'
	[ "$root_bytes" -le "$((112 * leb))" ] || die 'Rootfs too large'
	capacity 5 "$boot_bytes"
	capacity 6 "$root_bytes"
	if [ "$action" = update ]; then
		[ "$mode" = keep-factory ] || die 'Update requires Keep Factory'
		check_overlay
	fi
	if [ -f "$work/overlay.sha256" ]; then
		[ "$action" = update ] || die 'Overlay reset requires an update'
		grep -Eq '^[0-9a-f]{64}  /dev/ubi0_16$' "$work/overlay.sha256" &&
			[ "$(wc -l < "$work/overlay.sha256")" -eq 1 ] || die 'Invalid overlay backup checksum'
		( cd / && sha256sum -c "$work/overlay.sha256" >/dev/null ) || die 'Overlay changed after backup'
	fi
	if [ "$action" = stage ] && [ "$mode" = keep-factory ]; then
		[ ! -e "${ubi}_16" ] || { [ -f "$work/owner.pub" ] && [ -e "${ubi}_18" ]; } ||
			die 'Existing OpenWrt overlay: use the stock-side update'
	fi
	if [ "$action" = stage ] || [ -f "$work/overlay.sha256" ]; then
		[ ! -e "${ubi}_18" ] || [ -f "$work/owner.pub" ] ||
			die 'An SSH key handoff is already pending'
	fi
	if [ -f "$work/owner.pub" ]; then
		[ "$mode" = keep-factory ] || die 'SSH key provisioning requires Keep Factory'
		command -v dropbearkey >/dev/null || die 'Missing stock dropbearkey'
	fi
	if [ -e "${ubi}_16" ]; then
		[ "$mode" = keep-factory ] || die 'A/B trial requires an empty OpenWrt overlay'
		volume 16 owrt_data dynamic
		healthy 16
	fi
	if [ "$device_hash" != - ]; then
		[ "$(hash "$work/device.bin")" = "$device_hash" ] || die 'Device data upload hash mismatch'
		if [ ! -e "${ubi}_17" ]; then
			ubimkvol /dev/ubi0 -n 17 -N cudy_device -S 1 -t static
		fi
		volume 17 cudy_device static
		if [ "$(hash /dev/ubi0_17)" != "$device_hash" ]; then
			[ "$(cat "${ubi}_17/data_bytes")" = 0 ] || die 'Another device data bundle is present'
			ubiupdatevol /dev/ubi0_17 "$work/device.bin"
		fi
		check_device
	fi
	write_image 6 "$work/root.sq" "$root_bytes" "$root_hash"
	write_image 5 "$work/boot.itb" "$boot_bytes" "$boot_hash"
	if [ "$(cat "${ubi}_6/reserved_ebs")" -gt 112 ]; then
		ubirsvol /dev/ubi0 -n 6 -S 112
	fi
	check_slot2
	if [ "$action" = stage ] && [ -f "$work/owner.pub" ]; then
		provision_reset_access
	fi
	if [ -f "$work/overlay.sha256" ]; then
		check_overlay
		if [ -f "$work/owner.pub" ]; then
			provision_reset_access
		fi
		ubiupdatevol -t /dev/ubi0_16
		healthy 16
		echo 'OpenWrt overlay reset'
	fi
	if [ "$mode" = keep-factory ] && [ ! -e "${ubi}_16" ]; then
		free=$(cat "$ubi/avail_eraseblocks")
		[ "$free" -ge 72 ] || die 'Insufficient space for the OpenWrt overlay'
		ubimkvol /dev/ubi0 -n 16 -N owrt_data -S "$((free - 8))" -t dynamic
	fi
	sync
	check_backup "$work/factory.sha256"
	echo SLOT2_VERIFIED
	;;
trial)
	check_backup "$work/factory.sha256"
	check_slot2
	check_device
	bcm_bootstate 8
	bcm_bootstate 2>&1 | grep -q 'committed 1 ' || die 'Factory default changed'
	echo 'Trial requested. Reboot normally and verify the OpenWrt release over wired LAN.'
	;;
commit)
	check_backup "$work/factory.sha256"
	check_slot2
	check_device
	if ! printf '%s\n' "$state" | grep -q 'committed 2 '; then
		printf '%s\n' "$state" | grep -q 'committed 1 ' || die 'Unknown boot default'
		bcm_bootstate +2
	fi
	bcm_bootstate 2>&1 | grep -q 'committed 2 ' || die 'Slot 2 commit could not be verified'
	sync
	echo SLOT2_COMMITTED
	;;
restore|restore-check)
	[ "$mode" = keep-factory ] || die 'Restore requires factory slot 1'
	[ "$(nvram kget boardrev)" = 0x1104 ] || die 'Expected WR3600 R77 factory board identity'
	check_named_factory_backup "$work/factory.sha256"
	for pair in '10 data' '11 defaults' '15 rootfs_data'; do
		set -- $pair
		volume "$@" dynamic
		healthy "$1"
	done
	for path in "${ubi}_"*; do
		case "${path##*_}" in
		1|2|3|4|5|6|7|8|10|11|15|16|17|18) ;;
		*) die 'Unexpected UBI volume layout' ;;
		esac
	done
	[ "$(cat "${ubi}_5/reserved_ebs")" = "$factory_boot_lebs" ] || die 'Original bootfs2 capacity differs'
	capacity 5 "$boot_bytes"
	root_lebs=$(cat "${ubi}_6/reserved_ebs")
	[ "$root_lebs" -le "$factory_root_lebs" ] && [ "$root_bytes" -eq "$((factory_root_lebs * leb))" ] ||
		die 'Original rootfs2 capacity differs'
	free=$(cat "$ubi/avail_eraseblocks")
	reclaimable=$free
	if grep -Eq '^(/dev/(ubi0_|ubiblock0_)(16|17|18)|ubi0?(:|_)(16|17|18|owrt_data|cudy_device|cudy_access)) ' /proc/mounts; then
		die 'The OpenWrt volumes must be offline'
	fi
	for pair in '16 owrt_data dynamic' '17 cudy_device static' '18 cudy_access static'; do
		set -- $pair
		[ -e "${ubi}_$1" ] || continue
		volume "$@"
		[ ! -e "/sys/class/block/ubiblock0_$1" ] || die "Remove the block mapping for $2"
		reclaimable=$((reclaimable + $(cat "${ubi}_$1/reserved_ebs")))
	done
	needed=$((factory_root_lebs - root_lebs))
	[ "$reclaimable" -ge "$needed" ] || die 'Factory rootfs2 will not fit after removing OpenWrt'
	if [ "$action" = restore-check ]; then
		echo STOCK_RESTORE_PREFLIGHT_PASSED
		exit 0
	fi
	[ "$(wc -c < "$work/boot.itb")" -eq "$boot_bytes" ] && [ "$(hash "$work/boot.itb")" = "$boot_hash" ] &&
		[ "$(wc -c < "$work/root.sq")" -eq "$root_bytes" ] && [ "$(hash "$work/root.sq")" = "$root_hash" ] ||
		die 'Uploaded factory image differs from the verified backup'
	for tool in ubiupdatevol ubirsvol ubirmvol; do
		command -v "$tool" >/dev/null || die "Missing $tool"
	done
	if [ "$free" -lt "$needed" ]; then remove_openwrt_volumes; fi
	if [ "$needed" -gt 0 ]; then ubirsvol /dev/ubi0 -n 6 -S "$factory_root_lebs"; fi
	expect "${ubi}_6/reserved_ebs" "$factory_root_lebs"
	write_image 6 "$work/root.sq" "$root_bytes" "$root_hash"
	write_image 5 "$work/boot.itb" "$boot_bytes" "$boot_hash"
	check_slot2
	remove_openwrt_volumes
	for index in 16 17 18; do
		[ ! -e "${ubi}_$index" ] || die "OpenWrt volume $index still exists"
	done
	printf '%s\n' "$(bcm_bootstate 2>&1)" | grep -q 'committed 1 ' || die 'Stock is not the committed boot slot'
	sync
	echo STOCK_RESTORE_VERIFIED
	;;
convert)
	check_slot2
	check_device
	if [ -c /dev/ubi0_2 ]; then
		grep -q '  /dev/ubi0_2$' "$work/committed.sha256" ||
			die 'Saved slot 2 commit record is missing metadata2'
	fi
	check_backup "$work/committed.sha256"
	bdinfo_hash=$(awk '$2 == "/dev/mtd2ro" {print $1}' "$work/factory.sha256")
	[ -n "$bdinfo_hash" ] && [ "$(hash /dev/mtd2ro)" = "$bdinfo_hash" ] ||
		die 'This router does not match the saved factory bdinfo'
	[ "$(hash "$work/boot.itb")" = "$boot_hash" ] &&
		[ "$(hash "$work/root.sq")" = "$root_hash" ] || die 'Upload hash mismatch'
	volume 3 bootfs1 static
	volume 4 rootfs1 dynamic
	capacity 3 "$boot_bytes"
	capacity 4 "$root_bytes"
	if [ "$from_keep_factory" = 1 ]; then
		# A verified factory backup also allows retrying a partially written slot 1.
		for id in 3 4; do
			case "$id" in
			3) bytes=$boot_bytes; checksum=$boot_hash ;;
			4) bytes=$root_bytes; checksum=$root_hash ;;
			esac
			if [ "$(cat "${ubi}_$id/upd_marker"):$(cat "${ubi}_$id/corrupted")" = 0:0 ] &&
			   [ "$(prefix_hash "/dev/ubi0_$id" "$bytes")" != "$checksum" ]; then
				verify_factory_volume "$id"
			fi
		done
	elif [ ! -e "${ubi}_16" ]; then
		free=$(cat "$ubi/avail_eraseblocks")
		slot1_lebs=$(cat "${ubi}_4/reserved_ebs")
		if [ "$slot1_lebs" -gt 112 ]; then
			free=$((free + slot1_lebs - 112))
		fi
		for pair in '10 data' '11 defaults' '15 rootfs_data'; do
			set -- $pair
			[ -e "${ubi}_$1" ] || continue
			volume "$1" "$2" dynamic
			healthy "$1"
			verify_factory_volume "$1"
			free=$((free + $(cat "${ubi}_$1/reserved_ebs")))
		done
		[ "$free" -ge 600 ] || die 'A/B overlay capacity unexpectedly small'
	else
		volume 16 owrt_data dynamic
		healthy 16
		[ "$(cat "${ubi}_16/reserved_ebs")" -ge 592 ] || die 'Unexpected existing OpenWrt overlay'
		for index in 10 11 15; do
			[ ! -e "${ubi}_$index" ] || die 'Existing overlay does not match completed A/B layout'
		done
	fi
	if [ "$from_keep_factory" = 1 ]; then
		for pair in '10 data' '11 defaults' '15 rootfs_data'; do
			set -- $pair
			[ -e "${ubi}_$1" ] || continue
			volume "$@" dynamic
			healthy "$1"
			verify_factory_volume "$1"
		done
	fi
	write_image 4 "$work/root.sq" "$root_bytes" "$root_hash"
	write_image 3 "$work/boot.itb" "$boot_bytes" "$boot_hash"
	[ "$(cat "${ubi}_3/data_bytes")" = "$boot_bytes" ] || die 'Wrong slot 1 bootfs size'
	if [ "$(cat "${ubi}_4/reserved_ebs")" -gt 112 ]; then
		ubirsvol /dev/ubi0 -n 4 -S 112
	fi
	matches 4 "$root_bytes" "$root_hash"
	check_slot2
	for index in 10 11 15; do
		[ ! -e "${ubi}_$index" ] || ubirmvol /dev/ubi0 -n "$index"
	done
	if [ "$from_keep_factory" = 1 ]; then
		check_live_keep_factory
	elif [ ! -e "${ubi}_16" ]; then
		free=$(cat "$ubi/avail_eraseblocks")
		ubimkvol /dev/ubi0 -n 16 -N owrt_data -S "$((free - 8))" -t dynamic
	fi
	sync
	check_backup "$work/committed.sha256"
	echo AB_LAYOUT_VERIFIED
if [ "$from_keep_factory" = 1 ]; then
	echo 'The freed flash is available for OpenWrt overlay expansion.'
fi
	;;
*) die 'Unknown installer action' ;;
esac
