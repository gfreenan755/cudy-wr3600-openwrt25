#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Read existing state only: no UBI attach, mounts, flash commands or commits.
set -eu
echo '=== IDENTITY ==='
uname -a
cat /proc/uptime
cat /proc/cmdline
echo '=== MTD ==='
cat /proc/mtd
for directory in /sys/class/mtd/mtd[0-9]*; do
	[ -d "$directory" ] || continue
	device=${directory##*/}
	case "$device" in *ro) continue ;; esac
	for field in name type size erasesize writesize subpagesize oobsize flags bad_blocks ecc_strength ecc_step_size ecc_failures corrected_bits dev; do
		[ -f "$directory/$field" ] || continue
		value=$(cat "$directory/$field")
		printf 'MTD\t%s\t%s\t%s\n' "$device" "$field" "$value"
	done
done
echo '=== UBI ==='
for directory in /sys/class/ubi/ubi*; do
	[ -d "$directory" ] || continue
	device=${directory##*/}
	for field in name type data_bytes reserved_ebs usable_eb_size alignment upd_marker corrupted dev mtd_num total_eraseblocks avail_eraseblocks reserved_for_bad bad_peb_count eraseblock_size min_io_size max_vol_count ro_mode; do
		[ -f "$directory/$field" ] || continue
		value=$(cat "$directory/$field")
		printf 'UBI\t%s\t%s\t%s\n' "$device" "$field" "$value"
	done
done
echo '=== BOOT STATE (NO ARGUMENTS) ==='
if command -v bcm_bootstate >/dev/null 2>&1; then bcm_bootstate; fi
echo '=== MOUNTS ==='
cat /proc/mounts
echo '=== UTILITIES ==='
for utility in sha256sum dd nanddump ubinfo tar; do command -v "$utility" || true; done
echo '=== UBINFO ==='
if command -v ubinfo >/dev/null 2>&1; then ubinfo -a; fi
echo '=== NANDDUMP HELP ==='
if command -v nanddump >/dev/null 2>&1; then nanddump --help 2>&1 || true; fi
echo '=== KERNEL STORAGE MESSAGES ==='
dmesg | grep -i -e nand -e hsspi -e ubi -e mtd -e 'bad block' -e 'ecc' || true
