"""Exercise the installed R77 sysupgrade policy with mocked UBI writes."""

import subprocess
import tarfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest

PLATFORM = (Path(__file__).resolve().parents[1] /
            'kernel/independent/openwrt/installed-25/lib/upgrade/platform.sh').read_text()


def archive(path: Path, corrupt: bool = False) -> None:
    files = {'bootfs.itb': b'fit', 'rootfs.squashfs': b'rootfs'}
    sums = ''.join(f'{sha256(data).hexdigest()}  {name}\n' for name, data in files.items())
    files['SHA256SUMS'] = sums.encode()
    files['BOARD'] = b'cudy,wr3600-v1 25.12\n'
    if corrupt:
        files['rootfs.squashfs'] = b'changed'
    with tarfile.open(path, 'w') as output:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            output.addfile(entry, BytesIO(data))


@pytest.mark.parametrize(('active', 'fail_at', 'corrupt', 'expected'), [
    (1, '', False, ['6', '5', '1', '2']),
    (2, '', False, ['4', '3', '1', '2']),
    (1, '5', False, ['6', '5']),
    (1, '', True, []),
])
def test_sysupgrade_writes_inactive_pair_before_commit(
    tmp_path: Path, active: int, fail_at: str, corrupt: bool, expected: list[str],
) -> None:
    archive(tmp_path / 'image.tar', corrupt)
    (tmp_path / 'running').write_text(f'{active}\n')
    (tmp_path / 'mounts').write_text('')
    source = (PLATFORM.replace('/tmp/cudy-upgrade-slot', './running')
              .replace('/tmp/cudy-sysupgrade.XXXXXX', './stage.XXXXXX')
              .replace('/proc/mounts', './mounts').replace('/sys/class/block/', './offline/'))
    mock = f"""
    cudy_upgrade_layout() {{ return 0; }}
    cudy_image_fits() {{ return 0; }}
    dd() {{ printf 'COMMITTED={active}'; }}
    cudy_write_volume() {{
        printf '%s\n' "$1" >> writes
        [ "$1" != '{fail_at}' ]
    }}
    UPGRADE_BACKUP=backup
    platform_do_upgrade image.tar
    """
    result = subprocess.run(['sh', '-s'], cwd=tmp_path, input=source + mock,
                            capture_output=True, text=True, check=False)
    writes = tmp_path / 'writes'
    assert (writes.read_text().splitlines() if writes.exists() else []) == expected
    assert (result.returncode == 0) == (not fail_at and not corrupt), result.stderr


@pytest.mark.parametrize(("layout", "reason"), [
    ("factory", "Keep factory layout"),
    ("recovery", "Use recovery to update slot 2"),
])
def test_sysupgrade_refuses_non_ab_layout(tmp_path: Path, layout: str, reason: str) -> None:
    if layout == "factory":
        (tmp_path / 'ubi0_15').mkdir()
    else:
        (tmp_path / 'ubi0_4').mkdir()
        (tmp_path / 'ubi0_4' / 'reserved_ebs').write_text('1\n')
    (tmp_path / 'ubi0').mkdir()
    (tmp_path / 'ubi0' / 'mtd_num').write_text('3\n')
    (tmp_path / 'ubi0' / 'ro_mode').write_text('0\n')
    (tmp_path / 'mtd3').mkdir()
    (tmp_path / 'mtd3' / 'name').write_text('image\n')
    (tmp_path / 'board_name').write_text('cudy,wr3600-v1\n')
    (tmp_path / 'storage').write_text('private-overlay\n')
    source = (PLATFORM.replace('/sys/class/ubi/', './')
              .replace('/sys/class/mtd/', './')
              .replace('/tmp/sysinfo/board_name', './board_name')
              .replace('/etc/cudy-storage-mode', './storage'))
    result = subprocess.run(['sh', '-s'], cwd=tmp_path, input=source + '\ncudy_upgrade_layout\n',
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert reason in result.stderr


@pytest.mark.parametrize(
    ("mounts", "slot"),
    [
        ("40 30 254:0 / /rom ro - squashfs /dev/root ro\n", "1"),
        ("40 30 254:1 / /rom ro shared:1 - squashfs /dev/root ro\n", "2"),
        ("40 30 254:1 / / ro - squashfs /dev/root ro\n", "2"),
        ("40 30 254:0 / /rom ro - squashfs /dev/ubiblock0_6 ro\n", "1"),
        ("40 30 253:0 / /rom ro - squashfs /dev/ubiblock0_6 ro\n", None),
        (
            (
                "40 30 254:0 / /rom ro - squashfs /dev/root ro\n"
                "41 30 254:1 / / ro - squashfs /dev/root ro\n"
            ),
            None,
        ),
        ("40 30 254:0 /subtree /rom ro - squashfs /dev/root ro\n", None),
    ],
)
def test_sysupgrade_matches_the_mounted_device_number(tmp_path, mounts, slot):
    for block, device in (("ubiblock0_4", "254:0"), ("ubiblock0_6", "254:1")):
        (tmp_path / block).mkdir()
        (tmp_path / block / "dev").write_text(f"{device}\n")
    (tmp_path / "mountinfo").write_text(mounts)
    source = PLATFORM.replace("/sys/class/block/", "./").replace("/proc/self/mountinfo", "./mountinfo")
    result = subprocess.run(
        ["sh", "-s"], cwd=tmp_path, input=source + "\ncudy_running_slot\n",
        capture_output=True, text=True, check=False,
    )
    if slot is None:
        assert result.returncode != 0
        assert "Cannot identify the running slot" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == slot


@pytest.mark.parametrize(
    ("legacy", "fail_test", "action", "expected"),
    [
        (True, False, "check", ["bind", "test", "unmount"]),
        (True, True, "check", ["bind", "test", "unmount"]),
        (True, False, "apply", ["bind", "test", "apply"]),
        (True, True, "apply", ["bind", "test", "unmount"]),
        (False, False, "check", ["test"]),
    ],
)
def test_legacy_sysupgrade_uses_a_temporary_checked_platform(
    tmp_path, legacy, fail_test, action, expected
):
    repo = Path(__file__).resolve().parents[1]
    script = (repo / "tools/install/run-ab-sysupgrade.sh").read_text()
    old = b"legacy platform"
    fixed = b"new platform"
    payload = b"sysupgrade archive"
    script = (
        script.replace("/tmp/cudy-ab-update-", "./cudy-ab-update-")
        .replace("/tmp/cudy-public-install.lock", "./lock")
        .replace('= /tmp ]', '= . ]')
        .replace("/lib/upgrade/platform.sh", "./installed")
        .replace("/sys/class/ubi/ubi0_4/reserved_ebs", "./rootfs1_lebs")
        .replace("df2ad3948d4bc9172c70533127fc77ee4016585b47100e08f9b3be976bad45c9", sha256(old).hexdigest())
    )
    (tmp_path / "installed").write_bytes(old if legacy else fixed)
    (tmp_path / "rootfs1_lebs").write_text("112\n")
    work = tmp_path / "cudy-ab-update-test"
    work.mkdir()
    (work / "platform.sh").write_bytes(fixed)
    (work / "sysupgrade.tar").write_bytes(payload)
    helpers = f"""
stat() {{ echo '700 0 0'; }}
mount() {{
    cp "$4" original
    cp "$3" "$4"
    echo bind >> events
}}
umount() {{
    mv original "$1"
    echo unmount >> events
}}
sysupgrade() {{
    [ "$(cat ./installed)" = 'new platform' ] || return 1
    if [ "$1" = --test ]; then
        echo test >> events
        {'return 1' if fail_test else 'return 0'}
    fi
    [ "$1" = -v ] || return 1
    echo apply >> events
}}
"""
    runner = work / "upgrade.sh"
    runner.write_bytes((helpers + script).encode())
    result = subprocess.run(
        ["sh", "./cudy-ab-update-test/upgrade.sh", action,
         sha256(payload).hexdigest(), sha256(fixed).hexdigest()],
        cwd=tmp_path, text=True, capture_output=True, check=False,
    )
    assert (result.returncode != 0) == fail_test, result.stderr
    assert (tmp_path / "events").read_text().splitlines() == expected
    if action == "check" or fail_test:
        assert (tmp_path / "installed").read_bytes() == (old if legacy else fixed)
        assert not (tmp_path / "lock").exists()
