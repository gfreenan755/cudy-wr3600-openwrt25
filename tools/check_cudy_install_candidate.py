#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate review-only installed payloads; never authorize installation."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import zlib

from check_openwrt_ram import blob, fdt
from check_port import require
from check_squashfs_xz_filters import inspect


def sha(data):
    return hashlib.sha256(data).hexdigest()


def properties(path):
    result = {}

    def walk(node):
        for name in subprocess.check_output(['fdtget', '-p', str(path), node], text=True).splitlines():
            result[node, name] = blob(path, node, name)
        for child in subprocess.check_output(['fdtget', '-l', str(path), node], text=True).splitlines():
            walk(node.rstrip('/') + '/' + child)
    walk('/')
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('output', type=Path)
    out = ap.parse_args().output.resolve()
    manifest = json.loads((out / 'root-provenance.json').read_text())
    require(manifest['installation_allowed'] is False, 'candidate remains unapproved')
    fit = out / 'bootfs-candidate.DO-NOT-FLASH.itb'
    root = out / 'rootfs-candidate.DO-NOT-FLASH.squashfs'
    dt = out / 'board.dtb'
    require(fit.stat().st_size <= 3555328 and root.stat().st_size <= 22347776,
            'both payloads fit existing measured slot allocations without resizing')
    require(fdt(fit, '/configurations', 'default') == 'conf_lx_96764SV1', 'SDK board configuration is default')
    for field, node, data in [('kernel', 'kernel-1', (out / 'kernel.lzma').read_bytes()),
                               ('fdt', 'fdt-1', dt.read_bytes())]:
        require(fdt(fit, '/configurations/conf_lx_96764SV1', field) == node, 'FIT selects ' + field)
        require(blob(fit, '/images/' + node) == data, 'FIT contains exact ' + field + ' payload')
        found = []
        for child in subprocess.check_output(['fdtget', '-l', str(fit), '/images/' + node], text=True).splitlines():
            location = '/images/' + node + '/' + child
            algorithm = fdt(fit, location, 'algo')
            require(algorithm in ('sha256', 'crc32'), 'supported FIT hash algorithm')
            expected = hashlib.sha256(data).digest() if algorithm == 'sha256' else struct.pack('>I', zlib.crc32(data) & 0xffffffff)
            require(blob(fit, location, 'value') == expected, field + ' hash matches')
            found.append(algorithm)
        require('sha256' in found, field + ' has SHA256 integrity check')
    for prop in ('load', 'entry'):
        require(fdt(fit, '/images/kernel-1', prop, 'x') == '108000', 'normal kernel ' + prop + ' is unchanged')
    require(sha((out / 'kernel.lzma').read_bytes()) == manifest['normal_kernel_lzma_sha256'],
            'normal kernel matches the checked same-build preview')
    before, after = properties(out / 'source-readonly.dtb'), properties(dt)
    flash = '/spi@ff801000/flash@0'
    del before[flash, 'cudy,read-only-diagnostic']
    del before[flash + '/partitions/partition@240000', 'read-only']
    before['/', 'model'] = after['/', 'model']
    require(before == after, 'only model and two intended write-protection properties differ from tested DT')
    for address in ('0', '200000'):
        require((flash + '/partitions/partition@' + address, 'read-only') in after,
                'immutable partition protection retained: ' + address)
    args = fdt(dt, '/chosen', 'bootargs')
    require(not any(s in args for s in ('rdinit=', 'root=', 'ubi.mtd=')), 'SDK selects the installed root')
    require('CONFIG_UBIFS_FS=y' in (out / 'kernel.config').read_text().splitlines(), 'private UBIFS support is built in')
    raw = root.read_bytes()
    require(raw[:4] == b'hsqs' and struct.unpack_from('<H', raw, 20)[0] == 4 and
            96 <= struct.unpack_from('<Q', raw, 40)[0] <= len(raw), 'XZ SquashFS superblock is consistent')
    xz = inspect(root, out / 'kernel.config')
    require(xz['compatible'], 'XZ filters match the tested kernel')
    unsquashfs = shutil.which('unsquashfs4')
    require(unsquashfs is not None, 'OpenWrt host SquashFS inspector available')
    listing = subprocess.check_output([unsquashfs, '-lln', str(root)], text=True, stderr=subprocess.PIPE)
    expected = dict(manifest['source_files'])
    expected.update(manifest['changed_files'])
    expected.update(manifest['added_files'])
    seen, regular_count, link_count = set(), 0, 0
    for line in listing.splitlines():
        prefix, separator, tail = line.partition(' squashfs-root/')
        if not separator:
            continue
        name, link_sep, target = tail.partition(' -> ')
        require(name in expected and name not in seen, 'expected unique filesystem entry: ' + name)
        seen.add(name)
        item = expected[name]
        require(prefix[:10] == stat.filemode(item['mode']) and re.match(r'^.{10}\s+0/0\s', prefix),
                'file mode and root ownership match: ' + name)
        if stat.S_ISREG(item['mode']):
            payload = subprocess.check_output([unsquashfs, '-cat', str(root), name], stderr=subprocess.PIPE)
            require(sha(payload) == item['sha256'], 'root content matches: ' + name)
            regular_count += 1
        elif stat.S_ISLNK(item['mode']):
            require(link_sep and sha(target.encode()) == item['sha256'], 'symlink target matches: ' + name)
            link_count += 1
    require(seen == set(expected), 'candidate contains exactly the expected filesystem entries')
    marker = json.loads(subprocess.check_output([unsquashfs, '-cat', str(root), 'etc/cudy-install-candidate.json']))
    defaults = subprocess.check_output([unsquashfs, '-cat', str(root), 'etc/uci-defaults/99-cudy-ram'])
    require(b"set network.wan.auto='1'" in defaults and b"set dhcp.lan.dhcpv4='server'" in defaults and
            b"dhcp.lan.dhcp_option='3'" not in defaults and b"dhcp.lan.dhcp_option='6'" not in defaults,
            'installed profile enables WAN DHCP and restores normal LAN gateway/DNS advertisements')
    require(marker['approved_for_installation'] is False and marker['private_volume_name'] == 'owrt_data' and
            marker['proposed_volume_id'] == 16 and marker['proposed_volume_lebs'] == 128,
            'private volume is an explicit unapproved proposal, not factory rootfs_data')
    report = {'validation': 'passed', 'installation_allowed': False, 'hardware_test': 'pending',
              'flash_access': 'WRITABLE image partition and master; loader/bdinfo partitions read-only',
              'normal_kernel_unchanged': True, 'checked_regular_files': regular_count, 'checked_symlinks': link_count,
              'source_root_entries': len(manifest['source_files']), 'xz_filters': xz,
              'network_profile': 'WAN IPv4 DHCP enabled; LAN gateway/DNS advertisements restored; hardware WAN tests pending',
              'private_overlay': {'name': 'owrt_data', 'proposed_id': 16,
                                  'proposed_lebs': marker['proposed_volume_lebs'],
                                  'bytes': marker['proposed_volume_lebs'] * 126976,
                                  'created': False, 'persistence_tested': False},
              'artifacts': {p.name: {'bytes': p.stat().st_size, 'sha256': sha(p.read_bytes())} for p in (fit, root)},
              'remaining': ['Bootloader selection/recovery validation', 'Approval for explicitly scoped persistent changes',
                            'Private volume creation and persistence test', 'Installed slot trial and stock return',
                            'Software reboot with active Wi-Fi and WAN/NAT/DNS checks']}
    (out / 'candidate-validation.json').write_text(json.dumps(report, indent=2) + '\n')
    (out / 'SHA256SUMS').write_text(''.join(item['sha256'] + '  ' + name + '\n' for name, item in report['artifacts'].items()))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
