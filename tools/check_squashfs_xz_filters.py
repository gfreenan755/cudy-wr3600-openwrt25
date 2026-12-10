#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Conservative XZ-header compatibility guard for our SquashFS output.

Checks CRC-valid XZ stream/first-block headers found in the image. The
builder emits one XZ block per compressed SquashFS block. This does not
replace on-device mounting and file hashing.
"""
import argparse
import json
from pathlib import Path
import struct
import zlib

FILTER_CONFIG = {
    0x04: 'CONFIG_XZ_DEC_X86=y', 0x05: 'CONFIG_XZ_DEC_POWERPC=y',
    0x06: 'CONFIG_XZ_DEC_IA64=y', 0x07: 'CONFIG_XZ_DEC_ARM=y',
    0x08: 'CONFIG_XZ_DEC_ARMTHUMB=y', 0x09: 'CONFIG_XZ_DEC_SPARC=y',
    0x21: 'CONFIG_XZ_DEC=y',
}


def vli(data, offset, limit):
    value = 0
    for n in range(9):
        if offset >= limit:
            raise ValueError('Truncated XZ VLI')
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7f) << (7 * n)
        if not byte & 0x80:
            if n and byte == 0:
                raise ValueError('Noncanonical XZ VLI')
            return value, offset
    raise ValueError('Oversized XZ VLI')


def inspect(image, kernel_config):
    data = image.read_bytes()
    if data[:4] != b'hsqs':
        raise ValueError('Expected little-endian SquashFS')
    config = set(kernel_config.read_text().splitlines())
    records = []
    cursor = 0
    while True:
        offset = data.find(b'\xfd7zXZ\x00', cursor)
        if offset < 0:
            break
        cursor = offset + 6
        if offset + 16 > len(data):
            continue
        stream_flags = data[offset + 6:offset + 8]
        if stream_flags[0] or stream_flags[1] & 0xf0:
            continue
        if struct.unpack_from('<I', data, offset + 8)[0] != zlib.crc32(stream_flags):
            continue
        start = offset + 12
        if data[start] == 0:
            continue
        end = start + (data[start] + 1) * 4
        if end > len(data) or struct.unpack_from('<I', data, end - 4)[0] != zlib.crc32(data[start:end - 4]):
            continue
        flags = data[start + 1]
        if flags & 0x3c:
            raise ValueError('Reserved XZ block flags in a CRC-valid header')
        p = start + 2
        for bit in (0x40, 0x80):
            if flags & bit:
                _, p = vli(data, p, end - 4)
        filters = []
        for _ in range((flags & 3) + 1):
            filter_id, p = vli(data, p, end - 4)
            prop_size, p = vli(data, p, end - 4)
            p += prop_size
            if p > end - 4:
                raise ValueError('XZ filter properties exceed header')
            filters.append(filter_id)
        if any(data[p:end - 4]):
            raise ValueError('Nonzero XZ header padding')
        unsupported = [f for f in filters if f not in FILTER_CONFIG or FILTER_CONFIG[f] not in config]
        records.append({'offset': offset, 'filters': filters, 'unsupported': unsupported})
    if not records:
        raise ValueError('No CRC-valid compressed XZ block headers found')
    return {'xz_headers_checked': len(records),
            'filters_found': sorted({f for r in records for f in r['filters']}),
            'unsupported_blocks': [r for r in records if r['unsupported']],
            'compatible': not any(r['unsupported'] for r in records)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('image', type=Path)
    ap.add_argument('kernel_config', type=Path)
    args = ap.parse_args()
    report = inspect(args.image, args.kernel_config)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report['compatible'] else 1)


if __name__ == '__main__':
    main()
