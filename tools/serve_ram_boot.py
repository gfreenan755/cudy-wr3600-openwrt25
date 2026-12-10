#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Serve exactly one verified RAM image to one TFTP client, read-only."""
import argparse
import hashlib
from pathlib import Path
import socket
import struct
import time


def error(code, message):
    return struct.pack('!HH', 5, code) + message.encode('ascii') + b'\0'


def transfer(listener, request, peer, bind, filename, data, packet_timeout):
    if len(request) < 4 or struct.unpack_from('!H', request)[0] != 1:
        listener.sendto(error(2, 'Read requests only'), peer)
        return False
    fields = request[2:].split(b'\0')
    if fields[-1] != b'' or len(fields) < 3 or (len(fields) - 3) % 2:
        listener.sendto(error(4, 'Malformed request'), peer)
        return False
    if fields[0] != filename.encode('ascii') or fields[1].lower() != b'octet':
        listener.sendto(error(1, 'Only the selected RAM image in octet mode is available'), peer)
        return False
    options = {}
    blocksize = 512
    try:
        for index in range(2, len(fields) - 1, 2):
            name, value = fields[index].lower(), fields[index + 1]
            if name == b'blksize':
                requested = int(value)
                if not 8 <= requested <= 65464:
                    raise ValueError('invalid block size')
                blocksize = min(requested, 1468)
                options[name] = str(blocksize).encode()
            elif name == b'tsize' and value == b'0':
                options[name] = str(len(data)).encode()
            elif name == b'timeout' and 1 <= int(value) <= 30:
                options[name] = value
                packet_timeout = int(value)
    except ValueError:
        listener.sendto(error(8, 'Invalid option'), peer)
        return False

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as session:
        session.bind((bind, 0))

        def exchange(packet, expected):
            for attempt in range(12):
                session.sendto(packet, peer)
                deadline = time.monotonic() + packet_timeout
                while time.monotonic() < deadline:
                    session.settimeout(max(0.001, deadline - time.monotonic()))
                    try:
                        reply, sender = session.recvfrom(4096)
                    except socket.timeout:
                        break
                    if sender != peer or len(reply) < 4:
                        continue
                    opcode, block = struct.unpack_from('!HH', reply)
                    if opcode == 5:
                        raise RuntimeError('Client TFTP error: ' + reply[4:].rstrip(b'\0').decode(errors='replace'))
                    if opcode == 4 and block == expected:
                        return
            raise RuntimeError('TFTP ACK timeout for block %d' % expected)

        if options:
            packet = struct.pack('!H', 6) + b''.join(k + b'\0' + v + b'\0' for k, v in options.items())
            exchange(packet, 0)
        print('TRANSFER %s:%d blocksize=%d bytes=%d' % (*peer, blocksize, len(data)), flush=True)
        offset, block, progress = 0, 1, 0
        while True:
            chunk = data[offset:offset + blocksize]
            exchange(struct.pack('!HH', 3, block) + chunk, block)
            offset += len(chunk)
            if offset // (512 * 1024) > progress:
                progress = offset // (512 * 1024)
                print('PROGRESS %d/%d' % (offset, len(data)), flush=True)
            if len(chunk) < blocksize:
                break
            block = (block + 1) & 0xffff
        print('COMPLETE %d bytes sha256=%s' % (len(data), hashlib.sha256(data).hexdigest()), flush=True)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', required=True)
    parser.add_argument('--client', required=True)
    parser.add_argument('--file', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--port', type=int, default=69)
    parser.add_argument('--lifetime', type=float, default=1800)
    parser.add_argument('--packet-timeout', type=float, default=2)
    args = parser.parse_args()
    if args.bind == '0.0.0.0':
        parser.error('bind to the target Ethernet address explicitly')
    data = args.file.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != args.sha256:
        raise SystemExit('Image checksum differs from the verified build')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind((args.bind, args.port))
        listener.settimeout(1)
        print('READY %s:%d file=%s bytes=%d sha256=%s' % (*listener.getsockname(), args.file.name, len(data), digest), flush=True)
        deadline = time.monotonic() + args.lifetime
        while time.monotonic() < deadline:
            try:
                request, peer = listener.recvfrom(4096)
            except socket.timeout:
                continue
            if peer[0] != args.client:
                continue
            try:
                if transfer(listener, request, peer, args.bind, args.file.name, data, args.packet_timeout):
                    return
            except RuntimeError as exc:
                print('TRANSFER FAILED: ' + str(exc), flush=True)
        raise SystemExit('TFTP waiting period expired')


if __name__ == '__main__':
    main()
