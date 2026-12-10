#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only

field() { printf '%s\t%s\n' "$1" "$2"; }
read_file() { cat "$1" 2>/dev/null || true; }

printf 'WR3600_STATUS_V1\n'
field uid "$(id -u)"
kernel=$(uname -r)
field kernel "$kernel"
field model "$(read_file /proc/device-tree/model | tr -d '\000\r\n')"
field board "$(read_file /tmp/sysinfo/board_name)"
storage_mode=$(read_file /etc/cudy-storage-mode)
field storage_mode "$storage_mode"
field firmware "$(sed -n "s/^DISTRIB_DESCRIPTION='\(.*\)'$/\1/p" /etc/openwrt_release 2>/dev/null | head -n 1)"
if [ "$(read_file /sys/class/mtd/mtd2/name)" = bdinfo ] && [ -r /dev/mtd2ro ]; then
	field board_fingerprint "$(sha256sum /dev/mtd2ro 2>/dev/null | cut -d ' ' -f 1)"
fi

if [ "$kernel" = 4.19.294 ] && command -v bcm_bootstate >/dev/null 2>&1; then
	state=$(bcm_bootstate 2>&1)
	field stock_slot "$(printf '%s\n' "$state" | awk '/Booted Partition: First/ { print 1; exit } /Booted Partition: Second/ { print 2; exit }')"
	field stock_commit "$(printf '%s\n' "$state" | awk '{for (i=1; i<NF; i++) if ($i=="committed" && $(i+1) ~ /^[12]$/) { print $(i+1); exit }}')"
	if command -v nvram >/dev/null 2>&1; then
		field boardrev "$(nvram kget boardrev 2>/dev/null)"
	fi
fi

field mounted_root "$(awk '($2 == "/rom" || $2 == "/") && $3 == "squashfs" {print $1; exit}' /proc/mounts)"
field boot_root "$(awk '{for (i=1; i<=NF; i++) if ($i ~ /^root=/) { print substr($i, 6); exit }}' /proc/cmdline)"
for index in 3 4 5 6 10 11 15 16 17 18; do
	field "volume_$index" "$(read_file "/sys/class/ubi/ubi0_$index/name")"
done
field ubi_free "$(read_file /sys/class/ubi/ubi0/avail_eraseblocks)"
field overlay_lebs "$(read_file /sys/class/ubi/ubi0_16/reserved_ebs)"
field rootfs1_lebs "$(read_file /sys/class/ubi/ubi0_4/reserved_ebs)"
field bootfs2_lebs "$(read_file /sys/class/ubi/ubi0_5/reserved_ebs)"
field rootfs2_lebs "$(read_file /sys/class/ubi/ubi0_6/reserved_ebs)"
if awk '$2 == "/overlay" && $3 == "ubifs" {found=1} END {exit !found}' /proc/mounts; then
	field overlay_available_kib "$(df -k /overlay | awk 'END {print $4}')"
fi

for index in 1 2; do
	volume="/sys/class/ubi/ubi0_$index"
	dev="/dev/ubi0_$index"
	if [ -c "$dev" ] && [ "$(read_file "$volume/name")" = "metadata$index" ] &&
	   [ "$(read_file "$volume/type")" = static ] &&
	   [ "$(read_file "$volume/upd_marker"):$(read_file "$volume/corrupted")" = 0:0 ]; then
		commit=$(dd if="$dev" bs=1 skip=12 count=11 2>/dev/null)
		case "$commit" in COMMITTED=1|COMMITTED=2) field "commit_$index" "${commit#*=}" ;; esac
	fi
done
