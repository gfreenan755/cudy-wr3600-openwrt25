#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }
kind=$1
port=$2
case "$kind" in password|key) ;; *) die 'Invalid maintenance SSH authentication' ;; esac
case "$port" in ''|*[!0-9]*) die 'Invalid SSH port' ;; esac
[ "$port" -ge 1 ] && [ "$port" -le 65535 ] || die 'Invalid SSH port'
[ "$(id -u)" = 0 ] || die 'Root required'
expect /tmp/sysinfo/board_name cudy,wr3600-v1
expect /etc/cudy-storage-mode private-overlay
[ -f /rom/lib/preinit/79_cudy_overlay_maintenance ] ||
	die 'Install a release with SSH overlay maintenance before requesting this reboot'
[ ! -e /tmp/cudy-overlay-maintenance ] || die 'Overlay maintenance is already active'
ubi=/sys/class/ubi/ubi0
expect /sys/class/mtd/mtd3/name image
expect "$ubi/mtd_num" 3
expect "$ubi/ro_mode" 0
for id in 10 11 15; do
	[ ! -e "${ubi}_$id" ] || die 'Convert to OpenWrt A/B before expanding the overlay'
done
for pair in '1 metadata1' '2 metadata2' '3 bootfs1' '4 rootfs1' '5 bootfs2' '6 rootfs2' '16 owrt_data'; do
	set -- $pair
	expect "${ubi}_$1/name" "$2"
	expect "${ubi}_$1/upd_marker" 0
	expect "${ubi}_$1/corrupted" 0
done
commit=$(dd if=/dev/ubi0_1 bs=1 skip=12 count=11 2>/dev/null)
case "$commit" in COMMITTED=1|COMMITTED=2) ;; *) die 'Invalid boot record' ;; esac
[ "$(dd if=/dev/ubi0_2 bs=1 skip=12 count=11 2>/dev/null)" = "$commit" ] || die 'Boot records disagree'
[ "$(cat "$ubi/avail_eraseblocks")" -gt 8 ] || die 'No unused UBI eraseblocks beyond the reserve'
if [ "$kind" = password ]; then
	awk -F: '$1 == "root" && $2 ~ /^\$/ { ok=1 } END { exit !ok }' /etc/shadow ||
		die 'The installed root password could not be copied to maintenance'
else
	[ -s /etc/dropbear/authorized_keys ] && [ ! -L /etc/dropbear/authorized_keys ] ||
		die 'Maintenance key login requires a regular /etc/dropbear/authorized_keys file'
fi

lock=/tmp/cudy-public-install.lock
created=0
mkdir "$lock" || die 'Another install or resize is running'
cleanup() {
	if [ "$created" = 1 ]; then ubirmvol /dev/ubi0 -n 19; fi
	rm -f "$lock/request"
	rmdir "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
printf 'CUDY_OVERLAY_MAINTENANCE_V1 %s %s\n' "$kind" "$port" > "$lock/request"
if [ -e "${ubi}_19" ]; then
	expect "${ubi}_19/name" owrt_expand
	expect "${ubi}_19/type" static
else
	ubimkvol /dev/ubi0 -n 19 -N owrt_expand -S 1 -t static
	created=1
fi
ubiupdatevol /dev/ubi0_19 "$lock/request"
expect "${ubi}_19/upd_marker" 0
expect "${ubi}_19/corrupted" 0
cmp -s "$lock/request" /dev/ubi0_19 || die 'Maintenance request readback failed'
sync
created=0
printf 'OVERLAY_MAINTENANCE_QUEUED\n'
