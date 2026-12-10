#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Verify and package a matched OpenWrt 25 WR3600 R77 install pair."""

import argparse
import json
import lzma
import shutil
import subprocess
import tarfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from check_cudy_install_candidate import properties
from check_openwrt_ram import blob, fdt, require
from check_squashfs_xz_filters import inspect
from prepare_vendor_wifi import PINS


def digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def verify_fit(boot: Path, kernel: Path, scratch: Path) -> None:
    choice = 'conf_lx_96764SV1'
    require(fdt(boot, '/configurations', 'default') == choice, 'factory FIT configuration')
    node = f'/configurations/{choice}'
    for property_name, image_name in (('kernel', 'kernel-1'), ('fdt', 'fdt-1')):
        require(fdt(boot, node, property_name) == image_name, f'FIT {property_name} selection')
        image_node = f'/images/{image_name}'
        payload = blob(boot, image_node)
        hashes = subprocess.check_output(['fdtget', '-l', boot, image_node], text=True).splitlines()
        sha_nodes = [f'{image_node}/{name}' for name in hashes
                     if fdt(boot, f'{image_node}/{name}', 'algo') == 'sha256']
        require(len(sha_nodes) == 1 and blob(boot, sha_nodes[0], 'value') == sha256(payload).digest(),
                f'FIT {property_name} SHA-256')
        if property_name == 'kernel':
            require(lzma.decompress(payload) == (kernel.parent / 'Image').read_bytes(),
                    'FIT contains the normal kernel from this build')
            require(fdt(boot, image_node, 'load', 'x') == fdt(boot, image_node, 'entry', 'x') == '108000',
                    'FIT load and entry addresses')
        else:
            dtb = scratch / 'installed.dtb'
            dtb.write_bytes(payload)
            tree = properties(dtb)
            flash = '/spi@ff801000/flash@0'
            require((flash, 'cudy,read-only-diagnostic') not in tree and
                    (f'{flash}/partitions/partition@240000', 'read-only') not in tree,
                    'installed UBI image partition permits writes')
            for address in ('0', '200000'):
                require((f'{flash}/partitions/partition@{address}', 'read-only') in tree,
                        f'protected NAND partition {address}')
            require('rdinit=' not in fdt(dtb, '/chosen', 'bootargs'),
                    'device tree accepts the bootloader-selected external root')


def verify_rootfs(rootfs: Path, unsquashfs: Path, kernel: Path, scratch: Path, release: str) -> dict:
    def read(path: str) -> bytes:
        return subprocess.check_output([unsquashfs, '-cat', rootfs, path])

    require(inspect(rootfs, kernel / '.config')['compatible'], 'SquashFS XZ filters match the kernel')
    listing = subprocess.check_output([unsquashfs, '-l', rootfs], text=True).splitlines()
    paths = {line.removeprefix('squashfs-root/') for line in listing if line.startswith('squashfs-root/')}
    for name in ('sbin/sysupgrade', 'lib/upgrade/platform.sh', 'lib/upgrade/do_stage2',
                 'lib/preinit/79_cudy_overlay_maintenance', 'etc/init.d/done',
                 'etc/init.d/cudy-ssh-handoff', 'usr/sbin/ubiupdatevol', 'usr/sbin/cudy-wifi-stage',
                 'etc/rc.d/S99cudy-wifi-boot', 'etc/cudy-wifi-initial-setup',
                 'etc/cudy-archer-tx', 'etc/cudy-skb-fast-path', 'usr/sbin/wpad', 'usr/bin/wl66ctl',
                 'usr/libexec/rpcd/cudy-wifi-settings',
                 'www/cgi-bin/luci', 'usr/sbin/pppd', 'usr/bin/curl', 'usr/sbin/https-dns-proxy',
                 'etc/config/https-dns-proxy', 'etc/init.d/https-dns-proxy',
                 'usr/libexec/rpcd/luci.https-dns-proxy',
                 'usr/share/luci/menu.d/luci-app-https-dns-proxy.json',
                 'usr/share/rpcd/acl.d/luci-app-https-dns-proxy.json',
                 'www/luci-static/resources/view/https-dns-proxy/overview.js',
                 'usr/libexec/rpcd/zapret-manager', 'lib/apk/db/installed'):
        require(name in paths, f'installed rootfs contains {name}')
    require(not {'etc/dropbear/authorized_keys', 'lib/firmware/cudy/board.nvm', 'usr/lib/opkg/status'} & paths,
            'rootfs excludes local Wi-Fi calibration, SSH authorization, and the old package database')
    require(f"DISTRIB_DESCRIPTION='OpenWrt 25.12.6 {release}'".encode() in read('etc/openwrt_release'),
            'rootfs identifies the expected release')
    require(read('etc/cudy-storage-mode') == b'private-overlay\n' and
            b'owrt_data' in read('lib/libfstools.so') and
            b'private owrt_data absent, using tmpfs overlay' in read('sbin/mount_root'),
            'persistent overlay is separate from factory storage')
    platform = read('lib/upgrade/platform.sh')
    require(b'platform_do_upgrade "$IMAGE" ||' in read('lib/upgrade/do_stage2') and
            b'ubiupdatevol' in platform and b'/proc/self/mountinfo' in platform and
            b'Use recovery to update slot 2 on a slot 1 recovery layout' in platform,
            'sysupgrade verifies the mounted root device and invokes the guarded updater')
    require(b'CUDY_OVERLAY_MAINTENANCE_V1' in read('lib/preinit/79_cudy_overlay_maintenance') and
            b'/tmp/cudy-overlay-maintenance' in read('etc/init.d/done'),
            'SSH overlay maintenance uses RAM throughout startup')
    require(read('etc/cudy-wifi-board') == b'# Identity is provisioned on the target router.\n',
            'no per-router Wi-Fi identity embedded')
    profile = read('etc/config/cudy_wifi_boot')
    require(all(token in profile for token in (b"option enabled '0'", b"option channel_5g '44'",
                                               b"option wide_width_5g '80'")) and
            not any(token in profile for token in (b'option ssid', b'option psk', b'option sae_password')),
            'Wi-Fi starts disabled and contains no bench credentials')

    modules = sorted(name for name in paths if name.endswith('.ko'))
    require(bool(modules) and all(name.startswith('lib/modules/6.12.112/') for name in modules),
            'all installed modules use the same kernel directory')
    for name in modules:
        require(b'vermagic=6.12.112 ' in read(name), f'matching module ABI: {name}')
    vendor = scratch / 'vendor'
    vendor.mkdir()
    for name in PINS:
        (vendor / f'{name}.ko').write_bytes(read(f'lib/modules/6.12.112/{name}.ko'))
    (vendor / 'manifest.json').write_bytes(read('usr/share/cudy-wifi/vendor-manifest.json'))
    records = json.loads((vendor / 'manifest.json').read_text())['modules']
    require(set(records) == set(PINS) and all(
        records[name]['input_sha256'] == checksum and
        digest(vendor / f'{name}.ko') == records[name]['output_sha256']
        for name, checksum in PINS.items()), 'vendor module hashes match the audited source and output files')
    shim = scratch / 'bcm_shim.ko'
    shim.write_bytes(read('lib/modules/6.12.112/bcm_shim.ko'))
    subprocess.run(['python3', Path(__file__).with_name('check_vendor_wifi.py'),
                    vendor, kernel / 'Module.symvers', shim], check=True)
    return json.loads((vendor / 'import-audit.json').read_text())


def write_sysupgrade(destination: Path, boot: Path, rootfs: Path) -> None:
    files = {'bootfs.itb': boot.read_bytes(), 'rootfs.squashfs': rootfs.read_bytes()}
    files['SHA256SUMS'] = ''.join(f'{sha256(data).hexdigest()}  {name}\n'
                                for name, data in files.items()).encode()
    files['BOARD'] = b'cudy,wr3600-v1 25.12\n'
    with tarfile.open(destination, 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, BytesIO(data))
    with tarfile.open(destination, 'r') as archive:
        require({item.name for item in archive} == files.keys() and
                all(archive.extractfile(name).read() == data for name, data in files.items()),
                'sysupgrade archive round-trip verification')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('openwrt', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('release', choices=('wr3600-owrt-v9',))
    parser.add_argument('--rootfs', type=Path, help='Use a repacked rootfs from the same build')
    parser.add_argument('--recovery-layout', action='store_true',
                        help='Package for the expanded slot 2 managed by recovery')
    args = parser.parse_args()
    checkout, out, release = args.openwrt, args.output, args.release
    kbuild, = (checkout / 'build_dir').glob('target-*/linux-bcm6764_generic')
    kernel = kbuild / 'linux-6.12.112'
    kernel_config = kernel / '.config'
    config = kernel_config.read_text().splitlines()
    for option in ('CONFIG_CMDLINE_FROM_BOOTLOADER=y', '# CONFIG_CMDLINE_FORCE is not set',
                   'CONFIG_MTD_SPI_NAND=y', 'CONFIG_MTD_UBI=y', 'CONFIG_MTD_UBI_BLOCK=y',
                   'CONFIG_UBIFS_FS=y', 'CONFIG_SQUASHFS_XZ=y'):
        require(option in config, option)
    images = checkout / 'bin/targets/bcm6764/generic'
    source_boot, = images.glob('*-kernel.itb')
    if args.rootfs is None:
        source_root, = images.glob('*-rootfs.squashfs')
    else:
        source_root = args.rootfs
    boot_lebs, root_lebs = (37, 129) if args.recovery_layout else (28, 112)
    require(source_boot.stat().st_size <= boot_lebs * 126976, 'bootfs fits the supported slot size')
    require(source_root.stat().st_size <= root_lebs * 126976, 'rootfs fits the supported slot size')
    with TemporaryDirectory(prefix='cudy-installed-25-') as directory:
        scratch = Path(directory)
        verify_fit(source_boot, kernel, scratch)
        audit = verify_rootfs(source_root, checkout / 'staging_dir/host/bin/unsquashfs4', kernel, scratch, release)
    boot = out / f'{release}-bootfs.itb'
    rootfs = out / f'{release}-rootfs.squashfs'
    shutil.copyfile(source_boot, boot)
    shutil.copyfile(source_root, rootfs)
    upgrade = out / f'cudy-wr3600-sysupgrade-{release}.tar'
    write_sysupgrade(upgrade, boot, rootfs)
    info = out / 'build-info'
    info.mkdir(exist_ok=True)
    manifest, = images.glob('*.manifest')
    shutil.copyfile(manifest, info / 'packages.manifest')
    shutil.copyfile(kernel_config, info / 'kernel.config')
    shutil.copyfile(checkout / '.config', info / 'openwrt.config')
    (info / 'vendor-import-audit.json').write_text(json.dumps(audit, indent=2) + '\n')
    report = {
        'release': release, 'openwrt': '25.12.6', 'linux': '6.12.112',
        'target': 'cudy,wr3600-v1', 'board_revision': 'R77',
        'installation': 'installed candidate',
        'sysupgrade_layout': 'OpenWrt + Recovery',
        'slot2_geometry': 'expanded' if args.recovery_layout else 'factory',
        'bootfs_bytes': boot.stat().st_size, 'rootfs_bytes': rootfs.stat().st_size,
        'validation': 'offline passed', 'hardware_test': 'pending',
        'ssh_overlay_maintenance': True,
    }
    overlay_tar = Path(__file__).resolve().parents[1] / '.work/router-tools/tar-arm'
    helper_files = ()
    if overlay_tar.is_file():
        header = overlay_tar.read_bytes()[:20]
        require(header[:6] == b'\x7fELF\x01\x01' and header[18:20] == b'\x28\x00',
                'overlay archive tool is a 32-bit ARM ELF')
        helper = out / 'tar-arm'
        shutil.copyfile(overlay_tar, helper)
        helper_files = (helper,)
        report['overlay_archive_tool'] = helper.name
    metadata = out / 'manifest.json'
    metadata.write_text(json.dumps(report, indent=2) + '\n')
    output_files = (boot, rootfs, upgrade, metadata, *helper_files, *sorted(info.iterdir()))
    (out / 'SHA256SUMS').write_text(''.join(f'{digest(path)}  {path.relative_to(out)}\n' for path in output_files))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
