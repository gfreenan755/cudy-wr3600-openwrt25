#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check the actual diagnostic boot artifacts, including the init interpreter."""
import argparse
import hashlib
import lzma
from pathlib import Path
import stat
import struct
import subprocess


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def require(ok, message):
    if not ok:
        raise SystemExit('FAIL: ' + message)
    print('PASS: ' + message)


def cpio_entries(data):
    offset = 0
    while offset + 110 <= len(data):
        header = data[offset:offset + 110]
        if header[:6] != b'070701':
            raise SystemExit('FAIL: expected a newc initramfs archive')
        values = [int(header[6 + n * 8:14 + n * 8], 16) for n in range(13)]
        size, namesize = values[6], values[11]
        name = data[offset + 110:offset + 110 + namesize - 1].decode()
        start = (offset + 110 + namesize + 3) & ~3
        payload = data[start:start + size]
        offset = (start + size + 3) & ~3
        if name == 'TRAILER!!!':
            return
        yield name.removeprefix('./').lstrip('/'), values, payload
    raise SystemExit('FAIL: missing initramfs trailer')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--kernel-release', required=True)
    parser.add_argument('--profile', choices=('serial', 'ethernet'), default='serial')
    args = parser.parse_args()
    out = args.output.resolve()
    fit = str(out / 'cudy-wr3600-diagnostic.itb')
    dtb = str(out / 'bcm96764-cudy.dtb')
    config = (out / 'kernel.config').read_text()
    require('CONFIG_MACH_CUDY_WR3600=y' in config, 'independent board selected')
    localversion = args.kernel_release[args.kernel_release.index('-'):]
    require('CONFIG_LOCALVERSION="' + localversion + '"' in config, 'independent kernel version')
    description = command('fdtget', '-t', 's', fit, '/images/kernel', 'description')
    require(description == 'Linux ' + args.kernel_release + ' with diagnostic initramfs', 'FIT identifies the expected kernel release')
    dt_description = 'R77 CPU timer and UART device tree' if args.profile == 'serial' else 'R77 CPU timer UART and manual Ethernet test resources'
    require(command('fdtget', '-t', 's', fit, '/images/fdt', 'description') == dt_description, 'FIT identifies the selected diagnostic device-tree profile')
    require('CONFIG_BCM96764_OUTER_COHERENCY=y' not in config, 'no undefined release-kernel option')
    require('CONFIG_HIGH_RES_TIMERS=y' in config, 'high resolution timers enabled')
    for prop in ('load', 'entry'):
        value = command('fdtget', '-t', 'x', fit, '/images/kernel', prop)
        require(int(value, 16) == 0x108000, 'FIT kernel ' + prop + ' is 0x108000')
    default = command('fdtget', '-t', 's', fit, '/configurations', 'default')
    require(default == 'conf_cudy_r77', 'FIT default configuration selected')
    for name in ('kernel', 'fdt'):
        require(command('fdtget', '-t', 's', fit, '/configurations/' + default, name) == name, 'FIT configuration references the ' + name + ' image')
    require(command('fdtget', '-t', 'x', dtb, '/serial@ff812000', 'reg') == 'ff812000 1000', 'UART matches the vendor periph mapping')
    require(command('fdtget', '-t', 'x', dtb, '/memory@0', 'reg') == '0 20000000', '512 MiB RAM matches the factory live device tree')
    require(command('fdtget', '-t', 'x', dtb, '/ccb@81201000', 'reg') == '81201000 80', 'CCB register window matches the factory live device tree')
    require('rdinit=/init' in command('fdtget', '-t', 's', dtb, '/chosen', 'bootargs'), 'diagnostic init selected')
    nodes = command('fdtget', '-l', dtb, '/').splitlines()
    require(not any(any(word in node for word in ('nand', 'spi', 'pcie', 'wifi')) for node in nodes), 'diagnostic DT excludes flash, PCIe and Wi-Fi devices')
    if args.profile == 'serial':
        require(not any('ethernet' in node for node in nodes), 'serial profile excludes Ethernet devices')
    else:
        resources = {
            '/pmc@ffb20000': 'ffb20000 240',
            '/ethernet@80340000': '80340400 2c 80342000 1288 80344000 e60 80340000 5c',
            '/switch@80200000': '80200000 72724 80274000 20 80286000 10 80281024 4 80281018 4',
            '/serdes@80282000': '80282000 1300',
            '/ethernet-phy-top@80280000': '80280000 200',
            '/gpio@ff800500': 'ff800500 20 ff800520 20',
        }
        for node, reg in resources.items():
            require(command('fdtget', '-t', 'x', dtb, node, 'reg') == reg, node + ' matches factory physical resources')
        resource_names = {
            '/pmc@ffb20000': 'procmon',
            '/ethernet@80340000': 'systemport-rbuf-base systemport-rdma-base systemport-tdma-base systemport-topctrl-base',
            '/switch@80200000': 'switchcore-base switchreg-base switchmdio-base sphy-ctrl phy-test-ctrl',
            '/gpio@ff800500': 'gpio-dir gpio-data',
        }
        for node, names in resource_names.items():
            require(command('fdtget', '-t', 's', dtb, node, 'reg-names') == names, node + ' resource names preserve the driver mapping order')
        require(command('fdtget', '-t', 'u', dtb, '/switch@80200000', 'phy_base') == '8', 'R77 internal GPHY base is 8')
        require(command('fdtget', '-t', 'u', dtb, '/switch@80200000', 'phy_wkard_timeout') == '25000', 'R77 PHY power-up workaround delay is retained')
        props = command('fdtget', '-p', dtb, '/ethernet@80340000').splitlines()
        require('dma-coherent' not in props, 'SYSTEMPORT uses the noncoherent ARM DMA API path')
    raw = (out / 'Image').read_bytes()
    compressed = (out / 'Image.lzma').read_bytes()
    require(0x108000 + len(raw) < 0x02000000, 'decompressed kernel fits below the TFTP FIT load address')
    elf = (out / 'vmlinux').read_bytes()
    require(elf[:6] == b'\x7fELF\x01\x01' and struct.unpack_from('<H', elf, 18)[0] == 40, 'vmlinux is a little-endian 32-bit ARM ELF')
    require(struct.unpack_from('<I', elf, 24)[0] == 0xc0108000, 'ELF entry matches the physical FIT entry and ARM virtual offset')
    require(lzma.decompress(compressed, format=lzma.FORMAT_ALONE) == raw, 'LZMA round trip preserves the kernel Image')
    # Verify that the FIT hashes cover the actual embedded data.
    for node, expected in (('kernel', compressed), ('fdt', (out / 'bcm96764-cudy.dtb').read_bytes())):
        encoded = command('fdtget', '-t', 'bx', fit, '/images/' + node, 'data')
        embedded = bytes(int(value, 16) for value in encoded.split())
        require(embedded == expected, 'FIT embeds the expected ' + node)
        encoded_hash = command('fdtget', '-t', 'bx', fit, '/images/' + node + '/hash-1', 'value')
        require(bytes(int(value, 16) for value in encoded_hash.split()) == hashlib.sha256(embedded).digest(), 'FIT ' + node + ' hash matches')
    entries = {name: (values, payload) for name, values, payload in cpio_entries((out / 'initramfs.cpio').read_bytes())}
    require(all(name in entries for name in ('init', 'bin/busybox', 'bin/sh', 'dev/console', 'proc', 'sys')), 'initramfs contains init, its interpreter, and mount points')
    require(entries['init'][1].startswith(b'#!/bin/sh\n'), '/init uses the packaged shell')
    inputs = Path(__file__).resolve().parent.parent / 'kernel' / 'independent'
    require(entries['init'][1] == (inputs / 'init').read_bytes(), 'packaged init matches the current source')
    if (out / 'busybox.config').is_file():
        busybox_config = (out / 'busybox.config').read_text()
        for option in ('STATIC', 'SETSID', 'CTTYHACK'):
            require('CONFIG_' + option + '=y' in busybox_config, 'BusyBox enables ' + option)
        require(b'setsid cttyhack sh -i' in entries['init'][1], 'diagnostic shell acquires a controlling terminal')
        if args.profile == 'ethernet':
            for option in ('IP', 'HTTPD', 'SEQ', 'SHA256SUM'):
                require('CONFIG_' + option + '=y' in busybox_config, 'Ethernet test tool enabled: ' + option)
            require('bin/ethernet-start' in entries and b'insmod' not in entries['init'][1], 'Ethernet activation is packaged and remains manual')
            require(entries['bin/ethernet-start'][1] == (inputs / 'ethernet-start').read_bytes(), 'packaged Ethernet test helper matches the current source')
    require(stat.S_ISLNK(entries['bin/sh'][0][1]) and entries['bin/sh'][1].rstrip(b'\0') == b'busybox', '/bin/sh resolves to BusyBox')
    require(all(values[2:4] == [0, 0] for values, _ in entries.values()), 'initramfs entries are owned by root')
    console = entries['dev/console'][0]
    require(stat.S_ISCHR(console[1]) and console[9:11] == [5, 1], 'console has the correct device numbers')
    busybox = entries['bin/busybox'][1]
    require(busybox[:5] == b'\x7fELF\x01' and struct.unpack_from('<H', busybox, 18)[0] == 40, 'BusyBox is a 32-bit ARM ELF')
    modules = [name for name in entries if name.endswith('.ko')]
    require(all(name.startswith('lib/modules/' + args.kernel_release + '/') for name in modules), 'all packaged modules belong to the expected release')
    require(all(('vermagic=' + args.kernel_release + ' ').encode() in entries[name][1] for name in modules), 'all packaged module vermagic values match the kernel')
    require(any(name.endswith('/enet6764.ko') for name in modules), 'Ethernet module is packaged')
    require(any(name.endswith('/bcm_shim.ko') for name in modules), 'compatibility module is packaged')
    require(not any(name.endswith('/' + blob + '.ko') for name in modules for blob in ('wl', 'hnd', 'wlshared')), 'no proprietary Wi-Fi blobs in the diagnostic image')
    print('Artifact validation complete: %d initramfs entries, %d modules.' % (len(entries), len(modules)))


if __name__ == '__main__':
    main()
