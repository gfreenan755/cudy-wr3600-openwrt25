#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read original Broadcom modules and board calibration over authorized SSH."""
import argparse
import hashlib
import json
import shlex
from pathlib import Path, PurePosixPath

from install.cached_ssh import PasswordSession, run_ssh
from install.password_session import openssh_command


def main(argv: list[str] | None = None, *, session: PasswordSession | None = None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--host', default='192.168.11.1')
    ap.add_argument('--port', default=2222, type=int)
    auth = ap.add_mutually_exclusive_group()
    auth.add_argument('--key', type=Path, default=Path.home() / '.cudy-install/id_ed25519')
    auth.add_argument('--password-auth', action='store_true')
    ap.add_argument('--known-hosts', type=Path, default=Path.home() / '.ssh/known_hosts')
    ap.add_argument('--output', type=Path, default=Path('settings/calibrations/factory-wifi'))
    a = ap.parse_args(argv)
    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    ssh = session or openssh_command(a.host, a.port, a.known_hosts,
                                     None if a.password_auth else a.key, batch=not a.password_auth)

    def run(command):
        return run_ssh(ssh, command, timeout=90, check=True).stdout

    release = run('uname -r').decode().strip()
    if release != '4.19.294':
        raise SystemExit('Expected original factory kernel 4.19.294; found ' + release)
    files = []

    def save(name, data, remote=None):
        target = out / name
        if target.exists() and target.read_bytes() != data:
            raise SystemExit('Refusing to overwrite a different factory input: ' + name)
        target.write_bytes(data)
        files.append({'file': name, 'remote': remote, 'bytes': len(data),
                      'sha256': hashlib.sha256(data).hexdigest()})

    save('factory-version.txt', run('uname -a; cat /etc/openwrt_release; cat /proc/modules'))
    wanted = {'wl.ko', 'hnd.ko', 'wlshared.ko', 'emf.ko', 'igs.ko', 'bcmmcast.ko',
              'bcm_pcie_hcd.ko', 'bcm_knvram.ko', 'bcmlibs.ko'}
    paths = run('find /lib/modules -type f').decode().splitlines()
    found = set()
    for path in paths:
        p = PurePosixPath(path)
        if p.name not in wanted:
            continue
        if not str(p).startswith('/lib/modules/') or '..' in p.parts or p.name in found:
            raise SystemExit('Ambiguous module path: ' + path)
        data = run('cat ' + shlex.quote(path))
        if data[:6] != b'\x7fELF\x01\x01':
            raise SystemExit('Expected little-endian ARM ELF module: ' + path)
        remote_sum = run('sha256sum ' + shlex.quote(path)).decode().split()[0]
        if hashlib.sha256(data).hexdigest() != remote_sum:
            raise SystemExit('Module transfer checksum mismatch: ' + path)
        save(p.name, data, path)
        found.add(p.name)
        print('Collected and verified ' + p.name + ': ' + str(len(data)) + ' bytes')
    if not {'wl.ko', 'hnd.ko', 'wlshared.ko'} <= found:
        raise SystemExit('One or more required factory Wi-Fi modules were not found')
    nvm_paths = run("find /etc -type f -name '*.nvm' 2>/dev/null").decode().splitlines()
    for path in nvm_paths:
        p = PurePosixPath(path)
        if p.name != '96764SV1.nvm' or '..' in p.parts:
            continue
        save(p.name, run('cat ' + shlex.quote(path)), path)
        print('Collected manufacturing NVRAM board image: ' + p.name)
    # Deliberately exclude SSIDs, PSKs and general configuration dumps.
    keys = ['et0macaddr', 'sb/0/macaddr', 'sb/1/macaddr', 'boardid', 'boardtype', 'boardrev',
            'sb/0/ccode', 'sb/0/regrev', 'sb/1/ccode', 'sb/1/regrev']
    command = 'command -v nvram; command -v bdinfo; '
    command += '; '.join('printf ' + shlex.quote(key + '=') + '; nvram kget ' + shlex.quote(key) for key in keys)
    save('board-identity.txt', run(command + '; true'))
    save('unit-base-mac.txt', run('bdinfo mac'))
    report = {'kernel': release, 'host': a.host, 'files': files,
              'scope': 'read-only factory modules and manufacturing calibration; no flash/config writes'}
    (out / 'manifest.json').write_text(json.dumps(report, indent=2) + '\n')
    print('Factory inputs saved in ' + str(out))


if __name__ == '__main__':
    main()
