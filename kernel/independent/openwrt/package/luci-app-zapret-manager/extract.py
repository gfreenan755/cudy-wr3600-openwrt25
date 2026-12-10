#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Extract pinned, literal installer assets without executing any shell code."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re


DELIMITER = 'ZM_INSTALLER_EOF'
HEADER = re.compile(r'''(?<!>)>\s*(?:"([^"]+)"|'([^']+)'|([^\s<>]+))\s*<<\s*'ZM_INSTALLER_EOF'\s*$''')
ALLOWED_PREFIXES = (
    '/opt/zapret-manager-luci/', '/usr/share/zm-redbtn/',
    '/www/luci-static/resources/zapret-manager/',
    '/www/luci-static/resources/view/zapret-manager/',
    '/www/luci-static/resources/bytetube/',
    '/www/luci-static/resources/view/bytetube/', '/www/zm/',
)
ALLOWED_FILES = {
    '/usr/share/rpcd/acl.d/luci-app-zapret-manager.json',
    '/usr/share/luci/menu.d/luci-app-zapret-manager.json', '/www/zm-webui.html',
}


def patch_zapret_install(content):
    # The optional second LuCI app reloads rpcd and uhttpd from its opkg hook.
    # The manager already supplies the UI, and its job must finish through RPC.
    companion = '''\t\tfor p in luci-app-zapret_*.ipk; do
\t\t\t[ -f "$p" ] || continue
\t\t\techo "  - $(basename "$p")"; $INSTALL "$p" >&2
\t\tdone'''
    core = '''\t\tfor p in zapret_*.ipk; do
\t\t\t[ -f "$p" ] || continue
\t\t\techo "  - $(basename "$p")"; $INSTALL "$p" >&2 || { echo "ОШИБКА: $p"; return 1; }
\t\tdone'''
    if content.count(companion) != 1 or content.count(core) != 1:
        raise ValueError('Zapret opkg installation block changed')
    content = content.replace(companion, '')
    return content.replace(core, '''\t\tset -- zapret_*.ipk
\t\tif [ ! -f "$1" ]; then
\t\t\techo "No Zapret engine IPK in the archive for $arch"
\t\t\treturn 1
\t\tfi
''' + core + '''
\t\techo "Zapret Manager provides the LuCI interface; separate LuCI package skipped."
'''.rstrip('\n'))


def replace_once(content, old, new):
    if content.count(old) != 1:
        raise ValueError('Pinned OpenWrt Wi-Fi block changed: ' + old.splitlines()[0])
    return content.replace(old, new, 1)


def patch_openwrt_backend(content):
    # Use the same live hostapd API as the Cudy Wi-Fi page.
    content = replace_once(content, '_ow_wifi_json() {\n', '''_ow_live_ap_json() {
\tlocal radios
\tradios="$(
\t\tubus -t 2 list 'hostapd.*' 2>/dev/null | while IFS= read -r ap; do
\t\t\tcase "$ap" in hostapd.?*) ;; *) continue ;; esac
\t\t\tubus -t 2 call "$ap" get_status 2>/dev/null | jq -c --arg id "${ap#hostapd.}" '
\t\t\t\tselect(type == "object" and .status == "ENABLED"
\t\t\t\t\tand (.freq | type) == "number" and .freq > 0
\t\t\t\t\tand (.channel | type) == "number" and .channel > 0)
\t\t\t\t| {id: $id, ssid: ((.ssid | strings) // ""), channel, frequency: .freq,
\t\t\t\t   mode: "AP", on: true, live: true}
\t\t\t' 2>/dev/null
\t\tdone | jq -cs .
\t)" || return 1
\t[ "$radios" != '[]' ] || return 1
\tprintf '"wifi":{"present":true,"read_only":true,"radios":%s}' "$radios"
}

_ow_wifi_json() {
\tlocal wireless
\tif [ -z "$(_ow_wdevs)" ] && [ -z "$(_ow_wifaces)" ] &&
\t   wireless="$(ubus -t 5 call network.wireless status 2>/dev/null)" &&
\t   printf '%s' "$wireless" | jq -e 'type == "object" and length == 0' >/dev/null 2>&1; then
\t\t_ow_live_ap_json && return 0
\tfi
''')
    return replace_once(content,
                        '''[ -n "$(_ow_wdevs)" ] || { echo '{"error":"на роутере нет Wi-Fi"}'; return 1; }''',
                        '''[ -n "$(_ow_wdevs)" ] || { echo '{"error":"Без конфигурации OpenWrt Wi-Fi доступен только для просмотра"}'; return 1; }''')


def patch_openwrt_view(content):
    heading = "\t\t\twifiCard.appendChild(E('h3', {}, [ 'Wi-Fi ', wb ]));\n"
    content = replace_once(content, heading, heading + '''\t\t\tif (w.read_only) {
\t\t\t\twifiBtn = wifiNote = null;
\t\t\t\twifiCard.appendChild(E('p', { 'class': 'zm-hint' }, 'Только просмотр. Эти точки доступа управляются вне стандартной конфигурации OpenWrt.'));
\t\t\t\twifiCard.appendChild(E('div', { 'class': 'zm-ow-radios' }, rs.map(function(r) {
\t\t\t\t\tvar band = r.frequency >= 2400 && r.frequency < 2500 ? '2,4 ГГц' :
\t\t\t\t\t\tr.frequency >= 4900 && r.frequency < 5925 ? '5 ГГц' : '';
\t\t\t\t\treturn E('div', { 'class': 'zm-ow-radio' }, [
\t\t\t\t\t\tE('b', {}, r.ssid || r.id),
\t\t\t\t\t\tE('p', { 'class': 'zm-hint' }, [ r.id, band, 'канал ' + r.channel, r.frequency + ' МГц', r.mode ].filter(Boolean).join(' · '))
\t\t\t\t\t]);
\t\t\t\t})));
\t\t\t\treturn;
\t\t\t}
''')
    return replace_once(content, 'if (wifiSaving || !wifiDirty()) return;',
                        'if ((st.wifi || {}).read_only || wifiSaving || !wifiDirty()) return;')


def extract(data, version, build_id):
    text = data.decode('utf-8')
    if re.search(r'^# Version: ' + re.escape(version) + r'$', text, re.M) is None:
        raise ValueError('Installer version differs from the pinned package version')
    lines = text.splitlines(keepends=True)
    assets = {}
    index = 0
    while index < len(lines):
        line = lines[index].rstrip('\r\n')
        index += 1
        if not re.search(r"<<\s*'ZM_INSTALLER_EOF'", line):
            continue
        match = HEADER.search(line)
        if not match:
            raise ValueError('Unsupported asset header: ' + line)
        target = next(part for part in match.groups() if part is not None)
        if target.startswith('$_zmi_st/'):
            target = '/opt/zapret-manager-luci/' + target[len('$_zmi_st/'):]
        if ('$' in target or '..' in PurePosixPath(target).parts or
                not (target in ALLOWED_FILES or target.startswith(ALLOWED_PREFIXES))):
            raise ValueError('Unexpected installer target: ' + target)
        body = []
        while index < len(lines) and lines[index].rstrip('\r\n') != DELIMITER:
            body.append(lines[index])
            index += 1
        if index == len(lines):
            raise ValueError('Unterminated asset: ' + target)
        index += 1
        if target == '/opt/zapret-manager-luci/rpcd-plugin.zm-new':
            target = '/usr/libexec/rpcd/zapret-manager'
        if target in assets:
            raise ValueError('Duplicate asset: ' + target)
        content = ''.join(body)
        # Match the installer's substitutions only on their actual targets.
        # Lazy modules contain literal marker strings for future updates.
        if target == '/opt/zapret-manager-luci/backend.sh':
            content = ''.join(line.replace('@ZM_VERSION@', version, 1) for line in content.splitlines(keepends=True))
        if target == '/opt/zapret-manager-luci/mod/zapret.sh':
            content = patch_zapret_install(content)
        if target == '/opt/zapret-manager-luci/mod/openwrt.sh':
            content = patch_openwrt_backend(content)
        if target == '/www/luci-static/resources/view/zapret-manager/openwrt.js':
            content = patch_openwrt_view(content)
        if target in ('/www/luci-static/resources/zapret-manager/common.js',
                      '/www/luci-static/resources/bytetube/common.js'):
            content = content.replace('__ZM_BUILD__', build_id)
        if target in ('/www/zm/app.js', '/www/zm/app.css', '/www/zm-webui.html'):
            content = content.replace('__ZMW_BUILD__', build_id).replace('__ZMW_VER__', version)
        assets[target] = content.encode('utf-8')
    if len(assets) != 57:
        raise ValueError(f'Pinned installer should contain 57 assets, got {len(assets)}')
    for required in ('/opt/zapret-manager-luci/backend.sh',
                     '/opt/zapret-manager-luci/mod/openwrt.sh',
                     '/usr/libexec/rpcd/zapret-manager',
                     '/usr/share/luci/menu.d/luci-app-zapret-manager.json',
                     '/www/luci-static/resources/view/zapret-manager/openwrt.js',
                     '/www/luci-static/resources/view/zapret-manager/dashboard.js'):
        if required not in assets:
            raise ValueError('Missing core asset: ' + required)
    resource_prefix = '/www/luci-static/resources/'
    resources = sorted(path[len(resource_prefix):] for path in assets
                       if path.startswith(resource_prefix) and path.endswith(('.js', '.css')))
    assets[resource_prefix + 'zapret-manager/build.txt'] = (build_id + '\n' + '\n'.join(resources) + '\n').encode()
    for target, body in assets.items():
        if target.endswith('.json'):
            json.loads(body)
    return assets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installer', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--build-id', required=True)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    data = args.installer.read_bytes()
    if hashlib.sha256(data).hexdigest() != args.sha256:
        raise SystemExit('FAIL: installer SHA-256 differs from the reviewed source')
    if not args.build_id.isdecimal():
        raise SystemExit('FAIL: build ID must be a deterministic numeric identifier')
    assets = extract(data, args.version, args.build_id)
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise SystemExit('FAIL: extract into a new or empty package staging directory')
    output.mkdir(parents=True, exist_ok=True)
    manifest = []
    for target, body in sorted(assets.items()):
        path = output / target.lstrip('/')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        mode = 0o755 if target in ('/opt/zapret-manager-luci/backend.sh', '/usr/libexec/rpcd/zapret-manager') else 0o644
        path.chmod(mode)
        manifest.append({'path': target, 'bytes': len(body), 'mode': oct(mode),
                         'sha256': hashlib.sha256(body).hexdigest()})
    report = {'version': args.version, 'build_id': args.build_id,
              'installer_sha256': args.sha256, 'files': manifest}
    (output.parent / 'zapret-assets.json').write_text(json.dumps(report, indent=2) + '\n')
    print(f'Extracted {len(assets)} files ({sum(len(body) for body in assets.values())} bytes), without running the installer')


if __name__ == '__main__':
    main()
