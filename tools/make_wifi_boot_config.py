#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Build a private, injection-safe boot-only Wi-Fi profile from local JSON."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path


def render(settings, *, initial_channels: tuple[int, int] | None = None,
           initial_5g_width: int = 20) -> str:
    required = {'ssid_2g', 'ssid_5g', 'password', 'country'}
    if not required <= set(settings) <= required | {'security_2g', 'security_5g'}:
        raise ValueError('Expected country, ssid_2g, ssid_5g, password and optional per-band security')
    country = settings['country']
    if initial_channels is None and country != 'RU':
        raise ValueError('This tested boot profile currently requires country RU')
    if not isinstance(country, str) or not re.fullmatch(r'[A-Z]{2}', country):
        raise ValueError('Enter a two-letter Wi-Fi country code')
    password = settings['password']
    if not isinstance(password, str) or not 8 <= len(password) <= 63 or any(not 32 <= ord(c) <= 126 for c in password):
        raise ValueError('Password must be 8-63 printable ASCII characters')
    lines = ["config boot 'main'", "\toption enabled '1'", f"\toption country '{country}'",
             "\toption width_2g '20'"]
    if initial_channels is None:
        lines += ["\toption width_5g '40'", "\toption wide_width_5g '80'"]
    else:
        channel_2g, channel_5g = initial_channels
        if initial_5g_width not in (20, 80):
            raise ValueError('Initial 5 GHz width must be 20 or 80 MHz')
        lines += [f"\toption width_5g '{initial_5g_width:d}'", f"\toption channel_2g '{channel_2g:d}'",
                  f"\toption channel_5g '{channel_5g:d}'"]
        if initial_5g_width == 80:
            lines.append("\toption wide_width_5g '80'")
    for band in ('2g', '5g'):
        ssid = settings['ssid_' + band]
        if not isinstance(ssid, str) or any(ord(c) < 32 or ord(c) == 127 for c in ssid):
            raise ValueError('SSID must be text without control characters')
        raw = ssid.encode('utf-8')
        if not 1 <= len(raw) <= 32:
            raise ValueError('SSID must be 1-32 UTF-8 bytes')
        lines.append(f"\toption ssid2_{band} '{raw.hex()}'")
        security = settings.get('security_' + band, 'wpa2')
        if security in ('wpa3', 'wpa2wpa3'):
            lines += [f"\toption security_{band} '{security}'",
                      f"\toption sae_password_hex_{band} '{password.encode('ascii').hex()}'"]
        elif security == 'wpa2':
            psk = hashlib.pbkdf2_hmac('sha1', password.encode('ascii'), raw, 4096, 32).hex()
            lines.append(f"\toption psk_{band} '{psk}'")
        else:
            raise ValueError('Boot Wi-Fi security must be wpa2, wpa3, or wpa2wpa3')
    return '\n'.join(lines) + '\n'


def load_settings(path: Path) -> dict:
    if path.stat().st_size > 8192:
        raise ValueError('Unexpectedly large settings file')
    settings = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(settings, dict):
        raise TypeError('Expected a Wi-Fi settings object')
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('settings', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--initial-channels', type=int, nargs=2, metavar=('CH2', 'CH5'))
    parser.add_argument('--initial-5g-width', type=int, choices=(20, 80), default=20)
    args = parser.parse_args()
    channels = tuple(args.initial_channels) if args.initial_channels is not None else None
    data = render(load_settings(args.settings), initial_channels=channels,
                  initial_5g_width=args.initial_5g_width)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii', newline='\n') as stream:
        stream.write(data)
    os.chmod(args.output, 0o600)
    print('Prepared private boot Wi-Fi profile (credentials not printed)')


if __name__ == '__main__':
    main()
