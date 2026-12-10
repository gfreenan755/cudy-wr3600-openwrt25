#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Use the normal sysupgrade stages, including on the original R77 platform.
set -eu
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

action=$1
archive_sha=$2
platform_sha=$3
work=${0%/*}
archive="$work/sysupgrade.tar"
platform=/lib/upgrade/platform.sh
legacy_sha=df2ad3948d4bc9172c70533127fc77ee4016585b47100e08f9b3be976bad45c9
lock=/tmp/cudy-public-install.lock
bound=0

die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
hash() { sha256sum "$1" | cut -d ' ' -f 1; }

case "$action" in check|apply) ;; *) die 'Invalid sysupgrade action' ;; esac
case "$work" in /tmp/cudy-ab-update-*) ;; *) die 'Invalid update staging directory' ;; esac
[ "${work%/*}" = /tmp ] && [ -d "$work" ] && [ ! -L "$work" ] &&
	[ "$(stat -c '%a %u %g' "$work")" = '700 0 0' ] || die 'Invalid update staging directory'
[ "$(hash "$archive")" = "$archive_sha" ] || die 'Uploaded sysupgrade archive failed its checksum'
rootfs1_lebs=$(cat /sys/class/ubi/ubi0_4/reserved_ebs)
[ "$rootfs1_lebs" != 1 ] ||
	die 'The A/B updater cannot overwrite the slot 1 recovery layout'

mkdir "$lock" || die 'Another install or resize is running'
cleanup() {
	if [ "$bound" = 1 ]; then umount "$platform" || return 1; fi
	rmdir "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if [ "$(hash "$platform")" = "$legacy_sha" ]; then
	[ -f "$platform" ] && [ ! -L "$platform" ] || die 'Invalid installed upgrade script'
	[ "$(hash "$work/platform.sh")" = "$platform_sha" ] || die 'Invalid compatibility upgrade script'
	mount -o bind "$work/platform.sh" "$platform"
	bound=1
	printf 'Using the mounted-device check for the original OpenWrt updater.\n'
fi

sysupgrade --test "$archive"
if [ "$action" = check ]; then exit 0; fi

# procd reads platform.sh after dispatch; preserve the RAM-backed mount until reboot.
trap - EXIT HUP INT TERM
sysupgrade -v "$archive"
