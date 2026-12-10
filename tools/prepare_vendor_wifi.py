#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Adapt pinned, already-translated vendor modules for the measured RAM kernel.

This does not reconstruct the missing raw-factory-to-6.6 transformations.
Inputs must be the exact three modules extracted from the author's release.
Outputs are experimental manual-load artifacts, never autoloaded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import modvermagic as mv
import module_header_fix as mh

PINS = {
    'wlshared': '695dd825aa0ed22fa61430f75177e08bb737466e2da159dba702de0a7b971523',
    'hnd': '7e657377bf7bc9acbd509611dbf74b78dcb235169fc9d0bbb5484fdacb3288d6',
    'wl': '2f00b3a52787325d3c4148469871516e1f93b9fef74110d431257d1e2ff8f7b5',
}

# wlshared init ignores registration errors. Its callbacks expect legacy
# skbs/devices, so route only these audited imports to explicit refusal
# adapters until bridge acceleration has a complete ABI translation.
BRIDGE_OFFLOAD_IMPORTS = (
    ('nf_register_net_hook', '.rel.init.text', (0x38,)),
    ('nf_unregister_net_hook', '.rel.exit.text', (0x38,)),
    ('register_switchdev_notifier', '.rel.init.text', (0x1c, 0x24)),
    ('unregister_switchdev_notifier', '.rel.exit.text', (0x1c, 0x24)),
)

SCAN_IMPORTS = (
    ('cfg80211_scan_done', (0x2cfdac, 0x2d3430, 0x2d9fcc, 0x2dad7c, 0x2dd678,
                          0x2de5e0, 0x2e15d0, 0x2e1ef0, 0x2eb474, 0x2f4a48)),
    ('cfg80211_inform_bss_frame_data', (0x2ce0d4,)),
    ('cfg80211_put_bss', (0x2ce0e4, 0x2ce93c, 0x2e88b4, 0x2f3714)),
)

CH_SWITCH_IMPORT = ('cfg80211_ch_switch_notify', (0x2cb088, 0x2cba08, 0x2d1c38, 0x2f98b0))
CAC_EVENT_IMPORT = ('cfg80211_cac_event', (0x2c4d44, 0x2c4d6c))
EXTERNAL_AUTH_IMPORT = ('cfg80211_external_auth_request', (0x2bf344,))
BSS_612_IMPORTS = (
    ('cfg80211_get_bss', (0x2c5534, 0x2ce7a4, 0x2e8894, 0x2f36e4, 0x2f3fc8)),
    ('cfg80211_unlink_bss', (0x2e88a8,)),
)
WLAN_WORKER_BIND = (0x7a3c, 'kthread_bind', None, 'bcm419_wl_worker_bind')
CFG80211_EVENT_QUEUE = (0x2e3fb8, 'queue_work_on', None, 'bcm419_queue_cfg80211_event')

SHUTDOWN_CALLS = (
    (0x31086c, 'wl_free', 0x30db20, 'wl_free'),
    (0x30dc80, 'wl_eventq_detach', 0x30881c, 'eventq_detach'),
    (0x30dca0, 'wl_awl_detach', 0x197c, 'awl_detach'),
    (0x19e4, 'wl_awl_pktlist_free', 0x594, 'awl_pktlist_free'),
    (0x1a28, 'wl_awl_pktlist_free', 0x594, 'awl_locked_pktlist_free'),
    (0x19f0, 'wl_awl_proc_deinit', 0x3a4, 'awl_proc_deinit'),
)
POST_AWL_SHUTDOWN_CALLS = (
    (0x30dcb4, 'wlc_module_unregister', 0x3202d4, 'wlc_module_unregister'),
    (0x30e058, 'wl_mlo_ipc_deinit', 0x315f1c, 'mlo_ipc_deinit'),
    (0x315f78, 'kthread_stop', None, 'mlo_kthread_stop'),
    (0x30dd28, 'remove_proc_entry', None, 'wl_remove_proc_entry'),
    (0x30dd30, 'wlc_detach', 0x31d764, 'wlc_detach'),
)
WLC_DETACH_CALLS = (
    (0x31d780, 'wlc_led_deinit', 0x4625dc, 'wlc_led_deinit'),
    (0x31e6ac, 'wlc_bmac_pllreq', 0x3ba540, 'wlc_detach_pllreq'),
    (0x31e6b4, 'timer_stop', 0x249224, 'wlc_detach_pll_timer_stop'),
    (0x31d79c, 'timer_stop', 0x249224, 'wlc_detach_timer_stop'),
    (0x249290, 'del_timer_sync', None, 'wlc_detach_del_timer_sync'),
    (0x31d7b0, 'wlc_led_detach', 0x462538, 'wlc_led_detach'),
    (0x31d800, 'wlc_scbfree', 0x57a944, 'wlc_first_scbfree'),
    (0x31d830, 'wlc_txs_detach', 0x603258, 'wlc_txs_detach'),
    (0x31d870, 'wlc_scbfree', 0x57a944, 'wlc_second_scbfree'),
    (0x31d8ac, 'wlc_bsscfg_free', 0x3d21ec, 'wlc_bsscfg_free'),
    (0x3d2238, 'wlc_scbfree', 0x57a944, 'wlc_bss_scbfree'),
    (0x3d22e8, 'wlc_cubby_deinit', 0x40d9bc, 'wlc_first_bss_cubby_deinit'),
    (0x3d25b4, 'wlc_cubby_deinit', 0x40d9bc, 'wlc_second_bss_cubby_deinit'),
)


def redirect_calls(data, calls, prefix='', *, tail=False):
    """Redirect only the audited branches, retaining their ARM addends."""
    sections, _, _ = mv.parse_elf(data)
    text = mv._sec_by_name(sections, '.text')
    rel = mv._sec_by_name(sections, '.rel.text')
    symtab = mv._sec_by_name(sections, '.symtab')
    strtab = sections[symtab['link']]
    assert text['addr'] == 0 and rel['info'] == text['idx'] and rel['link'] == symtab['idx']
    assert symtab['entsz'] == 16 and rel['entsz'] == 8
    strings = bytearray(data[strtab['off']:strtab['off'] + strtab['size']])
    symbols = bytearray(data[symtab['off']:symtab['off'] + symtab['size']])
    positions = {offset: (i, idx, kind) for i, (offset, idx, kind) in enumerate(mv._rel_entries(data, rel))}
    buf = bytearray(data)
    branch_kind, instruction = (mv.R_ARM_JUMP24, 0xeafffffe) if tail else (mv.R_ARM_CALL, 0xebfffffe)
    for site, target, address, label in calls:
        i, idx, kind = positions[site]
        name, value, _, info, _, section = struct.unpack_from('<IIIBBH', symbols, idx * 16)
        assert kind == branch_kind, target
        if address is None:
            assert (value, info, section) == (0, 0x10, 0), target
        else:
            assert value == address and section == text['idx'], target
        assert strings[name:strings.index(0, name)].decode() == target
        assert struct.unpack_from('<I', data, text['off'] + site)[0] == instruction
        replacement = (prefix + label).encode() + b'\0'
        assert replacement not in strings
        new_index = len(symbols) // 16
        symbols.extend(struct.pack('<IIIBBH', len(strings), 0, 0, 0x10, 0, 0))
        strings.extend(replacement)
        struct.pack_into('<I', buf, rel['off'] + i * 8 + 4, (new_index << 8) | kind)
    # Move just these non-allocated tables. Existing symbols, indices, and
    # loaded section data retain their offsets and values.
    for section, payload in ((strtab, strings), (symtab, symbols)):
        buf.extend(b'\0' * (-len(buf) % max(1, section['align'])))
        section.update(off=len(buf), size=len(payload))
        buf.extend(payload)
        mv.write_sec(buf, section)
    return bytes(buf)


def remove_mlo_lock_import(data):
    """Remove the retired lock references from the disabled MLO routine."""
    sections, _, _ = mv.parse_elf(data)
    table = mv._sec_by_name(sections, '.symtab')
    strings = sections[table['link']]
    start = strings['off']
    symbols = mv._symtab_entries(data, table)
    index, = (index for index, symbol in enumerate(symbols)
              if data.startswith(b'dev_base_lock\0', start + symbol[0]))
    assert symbols[index][1:] == (0, 0, 0x10, 0, 0), 'Unexpected dev_base_lock symbol'
    expected = {('.rel.text', address, kind) for address, kind in (
        (0x2c63f4, 43), (0x2c63f8, 44), (0x2c66cc, 43), (0x2c66d0, 44)
    )}
    hits = {}
    for section in sections:
        if section['type'] == mv.SHT_REL:
            for slot, (offset, symbol, kind) in enumerate(mv._rel_entries(data, section)):
                if symbol == index:
                    hits[section['sname'], offset, kind] = section['off'] + slot * 8 + 4
    assert hits.keys() == expected, 'Unexpected dev_base_lock references'
    text = mv._sec_by_name(sections, '.text')
    assert struct.unpack_from('<II', data, text['off'] + 0x2c63bc) == (0xe3e0005e, 0xe12fff1e)
    output = bytearray(data)
    for offset in hits.values():
        struct.pack_into('<I', output, offset, 0)  # R_ARM_NONE
    struct.pack_into('<H', output, table['off'] + index * 16 + 14, 0xfff1)  # SHN_ABS
    return bytes(output)


def replace_modinfo(data, tag, value):
    """Replace one metadata tag, preserving alignment and existing contents.

    If a value grows, clear its old slot and append the replacement. This
    keeps every existing .modinfo-local symbol offset valid. Only file
    offsets after the section move; loaded section addresses do not change.
    """
    sections, shoff, _ = mv.parse_elf(data)
    section = mv._sec_by_name(sections, '.modinfo')
    prefix = tag.encode() + b'='
    blob = data[section['off']:section['off'] + section['size']]
    matches = [field for field in blob.split(b'\0') if field.startswith(prefix)]
    assert len(matches) == 1, ('Expected one module metadata tag', tag)
    old = matches[0]
    new = prefix + value.encode()
    offset = next(i for i in range(len(blob)) if (i == 0 or blob[i-1] == 0) and blob.startswith(old + b'\0', i))
    out = bytearray(data)
    start = section['off'] + offset
    if len(new) <= len(old):
        out[start:start + len(old)] = new + b'\0' * (len(old) - len(new))
    else:
        out[start:start + len(old)] = b'\0' * len(old)
        tail = section['off'] + section['size']
        alignment = max([s['align'] for s in sections if s['off'] >= tail and s['align'] > 1] + [4])
        appended = new + b'\0'
        growth = (len(appended) + alignment - 1) // alignment * alignment
        out[tail:tail] = appended + b'\0' * (growth - len(appended))
        moved_headers = shoff >= tail
        if moved_headers:
            struct.pack_into('<I', out, mv.SH_OFF, shoff + growth)
        for item in sections:
            if moved_headers:
                item['shoff'] += growth
            if item['off'] >= tail and item['idx'] != section['idx']:
                item['off'] += growth
                mv.write_sec(out, item)
        section['size'] += growth
        mv.write_sec(out, section)
    result = bytes(out)
    assert not mv.check_alignment(result), 'Metadata replacement changed ELF alignment'
    updated = mv._sec_by_name(mv.parse_elf(result)[0], '.modinfo')
    fields = result[updated['off']:updated['off'] + updated['size']].split(b'\0')
    assert [field for field in fields if field.startswith(prefix)] == [new]
    return result, old.decode().split('=', 1)[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('reference', type=Path)
    ap.add_argument('native_template', type=Path)
    ap.add_argument('native_layout', type=Path)
    ap.add_argument('output', type=Path)
    ap.add_argument('--archer-tx', action='store_true', help='Keep WLAN packet-list TX credit accounting')
    trace = ap.add_mutually_exclusive_group()
    trace.add_argument('--trace-shutdown', dest='shutdown_trace', action='store_const', const='awl')
    trace.add_argument('--trace-post-awl', dest='shutdown_trace', action='store_const', const='post-awl')
    trace.add_argument('--trace-wlc-detach', dest='shutdown_trace', action='store_const', const='wlc-detach')
    a = ap.parse_args()
    native = a.native_template.read_bytes()
    magic = mv.read_vermagic(native).split('=', 1)[1]
    assert magic.startswith(('6.6.144 ', '6.12.112 ')) and 'modversions' not in magic
    linux_612 = magic.startswith('6.12.112 ')
    layout = json.loads(a.native_layout.read_text())
    for key, value in {'module_size': 448, 'module_init': 204, 'module_exit': 392,
                       'pci_dev_dev': 120, 'resource_size': 32, 'pci_dev_vendor': 32,
                       'pci_dev_device': 34, 'pci_dev_devfn': 28, 'pci_dev_bus': 8,
                       'thread_info_preempt_count': 4, 'page_size': 36}.items():
        assert layout[key] == value, ('New native ABI requires audit', key, layout[key])
    # These offsets were independently measured from the configured target.
    assert (layout['pci_dev_irq'], layout['pci_dev_resource'], layout['pci_dev_driver_data'],
            layout['pci_dev_coherent_dma_mask']) == (404, 408, 184, 296)
    assert (layout['task_struct_thread_info'], layout['thread_info_cpu']) == (0, 8)
    assert (layout['netdev_queue_size'], layout['netdev_queue_state'],
            layout['netdev_queue_trans_start'], layout['netdev_queue_xmit_lock']) == (256, 76, 72, 64)
    report = {'source': 'nomorecoolnicknames/cudy-wr3600-openwrt release v2026-09-17',
              'source_rootfs_sha256': '0684a90947493c7733cecfd3f4f394fbd1fc0b50a88a00a51c1ccda2fa75b534',
              'native_vermagic': magic, 'native_layout': layout,
              'status': 'static adaptation only; hardware probe required', 'modules': {}}
    artifacts = {}
    for name, expected in PINS.items():
        data = (a.reference / (name + '.ko')).read_bytes()
        assert hashlib.sha256(data).hexdigest() == expected, ('Vendor input checksum mismatch', name)
        sections, _, _ = mv.parse_elf(data)
        assert not any(s['sname'] == '.pv_table' for s in sections), 'Reference PV adaptation missing'
        text = mv._sec_by_name(sections, '.text')
        buf = bytearray(data)
        changes = []

        def word(address, expected_word, replacement, reason):
            assert 0 <= address - text['addr'] <= text['size'] - 4
            off = text['off'] + address - text['addr']
            actual = struct.unpack_from('<I', buf, off)[0]
            assert actual == expected_word, (name, hex(address), hex(actual), hex(expected_word))
            struct.pack_into('<I', buf, off, replacement)
            changes.append({'address': hex(address), 'before': hex(actual),
                            'after': hex(replacement), 'reason': reason})

        if name == 'hnd':
            word(0x1a084, 0xe3a06020, 0xe3a06024, 'Native PFN-to-struct-page stride: 32 -> 36')
            word(0x19ca8, 0xe59421e8, 0xe5942128, 'Native PCI coherent_dma_mask low word: 488 -> 296')
            word(0x19cac, 0xe59431ec, 0xe594312c, 'Native PCI coherent_dma_mask high word: 492 -> 300')
            # Embedded-radio si_doattach reads BAR0 directly from its PCI
            # cookie. A zero enum_base_pa here makes ai_setcoreidx return
            # NULL, then the blob dereferences chipcommon+0x2c. Both R77
            # device branches must use this kernel's native resource[0].
            word(0x257cc, 0xe5913258, 0xe5913198, 'BCM6038 attach PCI BAR0 start: 600 -> 408')
            word(0x2584c, 0xe5913258, 0xe5913198, 'BCM603b attach PCI BAR0 start: 600 -> 408')
        if name == 'wl':
            if linux_612:
                # The legacy MLO callback walks native netdevices by obsolete offsets.
                word(0x2c63bc, 0xe92d4ff0, 0xe3e0005e, 'Return -EOPNOTSUPP from legacy MLO')
                word(0x2c63c0, 0xe1a04003, 0xe12fff1e, 'Skip legacy MLO netdevice traversal')
            # Store the CPU returned by the native bind before waking the worker.
            # Jump over the vendor's inline task flags and pi_lock accesses.
            word(0x7a40, 0xe59400bc, 0xe58400b8, 'Save the shim-selected WLAN worker CPU')
            word(0x7a44, 0xe0800005, 0xeaffffe7, 'Skip legacy task accesses and wake the WLAN worker')
            # The shim now supplies elem_base at +108 and the 36-byte global
            # slots. The TX handoff build needs the vendor's credit updates.
            if a.archer_tx:
                # Preserve the zero register used by each packet-chain fallback.
                # shortcut: skip CFP for handed-off lists until its skb_push refusal is understood.
                word(0x6acc, 0xe2508000, 0xe3b08000, 'Use packet-chain TX for intra-BSS lists')
                word(0x7040, 0xe2506000, 0xe3b06000, 'Use packet-chain TX for downstream lists')
            else:
                word(0x4748, 0xe52de004, 0xe12fff1e, 'Skip TX credits without a WFD producer')
            # The watchdog/IPC work scheduler reads the target kthread CPU
            # through a 4.19 task->stack->thread_info chain. Native ARM has
            # THREAD_INFO_IN_TASK: task+4 is preempt_count, often zero.
            # Preserve the LS condition and return register, using the
            # compiler-measured embedded thread_info.cpu instead.
            word(0x30a064, 0x95903004, 0x91a03000, 'Task thread_info is embedded: movls r3,r0 instead of task->stack load')
            word(0x30a068, 0x95937010, 0x95937008, 'Native thread_info.cpu offset: 16 -> 8')
            for address, old, new, reason in (
                (0x30f324, 0xe5942254, 0xe5942194, 'probe IRQ'),
                (0x30f378, 0xe5940298, 0xe59401d8, 'probe BAR2 start'),
                (0x30f384, 0xe594329c, 0xe59431dc, 'probe BAR2 end'),
                (0x30f3a4, 0xe59402d8, 0xe5940218, 'probe BAR4 start'),
                (0x30f3ac, 0xe59432dc, 0xe594321c, 'probe BAR4 end'),
                (0x30f3d8, 0xe5943254, 0xe5943194, 'attach IRQ'),
                (0x30f3e4, 0xe5942258, 0xe5942198, 'attach BAR0 start'),
                (0x30f4bc, 0xe5941254, 0xe5941194, 'debug IRQ'),
                (0x30f3fc, 0xe58450bc, 0xe58450b8, 'set native PCI driver_data'),
                (0x3105bc, 0xe59040bc, 0xe59040b8, 'remove get native PCI driver_data'),
                (0x3106f4, 0xe58530bc, 0xe58530b8, 'remove clear native PCI driver_data'),
                (0x310744, 0xe59040bc, 0xe59040b8, 'shutdown get native PCI driver_data'),
                (0x31087c, 0xe58530bc, 0xe58530b8, 'shutdown clear native PCI driver_data'),
                (0x30e29c, 0xe59ea2d8, 0xe59ea218, 'attach BAR4 start'),
            ):
                word(address, old, new, reason)
            for address, expected_word in ((0x30f37c, 0xe3a01000), (0x30f39c, 0xe3a01000),
                                           (0x30f444, 0xe3a02000), (0x30f46c, 0xe3a02000),
                                           (0x30e270, 0xe3a0b000)):
                off = text['off'] + address - text['addr']
                assert struct.unpack_from('<I', buf, off)[0] == expected_word, 'Reference 32-bit resource high-word adaptation missing'
        data = bytes(buf)
        import_changes = []
        if linux_612:
            redirects = {
                'hnd': (('vmalloc', 'vmalloc_noprof', (0x19adc,)),),
                'wl': (('vzalloc', 'vzalloc_noprof', (0x307c44,)),
                       ('seq_puts', '__seq_puts', (0x30a398,))),
            }
            for symbol, replacement, addresses in redirects.get(name, ()):
                expected_relocations = {('.rel.text', address, mv.R_ARM_CALL) for address in addresses}
                data, _ = mv._rename_und(data, symbol.encode(), replacement.encode(), expected_relocations)
                import_changes.append({'before': symbol, 'after': replacement,
                                       'reason': 'Use the equivalent Linux 6.12 export'})
            if name == 'wl':
                data = remove_mlo_lock_import(data)
                for site in (0x2e4cf4, 0x2ea0d0):
                    assert struct.unpack_from('<I', data, text['off'] + site)[0] == 0xe3e0301f
                site, symbol, _, replacement = CFG80211_EVENT_QUEUE
                data = redirect_calls(data, (CFG80211_EVENT_QUEUE,), tail=True)
                import_changes.append({'before': symbol, 'after': replacement,
                                       'address': hex(site), 'reason': 'Initialize 6.12 event work data'})
        if name == 'wl':
            cfg_imports = (*SCAN_IMPORTS, CH_SWITCH_IMPORT, CAC_EVENT_IMPORT, EXTERNAL_AUTH_IMPORT)
            if linux_612:
                cfg_imports += BSS_612_IMPORTS
            for symbol, addresses in cfg_imports:
                replacement = 'bcm419_' + symbol
                expected_relocations = {('.rel.text', address, mv.R_ARM_CALL) for address in addresses}
                data, _ = mv._rename_und(data, symbol.encode(), replacement.encode(), expected_relocations)
                import_changes.append({'before': symbol, 'after': replacement,
                    'reason': 'Translate legacy objects before calling native cfg80211'})
            site, symbol, _, replacement = WLAN_WORKER_BIND
            data = redirect_calls(data, (WLAN_WORKER_BIND,))
            import_changes.append({'before': symbol, 'after': replacement,
                                   'address': hex(site), 'reason': 'Bind the WLAN worker through the native shim'})
        if name == 'wl' and a.shutdown_trace:
            calls = SHUTDOWN_CALLS
            if a.shutdown_trace in ('post-awl', 'wlc-detach'):
                calls += POST_AWL_SHUTDOWN_CALLS
            if a.shutdown_trace == 'wlc-detach':
                calls += WLC_DETACH_CALLS
            data = redirect_calls(data, calls, 'bcm_shim_shutdown_')
            report['shutdown_trace_sites'] = [hex(site) for site, _, _, _ in calls]
        if name == 'wlshared':
            # Check the exact callback instructions from the RX fault too.
            off = text['off'] + 0x1cc - text['addr']
            assert data[off:off + 20] == struct.pack('<5I',
                0xe19120b3, 0xe591116c, 0xe30fcfff, 0xe0810002, 0xe191e0b2)
            for symbol, relsec, addresses in BRIDGE_OFFLOAD_IMPORTS:
                replacement = 'bcm419_' + symbol
                expected_relocations = {(relsec, address, mv.R_ARM_CALL) for address in addresses}
                data, _ = mv._rename_und(data, symbol.encode(), replacement.encode(), expected_relocations)
                import_changes.append({'before': symbol, 'after': replacement,
                    'reason': 'Reject optional unadapted native-to-legacy bridge offload callbacks'})
        data = mh.patch(data, native)
        data, _ = mv.patch_vermagic(data, magic.encode())
        assert not mv.check_alignment(data), 'Module ELF section alignment changed'
        assert mv.read_vermagic(data) == 'vermagic=' + magic
        artifacts[name] = data
        report['modules'][name] = {'input_sha256': expected,
                                   'output_sha256': hashlib.sha256(data).hexdigest(),
                                   'bytes': len(data), 'instruction_changes': changes,
                                   'import_changes': import_changes}
    a.output.mkdir(parents=True, exist_ok=True)
    for name, data in artifacts.items():
        (a.output / (name + '.ko')).write_bytes(data)
    (a.output / 'manifest.json').write_text(json.dumps(report, indent=2) + '\n')
    count = sum(len(item['instruction_changes']) for item in report['modules'].values())
    redirects = sum(len(item['import_changes']) for item in report['modules'].values())
    print(f'Prepared three pinned vendor modules with {count} guarded ABI instructions and {redirects} import redirects')


if __name__ == '__main__':
    main()
