#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Inventory factory storage and optionally copy immutable partitions over SSH.

Reads devices through their read-only MTD character nodes. Never stages files
on the router, mounts/attaches storage, writes devices or changes boot state.
Live raw-NAND and mounted mutable-volume copies are not consistency snapshots.
"""
import argparse
import hashlib
import json
import re
import subprocess
import tarfile
import threading
from pathlib import Path
from typing import BinaryIO

from install.cached_ssh import PasswordSession, run_ssh
from install.password_session import openssh_command


class PartitionOutput:
    def __init__(self, handle: BinaryIO, size: int) -> None:
        self.handle = handle
        self.size = size
        self.count = 0
        self.checksum = hashlib.sha256()

    def write(self, block: bytes) -> int:
        self.count += len(block)
        if self.count > self.size:
            raise ValueError('Device stream exceeds inventoried size')
        self.checksum.update(block)
        return self.handle.write(block)


def parse_inventory(data):
    result = {'mtd': {}, 'ubi': {}}
    for line in data.decode('utf-8', errors='replace').splitlines():
        parts = line.split('\t')
        if len(parts) == 4 and parts[0] in ('MTD', 'UBI'):
            kind, device, field, value = parts
            pattern = r'mtd[0-9]+' if kind == 'MTD' else r'ubi[0-9]+(?:_[0-9]+)?'
            if not re.fullmatch(pattern, device) or not re.fullmatch(r'[a-z_]+', field):
                raise ValueError('Invalid sysfs inventory record')
            fields = result[kind.lower()].setdefault(device, {})
            if field in fields:
                raise ValueError('Duplicate inventory field')
            fields[field] = value
    return result


def main(argv: list[str] | None = None, *, session: PasswordSession | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.168.11.1')
    parser.add_argument('--port', type=int, default=2222)
    auth = parser.add_mutually_exclusive_group(required=True)
    auth.add_argument('--identity', type=Path)
    auth.add_argument('--password-auth', action='store_true')
    parser.add_argument('--known-hosts', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--backup-static', action='store_true',
                        help='Also stream loader, bdinfo, metadata, bootfs/rootfs and U-Boot slots; excludes mutable volumes')
    parser.add_argument('--archive-config', action='store_true',
                        help='Also archive /data, /mnt/defaults and /overlay/upper as live files; not a raw consistency snapshot')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[0-9a-zA-Z.-]+', args.host):
        parser.error('Invalid host')
    if not 1 <= args.port <= 65535:
        parser.error('Invalid port')
    if not args.known_hosts.is_file():
        parser.error('Independently verified known-hosts file required')
    if args.identity is not None and not args.identity.is_file():
        parser.error('The SSH private key file does not exist')
    ssh = session or openssh_command(args.host, args.port, args.known_hosts, args.identity,
                                     batch=not args.password_auth)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    inventory_script = Path(__file__).with_name('storage_inventory.sh').read_bytes().replace(b'\r\n', b'\n')
    # Let OpenSSH display password prompts in the terminal.
    ssh_stderr = None if args.password_auth and session is None else subprocess.PIPE
    inventory = run_ssh(
        ssh, 'sh -s', input=inventory_script,
        stderr=ssh_stderr, timeout=120, check=False,
    )
    (out / 'inventory.txt').write_bytes(inventory.stdout)
    (out / 'inventory-stderr.txt').write_bytes(inventory.stderr or b'')
    if inventory.returncode:
        raise SystemExit('Inventory SSH failed. Check the terminal and the saved inventory logs.')
    parsed = parse_inventory(inventory.stdout)
    (out / 'inventory.json').write_text(json.dumps(parsed, indent=2) + '\n')
    report = {'operation': 'read-only inventory and immutable logical-data backups',
              'ssh_host': args.host, 'ssh_port': args.port, 'files': [],
              'limitations': ['No raw/OOB NAND backup in this phase',
                             'Mutable UBI volumes are not copied as consistent images',
                             'No restore procedure has yet been hardware validated'],
              'complete_recovery_backup': False}
    report_file = out / 'backup-manifest.json'

    def save_report():
        report_file.write_text(json.dumps(report, indent=2) + '\n')

    save_report()
    if args.archive_config:
        text = inventory.stdout.decode(errors='replace')
        if not re.search(r'Linux .*4\.19\.294', text) or 'BOOT_SET_PART1_IMAGE' not in text:
            raise SystemExit('Expected current factory slot-1 environment before collecting private configuration')
        destination = out / 'factory-config-files.tar.gz'
        with destination.open('xb') as handle, (out / 'factory-config-files.stderr.txt').open('xb') as errors:
            captured = run_ssh(
                ssh, 'tar -C / -czf - data mnt/defaults overlay/upper', stdout=handle,
                stderr=errors if ssh_stderr is not None else None, timeout=180,
            )
        # Inspect paths without extracting anything onto the PC.
        members = 0
        with tarfile.open(destination, 'r:gz') as archive:
            for member in archive:
                name = member.name
                if name.startswith('/') or '..' in name.split('/') or not name.startswith(('data/', 'mnt/defaults/', 'overlay/upper/')) and name not in ('data', 'mnt/defaults', 'overlay/upper'):
                    raise SystemExit('Unexpected configuration archive path; saved for inspection')
                members += 1
        report['config_archive'] = {'file': destination.name, 'bytes': destination.stat().st_size,
                                    'sha256': hashlib.sha256(destination.read_bytes()).hexdigest(),
                                    'members': members, 'tar_exit_code': captured.returncode,
                                    'consistency': 'Live mounted files; not an atomic or raw-volume snapshot',
                                    'private': True}
        save_report()
        if captured.returncode:
            raise SystemExit('Configuration tar failed; check the terminal and archive stderr log')
        print(f'Saved private live configuration archive: {members} members; not an atomic snapshot', flush=True)
    if not args.backup_static:
        print('Saved read-only storage inventory to ' + str(out))
        return
    text = inventory.stdout.decode(errors='replace')
    if not re.search(r'Linux .*4\.19\.294', text) or 'BOOT_SET_PART' not in text:
        raise SystemExit('Expected factory kernel and readable boot-state report. Refusing guessed backups.')
    allowed = {'loader', 'bdinfo', 'metadata1', 'metadata2', 'bootfs1', 'rootfs1',
               'bootfs2', 'rootfs2', 'uboot1', 'uboot2'}
    seen = set()
    for device, fields in parsed['mtd'].items():
        name = fields.get('name', '')
        if name not in allowed:
            continue
        if name in seen:
            raise SystemExit('Ambiguous partition name: ' + name)
        seen.add(name)
        size = int(fields['size'])
        if not 0 < size <= 64 * 1024 * 1024:
            raise SystemExit('Unexpected partition size for ' + name)
        remote = '/dev/' + device + 'ro'
        destination = out / (device + '-' + name + '.bin')
        stderr_path = destination.with_suffix('.stderr.txt')
        # remote consists only of a checked sysfs device name, never free text.
        command = 'test -c ' + remote + ' && cat ' + remote
        with destination.open('xb') as handle:
            output = PartitionOutput(handle, size)
            if isinstance(ssh, list):
                proc = subprocess.Popen(
                    [*ssh, command], stdout=subprocess.PIPE, stderr=ssh_stderr
                )
                timer = threading.Timer(300, proc.kill)
                timer.start()
                try:
                    while block := proc.stdout.read(256 * 1024):
                        output.write(block)
                    error = proc.stderr.read() if proc.stderr else b''
                    code = proc.wait(timeout=10)
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            else:
                result = ssh.run(command, stdout=output, stderr=subprocess.PIPE, timeout=300)
                error = result.stderr
                code = result.returncode
        stderr_path.write_bytes(error)
        record = {'partition': name, 'device': remote, 'file': destination.name,
                  'expected_bytes': size, 'received_bytes': output.count,
                  'sha256': output.checksum.hexdigest(), 'read_exit_code': code,
                  'remote_sha256': None, 'verified': False,
                  'format': 'ECC-corrected logical MTD data, no OOB'}
        report['files'].append(record)
        save_report()
        if code or output.count != size:
            raise SystemExit('Incomplete read: ' + name + '; partial evidence preserved, no retry loop')
        checked = run_ssh(
            ssh, 'sha256sum ' + remote,
            stderr=ssh_stderr, timeout=300, check=False,
        )
        (out / (destination.stem + '.remote-sha256.txt')).write_bytes(checked.stdout + (checked.stderr or b''))
        tokens = checked.stdout.decode(errors='replace').split()
        if checked.returncode or not tokens or not re.fullmatch(r'[0-9a-f]{64}', tokens[0]):
            raise SystemExit('Independent router checksum failed for ' + name)
        record['remote_sha256'] = tokens[0]
        record['verified'] = tokens[0] == record['sha256']
        save_report()
        if not record['verified']:
            raise SystemExit('Backup/readback checksum mismatch: ' + name)
        print(f'Verified {name}: {output.count} bytes, SHA256 {record["sha256"]}', flush=True)
    required = {'loader', 'bdinfo', 'metadata1', 'bootfs1', 'rootfs1', 'bootfs2', 'rootfs2', 'uboot1', 'uboot2'}
    if not required.issubset(seen):
        raise SystemExit('Factory inventory lacks required partitions: ' + ', '.join(sorted(required - seen)))
    report['static_backups_verified'] = True
    save_report()
    print('Static backups verified. Full raw/OOB and mutable configuration backup remain outstanding.')


if __name__ == '__main__':
    main()
