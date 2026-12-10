#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate the built WR3600 OpenWrt RAM image before offering it over TFTP."""
import argparse
import gzip
import hashlib
import json
import lzma
import posixpath
import re
from pathlib import Path
import stat
import struct
import subprocess
import zlib

from check_port import cpio_entries, require


def fdt(path, node, prop, kind='s'):
    return subprocess.check_output(['fdtget', '-t', kind, str(path), node, prop], text=True).strip()


def blob(path, node, prop='data'):
    return bytes(int(x, 16) for x in fdt(path, node, prop, 'bx').split())


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('output', type=Path)
    ap.add_argument('--profile', choices=('lan', 'wifi'), default='lan')
    ap.add_argument('--storage', choices=('none', 'read-only', 'read-only-ubi'), default='none')
    ap.add_argument('--installed-companion', action='store_true',
                    help='Read-only Wi-Fi11 RAM companion: accepts bootloader arguments and includes UBIFS')
    ap.add_argument('--openwrt-25', action='store_true',
                    help='OpenWrt 25.12.6 and Linux 6.12.112 diagnostics')
    args = ap.parse_args()
    out = args.output.resolve()
    wifi = args.profile == 'wifi'
    storage = args.storage != 'none'
    ubi = args.storage == 'read-only-ubi'
    companion = args.installed_companion
    require(not args.openwrt_25 or (ubi and not companion),
            'OpenWrt 25.12 diagnostics require RAM with read-only UBI')
    openwrt_version, kernel_version = ('25.12.6', '6.12.112') if args.openwrt_25 else ('24.10.8', '6.6.144')
    require(not companion or (wifi and ubi), 'installed-format companion requires Wi-Fi and read-only UBI')
    require(not storage or not wifi or ubi, 'combined Wi-Fi/storage uses the explicit read-only UBI profile')
    fit = out / ('cudy-wr3600-openwrt-wifi.itb' if wifi else 'cudy-wr3600-openwrt-ram.itb')
    dtb = out / 'bcm96764-cudy.dtb'
    config = (out / 'kernel.config').read_text().splitlines()
    for line in ('CONFIG_MACH_CUDY_WR3600=y', 'CONFIG_SMP=y', 'CONFIG_NR_CPUS=4',
                 'CONFIG_SERIAL_AMBA_PL011_CONSOLE=y', 'CONFIG_ARM_ARCH_TIMER=y',
                 'CONFIG_HIGH_RES_TIMERS=y', 'CONFIG_LOCALVERSION=""',
                 'CONFIG_INITRAMFS_COMPRESSION_GZIP=y'):
        require(line in config, line)
    if companion:
        require('CONFIG_CMDLINE_FROM_BOOTLOADER=y' in config and 'CONFIG_CMDLINE_FORCE=y' not in config,
                'companion accepts bootloader arguments for external-root testing')
        require('rdinit=' not in next(line for line in config if line.startswith('CONFIG_CMDLINE=')),
                'fallback kernel command line does not force initramfs startup')
        require('rdinit=/init' in fdt(dtb, '/chosen', 'bootargs') and 'ubi.mtd=' not in fdt(dtb, '/chosen', 'bootargs'),
                'RAM companion DT explicitly starts initramfs without automatic UBI attach')
    else:
        require('CONFIG_CMDLINE_FORCE=y' in config, 'CONFIG_CMDLINE_FORCE=y')
    require('CONFIG_ARM_LPAE=y' not in config, 'proven 32-bit physical DMA layout retained')
    require(fdt(fit, '/configurations', 'default') == 'conf_cudy_r77', 'expected default FIT configuration')
    for kind, node in [('kernel', 'kernel-1'), ('fdt', 'fdt-1')]:
        require(fdt(fit, '/configurations/conf_cudy_r77', kind) == node, 'FIT references ' + node)
        payload = blob(fit, '/images/' + node)
        children = subprocess.check_output(['fdtget', '-l', str(fit), '/images/' + node], text=True).splitlines()
        algorithms = []
        for child in children:
            require(child.startswith('hash-'), 'expected FIT hash node: ' + child)
            hash_node = '/images/' + node + '/' + child
            algorithm = fdt(fit, hash_node, 'algo')
            algorithms.append(algorithm)
            if algorithm == 'sha256':
                digest = hashlib.sha256(payload).digest()
            elif algorithm == 'crc32':
                digest = struct.pack('>I', zlib.crc32(payload) & 0xffffffff)
            else:
                raise SystemExit('FAIL: unexpected FIT hash algorithm: ' + algorithm)
            require(blob(fit, hash_node, 'value') == digest, node + ' embedded ' + algorithm + ' matches')
        require('sha256' in algorithms, node + ' includes SHA-256 integrity verification')
        if kind == 'fdt':
            require(payload == dtb.read_bytes(), 'FIT device tree matches exported artifact')
        else:
            require(fdt(fit, '/images/' + node, 'compression') == 'lzma', 'FIT kernel compression is LZMA')
            raw = lzma.decompress(payload, format=lzma.FORMAT_ALONE)
            require(raw == (out / 'Image').read_bytes(), 'FIT expands to the exported kernel Image')
    for prop in ('load', 'entry'):
        require(int(fdt(fit, '/images/kernel-1', prop, 'x'), 16) == 0x108000, 'kernel ' + prop + ' is 0x108000')
    require(0x108000 + len(raw) < 0x04000000, 'expanded kernel ends below the 0x04000000 TFTP container')
    require(0x04000000 + fit.stat().st_size < 0x07f00000, 'FIT container ends below the bootloader DT relocation area')
    elf = (out / 'vmlinux-initramfs').read_bytes()
    require(elf[:6] == b'\x7fELF\x01\x01' and struct.unpack_from('<H', elf, 18)[0] == 40, 'kernel ELF is little-endian ARM32')
    require(struct.unpack_from('<I', elf, 24)[0] == 0xc0108000, 'ELF entry agrees with FIT physical entry')
    if 'CONFIG_BCM6764_OUTER_SHAREABLE=y' in config:
        import modvermagic as mv_arm
        from check_vendor_wifi import symbols as arm_symbols
        arm = (out / 'arm-proc-v7.o').read_bytes()
        syms = dict(arm_symbols(arm))
        require(syms['PRRR'][1] == 0x000a81a8 and syms['NMRR'][1] == 0x555540e0,
                'compiled ARM memory attributes match the Cudy GPL outer-coherency branch')
        sections, _, _ = mv_arm.parse_elf(arm)
        fn = syms['cpu_v7_switch_mm']
        section = sections[fn[5]]
        start = section['off'] + fn[1] - section['addr']
        code = arm[start:start + 24]
        require(struct.unpack_from('<I', code, 4)[0] == 0xe380004a,
                'compiled SMP TTBR flags are outer-shareable (0x4a; NOS cleared)')
        require(code in raw, 'validated outer-shareable context-switch code is linked into the boot Image')
    require(fdt(dtb, '/', 'compatible').split()[0] == 'cudy,wr3600-v1', 'device tree identifies the board to OpenWrt')
    resources = {
        '/memory@0': '0 20000000', '/serial@ff812000': 'ff812000 1000',
        '/ccb@81201000': '81201000 80', '/pmc@ffb20000': 'ffb20000 240',
        '/switch@80200000': '80200000 72724 80274000 20 80286000 10 80281024 4 80281018 4',
        '/serdes@80282000': '80282000 1300', '/ethernet-phy-top@80280000': '80280000 200',
        '/gpio@ff800500': 'ff800500 20 ff800520 20',
    }
    for node, reg in resources.items():
        require(fdt(dtb, node, 'reg', 'x') == reg, node + ' matches the tested resources')
    nodes = subprocess.check_output(['fdtget', '-l', str(dtb), '/'], text=True).splitlines()
    forbidden = ('nand', 'spi@') if wifi else ('nand', 'spi@', 'pcie', 'wifi')
    checked_nodes = [node for node in nodes if not (storage and node == 'spi@ff801000')]
    require(not any(word in node.lower() for node in checked_nodes for word in forbidden), 'no unapproved controller nodes for this RAM profile')
    if storage:
        require(nodes.count('spi@ff801000') == 1, 'exactly the audited HSSPI controller is exposed')
        spi = '/spi@ff801000'
        flash = spi + '/flash@0'
        require(fdt(dtb, spi, 'compatible').split() == ['brcm,bcm6764-hsspi', 'brcm,bcmbca-hsspi-v1.1'],
                'HSSPI polling exception is restricted to this board controller')
        require(fdt(dtb, spi, 'reg', 'x') == 'ff801000 600 ff802610 4', 'HSSPI registers match factory DT and GPL')
        spi_props = subprocess.check_output(['fdtget', '-p', str(dtb), spi], text=True).splitlines()
        require('interrupts' not in spi_props, 'polling uses no guessed interrupt')
        require(fdt(dtb, '/clock-hsspi', 'clock-frequency', 'i') == '200000000', 'factory 200 MHz SPI reference clock')
        require(fdt(dtb, flash, 'compatible') == 'spi-nand', 'native SPI-NAND core selected')
        flash_props = subprocess.check_output(['fdtget', '-p', str(dtb), flash], text=True).splitlines()
        require('cudy,read-only-diagnostic' in flash_props, 'master MTD read-only guard explicitly requested')
        require(fdt(dtb, flash, 'spi-max-frequency', 'i') == '10000000', 'conservative 10 MHz initial flash transfers')
        for prop in ('spi-tx-bus-width', 'spi-rx-bus-width'):
            require(fdt(dtb, flash, prop, 'i') == '1', 'initial flash transfer uses a single data lane')
        for unit, label, reg in [('0', 'loader', '0 200000'), ('200000', 'bdinfo', '200000 40000'),
                                 ('240000', 'image', '240000 7cc0000')]:
            node = flash + '/partitions/partition@' + unit
            require(fdt(dtb, node, 'label') == label and fdt(dtb, node, 'reg', 'x') == reg,
                    'physical partition geometry: ' + label)
            props = subprocess.check_output(['fdtget', '-p', str(dtb), node], text=True).splitlines()
            require('read-only' in props, label + ' independently requests read-only partition access')
        for line in ('CONFIG_SPI_BCMBCA_HSSPI=y', 'CONFIG_MTD_SPI_NAND=y',
                     'CONFIG_MTD_PARTITIONED_MASTER=y', 'CONFIG_MTD_OF_PARTS=y', 'CONFIG_MTD_BLOCK_RO=y'):
            require(line in config, 'built-in storage support: ' + line)
        require('CONFIG_MTD_CMDLINE_PARTS=y' not in config, 'command-line partition replacement is disabled')
        if companion:
            require('CONFIG_UBIFS_FS=y' in config, 'UBIFS is built in for installed-format development')
        else:
            require(not any(line in config for line in ('CONFIG_UBIFS_FS=y', 'CONFIG_UBIFS_FS=m')),
                    'UBIFS is disabled in the original storage diagnostic')
        if ubi:
            for line in ('CONFIG_MTD_UBI=y', 'CONFIG_MTD_UBI_BLOCK=y', 'CONFIG_MTD_UBI_BEB_LIMIT=20'):
                require(line in config, 'read-only UBI test support: ' + line)
            require('CONFIG_MTD_UBI_GLUEBI=y' not in config and 'CONFIG_MTD_UBI_FASTMAP=y' not in config,
                    'UBI test uses direct volume nodes without gluebi or fastmap')
            require('ubi.mtd=' not in fdt(dtb, '/chosen', 'bootargs') and
                    not any('ubi.mtd=' in line for line in config if line.startswith('CONFIG_CMDLINE=')),
                    'UBI attach remains an explicit diagnostic step, not a boot action')
        else:
            require('CONFIG_MTD_UBI=y' not in config and 'CONFIG_MTD_UBI=m' not in config,
                    'first raw-NAND diagnostic has no UBI support')
        require(b'CUDY_STORAGE_RO: master and partitions reject writes' in raw,
                'read-only master registration guard is linked into the boot kernel')
    if wifi:
        require(sorted(n for n in nodes if 'pcie' in n or 'wifi' in n) == ['vpcie@90000000', 'vpcie@98000000'],
                'exactly the two audited virtual radio buses are exposed')
        for unit, base, cfg, devid, first_irq in [(0, 0x90000000, 0x800e0000, 0x603b, 96),
                                                (1, 0x98000000, 0x800f0000, 0x6038, 106)]:
            node = '/vpcie@' + format(base, 'x')
            require(fdt(dtb, node, 'compatible') == 'brcm,bcm963xx-vpcie', node + ' vendor bus binding')
            require(fdt(dtb, node, 'reg', 'x') == f'{base:x} 8000000 {cfg:x} 100', node + ' factory physical address ranges')
            for prop, value in [('linux,pci-domain', unit), ('brcm,coreid', unit), ('brcm,devid', devid)]:
                require(int(fdt(dtb, node, prop, 'x'), 16) == value, node + ' ' + prop)
            irq = [int(x, 16) for x in fdt(dtb, node, 'interrupts', 'x').split()]
            expected_irq = [v for offset in (0, 1, 2, 5, 3, 4, 6, 7, 8, 9) for v in (0, first_irq + offset, 4)]
            require(irq == expected_irq, node + ' ten factory SPI interrupts in the original order')
    sysport = '/ethernet@80340000'
    sysport_reg = fdt(dtb, sysport, 'reg', 'x')
    ethernet_windows = '80340400 2c 80342000 1288 80344000 e60 80340000 5c'
    ethernet_names = [
        'systemport-rbuf-base', 'systemport-rdma-base',
        'systemport-tdma-base', 'systemport-topctrl-base',
    ]
    props = subprocess.check_output(['fdtget', '-p', str(dtb), sysport], text=True).splitlines()
    if sysport_reg == ethernet_windows:
        require('interrupts' not in props and 'interrupt-names' not in props,
                'legacy Ethernet DT has no SysPort IRQ resources')
    else:
        require(sysport_reg == ethernet_windows + ' 80346000 2200 80348200 600',
                'SysPort includes the audited SPE and interrupt register windows')
        ethernet_names += ['systemport-spe-base', 'systemport-intc-base']
        require(fdt(dtb, sysport, 'interrupts', 'x') == '0 4c 4 0 4d 4 0 4e 4 0 4f 4 0 50 4 0 51 4',
                'SysPort declares the six factory level-high SPI interrupts')
        require(fdt(dtb, sysport, 'interrupt-names').split() == [f'sysport-irq-{i}' for i in range(6)],
                'SysPort IRQ names match the factory order')
    require(fdt(dtb, sysport, 'reg-names').split() == ethernet_names,
            'SysPort register names match the validated layout')
    require('dma-coherent' not in props, 'Ethernet retains the tested noncoherent DMA API path')
    archive = (out / 'initramfs.cpio.gz').read_bytes()
    cpio = gzip.decompress(archive)
    require(archive in raw, 'validated compressed root filesystem is embedded in the kernel')
    entries = {name: (values, data) for name, values, data in cpio_entries(cpio)}
    selection = (out / 'openwrt.config').read_text()
    has_panel = not args.openwrt_25 or 'CONFIG_PACKAGE_luci-app-zapret-manager=y' in selection.splitlines()
    wifi_driver = args.openwrt_25 and 'CONFIG_PACKAGE_kmod-cudy-wifi-vendor=y' in selection.splitlines()

    def content(path, seen=0):
        if seen >= 10:
            raise SystemExit('FAIL: symlink loop at ' + path)
        require(path in entries, 'root filesystem contains ' + path)
        if stat.S_ISLNK(entries[path][0][1]):
            target = entries[path][1].decode().rstrip('\0')
            return content(posixpath.normpath(posixpath.join(posixpath.dirname(path), target)).lstrip('/'), seen + 1)
        return entries[path][1]

    if storage:
        require(content('etc/cudy-storage-mode') == (args.storage + '\n').encode(), 'root filesystem identifies the read-only diagnostic')
        if wifi and not args.openwrt_25:
            require(b'owrt_data' in content('lib/libfstools.so'),
                    'combined image includes target-scoped private overlay discovery')
            require(b'private owrt_data absent, using tmpfs overlay' in content('sbin/mount_root'),
                    'combined image explicitly uses RAM overlay when private volume is absent')
        if ubi:
            for name in ('ubiattach', 'ubidetach', 'ubiblock', 'ubinfo'):
                content('usr/sbin/' + name)
            require(not any(line.lstrip().startswith(b'config ') for line in content('etc/config/ubihealthd').splitlines()),
                    'flash health daemon has no enabled device instances')
            require(b'/etc/init.d/ubihealthd disable' in content('etc/uci-defaults/zz-cudy-storage-ro'),
                    'automatic flash health service is disabled before use')

    required = ['init', 'sbin/procd', 'sbin/ubusd', 'sbin/netifd', 'usr/sbin/uhttpd',
                'usr/sbin/dropbear', 'etc/board.d/02_network']
    if has_panel:
        required += ['usr/sbin/pppd', 'lib/netifd/proto/ppp.sh', 'www/cgi-bin/luci',
                     'usr/share/luci/menu.d/luci-app-zapret-manager.json',
                     'usr/share/rpcd/acl.d/luci-app-zapret-manager.json',
                     'usr/libexec/rpcd/zapret-manager', 'etc/zapret-manager.nostats',
                     'opt/zapret-manager-luci/state/watch.off']
    if args.openwrt_25:
        require(any(name.endswith('/apk') for name in entries), 'apk is packaged')
        require(not any(name.endswith('/opkg') for name in entries), 'no opkg executable')
        required += ['usr/bin/curl', 'etc/ssl/certs/ca-certificates.crt']
        if has_panel:
            required += ['usr/sbin/conntrack', 'usr/sbin/https-dns-proxy', 'etc/init.d/https-dns-proxy',
                         'usr/share/luci/menu.d/luci-app-https-dns-proxy.json']
            require(b'/etc/init.d/https-dns-proxy disable' in content('etc/uci-defaults/05-cudy-doh'),
                    'DNS-over-HTTPS is disabled before normal service startup')
        libcurl = content('usr/lib/libcurl.so.4')
        for quic_library in ('ngtcp2', 'nghttp3'):
            require(any(path.startswith(f'usr/lib/lib{quic_library}.so.') for path in entries),
                    f'{quic_library} runtime library is packaged')
            require(f'{quic_library}_version'.encode() in libcurl,
                    f'libcurl links to {quic_library}')
    for path in required:
        content(path)
    require(content('init').startswith(b'#!/bin/sh\n'), 'init uses the packaged shell')
    for path in ('bin/sh', 'sbin/procd'):
        program = content(path)
        require(program[:6] == b'\x7fELF\x01\x01' and struct.unpack_from('<H', program, 18)[0] == 40,
                path + ' resolves to a little-endian ARM32 executable')
    console = entries['dev/console'][0]
    require(stat.S_ISCHR(console[1]) and console[9:11] == [5, 1], 'initramfs console has device numbers 5:1')
    if has_panel:
        panel = json.loads((out / 'zapret-assets.json').read_text())
        require(panel['version'] == '5.083' and len(panel['files']) == 58, 'pinned manager version and all 58 panel assets')
        for asset in panel['files']:
            name = asset['path'].lstrip('/')
            data = content(name)
            require(hashlib.sha256(data).hexdigest() == asset['sha256'], 'embedded manager asset hash: ' + name)
            require(stat.S_IMODE(entries[name][0][1]) == int(asset['mode'], 8), 'manager asset permissions: ' + name)
        require(any(name.endswith('/pppoe.so') for name in entries), 'PPPoE userspace plugin is present')
    require(b'ttyAMA0::askfirst:/usr/libexec/login.sh' in content('etc/inittab'), 'serial login is configured')
    early_network = content('lib/preinit/00_preinit.conf')
    require(b'pi_ifname="eth1"' in early_network and b'pi_ip="192.168.11.1"' in early_network,
            'preinit uses the same LAN interface and address')
    release = content('etc/openwrt_release')
    require(f"DISTRIB_RELEASE='{openwrt_version}'".encode() in release,
            'userspace identifies OpenWrt ' + openwrt_version)
    if args.openwrt_25:
        require('CONFIG_LIBCURL_HTTP3=y' in selection.splitlines(),
                'curl HTTP/3 is enabled in the OpenWrt build')
    build_code = re.search(r'^CONFIG_VERSION_CODE="(cudy-(?:ram|wifi)[0-9]+|cudy-wifi13-80-r2|wr3600-owrt-v[12])"$', selection, re.M)
    require(build_code is not None, 'explicit numbered RAM build code')
    build_code = build_code.group(1)
    skb_trials = {
        'cudy-wifi44': (False, True),
        'cudy-wifi45': (True, True),
        'cudy-wifi46': (False, False),
        'cudy-wifi47': (True, False),
        'cudy-wifi48': (True, False),
        'cudy-wifi49': (True, False),
        'cudy-wifi50': (True, False),
        'cudy-wifi51': (True, False),
        'cudy-wifi52': (True, False),
    }
    release_companion = companion and wifi and build_code in ('wr3600-owrt-v1', 'wr3600-owrt-v2')
    release_v2 = build_code == 'wr3600-owrt-v2'
    shutdown_hook_builds = ('cudy-wifi17', 'cudy-wifi18', 'cudy-wifi19', 'cudy-wifi20',
                            'cudy-wifi21', 'cudy-wifi22', 'cudy-wifi23', 'cudy-wifi24',
                            'cudy-wifi25', 'cudy-wifi26', 'cudy-wifi27')
    detach_trace_builds = ('cudy-wifi16',) + shutdown_hook_builds
    post_awl_trace_builds = ('cudy-wifi15',) + detach_trace_builds
    shutdown_builds = ('cudy-wifi14',) + post_awl_trace_builds
    require(not companion or build_code in ('cudy-wifi11', 'cudy-wifi12', 'cudy-wifi13-80-r2') + shutdown_builds or release_companion,
            'installed-format companion has an explicit build code')
    require(release_companion or build_code.startswith('cudy-wifi' if wifi else 'cudy-ram'), 'build code matches the requested RAM profile')
    require(f"DISTRIB_DESCRIPTION='OpenWrt {openwrt_version} {build_code}'".encode() in release,
            'userspace identifies this independent RAM build')
    modules = [name for name in entries if name.endswith('.ko')]
    require(bool(modules) and all(name.startswith(f'lib/modules/{kernel_version}/') for name in modules),
            'all modules are in the matching kernel directory')
    require(all(f'vermagic={kernel_version} '.encode() in entries[name][1] for name in modules),
            'every packaged module has matching vermagic')
    required_modules = ['enet6764', 'serdes6764', 'extsw6764']
    if args.openwrt_25:
        required_modules.append('leds-bca-cled')
        if has_panel:
            required_modules += ['nf_conntrack_netlink', 'nfnetlink_queue', 'nft_queue',
                                 'nft_tproxy', 'nft_socket', 'tun', 'inet_diag']
        driver_modules = ('cfg80211', 'bcm_shim', 'wlshared', 'hnd', 'wl', 'h30_rx_snapshot', 'h30_bpm_live')
        for mod in driver_modules:
            require((f'lib/modules/{kernel_version}/{mod}.ko' in modules) == wifi_driver,
                    mod + ' is restricted to the Wi-Fi driver profile')
        radio_modules = ('vpcie66', 'h30_irqgate', 'h30_ubus_all')
        for mod in radio_modules:
            require((f'lib/modules/{kernel_version}/{mod}.ko' in modules) == wifi,
                    mod + ' is restricted to the radio bus profile')
        if wifi:
            for option in ('CONFIG_PCI=y', 'CONFIG_PCI_MSI=y', 'CONFIG_PCI_DOMAINS=y'):
                require(option in config, 'radio bus kernel configuration: ' + option)
            autoloads = [content(name) for name in entries
                         if name.startswith(('etc/modules.d/', 'etc/modules-boot.d/'))]
            require(not any(mod.encode() in data.split() for mod in radio_modules + driver_modules for data in autoloads),
                    'radio bus and Wi-Fi modules require manual loading')
            require('lib/firmware/cudy/board.nvm' not in entries,
                    'Wi-Fi calibration comes from the target router')
        if wifi_driver:
            from prepare_vendor_wifi import PINS

            ap_test = build_code == 'cudy-wifi614'
            require(wifi and build_code in ('cudy-wifi613', 'cudy-wifi614'),
                    'vendor driver uses an explicit 6.12 Wi-Fi profile')
            require(('CONFIG_PACKAGE_cudy-wifi-boot=y' in selection.splitlines()) == ap_test,
                    'AP startup is selected only for the AP test profile')
            require(('etc/rc.d/S99cudy-wifi-boot' in entries) == ap_test,
                    'AP startup is enabled only for the AP test profile')
            if ap_test:
                boot = content('usr/sbin/cudy-wifi-boot')
                profile = content('etc/config/cudy_wifi_boot')
                for path in ('usr/bin/wl66ctl', 'usr/sbin/wpad', 'usr/sbin/hostapd_cli',
                             'usr/share/hostap/common.uc'):
                    content(path)
                require(all(token in boot for token in (
                    b'read-only-ubi', b'/sys/class/mtd/mtd3/flags',
                    b'/sys/class/ubi/ubi0/ro_mode', b'cudy-wifi-stage selftest',
                    b'cudy-wifi-stage probe', b'/sys/module/h30_irqgate/parameters/release',
                )), 'AP startup checks read-only calibration and runs the gated driver probe')
                require(all(token in profile for token in (
                    b"enabled '1'", b"channel_2g '1'",
                    b"width_2g '20'",
                )), 'AP test profile uses channel 1 at 20 MHz on 2.4 GHz')
                require(any(f"channel_5g '{channel}'".encode() in profile for channel in (36, 44, 149)),
                        'AP test profile uses channel 36, 44, or 149 on 5 GHz')
                require((b"option width_5g '20'" in profile and b"option wide_width_5g" not in profile)
                        or (b"option width_5g '80'" in profile and b"option wide_width_5g '80'" in profile),
                        'AP test profile selects 20 or 80 MHz on 5 GHz')
            for option in ('CONFIG_CFG80211=m', 'CONFIG_CFG80211_REQUIRE_SIGNED_REGDB=y',
                           'CONFIG_CFG80211_USE_KERNEL_REGDB_KEYS=y'):
                require(option in config, 'native Wi-Fi kernel configuration: ' + option)
            require('CONFIG_PACKAGE_kmod-cfg80211=y' not in selection.splitlines(),
                    'native cfg80211 is the only wireless core')
            helper = content('usr/sbin/cudy-wifi-stage')
            require(all(token in helper for token in (
                b'6.12.112', b'calibration_hash', b'/sys/class/ubi/ubi0/ro_mode',
                b'lib/firmware/cudy/board.nvm', b'verify_vendor'
            )), 'manual loader checks target calibration and module checksums')
            board = content('etc/cudy-wifi-board')
            require(not any(key in board for key in (b'ET0_MAC=', b'WL0_MAC=', b'WL1_MAC=')),
                    'Wi-Fi identity is provisioned at runtime')
            require(b'missing or invalid WR3600 R77 factory calibration' in
                    content(f'lib/modules/{kernel_version}/bcm_shim.ko'),
                    'shim refuses missing or invalid calibration')
            content('usr/sbin/iw')
            signed = {
                'regulatory.db': '2fb33ca0074db573e05ef7dd50bb45b63c0ff98b7e852e1105ebad536fae8e6b',
                'regulatory.db.p7s': 'c941c08f51c93e46722293b85631604c3740d86c3de0c75f79aef50d2e919179',
            }
            for name, expected in signed.items():
                require(hashlib.sha256(content('lib/firmware/' + name)).hexdigest() == expected,
                        'signed regulatory input matches pin: ' + name)
            layout = json.loads(content('usr/share/cudy-wifi/native-layout.json'))
            require(layout == json.loads((out / 'native-layout.json').read_text()),
                    'packaged ABI measurements match the compiler probe')
            require(tuple(layout[key] for key in ('netdev_queue_size', 'netdev_queue_state',
                    'netdev_queue_trans_start', 'netdev_queue_xmit_lock')) == (256, 76, 72, 64),
                    'native TX queue geometry matches vendor inline accesses')
            vendor = json.loads(content('usr/share/cudy-wifi/vendor-manifest.json'))
            require(vendor['native_layout'] == layout and set(vendor['modules']) == set(PINS),
                    'vendor module preparation uses the measured ABI and pinned inputs')
            checksums = set(content('usr/share/cudy-wifi/vendor.SHA256SUMS').decode().splitlines())
            for name, item in vendor['modules'].items():
                data = content(f'lib/modules/{kernel_version}/{name}.ko')
                digest = hashlib.sha256(data).hexdigest()
                require(item['input_sha256'] == PINS[name] and digest == item['output_sha256'] and
                        f'{digest}  {name}.ko' in checksums, 'verified vendor module: ' + name)
            audit = json.loads(content('usr/share/cudy-wifi/vendor-import-audit.json'))
            require(set(audit) == set(PINS) and all(
                not (item['unresolved'] or item['incompatible_gpl_imports'] or item['unavailable_at_load'])
                for item in audit.values()), 'vendor imports pass the manual load-order audit')
    else:
        required_modules += ['ppp_generic', 'pppox', 'pppoe', 'nft_queue', 'nft_tproxy']
    for mod in required_modules:
        require(any(name.endswith('/' + mod + '.ko') for name in modules), 'module packaged: ' + mod)
    classifier_build = build_code == 'cudy-wifi43' or build_code in skb_trials
    if build_code in ('cudy-wifi41', 'cudy-wifi42') or classifier_build:
        require('cudy,streaming-rx' in props, 'streaming RX test image enables the device-tree opt-in')
    if 'cudy,streaming-rx' in props:
        enet = content(f'lib/modules/{kernel_version}/enet6764.ko')
        require(all(token in enet for token in (b'cudy,streaming-rx\0', b'sysport_rx_streaming\0',
                                                b'sysport_rx_sync_cpu_ns\0', b'sysport_rx_sync_device_ns\0')),
                'streaming SysPort RX opt-in has matching driver support and sync counters')
    if build_code == 'cudy-wifi42' or classifier_build:
        require('interrupts' in props, 'TX IRQ test image declares the SysPort IRQ resources')
        enet = content('lib/modules/6.6.144/enet6764.ko')
        require(all(token in enet for token in (
            b'sysport-irq-1\0', b'SysPort TX IRQ %d confirmed on CPU%d',
            b'parmtype=tx_irq_enabled:bool\0', b'parmtype=tx_profile_enabled:bool\0',
            b'sysport_tx_irq_completions\0', b'sysport_tx_irq_fallbacks\0',
            b'sysport_tx_copy_ns\0', b'sysport_tx_poll_ns\0', b'sysport_tx_queue_stalls\0',
        )), 'SysPort TX IRQ handler, fallback and profiling counters are packaged')
        shim = content('lib/modules/6.6.144/bcm_shim.ko')
        require(b'packets_queued credit_fallbacks' in shim and b'callback_ns callback_max_ns' in shim,
                'WLAN TX callback time, batch and credit counters are packaged')
    if classifier_build:
        require(all(token in raw for token in (
            b'cudy_lan_mode\0', b'cudy_lan_stats\0',
            b'cudy_lan_profile_enabled\0', b'cudy_lan_profile\0',
            b'station_unavailable station_contended',
        )), 'native bridge LAN classifier, controls and profiling are built in')
        require(b'cudy_lan_classifier=sysport-lan\0' in enet and
                b'cudy_lan_classifier=wlan-d3lut\0' in shim,
                'SysPort LAN and WLAN station classifier endpoints are packaged')
    if build_code in ('cudy-wifi35', 'cudy-wifi36'):
        enet = content('lib/modules/6.6.144/enet6764.ko')
        require(b'sysport-irq-0\0' in enet and b'SysPort RX IRQ %d confirmed on CPU%d' in enet,
                'SysPort ring 0 RX interrupt handler is in the image')
        boot = content('usr/sbin/cudy-wifi-boot')
        require(b'cpu=$((unit + 2))' in boot and b'/smp_affinity_list' in boot,
                'Wi-Fi boot places radio IRQs on CPUs 2 and 3')
        if build_code == 'cudy-wifi36':
            require(b'awk -v hwirq="$hwirq"' in boot and b'for irq in $radio_irqs;' in boot,
                    'Wi-Fi boot resolves radio IRQs using the stable GIC hardware IDs')
    vendor_selected = 'CONFIG_PACKAGE_kmod-cudy-wifi-vendor=y' in selection.splitlines()
    if build_code in ('cudy-wifi12', 'cudy-wifi13-80-r2') + shutdown_builds:
        import modvermagic as mv

        require(ubi and vendor_selected and 'CONFIG_PACKAGE_cudy-wifi-boot=y' in selection.splitlines(),
                'shutdown test image uses read-only NAND and boot-only Broadcom Wi-Fi')
        shim = content('lib/modules/6.6.144/bcm_shim.ko')
        require(all(token in shim for token in (b'parmtype=trace_shutdown:bool\0',
                    b'Broadcom PCI shutdown enter', b'Broadcom PCI shutdown returned')),
                'shim contains the optional per-radio shutdown trace')
        wl = content('lib/modules/6.6.144/wl.ko')
        text = mv._sec_by_name(mv.parse_elf(wl)[0], '.text')
        for address, word in ((0x3105bc, 0xe59040b8), (0x3106f4, 0xe58530b8),
                              (0x310744, 0xe59040b8), (0x31087c, 0xe58530b8)):
            require(struct.unpack_from('<I', wl, text['off'] + address - text['addr'])[0] == word,
                    'native PCI driver data instruction at ' + hex(address))
        if build_code in shutdown_builds:
            from check_vendor_wifi import symbols
            from prepare_vendor_wifi import POST_AWL_SHUTDOWN_CALLS, SHUTDOWN_CALLS, WLC_DETACH_CALLS

            names = list(symbols(wl))
            rel = mv._sec_by_name(mv.parse_elf(wl)[0], '.rel.text')
            calls = {offset: (index, kind) for offset, index, kind in mv._rel_entries(wl, rel)}
            trace_sites = SHUTDOWN_CALLS
            if build_code in post_awl_trace_builds:
                trace_sites += POST_AWL_SHUTDOWN_CALLS
            if build_code in detach_trace_builds:
                trace_sites += WLC_DETACH_CALLS
            for site, _, _, label in trace_sites:
                index, kind = calls[site]
                name, symbol = names[index]
                require(kind == mv.R_ARM_CALL and not symbol[5] and name == 'bcm_shim_shutdown_' + label,
                        'shutdown call is routed to its trace adapter: ' + label)
                require(('Broadcom shutdown ' + label + ' returned').encode() in shim,
                        'shutdown adapter logs its return: ' + label)
            require(b'Broadcom shutdown free_netdev returned' in shim, 'netdev release trace is packaged')
            if build_code in ('cudy-wifi23', 'cudy-wifi24', 'cudy-wifi25', 'cudy-wifi26', 'cudy-wifi27'):
                from check_vendor_wifi import module_exports
                from prepare_vendor_wifi import CH_SWITCH_IMPORT, SCAN_IMPORTS

                exports = module_exports(shim, 'bcm_shim')
                rewritten = (*SCAN_IMPORTS, CH_SWITCH_IMPORT) if build_code == 'cudy-wifi27' else SCAN_IMPORTS
                for symbol, addresses in rewritten:
                    wrapper = 'bcm419_' + symbol
                    require(all(names[calls[site][0]][0] == wrapper and calls[site][1] == mv.R_ARM_CALL
                                for site in addresses) and wrapper in exports and
                            not exports[wrapper]['gpl'],
                            'legacy cfg80211 call is routed to its shim export: ' + symbol)
            if build_code == 'cudy-wifi18':
                require(all(token in shim for token in (
                        b'parmtype=wl1_gpio_skip_unchanged:bool\0',
                        b'BCM6038 control read enter', b'BCM6038 control already clear',
                        b'BCM6038 control needs the original write')),
                        'optional BCM6038 GPIO read-before-write experiment is present')
    if not vendor_selected:
        require(not any(name.endswith('/' + mod + '.ko') for name in modules for mod in ('wl', 'hnd', 'wlshared')), 'vendor modules excluded from this native-only test profile')
    if wifi and not args.openwrt_25:
        for line in ('CONFIG_CFG80211=m', 'CONFIG_CFG80211_REQUIRE_SIGNED_REGDB=y',
                     'CONFIG_CFG80211_USE_KERNEL_REGDB_KEYS=y', 'CONFIG_PCI=y'):
            require(line in config, 'Wi-Fi kernel configuration: ' + line)
        experimental = ('bcm_shim', 'vpcie66', 'wlprobe66', 'h30_ubus_all', 'h30_irqgate', 'h30_bpm_live')
        for mod in experimental + ('cfg80211',):
            content('lib/modules/6.6.144/' + mod + '.ko')
        content('usr/sbin/iw')
        content('usr/sbin/hostapd')
        helper = content('usr/sbin/cudy-wifi-stage')
        if build_code in ('cudy-wifi48', 'cudy-wifi49', 'cudy-wifi50', 'cudy-wifi51', 'cudy-wifi52'):
            country_rows = content('usr/share/cudy-wifi/cudy-ap-channels')
            ru = next(row.split() for row in country_rows.splitlines()
                      if row.startswith(b'RU '))
            menu = json.loads(content('usr/share/luci/menu.d/cudy-wifi-settings.json'))
            view_path = menu['admin/network/cudy_wifi_settings']['action']['path']
            view = content('www/luci-static/resources/view/' + view_path + '.js')
            boot = content('usr/sbin/cudy-wifi-boot')
            expanded = b'first_160_channel()' in boot
            expected_160 = 0xff if expanded else 1
            require(tuple(map(int, ru[3:])) ==
                    (0x1ff00ff, 0xff00ff, 0xff00ff, expected_160),
                    'RU AP channel table includes the permitted upper channels')
            expected_view = b'149, 153, 157, 161, 165'
            expected_boot = b'149|153|157|161|165'
            if expanded:
                expected_view += b', 169, 173, 177'
                expected_boot += b'|169|173|177'
            require(expected_view + b' ]' in view and expected_boot + b')' in boot,
                    'LuCI and boot loader accept the expanded 5 GHz catalog')
        if build_code in ('cudy-wifi50', 'cudy-wifi51'):
            require(all(token in shim for token in (
                b'parmtype=mgmt_trace:bool\0',
                b'parmtype=cfg_call_trace:bool\0',
                b'subtype=%u auth_alg=%d auth_txn=%d status=%d',
                b'mgmt TX-status cookie=0x%llx len=%zu ack=%d',
            )), 'shim includes runtime authentication and association tracing')
        if build_code == 'cudy-wifi38':
            require('etc/cudy-parallel-prep' in entries, 'packet preparation test image enables the opt-in')
        if build_code == 'cudy-wifi39':
            shim = content('lib/modules/6.6.144/bcm_shim.ko')
            require('etc/cudy-archer-tx' in entries and 'etc/cudy-parallel-prep' not in entries and
                    b'parmtype=archer_tx_bypass:bool\0' in shim,
                    'LAN handoff comparison starts enabled with synchronous packet preparation')
        if build_code in ('cudy-wifi40', 'cudy-wifi41', 'cudy-wifi42', 'cudy-wifi43'):
            shim = content('lib/modules/6.6.144/bcm_shim.ko')
            enet = content('lib/modules/6.6.144/enet6764.ko')
            require('etc/cudy-lan-profile' in entries and 'etc/cudy-archer-tx' in entries and
                    'etc/cudy-parallel-prep' not in entries and
                    b'tx_profile_enabled="$tx_profile"' in helper and
                    b'archer_tx_wait_profile' in shim and b'sysport_rx_budget_hits' in enet and
                    b'parmtype=rx_profile_enabled:bool\0' in enet,
                    'LAN profiling image includes SysPort RX, WLAN TX and callback wait counters')
        if build_code in skb_trials:
            fast_path, profiling = skb_trials[build_code]
            require(
                'CONFIG_PACKAGE_cudy-wifi-boot=y' in selection.splitlines(),
                'reduced-copy trial uses the automatic Wi-Fi boot profile',
            )
            for marker, enabled in (
                ('cudy-skb-fast-path', fast_path),
                ('cudy-lan-profile', profiling),
                ('cudy-archer-tx', True),
                ('cudy-archer-rx', False),
                ('cudy-parallel-prep', False),
            ):
                require((f'etc/{marker}' in entries) == enabled,
                        f'RAM marker {marker} matches {build_code} ({enabled})')
            cmdline = next(
                line for line in config if line.startswith('CONFIG_CMDLINE=')
            )
            require('cudy_rx_batch=' not in cmdline,
                    'RAM command line leaves the bundled RX options off')
            require(all(token in helper for token in (
                b'skb_fast_path=$rx_batch',
                b'if [ -f /etc/cudy-skb-fast-path ]; then skb_fast_path=1; fi',
                (
                    b'skb_fast_path="$skb_fast_path" '
                    b'skb_rx_batch="$rx_batch" skb_rx_pool="$rx_batch"'
                ),
                b'tx_profile_enabled="$tx_profile"',
                b'parallel_packet_prep="$parallel_prep"',
                b'archer_tx_handoff="$archer_tx"', b'skb_tx_room_selftest=1',
            )), 'loader enables reduced-copy translation independently')
            require(all(token in shim for token in (
                b'parmtype=skb_fast_path:bool\0', b'parmtype=skb_tx_cache:bool\0',
                b'parmtype=skb_rx_batch:bool\0', b'parmtype=skb_rx_pool:bool\0',
                b'parmtype=parallel_packet_prep:bool\0',
                b'parmtype=archer_tx_bypass:bool\0',
                b'parmtype=tx_profile_enabled:bool\0',
                b'SKB419_TX_ROOM PASS', b'SKB419_RX_CLASSIFY PASS',
                b'calls direct fallback cached',
                b'import_samples driver_samples import_ns',
                b'archer_tx_wait_profile',
            )) and all(token in enet for token in (
                b'sysport_rx_budget_hits\0', b'parmtype=rx_profile_enabled:bool\0',
            )), 'WLAN shim self-tests and LAN timing counters are packaged')
        if 'etc/cudy-parallel-prep' in entries:
            shim = content('lib/modules/6.6.144/bcm_shim.ko')
            require(b'parallel_packet_prep="$parallel_prep"' in helper and
                    b'parmtype=parallel_packet_prep:bool\0' in shim and b'packet_prep_stats' in shim,
                    'parallel WLAN packet preparation and counters are in the image')
        if b'SKB419_TX_ROOM' in helper:
            require(b'skb_tx_room_selftest=1' in helper,
                    'manual loader requires the TX reserve regression self-test')
            require(b'SKB419_TX_ROOM PASS' in content('lib/modules/6.6.144/bcm_shim.ko'),
                    'TX cached-header, VLAN and ownership regression fixture is linked into the shim')
        require(b'selftest)' in helper and b'radios)' in helper, 'explicit manual Wi-Fi stages packaged')
        require(stat.S_IMODE(entries['usr/sbin/cudy-wifi-stage'][0][1]) == 0o755, 'Wi-Fi helper executable with correct permissions')
        autoloads = [content(name) for name in entries if name.startswith(('etc/modules.d/', 'etc/modules-boot.d/'))]
        require(not any(mod.encode() in data for mod in experimental for data in autoloads), 'experimental Wi-Fi modules are never autoloaded')
        if 'CONFIG_PACKAGE_cudy-wifi-boot=y' in selection.splitlines():
            boot = content('usr/sbin/cudy-wifi-boot')
            init = content('etc/init.d/cudy-wifi-boot')
            profile = content('etc/config/cudy_wifi_boot').decode('ascii')
            require(stat.S_IMODE(entries['etc/config/cudy_wifi_boot'][0][1]) == 0o600,
                    'embedded Wi-Fi keys have root-only permissions')
            require("option enabled '1'" in profile and "option country 'RU'" in profile,
                    'boot-only Wi-Fi explicitly enabled with RU profile')
            if build_code in skb_trials:
                require("option wide_width_5g '80'" in profile,
                        'reduced-copy trial boots with the 80 MHz Wi-Fi profile')
            if build_code in ('cudy-wifi49', 'cudy-wifi50', 'cudy-wifi51'):
                require("option security_5g 'wpa2wpa3'" in profile,
                        '5 GHz boot profile selects WPA2/WPA3 transition mode')
            if build_code == 'cudy-wifi52':
                require(all(f"option psk_{band} '" in profile for band in ('2g', '5g'))
                        and 'option sae_password_hex_' not in profile,
                        'both bands boot with WPA2 credentials')
                wifi_ui = view
                require(all(mode not in wifi_ui for mode in (b"value: 'wpa3'", b"value: 'wpa2wpa3'")),
                        'LuCI hides unavailable SAE modes')
            if build_code == 'cudy-wifi51':
                require(b'driver_params=force_connect_cmd=1' in boot and
                        b'force_connect_cmd=1\0' in content('usr/sbin/wpad'),
                        'SAE AP enables hostapd external-auth completion')
            if build_code in shutdown_hook_builds:
                require("option shutdown_5g_first '1'" in profile and
                        b'shutdown_ap 5g wl0' in boot and b'shutdown_ap 2g wl1' in boot and
                        boot.index(b'shutdown_ap 5g wl0') < boot.index(b'shutdown_ap 2g wl1'),
                        'shutdown hook stops 5 GHz before 2.4 GHz')
                shutdown_link = entries.get('etc/rc.d/K01cudy-wifi-boot')
                require(shutdown_link is not None and stat.S_ISLNK(shutdown_link[0][1]) and
                        shutdown_link[1].rstrip(b'\0') == b'../init.d/cudy-wifi-boot' and
                        b'/usr/sbin/cudy-wifi-boot shutdown' in init,
                        'procd invokes the ordered AP stop during normal shutdown')
            if build_code == 'cudy-wifi13-80-r2':
                require("option width_5g '80'" in profile and all(token in boot for token in (
                        b'ieee80211ac=1', b'vht_oper_chwidth=1', b'vht_oper_centr_freq_seg0_idx=42',
                        b'AP did not retain')),
                        '80 MHz profile requests VHT80 and verifies driver width after AP startup')
                require('CONFIG_DRIVER_11AC_SUPPORT=y' in selection.splitlines() and
                        all(token in content('usr/sbin/wpad') for token in (
                            b'ieee80211ac\0', b'vht_oper_chwidth\0', b'vht_oper_centr_freq_seg0_idx\0')),
                        'packaged hostapd handles the VHT settings')
            for band in ('2g', '5g'):
                ssid = re.search(rf"option ssid2_{band} '([0-9a-f]+)'", profile)
                require(ssid is not None and 2 <= len(ssid[1]) <= 64 and len(ssid[1]) % 2 == 0,
                        'validated embedded SSID for ' + band)
                transition = f"option security_{band} 'wpa2wpa3'" in profile
                if transition or f"option security_{band} 'wpa3'" in profile:
                    key = re.search(rf"option sae_password_hex_{band} '((?:[0-9a-f]{{2}}){{8,63}})'", profile)
                    require(key is not None and all(32 <= byte <= 126 for byte in bytes.fromhex(key[1])),
                            'validated embedded SAE credential for ' + band)
                    security = content('usr/libexec/cudy-wifi-security')
                    wpad = content('usr/sbin/wpad')
                    if transition:
                        require(b"WPA-PSK SAE" in security and
                                b'sae_require_mfp=1' in security and
                                b'sae_require_mfp\0' in wpad,
                                'packaged hostapd supports SAE transition MFP')
                    else:
                        pure_sae = (b'wpa_key_mgmt=SAE' in security and
                                    b'ieee80211w=2' in security) or (
                                        b'akm=SAE mfp=2' in security and
                                        b'ieee80211w=%s' in security)
                        require(pure_sae and b'sae_pwe\0' in wpad,
                                'packaged hostapd enables SAE with required MFP')
                elif f"option security_{band} 'open'" not in profile:
                    require(re.search(rf"option psk_{band} '[0-9a-f]{{64}}'", profile) is not None,
                            'validated embedded PSK for ' + band)
            require(all(token in boot for token in (b'cudy-wifi-stage selftest', b'cudy-wifi-stage probe',
                        b'Both APs started', b'echo 0 > /proc/bcm96764_wdt_kick_secs')),
                    'cold startup retains self-tests and only removes test deadline after AP startup')
            require(b'restart() { stop; }' in init and b'reload() { stop; }' in init,
                    'init service rejects unvalidated live restart and reload')
            require('etc/rc.d/S99cudy-wifi-boot' in entries,
                    'boot-only Wi-Fi init service is enabled in the image')
            require(entries['etc/rc.d/S99cudy-wifi-boot'][1].rstrip(b'\0') == b'../init.d/cudy-wifi-boot',
                    'boot-only Wi-Fi startup link points to its owned service')
            require(stat.S_IMODE(entries['usr/sbin/cudy-wifi-boot'][0][1]) == 0o755 and
                    stat.S_IMODE(entries['etc/init.d/cudy-wifi-boot'][0][1]) == 0o755,
                    'boot-only Wi-Fi service and helper are executable')
            provenance = json.loads((out / 'wifi-inputs.json').read_text())
            require(hashlib.sha256(content('etc/config/cudy_wifi_boot')).hexdigest() == provenance['boot_profile_sha256'],
                    'embedded Wi-Fi profile matches the staged private build input')
            require(b'Experimental Wi-Fi: live changes are unavailable.' in
                    content('www/luci-static/resources/view/network/wireless.js'),
                    'LuCI Wireless page includes the live-change and RAM-profile warning')
            require(b'CUSTOM_REG_ASYNC_SELFTEST' in helper and
                    b'CUSTOM_REG_ASYNC_SELFTEST PASS' in content('lib/modules/6.6.144/bcm_shim.ko'),
                    'boot startup requires the regulatory queue/lifetime regression test')
            if 'CONFIG_PACKAGE_cudy-wifi-settings=y' in selection.splitlines():
                backend = content('usr/libexec/rpcd/cudy-wifi-settings')
                require(backend.startswith(b'\x7fELF') and
                        b'mbedtls_pkcs5_pbkdf2_hmac_ext\0' in backend,
                        'next-boot settings backend derives WPA2 keys with the native crypto library')
                advanced_settings = b'max_clients_2g' in backend
                live_apply = b'/usr/libexec/cudy-wifi-apply\0' in backend
                if build_code in ('cudy-wifi20', 'cudy-wifi21'):
                    require(advanced_settings, 'image contains the extended Wi-Fi profile backend')
                settings_acl = json.loads(content('usr/share/rpcd/acl.d/cudy-wifi-settings.json'))['luci-cudy-wifi-settings']
                iwinfo_methods = ['assoclist', 'info'] if advanced_settings else ['assoclist']
                write_methods = ['save', 'apply'] if live_apply else ['save']
                require(settings_acl['read'] == {'ubus': {
                            'cudy-wifi-settings': ['status'], 'iwinfo': iwinfo_methods,
                            'hostapd.wl0': ['get_status', 'get_clients'], 'hostapd.wl1': ['get_status', 'get_clients']}} and
                        settings_acl['write'] == {'ubus': {'cudy-wifi-settings': write_methods}},
                        'settings ACL is restricted to profile operations and radio status')
                settings_menu = json.loads(content('usr/share/luci/menu.d/cudy-wifi-settings.json'))
                route = settings_menu['admin/network/cudy_wifi_settings']
                view_path = route['action']['path']
                versioned_view = view_path == 'network/cudy_wifi_settings_v4'
                view_v6 = view_path == 'network/cudy_wifi_settings_v6'
                view_v8 = view_path == 'network/cudy_wifi_settings_v8'
                expected_view = (view_v6 or view_v8 or
                                 (not release_v2 and view_path == 'network/cudy_wifi_settings_v5')) if live_apply else (
                    versioned_view or view_path == 'network/cudy_wifi_settings')
                require(expected_view and route['title'] == 'Wi-Fi' and
                        'uci' not in route.get('depends', {}) and 'usr/share/luci/menu.d/cudy-wifi-status.json' not in entries,
                        'one Wi-Fi page is visible without netifd wireless configuration')
                if build_code == 'cudy-wifi21':
                    require(versioned_view or live_apply, 'Wi-Fi page uses a versioned view to bypass older cached scripts')
                settings_view = content('www/luci-static/resources/view/' + view_path + '.js')
                save_label = b'Save & Apply' if live_apply else b'Save for next boot'
                require(all(token in settings_view for token in (save_label, b'get_clients', b'assoclist')) and
                        b'handleSaveApply:null' in re.sub(rb'\s+', b'', settings_view),
                        'Wi-Fi view combines live clients and WR3600 profile actions')
                if live_apply:
                    apply_helper = 'usr/libexec/cudy-wifi-apply'
                    require(stat.S_IMODE(entries[apply_helper][0][1]) == 0o755 and b'ctrl reload' in content(apply_helper),
                            'live apply uses the dedicated hostapd reload helper')
                if build_code in ('cudy-wifi22', 'cudy-wifi23', 'cudy-wifi24', 'cudy-wifi25',
                                  'cudy-wifi26', 'cudy-wifi27'):
                    channels = content('usr/share/cudy-wifi/cudy-ap-channels').decode('ascii')
                    require(live_apply and b'country_channels' in backend and b'security_2g' in backend and
                            b'Security' in settings_view and b'80 MHz (experimental)' in settings_view and
                            re.search(r'^RU \d+ \d+ \d+ \d+ \d+$', channels, re.M) and
                            sum(1 for line in channels.splitlines() if line) > 1,
                            'test image includes the advanced radio and security settings and country channel table')
                    require(all('CONFIG_DRIVER_11' + feature + '_SUPPORT=y' in selection.splitlines()
                                for feature in ('AC', 'AX')),
                            'test image enables hostapd Wi-Fi 5 and Wi-Fi 6 configuration')
                    require(b'cudy_wifi_trial=' in boot and b'rdinit=/init' in boot and b'read-only-ubi' in boot,
                            'optional startup trials are scoped to the RAM boot profile')
                if build_code in ('cudy-wifi24', 'cudy-wifi25', 'cudy-wifi26', 'cudy-wifi27'):
                    retry = b'radio_retry_deadline' if build_code == 'cudy-wifi27' else b'he_retry_deadline'
                    require(all(token in boot for token in (b'cudy_wifi_trial=vht80',
                                b'uci set cudy_wifi_boot.main.width_5g=80', retry,
                                b'vht_oper_centr_freq_seg0_idx=42')),
                            'test image includes the 5 GHz VHT80 trial and bounded HE startup retry')
                if release_v2:
                    require(all(option in profile for option in ("option width_2g '20'", "option width_5g '40'")) and
                            b'5g:auto:40' in boot and b'radio_retry_deadline' in boot and b'retry_5g_ht40' in boot,
                            'release v2 requests 20 MHz on 2.4 GHz and 40 MHz on 5 GHz')
                    require(b'80 MHz' not in settings_view and b'vht_oper_chwidth=1' not in boot,
                            'release v2 exposes only 20 and 40 MHz widths')
                if advanced_settings:
                    require(all(token in settings_view and token in boot for token in
                                (b'max_clients', b'tx_power', b'hidden', b'isolate')) and
                            b'max_num_sta=' in boot and b'ignore_broadcast_ssid=' in boot and b'ap_isolate=' in boot,
                            'Wi-Fi view and boot startup use the extended profile fields')
                migration = 'etc/uci-defaults/97-cudy-wifi-ui'
                if view_v8:
                    migration = 'etc/uci-defaults/99-cudy-wifi-settings-v8'
                elif live_apply:
                    migration = 'etc/uci-defaults/99-cudy-wifi-settings-v6' if view_v6 else 'etc/uci-defaults/99-cudy-wifi-settings-v5'
                elif versioned_view:
                    migration = 'etc/uci-defaults/99-cudy-wifi-settings-v4'
                elif advanced_settings:
                    migration = 'etc/uci-defaults/98-cudy-wifi-settings-v3'
                require(stat.S_IMODE(entries[migration][0][1]) == 0o755 and
                        b'sha256sum -c' in content(migration) and b'/etc/config/cudy_wifi_boot' not in content(migration),
                        'first boot updates the exact trial UI files while retaining the saved profile')
                require(b'channel_2g' in boot and b'channel_5g' in boot and
                        (b'36|40|44|48)' in boot or all(token in boot for token in (
                            b'channel_5g_bit', b'country_channel_allowed',
                            b'phy_channels_allowed', b'disabled|no IR|radar detection',
                        ))),
                        'cold startup consumes saved channels with regulatory checks')
        layout = json.loads(content('usr/share/cudy-wifi/native-layout.json'))
        require(layout == json.loads((out / 'native-layout.json').read_text()), 'embedded native ABI measurements match the compiler probe')
        require(layout['module_size'] == 448 and layout['pci_dev_dev'] == 120 and layout['page_size'] in (32, 36), 'native ABI measurements retain audited boundary assumptions')
        board = content('etc/cudy-wifi-board')
        require(all(key in board for key in (b'ET0_MAC=', b'WL0_MAC=', b'WL1_MAC=')), 'per-unit factory MAC parameters are installed')
        require(stat.S_IMODE(entries['etc/cudy-wifi-board'][0][1]) == 0o600, 'per-unit parameters have mode 0600')
        require(b'00:90:4c:56:71:47' not in board.lower(), 'generic factory et0macaddr placeholder is excluded')
        require('CONFIG_PACKAGE_kmod-cfg80211=y' not in (out / 'openwrt.config').read_text().splitlines(), 'stock backports cannot replace the native cfg80211 API')
        signed = {'lib/firmware/regulatory.db': '2fb33ca0074db573e05ef7dd50bb45b63c0ff98b7e852e1105ebad536fae8e6b',
                  'lib/firmware/regulatory.db.p7s': 'c941c08f51c93e46722293b85631604c3740d86c3de0c75f79aef50d2e919179'}
        for name, expected in signed.items():
            require(hashlib.sha256(content(name)).hexdigest() == expected, 'upstream signed regulatory input: ' + name)
        require('CONFIG_PACKAGE_cudy-signed-regdb=y' in selection.splitlines(), 'signed regulatory provider selected')
        require('CONFIG_PACKAGE_wireless-regdb=y' not in selection.splitlines(), 'regenerated unsigned provider excluded')
        content('lib/modules/6.6.144/sha256_generic.ko')
        require(b'load sha256_generic' in helper, 'SHA-256 implementation is available before cfg80211 signature verification')
        if vendor_selected:
            from prepare_vendor_wifi import PINS
            import modvermagic as mv
            vendor = json.loads(content('usr/share/cudy-wifi/vendor-manifest.json'))
            require(vendor['native_layout'] == layout, 'vendor adaptation uses the measured native layout')
            require(set(vendor['modules']) == set(PINS), 'exactly the three pinned vendor modules are packaged')
            if 'CONFIG_PACKAGE_cudy-wifi-tools=y' in selection.splitlines():
                content('usr/bin/wl66ctl')
                content('usr/sbin/hostapd_cli')
                from check_vendor_wifi import symbols
                from prepare_vendor_wifi import BRIDGE_OFFLOAD_IMPORTS
                imports = {symbol for symbol, sym in symbols(content('lib/modules/6.6.144/wlshared.ko')) if not sym[5]}
                for symbol, _, _ in BRIDGE_OFFLOAD_IMPORTS:
                    require(symbol not in imports and 'bcm419_' + symbol in imports,
                            'wlshared cannot install unsafe native bridge offload callback: ' + symbol)
            require(all(stage in helper for stage in (b'vendor-base)', b'probe)', b'verify_vendor')), 'vendor loading requires explicit stages and checksum verification')
            for name, item in vendor['modules'].items():
                data = content('lib/modules/6.6.144/' + name + '.ko')
                require(item['input_sha256'] == PINS[name], name + ' exact reference input pin')
                require(hashlib.sha256(data).hexdigest() == item['output_sha256'], name + ' full adapted file hash preserved in image')
                sections, _, _ = mv.parse_elf(data)
                info = mv._sec_by_name(sections, '.modinfo')
                tags = data[info['off']:info['off'] + info['size']].split(b'\0')
                dependencies = [tag.decode().split('=', 1)[1] for tag in tags if tag.startswith(b'depends=')]
                require(dependencies == [','.join(item['module_dependencies'])], name + ' declares its audited native module dependencies')
                require(not any(name.encode() in data for data in autoloads), name + ' has no module autoload entry')
                if name == 'hnd':
                    secs, _, _ = mv.parse_elf(data)
                    text = mv._sec_by_name(secs, '.text')
                    for address in (0x257cc, 0x2584c):
                        word = struct.unpack_from('<I', data, text['off'] + address - text['addr'])[0]
                        require(word == 0xe5913198, 'HND attach uses native BAR0 offset at ' + hex(address))
                if name == 'wl' and 'task_struct_thread_info' in layout:
                    require('CONFIG_HZ=1000' in config and 'CONFIG_HZ_1000=y' in config,
                            'kernel tick rate matches the factory proprietary driver HZ=1000')
                    require((layout['task_struct_thread_info'], layout['thread_info_cpu']) == (0, 8),
                            'target compiler confirms embedded native thread_info CPU layout')
                    secs, _, _ = mv.parse_elf(data)
                    text = mv._sec_by_name(secs, '.text')
                    for address, expected in ((0x30a064, 0x91a03000), (0x30a068, 0x95937008)):
                        word = struct.unpack_from('<I', data, text['off'] + address - text['addr'])[0]
                        require(word == expected, 'WL worker reads native task CPU at ' + hex(address))
                    if 'etc/cudy-archer-tx' in entries:
                        credit_offset = text['off'] + 0x4748 - text['addr']
                        require(struct.unpack_from('<I', data, credit_offset)[0] == 0xe52de004,
                                'Archer TX marker enables the vendor credit-completion routine')
                        for address, expected in (
                            (0x6acc, (0xe3b08000, 0x0a000068)),
                            (0x7040, (0xe3b06000, 0x0a000078)),
                        ):
                            offset = text['off'] + address - text['addr']
                            require(struct.unpack_from('<II', data, offset) == expected,
                                    'Archer TX uses the packet-chain fallback at ' + hex(address))
                        shim = content('lib/modules/6.6.144/bcm_shim.ko')
                        require(b'parmtype=archer_tx_handoff:bool\0' in shim and
                                b'ARCHER_TX_SELFTEST PASS' in shim,
                                'Archer TX handoff and packet-list self-test are in the shim')
            checksums = content('usr/share/cudy-wifi/vendor.SHA256SUMS').decode().splitlines()
            require(set(checksums) == {item['output_sha256'] + '  ' + name + '.ko' for name, item in vendor['modules'].items()}, 'manual loader checksum list matches all adapted modules')
            audit = json.loads(content('usr/share/cudy-wifi/vendor-import-audit.json'))
            require(set(audit) == set(PINS) and all(not (item['unresolved'] or item['incompatible_gpl_imports'] or item['unavailable_at_load']) for item in audit.values()), 'vendor imports resolve in the declared manual load order')
    autoload = content('etc/modules-boot.d/15-cudy-ethernet')
    require(autoload.splitlines() == [b'enet6764 split=1 tag_fmt=1 wan_port=0 serdes_port=5', b'serdes6764 cores=1',
                                    b'extsw6764 reset_gpio=24 reset_active_low=1 ext_sw_sgmii=6', b'leds-bca-cled'],
            'Ethernet and LED modules load early in dependency order')
    defaults = content('etc/uci-defaults/99-cudy-ram')
    for token in (b"network.lan.ipaddr='192.168.11.1'", b"network.wan.auto='0'", b"dropbear.@dropbear[0].Port='2222'", b"dhcp.lan.dhcpv4='server'", b"dhcp.lan.dhcp_option='3'", b"dhcp.lan.dhcp_option='6'"):
        require(token in defaults, 'RAM network/access default: ' + token.decode())
    require(b'1800' in content('etc/init.d/cudy-platform'), 'RAM watchdog kicking has a 30 minute deadline')
    require(b'return 1' in content('lib/upgrade/platform.sh'), 'platform rejects persistent image installation')
    has_key = 'etc/dropbear/authorized_keys' in entries
    if not args.openwrt_25 or has_key:
        key = content('etc/dropbear/authorized_keys')
        require(key.startswith(b'ssh-ed25519 ') and len(key.splitlines()) == 1,
                'only the authorized public SSH key is installed')
        require(stat.S_IMODE(entries['etc/dropbear/authorized_keys'][0][1]) == 0o600,
                'authorized_keys has mode 0600')
    for name, mode in [('etc', 0o755), ('lib', 0o755), ('etc/inittab', 0o644),
                       ('lib/upgrade/platform.sh', 0o644),
                       ('etc/init.d/cudy-platform', 0o755), ('etc/uci-defaults/99-cudy-ram', 0o755)]:
        require(stat.S_IMODE(entries[name][0][1]) == mode, 'board overlay permissions: ' + name)
    if not args.openwrt_25 or has_key:
        require(stat.S_IMODE(entries['etc/dropbear'][0][1]) in (0o700, 0o755),
                'SSH key directory has no group/other write access')
    private_headers = tuple(b'-----BEGIN ' + kind + b' PRIVATE KEY-----'
                            for kind in (b'OPENSSH', b'RSA', b'EC', b'DSA', b'ENCRYPTED')) + (b'-----BEGIN PRIVATE KEY-----',)
    dropbear_headers = tuple(struct.pack('>I', len(kind)) + kind
                             for kind in (b'ssh-ed25519', b'ssh-rsa', b'ecdsa-sha2-nistp256'))
    # SSH tools themselves contain PEM marker strings; inspect file headers.
    require(not any(data.lstrip().startswith(private_headers) or data.startswith(dropbear_headers)
                    for _, data in entries.values()), 'no private key file embedded')
    require(all(values[2:4] == [0, 0] for values, _ in entries.values()), 'root filesystem entries owned by root')
    report = {'image': fit.name, 'sha256': hashlib.sha256(fit.read_bytes()).hexdigest(),
              'image_bytes': fit.stat().st_size, 'expanded_kernel_bytes': len(raw),
              'rootfs_cpio_bytes': len(cpio), 'rootfs_entries': len(entries), 'modules': len(modules),
              'tftp_address': '0x04000000', 'kernel_entry': '0x00108000',
              'openwrt': openwrt_version, 'linux': kernel_version, 'build_code': build_code, 'validation': 'passed',
              'hardware_test': 'pending', 'installation': 'RAM only', 'profile': args.profile,
              'storage_mode': args.storage, 'installed_companion': companion,
              'ram_boot_requires_explicit_bootargs': companion}
    (out / 'image-validation.json').write_text(json.dumps(report, indent=2) + '\n')
    (out / 'SHA256SUMS').write_text(report['sha256'] + '  ' + fit.name + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
