import base64
import hashlib
import json
import shutil
import struct
import subprocess
import tarfile
import threading
import zlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import public_install
import pytest
from public_install import (
    bundle,
    calibration,
    factory_slot2,
    main,
    saved_checksums,
)


def test_factory_restore_only_accepts_original_verified_slot2_backup(tmp_path):
    inventory, entries = {}, []
    for index, name, kind, payload in (
        (5, "bootfs2", "static", bytes.fromhex("d00dfeed") + b"boot"),
        (6, "rootfs2", "dynamic", b"hsqs" + bytes(126976 - 4)),
    ):
        file = tmp_path / f"{name}.bin"
        file.write_bytes(payload)
        entries.append(
            {
                "partition": name,
                "file": file.name,
                "verified": True,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "expected_bytes": len(payload),
                "received_bytes": len(payload),
            }
        )
        inventory[f"ubi0_{index}"] = {
            "name": name,
            "type": kind,
            "data_bytes": len(payload),
            "reserved_ebs": 1,
            "usable_eb_size": 126976,
        }
    (tmp_path / "backup-manifest.json").write_text(
        json.dumps(
            {
                "static_backups_verified": True,
                "files": entries,
            }
        )
    )
    report = tmp_path / "inventory.json"
    report.write_text(json.dumps({"ubi": inventory}))
    assert factory_slot2(tmp_path)[-1] == (1, 1)
    inventory["ubi0_16"] = {"name": "owrt_data"}
    report.write_text(json.dumps({"ubi": inventory}))
    with pytest.raises(ValueError, match="before OpenWrt"):
        factory_slot2(tmp_path)
    del inventory["ubi0_16"]
    report.write_text(json.dumps({"ubi": inventory}))
    (tmp_path / "bootfs2.bin").write_bytes(bytes.fromhex("d00dfeed") + b"oops")
    with pytest.raises(ValueError, match="checksum mismatch"):
        factory_slot2(tmp_path)


def test_ab_factory_recovery_verifies_identity_and_offline_contents(tmp_path, monkeypatch):
    fingerprint = "a" * 64
    factory = tmp_path / "factory"
    records = tmp_path / "keep-factory-conversion"
    offline = records / "offline"
    factory.mkdir()
    offline.mkdir(parents=True)
    monkeypatch.setattr(
        public_install, "static_backup", lambda *a, **k: f"{fingerprint}  bdinfo\n"
    )
    slot2 = factory / "slot2.bin"
    slot2.touch()
    monkeypatch.setattr(
        public_install, "factory_slot2", lambda _: (slot2, slot2, fingerprint, fingerprint, (1, 1))
    )
    inventory, checksums = {}, []
    for index, name in zip(public_install.OFFLINE_IDS, (
        "bootfs1", "rootfs1", "data", "defaults", "rootfs_data",
    )):
        payload = bytes([index]) * public_install.OVERLAY_LEB
        volume_file = f"ubi0_{index}"
        (offline / f"{volume_file}.bin").write_bytes(payload)
        checksums.append(f"{hashlib.sha256(payload).hexdigest()}  /dev/{volume_file}\n")
        inventory[volume_file] = {
            "name": name,
            "type": "static" if index == 3 else "dynamic",
            "data_bytes": len(payload),
            "reserved_ebs": 1,
            "usable_eb_size": len(payload),
        }
    (factory / "inventory.json").write_text(json.dumps({"ubi": inventory}))
    (records / "offline.sha256").write_text("".join(checksums))

    public_install.check_ab_factory_backup(tmp_path, fingerprint)
    with pytest.raises(ValueError, match="different router"):
        public_install.check_ab_factory_backup(tmp_path, "b" * 64)
    (offline / "ubi0_10.bin").write_bytes(bytes(public_install.OVERLAY_LEB))
    with pytest.raises(ValueError, match="failed verification for data"):
        public_install.check_ab_factory_backup(tmp_path, fingerprint)


@pytest.mark.parametrize(("confirm", "automatic"), [(False, False), (True, False), (True, True)])
def test_ab_factory_restore_requires_remote_preflight_and_confirmation(
    tmp_path, monkeypatch, confirm, automatic
):
    fingerprint = "a" * 64
    work = "/tmp/cudy-factory-test"
    payload = tmp_path / "factory.bin"
    payload.touch()
    payloads = {index: (payload, str(index)) for index in (3, 4, 5, 6, 10, 11, 15)}
    backup_steps = []
    flash_steps = []
    reboots = []

    def remote(ssh, command, data=None):
        if "sleep 2; reboot" in command:
            assert flash_steps == ["inspect", "check", "apply"]
            reboots.append(command)
        if command.startswith("sha256sum"):
            return fingerprint.encode()
        if command.startswith("df"):
            return b"200000\n"
        if command == "ubinfo -a":
            return b"inventory\n"
        if command.startswith("sh -s -- "):
            step = command.split()[3]
            flash_steps.append(step)
            return {
                "inspect": b"900\n1 2 3 4 5 6 16 17\n",
                "check": b"FACTORY_RESTORE_PREFLIGHT_PASSED\n",
                "apply": b"FACTORY_VOLUMES_RESTORED\nFACTORY_SLOT1_COMMITTED\n",
            }[step]
        return b""

    def capture(ssh, folder, ids):
        assert flash_steps == ["inspect"]
        backup_steps.extend(ids)
        folder.mkdir()
        return ""

    monkeypatch.setattr(public_install, "remote", remote)
    monkeypatch.setattr(public_install, "check_ab_factory_backup", lambda *_: payloads)
    monkeypatch.setattr(
        public_install, "factory_slot1_metadata",
        lambda _: {1: (payload, fingerprint), 2: (payload, fingerprint)},
    )
    monkeypatch.setattr(public_install, "capture_offline", capture)
    monkeypatch.setattr(public_install, "new_ram_workspace", lambda *_: work)
    monkeypatch.setattr(public_install, "put", lambda *_: None)
    def confirmation(_):
        assert not automatic
        return "RESTORE STOCK" if confirm else ""

    monkeypatch.setattr("builtins.input", confirmation)
    assert public_install.restore_ab_factory(
        [], tmp_path, reboot=automatic, confirmed=automatic,
    ) is confirm
    assert backup_steps == [1, 2, 3, 4, 5, 6, 16, 17]
    assert flash_steps == (["inspect", "check", "apply"] if confirm else ["inspect", "check"])
    assert bool(reboots) is automatic


@pytest.mark.parametrize("confirm", [False, True])
def test_slot1_recovery_trial_stages_only_after_preflight(tmp_path, monkeypatch, confirm):
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    image = recovery / "wr3600-storage-recovery.itb"
    image.write_bytes(b"test FIT")
    root = recovery / "rootfs1.squashfs"
    root.write_bytes(b"hsqs test root")
    monkeypatch.setattr(
        public_install, "verified_slot1_recovery",
        lambda _: ((image, public_install.digest(image)), (root, public_install.digest(root))),
    )
    installer = tmp_path / "install"
    installer.mkdir()
    (installer / "stage-slot1-recovery.sh").touch()
    monkeypatch.setattr(public_install, "HERE", installer)
    calls = []

    def remote(ssh, command, data=None):
        if command.startswith("sh -s -- "):
            step = command.split()[3]
            calls.append(step)
            return {
                "inspect": b"OpenWrt slot 2 verified.\n",
                "check": b"SLOT1_RECOVERY_PREFLIGHT_PASSED\n",
                "apply": b"SLOT1_RECOVERY_STAGED\n",
            }[step]
        return b""

    def capture(ssh, backup, ids):
        assert ids == (1, 2, 3, 4, 5, 6)
        assert calls == ["inspect"]
        return ""

    monkeypatch.setattr(public_install, "remote", remote)
    monkeypatch.setattr(public_install, "capture_offline", capture)
    monkeypatch.setattr(public_install, "new_ram_workspace", lambda *_: "/tmp/cudy-recovery-trial-test")
    monkeypatch.setattr(public_install, "put", lambda *_: None)
    monkeypatch.setattr("builtins.input", lambda _: "STAGE RECOVERY" if confirm else "")
    public_install.stage_slot1_recovery([], tmp_path / "backup")
    assert calls == (["inspect", "check", "apply"] if confirm else ["inspect", "check"])


@pytest.mark.parametrize(("committed", "valid_crc"), [(1, True), (2, True), (1, False)])
def test_factory_slot1_metadata_requires_verified_stock_boot_records(tmp_path, committed, valid_crc):
    body = f"COMMITTED={committed}\0VALID=1,2\0SEQ=1,2\0\0".encode().ljust(252, b"\0")
    crc = zlib.crc32(body) ^ (0 if valid_crc else 1)
    record = (struct.pack("<III", 256, 256, crc) + body).ljust(1280, b"\0")
    entries = []
    for index in (1, 2):
        name = f"metadata{index}"
        path = tmp_path / f"{name}.bin"
        path.write_bytes(record)
        entries.append({
            "partition": name, "file": path.name, "verified": True,
            "expected_bytes": len(record), "received_bytes": len(record),
            "sha256": hashlib.sha256(record).hexdigest(),
        })
    (tmp_path / "backup-manifest.json").write_text(json.dumps({"files": entries}))

    if committed == 1 and valid_crc:
        assert set(public_install.factory_slot1_metadata(tmp_path)) == {1, 2}
    else:
        with pytest.raises(ValueError, match="not a verified slot 1 boot record"):
            public_install.factory_slot1_metadata(tmp_path)


@pytest.mark.parametrize("target", [1, 2])
@pytest.mark.parametrize("confirmed", [False, True])
def test_recovery_boot_uses_verified_records_before_reboot(tmp_path, monkeypatch, target, confirmed):
    body = b"COMMITTED=2\0VALID=1,2\0SEQ=1,2\0\0".ljust(252, b"\0")
    saved = (struct.pack("<III", 256, 256, zlib.crc32(body)) + body).ljust(1280, b"\0")
    for index in (1, 2):
        (tmp_path / f"ubi0_{index}.bin").write_bytes(saved)
    root2 = b"hsqs saved slot 2"
    (tmp_path / "ubi0_6.bin").write_bytes(root2)
    codes = {1: hashlib.sha256(saved).hexdigest(), 2: hashlib.sha256(saved).hexdigest(),
             6: hashlib.sha256(root2).hexdigest()}
    (tmp_path / "SHA256SUMS").write_text("".join(
        f"{codes.get(index, 'a' * 64)}  /dev/ubi0_{index}\n" for index in range(1, 7)
    ))
    calls = {}

    def remote(ssh, command, data=None):
        calls[command] = data
        if command.startswith("sh -s") and confirmed:
            return f"RECOVERY_PILOT_BOOT_SLOT_{target}\n".encode()
        return b""

    work = "/tmp/cudy-recovery-boot-test"
    root = tmp_path / "rootfs1.squashfs"
    root.write_bytes(b"hsqs test root")
    monkeypatch.setattr(
        public_install, "verified_slot1_recovery",
        lambda _: ((tmp_path, "b" * 64), (root, "c" * 64)),
    )
    monkeypatch.setattr(public_install, "new_ram_workspace", lambda *_: work)
    monkeypatch.setattr(public_install, "remote", remote)
    if confirmed:
        public_install.boot_recovery_slot([], tmp_path, target)
    else:
        with pytest.raises(ValueError, match="did not confirm"):
            public_install.boot_recovery_slot([], tmp_path, target)
    for index in (1, 2):
        record = calls[f"cat > {work}/metadata{index}.bin"]
        assert record[12:24] == f"COMMITTED={target}\0".encode()
        assert struct.unpack_from("<III", record) == (256, 256, zlib.crc32(record[12:264]))
        if target == 2:
            assert record == saved
    assert (b"/dev/ubi0_3" in calls[f"cat > {work}/images.sha256"]) is (target == 1)
    assert any("sleep 2; reboot" in call for call in calls) is confirmed


@pytest.mark.parametrize("case", ["valid", "oversized", "checksum", "other-board"])
def test_recovery_update_checks_archive_before_booting(tmp_path, case):
    archive = tmp_path / "update.tar"
    boot = bytes.fromhex("d00dfeed") + b"FIT"
    root = b"hsqs" + b"root"
    if case == "oversized":
        root = root.ljust(129 * public_install.OVERLAY_LEB + 1, b"\0")
    files = {"bootfs.itb": boot, "rootfs.squashfs": root}
    files["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()
    ).encode()
    if case == "checksum":
        files["SHA256SUMS"] = b"wrong\n"
    files["BOARD"] = b"other\n" if case == "other-board" else b"cudy,wr3600-v1 25.12\n"
    with tarfile.open(archive, "w") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, BytesIO(data))
    if case == "valid":
        assert public_install.verify_recovery_archive(archive) == (boot, root)
    else:
        with pytest.raises(ValueError, match={
            "oversized": "oversized", "checksum": "checksums", "other-board": "board",
        }[case]):
            public_install.verify_recovery_archive(archive)


@pytest.mark.parametrize("committed", [False, True])
def test_boot_stock_slot1_reboots_only_after_verified_commit(tmp_path, monkeypatch, committed):
    calls = []

    def remote(ssh, command, data=None):
        calls.append(command)
        if command.startswith("sh -s -- ") and committed:
            return b"FACTORY_SLOT1_COMMITTED\n"
        return b""

    monkeypatch.setattr(public_install, "ssh_command", lambda _: [])
    monkeypatch.setattr(public_install, "static_backup", lambda *a, **k: "sums")
    monkeypatch.setattr(public_install, "new_ram_workspace", lambda *_: "/tmp/factory")
    monkeypatch.setattr(public_install, "remote", remote)
    args = SimpleNamespace(action="boot-stock-slot1", mode="keep-factory", backup=tmp_path)
    if committed:
        public_install.install(args)
    else:
        with pytest.raises(ValueError, match="did not confirm"):
            public_install.install(args)
    assert any("boot-stock-slot1" in call for call in calls)
    assert any("sleep 2; reboot" in call for call in calls) is committed


@pytest.mark.parametrize("changed", [False, True])
def test_restore_matches_renumbered_factory_partitions_by_name(tmp_path, changed):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for stock restore checksum test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    check = source[
        source.index("check_named_factory_backup()") : source.index("check_overlay()")
    ]
    check = (
        check.replace("/sys/class/mtd/", "mtd/")
        .replace("/dev/", "dev/")
        .replace('[ -c "$device" ]', '[ -f "$device" ]')
    )
    (tmp_path / "dev").mkdir()
    sums = []
    for index, name in (
        (1, "loader"),
        (2, "bdinfo"),
        (6, "bootfs1"),
        (7, "rootfs1"),
        (10, "uboot1"),
        (11, "uboot2"),
    ):
        path = tmp_path / "mtd" / f"mtd{index}"
        path.mkdir(parents=True)
        (path / "name").write_bytes(name.encode())
        content = name.encode()
        (tmp_path / "dev" / f"mtd{index}ro").write_bytes(
            b"changed" if changed and name == "rootfs1" else content
        )
        sums.append(f"{hashlib.sha256(content).hexdigest()}  {name}\n")
    (tmp_path / "factory.sha256").write_bytes("".join(sums).encode())
    harness = 'set -eu\ndie() { echo "$*" >&2; exit 1; }\n'
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(
            harness + check + "check_named_factory_backup factory.sha256\n"
        ).encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is not changed
    if changed:
        assert b"Factory partition rootfs1 does not match the backup" in result.stderr


@pytest.mark.parametrize(
    ("action", "valid", "expected"),
    [
        ("restore-check", True, []),
        ("restore", False, []),
        (
            "restore",
            True,
            ["remove 17", "remove 16", "resize 6", "write 6", "write 5", "verify slot"],
        ),
    ],
)
def test_stock_restore_reclaims_space_only_after_payload_verification(
    tmp_path, action, valid, expected
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for stock restore test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    remove = source[
        source.index("remove_openwrt_volumes()") : source.index('\n[ "$(id -u)"')
    ]
    restore = source[
        source.index("restore|restore-check)") : source.index("\nconvert)\n")
    ]
    restore = restore.replace("/proc/mounts", "mounts").replace("/sys/class/block/", "")
    (tmp_path / "mounts").touch()
    (tmp_path / "ubi0").mkdir()
    (tmp_path / "ubi0" / "avail_eraseblocks").write_bytes(b"0\n")
    for index in (5, 6, 16, 17):
        volume = tmp_path / f"ubi0_{index}"
        volume.mkdir()
        (volume / "reserved_ebs").write_bytes(b"1\n")
    (tmp_path / "boot.itb").write_bytes(b"boot")
    (tmp_path / "root.sq").write_bytes(b"rootroot")
    harness = f"""
set -eu
action={action} mode=keep-factory work=. ubi=ubi0 leb=4
factory_boot_lebs=1 factory_root_lebs=2 boot_bytes=4 root_bytes=8
boot_hash=verified root_hash={"verified" if valid else "invalid"}
die() {{ echo "$*" >&2; exit 1; }}
nvram() {{ echo 0x1104; }}
check_named_factory_backup() {{ :; }}
volume() {{ :; }}
healthy() {{ :; }}
capacity() {{ :; }}
hash() {{ echo verified; }}
expect() {{ [ "$(cat "$1")" = "$2" ]; }}
bcm_bootstate() {{ echo 'committed 1 '; }}
ubirmvol() {{ echo "remove $3" >> events; mv "ubi0_$3" "removed-$3"; }}
ubirsvol() {{ echo "resize $3" >> events; echo "$5" > "ubi0_$3/reserved_ebs"; }}
ubiupdatevol() {{ :; }}
write_image() {{ echo "write $1" >> events; }}
check_slot2() {{ echo 'verify slot' >> events; }}
sync() {{ :; }}
"""
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(
            harness + remove + 'case "$action" in\n' + restore + "\nesac\n"
        ).encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is valid, result.stderr
    events = tmp_path / "events"
    assert (events.read_text().splitlines() if events.exists() else []) == expected


@pytest.mark.parametrize("layout", [None, "OpenWrt A/B", "OpenWrt + Recovery"])
def test_public_bundle_checks_both_payloads(tmp_path, layout):
    installed = layout is not None
    release = "wr3600-owrt-v9" if installed else "wr3600-owrt-v8_r1"
    fit = tmp_path / f"{release}-bootfs.itb"
    root = tmp_path / f"{release}-rootfs.squashfs"
    fit.write_bytes(bytes.fromhex("d00dfeed") + b"boot")
    root.write_bytes(b"hsqsroot")
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "release": release,
                "target": "cudy,wr3600-v1",
                "board_revision": "R77",
                "public": not installed,
                "openwrt": "25.12.6",
                "installation": "installed candidate",
                "sysupgrade_layout": layout,
                "validation": "offline passed",
                "bootfs_bytes": 8,
                "rootfs_bytes": 8,
            }
        )
    )
    checksums = "\n".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in (fit, root)
    )
    (tmp_path / "SHA256SUMS").write_text(checksums + "\n")
    if installed:
        with pytest.raises(ValueError, match="supported by this installer action"):
            bundle(tmp_path)
    assert bundle(tmp_path, allow_v9=installed)[:2] == (fit, root)
    if layout == "OpenWrt + Recovery":
        manifest_path = tmp_path / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest_path.write_text(json.dumps({**manifest, "slot2_geometry": "expanded"}))
        with pytest.raises(ValueError, match="supported by this installer action"):
            bundle(tmp_path, allow_v9=True)
        manifest_path.write_text(json.dumps({**manifest, "slot2_geometry": "factory"}))
    root.write_bytes(b"hsqsfail")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        bundle(tmp_path, allow_v9=installed)


@pytest.mark.parametrize(
    ("reset", "backup_valid", "slot_valid", "expected"),
    [
        (False, True, True, ["write 6", "write 5", "verify slot"]),
        (True, False, True, []),
        (True, True, False, ["write 6", "write 5", "verify slot"]),
        (
            True,
            True,
            True,
            ["write 6", "write 5", "verify slot", "SSH key", "-t /dev/ubi0_16"],
        ),
    ],
)
@pytest.mark.parametrize("use_key", [False, True])
def test_stock_update_resets_only_verified_openwrt_overlay(
    tmp_path, reset, backup_valid, slot_valid, expected, use_key
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for stock update test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    stage = source[source.index("stage|update)") : source.index("\ntrial)")]
    stage = stage.replace("cd / && ", "").replace("/dev/ubi0_16$", "overlay$")
    (tmp_path / "root.sq").write_bytes(b"root")
    (tmp_path / "boot.itb").write_bytes(b"boot")
    (tmp_path / "overlay").write_bytes(b"overlay")
    (tmp_path / "ubi_16").mkdir()
    (tmp_path / "ubi_6").mkdir()
    (tmp_path / "ubi_6" / "reserved_ebs").write_bytes(b"112\n")
    if reset:
        checksum = hashlib.sha256(b"overlay").hexdigest() if backup_valid else "0" * 64
        (tmp_path / "overlay.sha256").write_bytes(f"{checksum}  overlay\n".encode())
        if use_key:
            (tmp_path / "owner.pub").write_bytes(b"mock")
    harness = f"""
set -eu
action=update mode=keep-factory work=. ubi=ubi leb=126976 device_hash=-
boot_bytes=4 root_bytes=4
hash() {{ sha256sum "$1" | cut -d ' ' -f1; }}
boot_hash=$(hash boot.itb) root_hash=$(hash root.sq)
die() {{ exit 1; }}
check_backup() {{ :; }}
capacity() {{ :; }}
check_overlay() {{ :; }}
volume() {{ :; }}
healthy() {{ :; }}
dropbearkey() {{ :; }}
write_image() {{ echo "write $1" >> writes; }}
check_slot2() {{ echo 'verify slot' >> writes; {"true" if slot_valid else "false"}; }}
provision_reset_access() {{ echo 'SSH key' >> writes; }}
ubiupdatevol() {{ echo "$*" >> writes; }}
sync() {{ :; }}
case "$action" in
"""
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(harness + stage + "\nesac\n").encode(),
        capture_output=True,
        check=False,
    )
    writes = tmp_path / "writes"
    expected_writes = expected if use_key else [step for step in expected if step != "SSH key"]
    assert (writes.read_text().splitlines() if writes.exists() else []) == expected_writes
    assert (result.returncode == 0) == (backup_valid and slot_valid), result.stderr


def test_reset_ssh_handoff_can_reuse_only_the_same_owner_key(tmp_path):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for reset handoff test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    provision = source[
        source.index("provision_reset_access()") : source.index(
            "check_conversion_boot()"
        )
    ].replace("/dev/ubi0_18", "handoff")
    key = b"ssh-ed25519 " + b"A" * 68 + b"\n"
    (tmp_path / "owner.pub").write_bytes(key)
    harness = """
set -eu
ubi=ubi work=.
die() { echo "$*" >&2; exit 1; }
volume() { :; }
healthy() { :; }
hash() { sha256sum "$1" | cut -d ' ' -f1; }
ubimkvol() { mkdir ubi_18; echo 0 > ubi_18/data_bytes; }
write_image() { cp "$2" handoff; echo "$3" > ubi_18/data_bytes; }
dropbearkey() {
    if [ "$1" = -t ]; then printf 'host key' > "$4"; else echo 'Fingerprint: test'; fi
}
"""

    def run():
        return subprocess.run(
            [shell, "-s"],
            cwd=tmp_path,
            input=(harness + provision + "provision_reset_access\n").encode(),
            capture_output=True,
            check=False,
        )

    assert run().returncode == 0
    assert (tmp_path / "handoff").read_bytes() == key + b"host key"
    assert run().returncode == 0
    (tmp_path / "owner.pub").write_bytes(key.replace(b"A", b"B"))
    assert b"different key" in run().stderr
    assert (tmp_path / "handoff").read_bytes() == key + b"host key"


def test_factory_calibration_carries_only_verified_identity(tmp_path):
    raw = b"boardtype=0x0acf\0boardrev=0x1104\0cal=" + b"x" * 1000 + b"\0"
    files = {
        "96764SV1.nvm": raw,
        "unit-base-mac.txt": b"020000000001\n",
        "board-identity.txt": b"sb/0/macaddr=02:00:00:00:00:03\nsb/1/macaddr=02:00:00:00:00:04\n",
    }
    manifest = []
    for path, data in files.items():
        (tmp_path / path).write_bytes(data)
        manifest.append({"file": path, "sha256": hashlib.sha256(data).hexdigest()})
    (tmp_path / "manifest.json").write_text(json.dumps({"files": manifest}))
    output = calibration(tmp_path)
    assert output[:54] == b"02:00:00:00:00:01\n02:00:00:00:00:03\n02:00:00:00:00:04\n"
    assert output[54:119] == hashlib.sha256(raw).hexdigest().encode() + b"\n"
    assert output[119:] == raw
    (tmp_path / "96764SV1.nvm").write_bytes(raw + b"broken")
    with pytest.raises(ValueError, match="checksum"):
        calibration(tmp_path)


def test_maintenance_backup_rejects_unexpected_device(tmp_path):
    path = tmp_path / "checksum"
    path.write_text(f"{'0' * 64}  /dev/ubi0_3\n")
    with pytest.raises(ValueError, match="Invalid saved router checksum"):
        saved_checksums(path, ("/dev/ubi0_4",))


@pytest.mark.parametrize(
    ("root", "mount_source", "extra_mount", "factory_block", "accepted"),
    [
        ("ubiblock0_6", "/dev/ubiblock0_6", "", False, True),
        ("ubiblock0_6", "/dev/root", "", False, True),
        ("ubiblock0_4", "/dev/root", "", False, False),
        ("ubiblock0_4", "/dev/ubiblock0_6", "", False, False),
        ("ubiblock0_6", "/dev/root", "ubi0:data /data ubifs rw 0 0\n", False, False),
        ("ubiblock0_6", "/dev/root", "", True, False),
    ],
)
def test_conversion_requires_running_slot2_and_idle_factory_volumes(
    tmp_path, root, mount_source, extra_mount, factory_block, accepted
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for conversion guard test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    guard = source[
        source.index("check_conversion_boot()") : source.index('\n[ "$(id -u)"')
    ]
    for path in ("/tmp/sysinfo/", "/proc/", "/sys/class/block/", "/rom/etc/", "/etc/"):
        guard = guard.replace(path, "")
    (tmp_path / "board_name").write_bytes(b"cudy,wr3600-v1\n")
    (tmp_path / "cudy-storage-mode").write_bytes(b"private-overlay\n")
    (tmp_path / "cudy-public-release").touch()
    (tmp_path / "cmdline").write_bytes(b"root=/dev/root\n")
    (tmp_path / "ubiblock0_6").mkdir()
    (tmp_path / "ubiblock0_6/dev").write_bytes(b"253:6\n")
    number = "253:6" if root == "ubiblock0_6" else "253:4"
    (tmp_path / "self").mkdir()
    (tmp_path / "self/mountinfo").write_bytes(
        f"31 1 {number} / /rom ro shared:1 - squashfs {mount_source} ro\n".encode()
    )
    (tmp_path / "mounts").write_bytes(
        (f"{mount_source} /rom squashfs ro 0 0\n" + extra_mount).encode()
    )
    if factory_block:
        (tmp_path / "ubiblock0_4").touch()
    harness = 'die() { echo "$*" >&2; exit 1; }\n'
    harness += 'expect() { [ "$(cat "$1")" = "$2" ] || die "Unexpected $1"; }\n'
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(harness + guard + "check_conversion_boot\n").encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted, result.stderr


@pytest.mark.parametrize(
    ("committed", "mounted", "accepted"),
    [
        (2, True, True),
        (1, True, False),
        (2, False, False),
    ],
)
def test_keep_factory_conversion_requires_both_commits_and_live_overlay(
    tmp_path, committed, mounted, accepted
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for conversion guard test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    guard = source[
        source.index("check_live_keep_factory()") : source.index(
            "verify_factory_volume()"
        )
    ]
    guard = guard.replace("/proc/mounts", "mounts")
    overlay = "/dev/ubi0_16 /overlay ubifs rw,noatime 0 0\n" if mounted else ""
    (tmp_path / "mounts").write_bytes(("tmpfs /tmp tmpfs rw 0 0\n" + overlay).encode())
    harness = f"""
set -eu
expect() {{ :; }}
volume() {{ :; }}
healthy() {{ :; }}
die() {{ echo "$*" >&2; exit 1; }}
dd() {{ case "$1" in */ubi0_1) printf COMMITTED=2 ;; *) printf COMMITTED={committed} ;; esac; }}
"""
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(harness + guard + "check_live_keep_factory\n").encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted, result.stderr


@pytest.mark.parametrize("bad_backup", [False, True])
def test_keep_factory_conversion_writes_only_slot1_and_retires_backed_stock_data(
    tmp_path, bad_backup
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for conversion test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    convert = source[
        source.index("\nconvert)\n") : source.index(
            "\n*) die 'Unknown installer action'"
        )
    ]
    for index in (3, 4, 10, 11, 15, 16):
        sysfs = tmp_path / f"ubi0_{index}"
        sysfs.mkdir()
        for field, value in (
            ("upd_marker", 0),
            ("corrupted", 0),
            ("data_bytes", 4),
            ("reserved_ebs", 112),
        ):
            (sysfs / field).write_bytes(f"{value}\n".encode())
    (tmp_path / "factory.sha256").write_bytes(b"bdinfo  /dev/mtd2ro\n")
    harness = f"""
set -eu
action=convert from_keep_factory=1 work=. ubi=ubi0
boot_bytes=4 root_bytes=4 boot_hash=new root_hash=new
check_slot2() {{ :; }}
check_device() {{ :; }}
check_backup() {{ :; }}
check_live_keep_factory() {{ :; }}
volume() {{ :; }}
capacity() {{ :; }}
healthy() {{ :; }}
die() {{ echo "$*" >&2; exit 1; }}
hash() {{ case "$1" in /dev/mtd2ro) echo bdinfo ;; *) echo new ;; esac; }}
prefix_hash() {{ echo stock; }}
verify_factory_volume() {{ [ "$1" != 15 ] || {"false" if bad_backup else "true"}; }}
write_image() {{ echo "write $1" >> writes; }}
matches() {{ :; }}
ubirmvol() {{ echo "retire $3" >> writes; }}
sync() {{ :; }}
case "$action" in
"""
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(harness + convert + "\nesac\n").encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is not bad_backup, result.stderr
    writes = tmp_path / "writes"
    if bad_backup:
        assert not writes.exists()
    else:
        assert writes.read_text().splitlines() == [
            "write 4",
            "write 3",
            "retire 10",
            "retire 11",
            "retire 15",
        ]
        assert b"AB_LAYOUT_VERIFIED" in result.stdout


@pytest.mark.parametrize("valid_host", [True, False])
def test_ssh_handoff_validates_host_before_persisting_keys(tmp_path, valid_host):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for SSH handoff test")
    source = (Path(__file__).parents[1] / "build" / "public-ssh-init").read_text()
    for path, replacement in (
        ("/sys/class/ubi/ubi0_18", "sys-volume"),
        ("/dev/ubi0_18", "ubi0_18"),
        ("/etc/dropbear", "dropbear"),
        ("/proc/mounts", "mounts"),
        ("/tmp/cudy-access.", "./cudy-access."),
    ):
        source = source.replace(path, replacement)
    volume = tmp_path / "sys-volume"
    volume.mkdir()
    key = b"ssh-ed25519 " + b"A" * 68 + b"\n"
    host = b"test-host-key"
    for file, value in {
        "name": "cudy_access",
        "type": "static",
        "upd_marker": "0",
        "corrupted": "0",
        "data_bytes": str(len(key + host)),
    }.items():
        (volume / file).write_text(value)
    (tmp_path / "ubi0_18").write_bytes(key + host)
    (tmp_path / "mounts").write_bytes(b"ubi0:owrt_data /overlay ubifs rw,noatime 0 0\n")
    harness = (
        "dropbearkey() { echo 'ssh-ed25519 test'; }\n"
        if valid_host
        else "dropbearkey() { return 1; }\n"
    )
    harness += "sync() { :; }; ubirmvol() { touch retired; }\n"
    result = subprocess.run(
        [shell, "-s"],
        cwd=tmp_path,
        input=(harness + source + "boot\n").encode(),
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is valid_host, result.stderr
    if valid_host:
        assert (tmp_path / "dropbear" / "authorized_keys").read_bytes() == key
        assert (
            tmp_path / "dropbear" / "dropbear_ed25519_host_key"
        ).read_bytes() == host
    assert (tmp_path / "dropbear" / "authorized_keys").exists() is valid_host
    assert (tmp_path / "retired").exists() is valid_host


@pytest.mark.parametrize(
    ("mode", "action", "extra"),
    [
        ("keep-factory", "convert", ["--replace-factory"]),
        ("openwrt-ab", "convert", []),
        ("openwrt-ab", "convert", ["--from-keep-factory"]),
        ("keep-factory", "update", ["--from-keep-factory"]),
        ("keep-factory", "restore", []),
        ("openwrt-ab", "restore", ["--confirm-remove-openwrt"]),
        ("openwrt-ab", "commit", []),
    ],
)
def test_dangerous_actions_require_matching_mode_and_confirmation(
    tmp_path, mode, action, extra
):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    with pytest.raises(SystemExit) as error:
        main(
            [
                mode,
                action,
                "--router",
                "192.168.11.1",
                "--release",
                str(tmp_path),
                "--backup",
                str(tmp_path),
                "--known-hosts",
                str(known_hosts),
                *extra,
            ]
        )
    assert error.value.code == 2


def test_keep_factory_conversion_saves_and_reuses_router_backups(tmp_path, monkeypatch):
    known_hosts = tmp_path / "known_hosts"
    identity = tmp_path / "key"
    known_hosts.touch()
    identity.touch()
    boot = tmp_path / "wr3600-owrt-v9-bootfs.itb"
    boot.touch()
    committed = f"{'0' * 64}  /dev/ubi0_1\n{'1' * 64}  /dev/ubi0_2\n"
    calls = []

    def run_remote(ssh, command, data=None):
        assert "IdentitiesOnly=yes" in ssh
        if command.startswith("sh -s -- capture "):
            calls.append("capture")
            return committed.encode()
        if command.startswith("sh -s -- convert "):
            calls.append("convert")
            assert (records / "committed.sha256").read_text() == committed
            assert (records / "offline.sha256").is_file()
        return b""

    def capture(ssh, folder):
        folder.mkdir()
        checksums = []
        for index in public_install.OFFLINE_IDS:
            file = folder / f"ubi0_{index}.bin"
            file.write_bytes(bytes([index]))
            checksums.append(f"{public_install.digest(file)}  /dev/ubi0_{index}\n")
        return "".join(checksums)

    monkeypatch.setattr(
        public_install, "bundle", lambda *_, **__: (boot, boot, "a", "b")
    )
    monkeypatch.setattr(public_install, "static_backup", lambda _: "")
    monkeypatch.setattr(public_install, "remote", run_remote)
    monkeypatch.setattr(public_install, "put", lambda *args: None)
    monkeypatch.setattr(public_install, "capture_offline", capture)
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: None)
    records = tmp_path / "keep-factory-conversion"
    args = [
        "openwrt-ab",
        "convert",
        "--from-keep-factory",
        "--replace-factory",
        "--router",
        "192.168.11.1",
        "--release",
        str(tmp_path),
        "--backup",
        str(tmp_path),
        "--known-hosts",
        str(known_hosts),
        "--identity",
        str(identity),
    ]
    assert main(args) == 0
    assert main(args) == 0
    assert calls == ["capture", "convert", "convert"]


@pytest.mark.parametrize("action", ["backup", "stage"])
def test_password_install_uses_no_client_key(tmp_path, monkeypatch, capsys, action):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    image = tmp_path / "image"
    image.touch()
    commands = []

    def run_remote(ssh, command, data=None):
        assert ssh[0] == "ssh"
        assert "PreferredAuthentications=keyboard-interactive,password" in ssh
        assert "PubkeyAuthentication=no" in ssh
        assert "StrictHostKeyChecking=yes" in ssh
        assert "-i" not in ssh
        assert "owner.pub" not in command
        return b"SLOT2_VERIFIED\n" if command.startswith("sh -s -- stage ") else b""

    monkeypatch.setattr(
        public_install, "bundle", lambda *_, **__: (image, image, "a", "b")
    )
    monkeypatch.setattr(public_install, "remote", run_remote)
    monkeypatch.setattr(public_install, "put", lambda *args: None)
    monkeypatch.setattr(public_install, "static_backup", lambda _: "")
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kwargs: commands.append(command)
    )
    backup = tmp_path / "backup"

    assert (
        main(
            [
                "keep-factory",
                action,
                "--router",
                "192.168.11.1",
                "--release",
                str(tmp_path),
                "--backup",
                str(backup),
                "--known-hosts",
                str(known_hosts),
            ]
        )
        == 0
    )

    if action == "backup":
        assert len(commands) == 2
        assert all("--password-auth" in command for command in commands)
        assert all(
            "--identity" not in command and "--key" not in command
            for command in commands
        )
    else:
        assert len(commands) == 1
        assert commands[0][0] == "ssh"
        assert "SLOT2_VERIFIED" in capsys.readouterr().out
        assert not (backup / "openwrt-known_hosts").exists()


def test_factory_backup_passes_selected_key_to_both_collectors(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.touch()
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    commands = []
    monkeypatch.setattr(public_install, "bundle", lambda *_, **__: (key, key, "a", "b"))
    monkeypatch.setattr(public_install, "remote", lambda *_, **__: b"")
    monkeypatch.setattr(subprocess, "run", lambda command, **_: commands.append(command))

    assert main([
        "keep-factory", "backup", "--router", "192.168.10.1",
        "--release", str(tmp_path), "--backup", str(tmp_path / "backup"),
        "--known-hosts", str(known_hosts), "--identity", str(key),
    ]) == 0
    for command, option in zip(commands, ("--identity", "--key"), strict=True):
        assert command[command.index(option) + 1] == str(key)
        assert "--password-auth" not in command


@pytest.mark.parametrize(
    ("action", "extra", "steps"),
    [
        ("install", [], ["backup", "stage", "trial", "reboot"]),
        ("update", ["--create-backup"], ["backup", "update"]),
        ("update", ["--offer-trial"], ["update", "trial", "reboot"]),
        ("trial", ["--reboot"], ["trial", "reboot"]),
        ("trial", ["--create-backup", "--reboot"], ["backup", "trial", "reboot"]),
        ("commit", ["--confirm-trial-passed", "--reboot"], ["commit", "reboot"]),
        (
            "commit",
            ["--create-backup", "--confirm-trial-passed", "--reboot"],
            ["backup", "commit", "reboot"],
        ),
    ],
)
def test_installer_runs_actions_in_order(tmp_path, monkeypatch, action, extra, steps):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    events = []

    def run_action(args):
        events.append(args.action)

    monkeypatch.setattr(public_install, "install", run_action)
    monkeypatch.setattr("builtins.input", lambda _: events.append("confirm") or "1")
    result = main(
        [
            "keep-factory",
            action,
            "--release",
            str(tmp_path),
            "--backup",
            str(tmp_path / "backup"),
            "--router",
            "192.168.11.1",
            "--known-hosts",
            str(known_hosts),
            "--password",
            *extra,
        ]
    )

    assert result == 0
    expected = (
        ["update", "confirm", "trial", "reboot"] if "--offer-trial" in extra else steps
    )
    assert events == expected


def test_new_backup_failure_stops_update(tmp_path, monkeypatch):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    events = []

    def run_action(args):
        events.append(args.action)
        raise ValueError("Backup verification failed")

    monkeypatch.setattr(public_install, "install", run_action)
    monkeypatch.setattr(
        "builtins.input", lambda _: pytest.fail("Trial offered after failed backup")
    )
    with pytest.raises(SystemExit) as result:
        main(
            [
                "keep-factory",
                "update",
                "--create-backup",
                "--offer-trial",
                "--release",
                str(tmp_path),
                "--backup",
                str(tmp_path / "backup"),
                "--router",
                "192.168.11.1",
                "--known-hosts",
                str(known_hosts),
            ]
        )
    assert result.value.code == 1
    assert events == ["backup"]


@pytest.mark.parametrize(
    ("answers", "steps"),
    [(["invalid", "1"], ["update", "trial", "reboot"]), ([""], ["update"])],
)
def test_offer_trial_does_not_commit(tmp_path, monkeypatch, answers, steps):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    events = []

    def run_action(args):
        assert args.release == tmp_path
        assert args.backup == tmp_path / "backup"
        if args.action == "trial":
            assert args.reset_overlay is None
        events.append(args.action)

    monkeypatch.setattr(public_install, "install", run_action)
    answers = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert (
        main(
            [
                "keep-factory",
                "update",
                "--offer-trial",
                "--reset-overlay",
                str(tmp_path / "overlay"),
                "--openwrt-public-key",
                str(tmp_path / "key.pub"),
                "--release",
                str(tmp_path),
                "--backup",
                str(tmp_path / "backup"),
                "--router",
                "192.168.11.1",
                "--known-hosts",
                str(known_hosts),
            ]
        )
        == 0
    )
    assert events == steps


@pytest.mark.parametrize("action", ["stage", "update"])
def test_slot2_write_uploads_verified_device_data_first(tmp_path, monkeypatch, action):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    image = tmp_path / "image"
    image.touch()
    device = tmp_path / "device.bin"
    device.write_bytes(b"mock factory calibration")
    events = []

    def run_remote(ssh, command, data=None):
        if command.startswith(f"sh -s -- {action} "):
            assert public_install.digest(device) in command
            events.append(action)
        return b""

    monkeypatch.setattr(
        public_install, "bundle", lambda *a, **k: (image, image, "a", "b")
    )
    monkeypatch.setattr(public_install, "static_backup", lambda _: "")
    monkeypatch.setattr(public_install, "calibration", lambda _: device.read_bytes())
    monkeypatch.setattr(public_install, "remote", run_remote)
    monkeypatch.setattr(
        public_install,
        "put",
        lambda ssh, src, dest: events.append(dest.rsplit("/", 1)[-1]),
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    assert (
        main(
            [
                "keep-factory",
                action,
                "--release",
                str(tmp_path),
                "--backup",
                str(tmp_path),
                "--router",
                "192.168.11.1",
                "--known-hosts",
                str(known_hosts),
            ]
        )
        == 0
    )
    assert events == ["boot.itb", "root.sq", "device.bin", action]


@pytest.mark.parametrize("release", ["wr3600-owrt-v8_r2", "wr3600-owrt-v9"])
def test_fresh_install_stages_verified_ssh_key(tmp_path, monkeypatch, release):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    fit = tmp_path / f"{release}-bootfs.itb"
    fit.touch()
    (tmp_path / "manifest.json").write_text('{"ssh_handoff": true}')
    key = tmp_path / "test.pub"
    public = b"ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(32))
    key.write_bytes(public + b" comment\n")
    events = []

    def bundle(folder, *, allow_v9):
        assert allow_v9
        return fit, fit, "a", "b"

    def remote(ssh, command, data=None):
        if command.endswith("/owner.pub"):
            assert data == public + b"\n"
            events.append("owner key")
        if command.startswith("sh -s -- stage "):
            events.append("stage")
        return b""

    monkeypatch.setattr(public_install, "bundle", bundle)
    monkeypatch.setattr(public_install, "remote", remote)
    monkeypatch.setattr(public_install, "static_backup", lambda _: "")
    monkeypatch.setattr(public_install, "put", lambda *a: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    assert main([
        "keep-factory", "stage", "--release", str(tmp_path), "--backup", str(tmp_path),
        "--router", "192.168.11.1", "--known-hosts", str(known_hosts), "--openwrt-public-key", str(key),
    ]) == 0
    assert events == ["owner key", "stage"]


@pytest.mark.parametrize("existing_overlay", [False, True])
@pytest.mark.parametrize("use_key", [False, True])
def test_fresh_install_provisions_access_only_after_slot_verification(
    tmp_path, existing_overlay, use_key
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for v9 stage test")
    source = Path(__file__).with_name("install-public.sh").read_text()
    stage = source[source.index("stage|update)") : source.index("\ntrial)")]
    for name in ("boot.itb", "root.sq"):
        (tmp_path / name).write_bytes(b"mock")
    if use_key:
        (tmp_path / "owner.pub").write_bytes(b"mock")
    (tmp_path / "ubi").mkdir()
    (tmp_path / "ubi" / "avail_eraseblocks").write_bytes(b"100\n")
    (tmp_path / "ubi_6").mkdir()
    (tmp_path / "ubi_6" / "reserved_ebs").write_bytes(b"112\n")
    if existing_overlay:
        (tmp_path / "ubi_16").mkdir()
    harness = """
set -eu
action=stage mode=keep-factory work=. ubi=ubi device_hash=- leb=126976
boot_bytes=4 root_bytes=4 boot_hash=good root_hash=good
hash() { echo good; }
die() { echo "$*" >&2; exit 1; }
check_backup() { :; }
capacity() { :; }
dropbearkey() { :; }
write_image() { echo "write $1" >> writes; }
check_slot2() { echo 'verify slot' >> writes; }
provision_reset_access() { echo 'SSH key' >> writes; }
ubimkvol() { echo "create $3" >> writes; }
sync() { :; }
case "$action" in
"""
    result = subprocess.run([shell, "-s"], cwd=tmp_path, input=(harness + stage + "\nesac\n").encode(),
                            capture_output=True, check=False)
    writes = tmp_path / "writes"
    if existing_overlay:
        assert result.returncode == 1 and not writes.exists()
    else:
        assert result.returncode == 0, result.stderr
        expected = ["write 6", "write 5", "verify slot"]
        if use_key:
            expected.append("SSH key")
        assert writes.read_text().splitlines() == [*expected, "create 16"]


def test_password_argument_does_not_echo_inline_value(capsys):
    with pytest.raises(SystemExit):
        main(["keep-factory", "install", "--password", "credential-placeholder"])
    assert "credential-placeholder" not in capsys.readouterr().err


def test_long_step_prints_progress_and_finishes_the_line(monkeypatch, capsys):
    tick = threading.Event()
    real_print = print

    def observe(*args, **kwargs):
        real_print(*args, **kwargs)
        if args == ("Processing:.",):
            tick.set()

    monkeypatch.setattr(public_install, "print", observe, raising=False)
    with public_install.progress("Backing up", interval=0.01):
        assert tick.wait(timeout=2)
    result = capsys.readouterr().out
    assert result.startswith("Backing up\nProcessing:.")
    assert result.endswith("\n")


def test_expand_overlay_verifies_backup_before_sending_expand(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    tar = tmp_path / "tar-arm"
    tar.write_bytes(b"test tar")
    board = "b" * 64
    payload = b"\0" * (public_install.OVERLAY_LEB * 2)
    checksum = hashlib.sha256(payload).hexdigest()
    trace = []

    def remote(ssh, command, data=None):
        if command == "sh -s -- inspect":
            return f"{board} 2 3\n".encode()
        if command.startswith("sh -s -- expand "):
            assert checksum in command and board in command
            trace.append("expand")
            return b"OVERLAY_EXPANDED 100 200 KiB\n"
        return b""

    def capture(ssh, directory, volume_ids):
        assert volume_ids == (16,)
        (directory / "ubi0_16.bin").write_bytes(payload)
        trace.append("backup")
        return f"{checksum}  /dev/ubi0_16\n"

    def put(ssh, source, target):
        assert (backup / "overlay.json").is_file()
        trace.append(source.name)

    monkeypatch.setattr(public_install, "OVERLAY_TAR", tar)
    monkeypatch.setattr(public_install, "remote", remote)
    monkeypatch.setattr(public_install, "capture_offline", capture)
    monkeypatch.setattr(public_install, "put", put)
    public_install.expand_overlay(SimpleNamespace(action="expand-overlay", backup=backup), [])
    assert trace == ["backup", "ubi0_16.bin", "tar-arm", "expand"]


def test_ab_update_runs_sysupgrade_only_after_test(tmp_path, monkeypatch):
    archive = tmp_path / "sysupgrade.tar"
    archive.write_bytes(b"test image")
    calls = []

    def remote(ssh, command, data=None):
        calls.append(command)
        if "upgrade.sh check" in command:
            assert hashlib.sha256(archive.read_bytes()).hexdigest() in command
            raise subprocess.CalledProcessError(1, "sysupgrade --test")
        return b""

    monkeypatch.setattr(public_install, "remote", remote)
    monkeypatch.setattr(public_install, "put", lambda *args: calls.append("upload"))
    with pytest.raises(subprocess.CalledProcessError):
        public_install.update_ab([], archive)
    assert calls[2] == "upload"
    assert calls[3].endswith("/upgrade.sh")
    assert calls[4].endswith("/platform.sh")
    assert "upgrade.sh check" in calls[5]
    assert not any("upgrade.sh apply" in call for call in calls)


@pytest.mark.parametrize("confirmed", [False, True])
def test_maintenance_queue_accepts_the_marker_after_ubi_output(monkeypatch, confirmed):
    output = b"Volume ID 19, size 1 LEBs\n"
    if confirmed:
        output += b"OVERLAY_MAINTENANCE_QUEUED\n"
    monkeypatch.setattr(public_install, "ssh_command", lambda _: [])
    monkeypatch.setattr(public_install, "overlay_archive_tool", lambda: None)
    monkeypatch.setattr(public_install, "remote", lambda *args: output)
    args = SimpleNamespace(action="prepare-overlay", identity=None, port=2222)
    if confirmed:
        public_install.install(args)
    else:
        with pytest.raises(ValueError, match="did not confirm"):
            public_install.install(args)


@pytest.mark.parametrize("with_password", [False, True])
def test_preinit_consumes_request_after_copying_credentials_and_unmounting(tmp_path, with_password):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for maintenance preinit test")
    source = (
        Path(__file__).parents[2]
        / "kernel/independent/openwrt/installed-25/lib/preinit/79_cudy_overlay_maintenance"
    ).read_text()
    for original, fixture in (
        ("/tmp/sysinfo/", ""),
        ("/sys/class/ubi/", ""),
        ("/tmp/", ""),
        ("/dev/", "devices/"),
    ):
        source = source.replace(original, fixture)
    auth = "password" if with_password else "key"
    credential = (
        ("shadow", b"root:$6$fixture:1:0:99999:7:::")
        if with_password else ("dropbear/authorized_keys", b"public key fixture")
    )
    files = {
        "board_name": b"cudy,wr3600-v1",
        "ubi0_19/name": b"owrt_expand",
        "ubi0_19/type": b"static",
        "ubi0_19/upd_marker": b"0",
        "ubi0_19/corrupted": b"0",
        "ubi0_19/data_bytes": b"41",
        "ubi0_16/name": b"owrt_data",
        "ubi0_16/upd_marker": b"0",
        "ubi0_16/corrupted": b"0",
        "devices/ubi0_19": f"CUDY_OVERLAY_MAINTENANCE_V1 {auth} 2244\n".encode(),
        "cudy-overlay-source/upper/etc/config/network": b"lan configuration fixture",
        "cudy-overlay-source/upper/etc/dropbear/dropbear_ed25519_host_key": b"host key fixture",
        f"cudy-overlay-source/upper/etc/{credential[0]}": credential[1],
    }
    for filename, contents in files.items():
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    helpers = """
mount() { printf 'mounted\n' >> events; }
umount() { printf 'unmounted\n' >> events; }
ubirmvol() { printf 'consumed\n' >> events; }
sync() { :; }
"""
    command = "\ncudy_prepare_overlay_maintenance && echo prepared\n"
    result = subprocess.run(
        [shell, "-s"], cwd=tmp_path, input=(helpers + source + command).encode(),
        capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"prepared"
    assert (tmp_path / "events").read_text().splitlines() == ["mounted", "unmounted", "consumed"]
    assert (tmp_path / "cudy-overlay-config/auth").read_text().strip() == f"{auth} 2244"
    assert (tmp_path / f"cudy-overlay-config/{credential[0]}").read_bytes() == credential[1]

    (tmp_path / f"cudy-overlay-source/upper/etc/{credential[0]}").unlink()
    (tmp_path / f"cudy-overlay-config/{credential[0]}").unlink()
    (tmp_path / "events").write_text("")
    result = subprocess.run(
        [shell, "-s"], cwd=tmp_path, input=(helpers + source + command).encode(),
        capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert (tmp_path / "events").read_text().splitlines() == ["mounted", "unmounted"]

    (tmp_path / "ubi0_10").mkdir()
    (tmp_path / "events").write_text("")
    result = subprocess.run(
        [shell, "-s"], cwd=tmp_path, input=(helpers + source + command).encode(),
        capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert (tmp_path / "events").read_text() == ""


@pytest.mark.parametrize("fail_extract", [False, True])
@pytest.mark.parametrize("ssh_maintenance", [False, True])
def test_offline_expansion_restores_the_original_volume_on_failure(
    tmp_path, fail_extract, ssh_maintenance
):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell required for offline overlay test")
    source = Path(__file__).with_name("expand-overlay.sh").read_text()
    for original, fixture in (
        ("/tmp/sysinfo/", ""),
        ("/sys/class/ubi/ubi0", "ubi0"),
        ("/sys/class/mtd/", "mtd/"),
        ("/sys/class/block/", "blocks/"),
        ("/dev/mtd2ro", "devices/bdinfo"),
        ("/dev/ubi0", "devices/ubi0"),
        ("/etc/cudy-storage-mode", "storage"),
        ("/proc/", ""),
        ("/tmp", "ram"),
    ):
        source = source.replace(original, fixture)
    source = source.replace("[ -c ", "[ -f ")
    files = {
        "storage": b"ubi-maintenance-ram",
        "board_name": b"cudy,wr3600-v1",
        "cmdline": b"rdinit=/init",
        "mounts": b"tmpfs ram tmpfs rw,nosuid 0 0\n",
        "mtd/mtd0/size": b"134217728",
        "mtd/mtd0/erasesize": b"131072",
        "mtd/mtd2/name": b"bdinfo",
        "mtd/mtd3/name": b"image",
        "ubi0/mtd_num": b"3",
        "ubi0/ro_mode": b"0",
        "ubi0/eraseblock_size": b"126976",
        "ubi0/avail_eraseblocks": b"9",
        "ubi0_16/reserved_ebs": b"2",
        "ubi0_16/usable_eb_size": b"126976",
        "ubi0_16/data_bytes": b"253952",
        "devices/bdinfo": b"test board",
    }
    if ssh_maintenance:
        files.update({
            "storage": b"private-overlay",
            "ram/cudy-overlay-maintenance": b"",
            "mounts": (
                b"tmpfs ram tmpfs rw,nosuid 0 0\n"
                b"tmpfs ram/root tmpfs rw,nosuid 0 0\n"
                b"overlayfs:ram/root / overlay rw 0 0\n"
                b"/dev/ubiblock0_6 /rom squashfs ro 0 0\n"
            ),
        })
    for index, name in enumerate(("metadata1", "metadata2", "bootfs1", "rootfs1", "bootfs2", "rootfs2"), 1):
        files[f"ubi0_{index}/name"] = name.encode()
        files[f"ubi0_{index}/type"] = b"static" if index in (1, 2, 3, 5) else b"dynamic"
        files[f"devices/ubi0_{index}"] = bytes(12) + b"COMMITTED=2"
    files["ubi0_16/name"] = b"owrt_data"
    files["ubi0_16/type"] = b"dynamic"
    for index in (1, 2, 3, 4, 5, 6, 16):
        files[f"ubi0_{index}/upd_marker"] = b"0"
        files[f"ubi0_{index}/corrupted"] = b"0"
    original = b"a" * 253952
    files["devices/ubi0_16"] = original
    work = "ram/cudy-overlay-test"
    files[f"{work}/original.bin"] = original
    tar = b"""#!/bin/sh
case "$1" in
    --version) echo 'tar (GNU tar)' ;;
    --sort=name)
        while [ "$1" != -czf ]; do shift; done
        printf 'archive data' > "$2"
        ;;
    --list) : ;;
    --extract) test ! -f fail-extract ;;
esac
"""
    files[f"{work}/tar-arm"] = tar
    if fail_extract:
        files["fail-extract"] = b"1"
    for filename, content in files.items():
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    harness = """
id() { echo 0; }
stat() { echo '700 0 0'; }
mount() { :; }
umount() { :; }
df() { if [ -f formatted ]; then echo 'overlay 300'; else echo 'overlay 200'; fi; }
ubirsvol() { printf '%s' "$5" > ubi0_16/reserved_ebs; }
ubiupdatevol() {
    if [ "$1" = -t ]; then
        printf 'new filesystem' > "$2"
        touch formatted
    else
        cp "$2" "$1"
    fi
}
sync() { :; }
"""
    args = [
        shell, "-s", "--", "expand", work, hashlib.sha256(original).hexdigest(),
        "2", hashlib.sha256(b"test board").hexdigest(), hashlib.sha256(tar).hexdigest()
    ]
    result = subprocess.run(
        args, input=(harness + source).encode(), cwd=tmp_path, capture_output=True, check=False
    )
    if fail_extract:
        assert result.returncode != 0
        assert b"original overlay was restored" in result.stderr
        assert (tmp_path / "devices/ubi0_16").read_bytes() == original
        assert (tmp_path / "ubi0_16/reserved_ebs").read_text() == "2"
    else:
        assert result.returncode == 0, result.stderr
        assert b"OVERLAY_EXPANDED 200 300 KiB" in result.stdout
        assert (tmp_path / "ubi0_16/reserved_ebs").read_text() == "3"
