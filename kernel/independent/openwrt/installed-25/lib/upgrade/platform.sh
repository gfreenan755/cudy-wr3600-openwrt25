#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only

RAMFS_COPY_BIN="sha256sum head mktemp"
RAMFS_COPY_DATA="/etc/cudy-storage-mode /usr/share/cudy/meta-committed1.bin /usr/share/cudy/meta-committed2.bin"

cudy_error() {
	echo "Cudy upgrade: $*" >&2
	return 1
}

cudy_running_slot() {
	local slot1 slot2
	slot1=$(cat /sys/class/block/ubiblock0_4/dev 2>/dev/null) || slot1=
	slot2=$(cat /sys/class/block/ubiblock0_6/dev 2>/dev/null) || slot2=
	# Mount sources may be aliases such as /dev/root; the device number identifies the volume.
	awk -v slot1="$slot1" -v slot2="$slot2" '$4 == "/" && ($5 == "/" || $5 == "/rom") {
		for (i = 7; i < NF; i++) {
			if ($i != "-") continue
			if ($(i + 1) != "squashfs") break
			if (slot1 != "" && $3 == slot1) hit1 = 1
			else if (slot2 != "" && $3 == slot2) hit2 = 1
			else unknown = 1
			break
		}
	} END {
		if (unknown || hit1 == hit2) exit 1
		print hit1 ? 1 : 2
	}' /proc/self/mountinfo ||
		cudy_error 'Cannot identify the running slot from the mounted SquashFS'
}

cudy_volume() {
	local volume=/sys/class/ubi/ubi0_$1
	[ -c "/dev/ubi0_$1" ] && [ "$(cat "$volume/name")" = "$2" ] &&
		[ "$(cat "$volume/type")" = "$3" ] ||
		cudy_error "Unexpected UBI volume $1 ($2)"
}

cudy_upgrade_layout() {
	local ubi=/sys/class/ubi/ubi0 mtd index rootfs1_lebs
	grep -qx 'cudy,wr3600-v1' /tmp/sysinfo/board_name &&
		grep -qx private-overlay /etc/cudy-storage-mode ||
		{ cudy_error 'Expected an installed R77 image'; return 1; }
	mtd=$(cat "$ubi/mtd_num") || return 1
	[ "$(cat "/sys/class/mtd/mtd$mtd/name")" = image ] &&
		[ "$(cat "$ubi/ro_mode")" = 0 ] ||
		{ cudy_error 'Expected writable image UBI'; return 1; }
	for index in 10 11 15; do
		[ ! -e "${ubi}_$index" ] ||
			{ cudy_error 'Keep factory layout: use the offline slot-2 maintenance updater'; return 1; }
	done
	rootfs1_lebs=$(cat "${ubi}_4/reserved_ebs") || return 1
	[ "$rootfs1_lebs" != 1 ] ||
		{ cudy_error 'Use recovery to update slot 2 on a slot 1 recovery layout'; return 1; }
	cudy_volume 1 metadata1 static && cudy_volume 2 metadata2 static &&
		cudy_volume 3 bootfs1 static && cudy_volume 4 rootfs1 dynamic &&
		cudy_volume 5 bootfs2 static && cudy_volume 6 rootfs2 dynamic &&
		cudy_volume 16 owrt_data dynamic
}

platform_check_image() {
	local entries
	[ "$#" = 1 ] && [ -f "$1" ] || return 1
	[ "${SAVE_CONFIG:-1}" = 1 ] ||
		{ cudy_error 'Keep settings is required for the shared OpenWrt overlay'; return 1; }
	cudy_upgrade_layout && cudy_running_slot >/dev/null || return 1
	entries=$(tar -tf "$1") || return 1
	[ "$(printf '%s\n' "$entries" | LC_ALL=C sort)" = "$(printf '%s\n' BOARD SHA256SUMS bootfs.itb rootfs.squashfs)" ] &&
		[ "$(tar -xOf "$1" BOARD)" = 'cudy,wr3600-v1 25.12' ] ||
		cudy_error 'Expected an OpenWrt 25.12 R77 sysupgrade archive'
}

platform_pre_upgrade() {
	cudy_running_slot > /tmp/cudy-upgrade-slot
}

cudy_image_fits() {
	local volume=/sys/class/ubi/ubi0_$1 bytes lebs leb
	bytes=$(wc -c < "$2") && lebs=$(cat "$volume/reserved_ebs") &&
		leb=$(cat "$volume/usable_eb_size") || return 1
	[ "$bytes" -gt 0 ] && [ "$bytes" -le "$((lebs * leb))" ] ||
		cudy_error "Payload does not fit volume $1"
}

cudy_write_volume() {
	local id=$1 image=$2 dev bytes expected
	dev=/dev/ubi0_$id
	bytes=$(wc -c < "$image") && expected=$(sha256sum "$image" | cut -d ' ' -f 1) || return 1
	ubiupdatevol "$dev" "$image" &&
		[ "$(cat "/sys/class/ubi/ubi0_$id/upd_marker")" = 0 ] &&
		[ "$(cat "/sys/class/ubi/ubi0_$id/corrupted")" = 0 ] &&
		[ "$(head -c "$bytes" "$dev" | sha256sum | cut -d ' ' -f 1)" = "$expected" ] ||
		cudy_error "Volume $id write or readback failed"
}

platform_do_upgrade() (
	local running next boot root work index part meta entries committed
	umask 077
	[ -n "$UPGRADE_BACKUP" ] && cudy_upgrade_layout || return 1
	running=$(cat /tmp/cudy-upgrade-slot) || return 1
	case "$running" in 1) next=2; boot=5; root=6 ;; 2) next=1; boot=3; root=4 ;; *) return 1 ;; esac
	# Require both boot records to agree with the mounted slot before replacing its fallback.
	for index in 1 2; do
		committed=$(dd if="/dev/ubi0_$index" bs=1 skip=12 count=11 2>/dev/null) || return 1
		[ "$committed" = "COMMITTED=$running" ] ||
			{ cudy_error 'Boot metadata does not identify the running slot as committed'; return 1; }
	done
	work=$(mktemp -d /tmp/cudy-sysupgrade.XXXXXX) || return 1
	trap 'rm -f "$work/bootfs.itb" "$work/rootfs.squashfs" "$work/SHA256SUMS"; rmdir "$work"' EXIT
	entries=$(tar -tf "$1") || return 1
	[ "$(printf '%s\n' "$entries" | LC_ALL=C sort)" = "$(printf '%s\n' BOARD SHA256SUMS bootfs.itb rootfs.squashfs)" ] &&
		[ "$(tar -xOf "$1" BOARD)" = 'cudy,wr3600-v1 25.12' ] || return 1
	for part in bootfs.itb rootfs.squashfs SHA256SUMS; do
		tar -xOf "$1" "$part" > "$work/$part" || return 1
	done
	[ "$(awk 'length($1) == 64 && $1 ~ /^[0-9a-f]+$/ {print $2}' "$work/SHA256SUMS" | LC_ALL=C sort)" = \
		"$(printf '%s\n' bootfs.itb rootfs.squashfs)" ] &&
		[ "$(wc -l < "$work/SHA256SUMS")" = 2 ] &&
		(cd "$work" && sha256sum -c SHA256SUMS) ||
		{ cudy_error 'Image checksum verification failed'; return 1; }
	meta=/usr/share/cudy/meta-committed$next.bin
	cudy_image_fits "$root" "$work/rootfs.squashfs" &&
		cudy_image_fits "$boot" "$work/bootfs.itb" &&
		cudy_image_fits 1 "$meta" && cudy_image_fits 2 "$meta" || return 1
	for index in "$boot" "$root"; do
		if grep -Eq "^(/dev/(ubi0_$index|ubiblock0_$index)|ubi0:$(cat "/sys/class/ubi/ubi0_$index/name")) " /proc/mounts; then
			cudy_error 'Destination volume is mounted'
			return 1
		fi
		if [ -e "/sys/class/block/ubiblock0_$index" ]; then
			ubiblock -r "/dev/ubi0_$index" || return 1
		fi
	done
	cudy_write_volume "$root" "$work/rootfs.squashfs" &&
		cudy_write_volume "$boot" "$work/bootfs.itb" || return 1
	sync
	# Commit only after both images have been read back. The previous slot stays intact.
	cudy_write_volume 1 "$meta" && cudy_write_volume 2 "$meta" || return 1
	sync
	echo "Cudy upgrade: verified and committed slot $next"
)

platform_copy_config() {
	# The same-version A/B slots share the existing private UBIFS overlay.
	return 0
}
