#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Derive the WR3600's selectable non-DFS AP channels from wireless-regdb."""
import re
import sys
from pathlib import Path

COUNTRY = re.compile(r'^country ([A-Z]{2}):')
RULE = re.compile(r'^\(([\d.]+)\s*-\s*([\d.]+)\s*@\s*([\d.]+)\),\s*\([^)]*\)(.*)$')
CHANNELS_5G = (*range(36, 65, 4), *range(100, 145, 4), *range(149, 178, 4))
# Match the 160 MHz chanspec centers in wl66ctl.
CENTERS_160 = {
    primary: 5000 + 5 * center
    for center in (50, 114, 163)
    for primary in range(center - 14, center + 15, 4)
}


def read_rules(path):
    countries = {}
    current = None
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.split('#', 1)[0].strip()
        if line.startswith('country '):
            country = COUNTRY.match(line)
            current = countries.setdefault(country[1], []) if country else None
        elif current is not None and (rule := RULE.match(line)):
            flags = [flag.strip() for flag in rule[4].split(',') if flag.strip()]
            if all(flag in {'NO-OUTDOOR', 'AUTO-BW'} or flag.startswith('wmmrule=') for flag in flags):
                current.append(tuple(map(float, rule.groups()[:3])))
    return countries


def channel_mask(rules: list[tuple[float, float, float]], band: int, width: int) -> int:
    channels = range(1, 14) if band == 2 else CHANNELS_5G
    mask = 0
    for index, primary in enumerate(channels):
        frequency = (2407 if band == 2 else 5000) + 5 * primary
        if width == 40:
            above = primary <= 7 if band == 2 else index % 2 == 0
            frequency += 10 if above else -10
        elif width == 80:
            frequency += 30 - 20 * (index % 4)
        elif width == 160:
            if primary not in CENTERS_160:
                continue
            frequency = CENTERS_160[primary]
        if any(start <= frequency - width / 2 and frequency + width / 2 <= end and
               width <= limit for start, end, limit in rules):
            mask |= 1 << index
    return mask


bands_and_widths = ((2, 20), (2, 40), (5, 20), (5, 40), (5, 80), (5, 160))
rows = []
for country, rules in sorted(read_rules(Path(sys.argv[1])).items()):
    masks = [channel_mask(rules, band, width) for band, width in bands_and_widths]
    if masks[0] and masks[2]:
        rows.append(' '.join((country, *map(str, masks))))
if not any(row.startswith('RU ') for row in rows):
    raise SystemExit('Regulatory channel table is missing the default country')
Path(sys.argv[2]).write_text('\n'.join(rows) + '\n', encoding='ascii')
