#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check vendor import resolution and GPL export compatibility without loading code."""
import argparse
import hashlib
import json
from pathlib import Path

import modvermagic as mv


def symbols(data):
    sections, _, _ = mv.parse_elf(data)
    names = mv._sec_by_name(sections, '.strtab')
    strings = data[names['off']:names['off'] + names['size']]
    for sym in mv._symtab_entries(data, mv._sec_by_name(sections, '.symtab')):
        yield strings[sym[0]:strings.find(b'\0', sym[0])].decode(), sym


def module_exports(data, provider):
    sections, _, _ = mv.parse_elf(data)
    syms = mv._symtab_entries(data, mv._sec_by_name(sections, '.symtab'))
    result = {}
    for table in sections:
        if table['sname'] not in ('__ksymtab', '__ksymtab_gpl'):
            continue
        rel = next((s for s in sections if s['type'] == mv.SHT_REL and s['info'] == table['idx']), None)
        assert rel is not None and table['size'] % 12 == 0, 'Unexpected native export table layout'
        count = 0
        for offset, idx, kind in mv._rel_entries(data, rel):
            if offset % 12 != 4:
                continue
            assert kind == mv.R_ARM_ABS32
            sym = syms[idx]
            target = sections[sym[5]]
            addend = int.from_bytes(data[table['off'] + offset:table['off'] + offset + 4], 'little')
            start = target['off'] + sym[1] + addend
            name = data[start:data.index(b'\0', start)].decode()
            assert name and all(c.isalnum() or c == '_' for c in name)
            result[name] = {'provider': provider, 'gpl': 'gpl' in table['sname']}
            count += 1
        assert count == table['size'] // 12
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('vendor', type=Path)
    ap.add_argument('kernel_symvers', type=Path)
    ap.add_argument('native_modules', type=Path, nargs='+')
    ap.add_argument('--fix-depends', action='store_true', help='write dependencies derived from actual import providers')
    ap.add_argument('--v4-worker-layout', action='store_true', help='expect the installed V4 vendor worker bindings')
    a = ap.parse_args()
    exports = {}
    for line in a.kernel_symvers.read_text().splitlines():
        fields = line.split()
        exports[fields[1]] = {'provider': fields[2], 'gpl': 'GPL' in fields[3]}
    for path in a.native_modules:
        data = path.read_bytes()
        header = mv._sec_by_name(mv.parse_elf(data)[0], '.gnu.linkonce.this_module')
        name = data[header['off'] + 12:header['off'] + 76].split(b'\0', 1)[0].decode()
        assert name and all(c.isalnum() or c in '_-' for c in name), 'Unexpected native module name'
        exports.update(module_exports(data, name))
    order = ('wlshared', 'hnd', 'wl')
    for name in order:
        exports.update(module_exports((a.vendor / (name + '.ko')).read_bytes(), name))
    report = {}
    manifest_path = a.vendor / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    from prepare_vendor_wifi import (
        BRIDGE_OFFLOAD_IMPORTS, BSS_612_IMPORTS, CAC_EVENT_IMPORT, CFG80211_EVENT_QUEUE,
        CH_SWITCH_IMPORT, EXTERNAL_AUTH_IMPORT, SCAN_IMPORTS, WLAN_WORKER_BIND,
    )
    wlshared_imports = {symbol for symbol, sym in symbols((a.vendor / 'wlshared.ko').read_bytes()) if not sym[5]}
    for symbol, _, _ in BRIDGE_OFFLOAD_IMPORTS:
        assert symbol not in wlshared_imports, 'Unsafe direct legacy offload registration: ' + symbol
        assert 'bcm419_' + symbol in wlshared_imports, 'Missing bridge offload refusal adapter: ' + symbol
    wl = (a.vendor / 'wl.ko').read_bytes()
    wl_symbols = list(symbols(wl))
    wl_imports = {symbol for symbol, sym in wl_symbols if not sym[5]}
    cfg_imports = (*SCAN_IMPORTS, CH_SWITCH_IMPORT, CAC_EVENT_IMPORT, EXTERNAL_AUTH_IMPORT)
    if manifest['native_vermagic'].startswith('6.12.112 '):
        cfg_imports += BSS_612_IMPORTS
        assert 'dev_base_lock' not in wl_imports, 'Legacy MLO must not use the removed netdevice lock'
    for symbol, _ in cfg_imports:
        assert symbol not in wl_imports, 'Untranslated legacy cfg80211 import: ' + symbol
        assert 'bcm419_' + symbol in wl_imports, 'Missing cfg80211 adapter: ' + symbol
    worker_site, native_bind, _, shim_bind = WLAN_WORKER_BIND
    sections, _, _ = mv.parse_elf(wl)
    relocations = list(mv._rel_entries(wl, mv._sec_by_name(sections, '.rel.text')))
    if manifest['native_vermagic'].startswith('6.12.112 '):
        queue_site, _, _, shim_queue = CFG80211_EVENT_QUEUE
        queue_calls = {(offset, kind) for offset, index, kind in relocations
                       if wl_symbols[index][0] == shim_queue}
        assert queue_calls == {(queue_site, mv.R_ARM_JUMP24)}, 'Unexpected 6.12 event queue redirect'
    bind_calls = {
        offset: wl_symbols[index][0]
        for offset, index, kind in relocations
        if kind == mv.R_ARM_CALL and wl_symbols[index][0] in (native_bind, shim_bind)
    }
    worker_bind = native_bind if a.v4_worker_layout else shim_bind
    assert bind_calls == {worker_site: worker_bind, 0x30e51c: native_bind}, 'Unexpected WLAN worker bind redirects'
    for name in order:
        missing, incompatible, late = [], [], []
        dependencies = set()
        for symbol, sym in symbols((a.vendor / (name + '.ko')).read_bytes()):
            if not symbol or sym[5] or sym[3] >> 4 == 2:
                continue
            if symbol not in exports:
                missing.append(symbol)
                continue
            target = exports[symbol]
            provider = Path(target['provider']).stem
            if provider not in ('vmlinux', 'kernel'):
                dependencies.add(provider)
            if name == 'wl' and target['gpl']:
                incompatible.append(symbol)
            if target['provider'] in order and order.index(target['provider']) >= order.index(name):
                late.append(symbol)
        report[name] = {'unresolved': sorted(missing), 'incompatible_gpl_imports': sorted(incompatible),
                        'unavailable_at_load': sorted(late), 'module_dependencies': sorted(dependencies)}
        if name == 'wlshared':
            report[name]['legacy_bridge_offload'] = 'registration explicitly rejected; native callbacks are not installed'
        assert not (missing or incompatible or late), (name, report[name])
        if a.fix_depends:
            from prepare_vendor_wifi import replace_modinfo
            path = a.vendor / (name + '.ko')
            updated, previous = replace_modinfo(path.read_bytes(), 'depends', ','.join(sorted(dependencies)))
            path.write_bytes(updated)
            item = manifest['modules'][name]
            item.update(output_sha256=hashlib.sha256(updated).hexdigest(), bytes=len(updated),
                        module_dependencies=sorted(dependencies), previous_module_dependencies=previous)
        print('PASS: ' + name + ' imports resolve in manual load order without incompatible GPL-only imports')
        print('  Actual module dependencies: ' + ','.join(sorted(dependencies)))
    if a.fix_depends:
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    (a.vendor / 'import-audit.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
