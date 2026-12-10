#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Repack the storage recovery FIT with a password provisioned at boot."""

import argparse
import hashlib
import re
import secrets
import stat
import struct
import zlib
from pathlib import Path

from check_port import cpio_entries

RECOVERY = Path(__file__).with_name("recovery")
RAMDISK = b"/images/initrd-1"
DATA = (RAMDISK, b"data")
CRC = (RAMDISK + b"/hash-1", b"value")
SHA = (RAMDISK + b"/hash-2", b"value")
HEADER = struct.Struct(">10I")
CRYPT_ALPHABET = b"./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def sha512_crypt(password: bytes, salt: bytes | None = None) -> bytes:
    """Produce the default-round SHA-512 crypt format used by recovery."""
    if salt is None:
        salt = bytes(secrets.choice(CRYPT_ALPHABET) for _ in range(16))
    sha = hashlib.sha512
    alternate = sha(password + salt + password).digest()
    alternate_bytes = (alternate * ((len(password) + 63) // 64))[:len(password)]
    digest = sha(password + salt + alternate_bytes)
    length = len(password)
    while length:
        digest.update(alternate if length & 1 else password)
        length >>= 1
    value = digest.digest()
    password_bytes = (sha(password * len(password)).digest() * ((len(password) + 63) // 64))[:len(password)]
    salt_bytes = sha(salt * (16 + value[0])).digest()[:len(salt)]
    for index in range(5000):
        odd = index & 1
        digest = sha(password_bytes if odd else value)
        if index % 3:
            digest.update(salt_bytes)
        if index % 7:
            digest.update(password_bytes)
        digest.update(value if odd else password_bytes)
        value = digest.digest()

    groups = (
        (0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4),
        (47, 5, 26), (6, 27, 48), (28, 49, 7), (50, 8, 29), (9, 30, 51),
        (31, 52, 10), (53, 11, 32), (12, 33, 54), (34, 55, 13), (56, 14, 35),
        (15, 36, 57), (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41),
    )
    encoded = bytearray()
    for high, middle, low in groups:
        word = (value[high] << 16) | (value[middle] << 8) | value[low]
        encoded.extend(CRYPT_ALPHABET[(word >> shift) & 63] for shift in (0, 6, 12, 18))
    encoded.extend((CRYPT_ALPHABET[value[63] & 63], CRYPT_ALPHABET[value[63] >> 6]))
    return b"$6$" + salt + b"$" + encoded


def align(data: bytes, boundary: int = 4) -> bytes:
    return data + bytes(-len(data) % boundary)


def recovery_archive(archive: bytes, password_hash: bytes) -> bytes:
    entries = {name: (header, content) for name, header, content in cpio_entries(archive)}
    if entries.get("etc/cudy-storage-mode", (None, b""))[1] != b"ubi-maintenance-ram\n":
        raise ValueError("The FIT must contain the storage recovery RAM disk")
    additions = (
        ("etc/uci-defaults", stat.S_IFDIR | 0o755, b""),
        ("etc/uci-defaults/zz-cudy-recovery-password", stat.S_IFREG | 0o755,
         (RECOVERY / "recovery-default-password").read_bytes()),
        ("etc/cudy-recovery-password.hash", stat.S_IFREG | 0o600, password_hash + b"\n"),
        ("usr/sbin/recovery-ssh-password", stat.S_IFREG | 0o755,
         (RECOVERY / "recovery-ssh-password").read_bytes()),
    )
    entries.pop("etc/profile.d/90-cudy-recovery-password.sh", None)
    for name, _, _ in additions:
        entries.pop(name, None)
    inode = max(header[0] for header, _ in entries.values())
    for name, mode, content in additions:
        inode += 1
        header = [inode, mode, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0]
        entries[name] = (header, content.replace(b"\r\n", b"\n"))
    return pack_cpio(entries)


def pack_cpio(entries: dict[str, tuple[list[int], bytes]]) -> bytes:
    trailer = ("TRAILER!!!", ([0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0], b""))
    output = bytearray()
    for name, (header, content) in (*entries.items(), trailer):
        encoded = name.encode() + b"\0"
        header[6], header[11] = len(content), len(encoded)
        fields = "".join(f"{value:08x}" for value in header).encode()
        output.extend(align(b"070701" + fields + encoded))
        output.extend(align(content))
    return align(bytes(output), 512)


def fit_properties(tree: bytes, strings: bytes) -> dict[tuple[bytes, bytes], tuple[int, bytes]]:
    properties = {}
    offset = 0
    names = []
    while offset < len(tree):
        token, = struct.unpack_from(">I", tree, offset)
        offset += 4
        if token == 1:
            end = tree.index(b"\0", offset)
            names.append(tree[offset:end])
            offset = (end + 4) & ~3
        elif token == 2:
            names.pop()
        elif token == 3:
            length, name_offset = struct.unpack_from(">II", tree, offset)
            name_end = strings.index(b"\0", name_offset)
            key = b"/".join(names), strings[name_offset:name_end]
            properties[key] = offset, tree[offset + 8:offset + 8 + length]
            offset += 8 + ((length + 3) & ~3)
        elif token == 9:
            return properties
        elif token != 4:
            raise ValueError(f"Unknown FIT structure token {token}")
    raise ValueError("Missing FIT end token")


def fit_sections(fit: bytes) -> tuple[list[int], dict[tuple[bytes, bytes], tuple[int, bytes]]]:
    header = list(HEADER.unpack_from(fit))
    magic, total, tree_offset, strings_offset = header[:4]
    strings_size, tree_size = header[8:]
    if not (
        magic == 0xD00DFEED and total == len(fit)
        and tree_offset + tree_size == strings_offset
        and strings_offset + strings_size <= total
    ):
        raise ValueError("Unsupported recovery FIT layout")
    return header, fit_properties(
        fit[tree_offset:strings_offset], fit[strings_offset:strings_offset + strings_size],
    )


def update_recovery_fit(fit: bytes, password_hash: bytes) -> bytes:
    if not re.fullmatch(rb"\$6\$[A-Za-z0-9./]{1,16}\$[A-Za-z0-9./]{86}", password_hash):
        raise ValueError("Invalid SHA-512 crypt password hash")
    _, properties = fit_sections(fit)
    if (
        properties[(RAMDISK, b"compression")][1] != b"none\0"
        or properties[(RAMDISK + b"/hash-1", b"algo")][1] != b"crc32\0"
        or properties[(RAMDISK + b"/hash-2", b"algo")][1] != b"sha256\0"
        or any(b"/signature" in node for node, _ in properties)
    ):
        raise ValueError("Unsupported recovery ramdisk or FIT hashes")
    archive = properties[DATA][1]
    if (
        properties[CRC][1] != struct.pack(">I", zlib.crc32(archive))
        or properties[SHA][1] != hashlib.sha256(archive).digest()
    ):
        raise ValueError("The input recovery ramdisk failed integrity checks")
    updated = recovery_archive(archive, password_hash)
    return replace_fit_properties(fit, {
        DATA: updated, CRC: struct.pack(">I", zlib.crc32(updated)),
        SHA: hashlib.sha256(updated).digest(),
    })


def replace_fit_properties(fit: bytes, changes: dict[tuple[bytes, bytes], bytes]) -> bytes:
    header, properties = fit_sections(fit)
    tree_offset, strings_offset = header[2:4]
    tree_size = header[9]
    tree = bytearray(fit[tree_offset:strings_offset])
    for key in sorted(changes, key=lambda key: properties[key][0], reverse=True):
        offset, original = properties[key]
        new = changes[key]
        tree[offset + 8:offset + 8 + len(align(original))] = align(new)
        struct.pack_into(">I", tree, offset, len(new))
    growth = len(tree) - tree_size
    header[1] += growth
    header[3] += growth
    header[9] += growth
    return HEADER.pack(*header) + fit[HEADER.size:tree_offset] + tree + fit[strings_offset:]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--password-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        password = args.password_file.read_bytes().strip()
        if not re.fullmatch(rb"[!-~]{20,128}", password):
            raise ValueError("Use a single recovery password of 20 to 128 printable non-space characters")
        result = update_recovery_fit(args.source.read_bytes(), sha512_crypt(password))
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    with args.output.open("xb") as target:
        target.write(result)


if __name__ == "__main__":
    main()
