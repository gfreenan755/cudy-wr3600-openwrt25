#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Migrate the A/B overlay in storage maintenance RAM.
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
work=${2:-}
backup_sha=${3:-}
backup_lebs=${4:-}
backup_board=${5:-}
tar_sha=${6:-}
ubi=/sys/class/ubi/ubi0
volume=${ubi}_16
device=/dev/ubi0_16
reserve=8

die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
hash() { sha256sum "$1" | cut -d ' ' -f 1; }
report() { printf '%s\n' "$*" >&2; }

[ "$(id -u)" = 0 ] || die 'Root required'
expect /tmp/sysinfo/board_name cudy,wr3600-v1
mode=$(cat /etc/cudy-storage-mode)
case "$mode" in
	ubi-maintenance-ram)
		grep -Eq '(^| )rdinit=/init( |$)' /proc/cmdline ||
			awk '$2 == "/" && $3 ~ /^(rootfs|ramfs|tmpfs)$/ { ok=1 } END { exit !ok }' /proc/mounts ||
			die 'Boot the storage maintenance RAM image'
		if grep -Eq '^(ubi|/dev/(ubi|mtd))' /proc/mounts ||
		   ls /sys/class/block/ubiblock* >/dev/null 2>&1; then
			die 'Flash filesystems and UBI block mappings must be offline'
		fi
		;;
	private-overlay)
		[ -f /tmp/cudy-overlay-maintenance ] &&
			grep -Eq '^overlayfs:/tmp/root / overlay ' /proc/mounts &&
			grep -Eq '^tmpfs /tmp/root tmpfs ' /proc/mounts ||
			die 'Start the OpenWrt RAM-overlay maintenance boot first'
		[ ! -e /sys/class/block/ubiblock0_16 ] || die 'Remove the overlay block mapping first'
		;;
	*) die 'Boot OpenWrt overlay maintenance first' ;;
esac
expect /sys/class/mtd/mtd0/size 134217728
expect /sys/class/mtd/mtd0/erasesize 131072
expect /sys/class/mtd/mtd2/name bdinfo
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
expect "$ubi/eraseblock_size" 126976
for pair in '1 metadata1 static' '2 metadata2 static' '3 bootfs1 static' '4 rootfs1 dynamic' \
            '5 bootfs2 static' '6 rootfs2 dynamic' '16 owrt_data dynamic'; do
	set -- $pair
	[ -c "/dev/ubi0_$1" ] || die "Missing /dev/ubi0_$1"
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/type" "$3"
	if [ "$1" != 16 ] || [ "$action" != restore ]; then
		expect "${ubi}_$1/upd_marker" 0
		expect "${ubi}_$1/corrupted" 0
	fi
done
for index in 10 11 15; do
	[ ! -e "${ubi}_$index" ] || die 'Convert to OpenWrt A/B before expanding the overlay'
done
commit=$(dd if=/dev/ubi0_1 bs=1 skip=12 count=11 2>/dev/null)
case "$commit" in COMMITTED=1|COMMITTED=2) ;; *) die 'Invalid boot record' ;; esac
[ "$(dd if=/dev/ubi0_2 bs=1 skip=12 count=11 2>/dev/null)" = "$commit" ] || die 'Boot records disagree'
if grep -q ' ubifs ' /proc/mounts; then die 'The flash overlay must be unmounted'; fi

old=$(cat "$volume/reserved_ebs")
free=$(cat "$ubi/avail_eraseblocks")
leb=$(cat "$volume/usable_eb_size")
expect "$volume/data_bytes" "$((old * leb))"
expect "$volume/usable_eb_size" 126976
board=$(hash /dev/mtd2ro)
[ -n "$board" ] || die 'Could not verify the router identity'
target=$old
if [ "$free" -gt "$reserve" ]; then target=$((old + free - reserve)); fi
if [ "$action" = inspect ]; then
	printf '%s %s %s\n' "$board" "$old" "$target"
	exit 0
fi

case "$action" in expand|restore) ;; *) die 'Invalid overlay action' ;; esac
case "$backup_lebs" in ''|*[!0-9]*) die 'Invalid backup size' ;; esac
[ "$board" = "$backup_board" ] || die 'The overlay backup belongs to a different router'
grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts || die 'Staging must be in RAM'
case "$work" in /tmp/cudy-overlay-*) ;; *) die 'Invalid staging path' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Invalid staging directory'
raw="$work/original.bin"
[ "$(wc -c < "$raw")" -eq "$((backup_lebs * leb))" ] && [ "$(hash "$raw")" = "$backup_sha" ] ||
	die 'The uploaded overlay backup did not verify'
for tool in ubirsvol ubiupdatevol; do
	command -v "$tool" >/dev/null || die "Missing $tool in storage maintenance RAM"
done

lock=/tmp/cudy-public-install.lock
mkdir "$lock" || die 'Another install or resize is running'
mountpoint="$work/overlay"
mounted=0
rollback=0

restore_previous() {
	current=$(cat "$volume/reserved_ebs") || return 1
	if [ "$current" -ne "$backup_lebs" ]; then
		ubirsvol /dev/ubi0 -n 16 -S "$backup_lebs" || return 1
	fi
	ubiupdatevol "$device" "$raw" &&
		[ "$(cat "$volume/upd_marker"):$(cat "$volume/corrupted")" = 0:0 ] &&
		[ "$(hash "$device")" = "$backup_sha" ] && sync
}

cleanup() {
	code=$?
	trap - EXIT HUP INT TERM
	if [ "$mounted" = 1 ]; then
		if umount "$mountpoint"; then mounted=0; fi
	fi
	if [ "$rollback" = 1 ]; then
		if [ "$mounted" = 0 ] && restore_previous; then
			report 'Expansion failed. The original overlay was restored and verified.'
		else
			report 'Restore required. Keep the PC backup and stay in storage maintenance RAM.'
		fi
	fi
	rmdir "$lock"
	exit "$code"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if [ "$action" = restore ]; then
	report 'Restoring the original overlay from the verified backup'
	restore_previous || die 'Overlay restore failed; keep the verified backup'
	printf 'OVERLAY_RESTORED\n'
	exit 0
fi

[ "$old" -eq "$backup_lebs" ] && [ "$(hash "$device")" = "$backup_sha" ] ||
	die 'Router overlay changed after the backup'
[ "$target" -gt "$old" ] || die 'No unused UBI space beyond the reserve'
tar="$work/tar-arm"
[ "$(hash "$tar")" = "$tar_sha" ] || die 'Archive tool checksum mismatch'
chmod 700 "$tar"
"$tar" --version | grep -q '^tar (GNU tar)' || die 'GNU tar with xattrs is required'

create_archive() {
	# Sparse PAX 0.0 avoids the per-process header names used by newer formats.
	"$tar" --sort=name --format=pax --pax-option='exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime' \
		--xattrs --xattrs-include='*' --numeric-owner --sparse --sparse-version=0.0 \
		-C "$mountpoint" -czf "$1" .
}

mkdir "$mountpoint"
archive="$work/overlay.tar.gz"
report 'Archiving the original UBIFS overlay and its extended attributes'
mount -t ubifs -o ro "$device" "$mountpoint"
mounted=1
old_size=$(df -k "$mountpoint" | awk 'END { print $2 }')
create_archive "$archive"
"$tar" --list --file "$archive" >/dev/null
umount "$mountpoint"
mounted=0
[ "$(hash "$device")" = "$backup_sha" ] || die 'Overlay changed while preparing the migration'

report "Expanding owrt_data from $old to $target eraseblocks"
rollback=1
ubirsvol /dev/ubi0 -n 16 -S "$target"
expect "$volume/reserved_ebs" "$target"
ubiupdatevol -t "$device"
mount -t ubifs "$device" "$mountpoint"
mounted=1
new_size=$(df -k "$mountpoint" | awk 'END { print $2 }')
[ "$new_size" -gt "$old_size" ] || die 'The new UBIFS filesystem did not grow'
report 'Restoring overlay files and verifying their metadata'
"$tar" --extract --file "$archive" --numeric-owner --same-owner --same-permissions \
	--xattrs --xattrs-include='*' -C "$mountpoint"
create_archive "$work/check.tar.gz"
[ "$(hash "$archive")" = "$(hash "$work/check.tar.gz")" ] || die 'Restored overlay differs from the original archive'
sync
umount "$mountpoint"
mounted=0
expect "$volume/reserved_ebs" "$target"
expect "$volume/upd_marker" 0
expect "$volume/corrupted" 0
rollback=0
printf 'OVERLAY_EXPANDED %s %s KiB\n' "$old_size" "$new_size"
