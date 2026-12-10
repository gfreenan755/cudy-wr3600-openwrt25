#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Install OpenWrt or boot the retained factory firmware."""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from password_session import openssh_command
from public_install import main as public_main


def to_stock(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Return older OpenWrt firmware to stock over SSH."
    )
    parser.add_argument("--to-stock", action="store_true", required=True)
    parser.add_argument("--router", default="192.168.10.1")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--known-hosts", type=Path)
    parser.add_argument("--identity", type=Path)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Boot the other slot even if it is not the factory firmware",
    )
    args = parser.parse_args(argv)
    if (
        not re.fullmatch(r"[0-9A-Za-z.-]+", args.router)
        or args.router.startswith("-")
        or not 1 <= args.port <= 65535
    ):
        parser.error("Invalid router address or port")
    if args.known_hosts and not args.known_hosts.is_file():
        parser.error("A verified known-hosts file is required")
    force = "--force" if args.force else ""
    remote = r"""
if [ -x /usr/bin/cudy-update ]; then exec /usr/bin/cudy-update to-stock @FORCE@; fi
if grep -qx private-overlay /etc/cudy-storage-mode 2>/dev/null; then
    set -eu
    grep -qx 'cudy,wr3600-v1' /tmp/sysinfo/board_name
    grep -qw 'root=/dev/ubiblock0_6' /proc/cmdline
    for pair in 1:metadata1 2:metadata2 3:bootfs1 4:rootfs1 10:data 11:defaults 15:rootfs_data; do
        id=${pair%%:*}
        volume=/sys/class/ubi/ubi0_$id
        [ "$(cat "$volume/name")" = "${pair#*:}" ]
        [ "$(cat "$volume/upd_marker"):$(cat "$volume/corrupted")" = 0:0 ]
    done
    record=/usr/share/cudy/meta-committed1.bin
    [ "$(dd if="$record" bs=1 skip=12 count=11 2>/dev/null)" = 'COMMITTED=1' ]
    expected=$(sha256sum "$record" | cut -d ' ' -f1)
    for dev in /dev/ubi0_1 /dev/ubi0_2; do
        ubiupdatevol "$dev" "$record"
        [ "$(sha256sum "$dev" | cut -d ' ' -f1)" = "$expected" ]
    done
    sync
    echo 'Rebooting into factory firmware for the next step.'
    (sleep 2; reboot) </dev/null >/dev/null 2>&1 &
    exit 0
fi
dev=$(cat /tmp/.cudy-rootdev 2>/dev/null); [ -n "$dev" ] || dev=$(awk '$2=="/rom"{print $1}' /proc/mounts)
case "$dev" in *ubiblock0_4*) run=1;; *ubiblock0_6*) run=2;; *) echo "cannot tell the running slot"; exit 1;; esac
other=$((3-run)); [ $other = 1 ] && blk=/dev/ubiblock0_4 || blk=/dev/ubiblock0_6
mkdir -p /tmp/ts; mount -t squashfs -o ro $blk /tmp/ts 2>/dev/null || { echo "slot $other is empty"; exit 1; }
if [ -f /tmp/ts/etc/cudy-release ] && [ -z "@FORCE@" ]; then umount /tmp/ts; echo "slot $other is not the factory firmware (--force to boot it anyway)"; exit 1; fi
umount /tmp/ts
ubiwrite /dev/ubi0_1 /usr/share/cudy/meta-committed$other.bin >/dev/null && ubiwrite /dev/ubi0_2 /usr/share/cudy/meta-committed$other.bin >/dev/null || { echo "metadata write failed"; exit 1; }
sync; echo "slot $other is now the boot slot, rebooting"; ( sleep 2; reboot ) >/dev/null 2>&1 &
""".replace("@FORCE@", force)
    if args.known_hosts:
        command = openssh_command(
            args.router, args.port, args.known_hosts, args.identity
        )
    else:
        identity = (
            ["-i", str(args.identity.resolve()), "-o", "IdentitiesOnly=yes"]
            if args.identity
            else ["-o", "PreferredAuthentications=keyboard-interactive,password",
                  "-o", "PubkeyAuthentication=no"]
        )
        command = [
            "ssh",
            "-F",
            os.devnull,
            "-T",
            "-p",
            str(args.port),
            *identity,
            "-o",
            "StrictHostKeyChecking=ask",
            "-o",
            "ConnectTimeout=8",
            "root@" + args.router,
        ]
    try:
        subprocess.run([*command, remote], check=True, timeout=120)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Return to stock stopped: {error}\n")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    main = to_stock if "--to-stock" in args else public_main
    raise SystemExit(main(args))
