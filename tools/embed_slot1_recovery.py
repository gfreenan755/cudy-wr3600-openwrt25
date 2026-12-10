#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Bake recovery-only settings into the kernel's existing initramfs extent."""

import argparse
import hashlib
import lzma
import re
import struct
import zlib
from pathlib import Path

from check_port import cpio_entries
from package_storage_recovery import (
    RAMDISK,
    RECOVERY,
    fit_sections,
    pack_cpio,
    replace_fit_properties,
)


def embed_recovery(fit: bytes, *, public_template: bool = False) -> bytes:
    _, props = fit_sections(fit)
    if any(b"/signature" in node for node, _ in props):
        raise ValueError("A signed FIT cannot be repacked")
    kernel_node = b"/images/kernel-1"
    if props[(kernel_node, b"compression")][1] != b"lzma\0":
        raise ValueError("Expected the recovery's LZMA kernel")
    kernel_fit = verified_payload(props, kernel_node)
    overlay = verified_payload(props, RAMDISK)
    kernel = lzma.decompress(kernel_fit, format=lzma.FORMAT_ALONE)
    positions = [match.start() for match in re.finditer(rb"\x1f\x8b\x08\x00", kernel)]
    if len(positions) != 1:
        raise ValueError("Expected one embedded gzip initramfs")
    offset = positions[0]
    decoder = zlib.decompressobj(wbits=31)
    archive = decoder.decompress(kernel[offset:])
    if not decoder.eof or not archive.startswith(b"070701"):
        raise ValueError("Invalid embedded initramfs")
    extent = len(kernel) - offset - len(decoder.unused_data)

    entries = {name: (header, data) for name, header, data in cpio_entries(archive)}
    overrides = {name: (header, data) for name, header, data in cpio_entries(overlay)}
    required = {
        "etc/cudy-storage-mode", "sbin/mount_root", "usr/sbin/cudy-wifi-boot",
    }
    if not public_template:
        required.update({
            "etc/uci-defaults/zz-cudy-recovery-password", "etc/cudy-recovery-password.hash",
        })
    if not required <= overrides.keys() or overrides["etc/cudy-storage-mode"][1] != b"ubi-maintenance-ram\n":
        raise ValueError("The FIT is missing the recovery access or storage overrides")
    entries.pop("lib/modules/6.6.144/wl.ko", None)
    if public_template:
        remove_local_recovery_settings(entries)
        remove_local_recovery_settings(overrides)
    else:
        inode = max(header[0] for header, _ in entries.values())
        for name, (header, data) in overrides.items():
            if name == "etc/uci-defaults/zz-cudy-recovery-password":
                # The SDK may supply root= and omit rdinit with the embedded initramfs.
                data = (RECOVERY / "recovery-default-password").read_bytes().replace(b"\r\n", b"\n")
            inode += 1
            header[0] = inode
            entries[name] = header, data
    compressed = zlib.compress(pack_cpio(entries), level=9, wbits=31)
    if len(compressed) > extent:
        raise ValueError("The replacement initramfs exceeds the linked kernel extent")
    patched = kernel[:offset] + compressed.ljust(extent, b"\0") + kernel[offset + extent:]

    props_byte = kernel_fit[0]
    remainder, lc = divmod(props_byte, 9)
    pb, lp = divmod(remainder, 5)
    filters = [{
        "id": lzma.FILTER_LZMA1, "dict_size": struct.unpack_from("<I", kernel_fit, 1)[0],
        "lc": lc, "lp": lp, "pb": pb,
    }]
    payload = lzma.compress(patched, format=lzma.FORMAT_ALONE, filters=filters)
    payload = payload[:5] + kernel_fit[5:13] + payload[13:]
    if lzma.decompress(payload, format=lzma.FORMAT_ALONE) != patched:
        raise ValueError("The patched kernel failed its LZMA readback")
    changes = {
        (kernel_node, b"data"): payload,
        (kernel_node + b"/hash-1", b"value"): struct.pack(">I", zlib.crc32(payload)),
        (kernel_node + b"/hash-2", b"value"): hashlib.sha256(payload).digest(),
    }
    if public_template:
        overlay = pack_cpio(overrides)
        changes.update({
            (RAMDISK, b"data"): overlay,
            (RAMDISK + b"/hash-1", b"value"): struct.pack(">I", zlib.crc32(overlay)),
            (RAMDISK + b"/hash-2", b"value"): hashlib.sha256(overlay).digest(),
        })
    return replace_fit_properties(fit, changes)


def remove_local_recovery_settings(entries: dict[str, tuple[list[int], bytes]]) -> None:
    remove = {
        "etc/cudy-recovery-password.hash", "etc/uci-defaults/zz-cudy-recovery-password",
        "etc/profile.d/90-cudy-recovery-password.sh", "etc/uci-defaults/50-root-passwd",
        "etc/cudy-wifi-board", "etc/config/cudy_wifi_boot", "etc/config/wireless",
        "etc/uci-defaults/99-cudy-wifi-settings-v6",
    }
    wifi_modules = {"bcm_shim.ko", "hnd.ko", "vpcie66.ko", "wl.ko", "wlprobe66.ko", "wlshared.ko"}
    for name in tuple(entries):
        if (
            name in remove
            or name.startswith(("etc/dropbear/", "root/.ssh", "lib/firmware/cudy/"))
            or (name.startswith("lib/modules/") and name.rpartition("/")[2] in wifi_modules)
        ):
            del entries[name]
    if "etc/shadow" in entries:
        header, shadow = entries["etc/shadow"]
        entries["etc/shadow"] = header, re.sub(rb"(?m)^root:[^:]*:", b"root:!:", shadow)


def verified_payload(props: dict, node: bytes) -> bytes:
    if (
        props[(node + b"/hash-1", b"algo")][1] != b"crc32\0"
        or props[(node + b"/hash-2", b"algo")][1] != b"sha256\0"
    ):
        raise ValueError("Unsupported FIT hash algorithms")
    data = props[(node, b"data")][1]
    if (
        props[(node + b"/hash-1", b"value")][1] != struct.pack(">I", zlib.crc32(data))
        or props[(node + b"/hash-2", b"value")][1] != hashlib.sha256(data).digest()
    ):
        raise ValueError("Input FIT image failed integrity checks")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-template", action="store_true", help="Remove local SSH and Wi-Fi settings")
    args = parser.parse_args()
    try:
        data = embed_recovery(args.source.read_bytes(), public_template=args.public_template)
    except (ValueError, KeyError, lzma.LZMAError, zlib.error) as error:
        parser.error(str(error))
    with args.output.open("xb") as target:
        target.write(data)


if __name__ == "__main__":
    main()
