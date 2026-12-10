import ipaddress
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import router_status


@pytest.fixture
def password_sessions(monkeypatch):
    sessions = []

    def create(*args, **kwargs):
        session = SimpleNamespace(
            closed=False, authenticated_password=lambda: None, password=kwargs.get("password"),
            allow_new_host=kwargs["allow_new_host"],
        )

        def close():
            session.closed = True

        session.close = close
        sessions.append(session)
        return session

    monkeypatch.setattr(router_status, "PasswordSession", create)
    return sessions


@pytest.mark.parametrize(
    ("args", "actions"), [([], True), (["--actions"], True), (["--status-only"], False)]
)
def test_menu_is_on_by_default(monkeypatch, args, actions):
    calls = []
    monkeypatch.setattr(sys, "argv", ["router_status.py", *args])
    monkeypatch.setattr(router_status, "choose_adapter", lambda: 19)
    monkeypatch.setattr(
        router_status, "connect_and_run", lambda *args: calls.append(args)
    )
    assert router_status.main() == 0
    assert calls == [(19, actions, None, None)]


@pytest.mark.parametrize(
    ("stock", "overlay", "factory", "expected"),
    [
        (True, False, True, "Factory"),
        (True, True, True, "Keep Factory"),
        (False, True, True, "Keep Factory"),
        (False, True, False, "Unsupported OpenWrt layout"),
        (False, False, False, "Unknown or incomplete"),
    ],
)
def test_layout_report(capsys, stock, overlay, factory, expected):
    fields = {
        "kernel": "4.19.294" if stock else "6.12.112",
        "uid": "0",
        "mounted_root": "/dev/ubiblock0_4" if stock else "/dev/ubiblock0_6",
        "commit_1": "1",
        "commit_2": "2",
        "volume_3": "bootfs1",
        "volume_4": "rootfs1",
        "volume_5": "bootfs2",
        "volume_6": "rootfs2",
    }
    if stock:
        fields.update(stock_slot="1", boardrev="0x1104")
    else:
        fields.update(board="cudy,wr3600-v1", firmware="OpenWrt 25.12.6 wr3600-owrt-v9")
    if overlay:
        fields["volume_16"] = "owrt_data"
    if factory:
        fields.update(volume_10="data", volume_11="defaults", volume_15="rootfs_data")
    router_status.show_status(fields)
    output = capsys.readouterr().out
    assert f"Storage layout    {expected}\n" in output
    assert f"Running slot      {'1' if stock else '2'}\n" in output
    assert "Committed slot    Conflicting boot records\n" in output


@pytest.mark.parametrize(
    ("volume_15", "expected"), [("rootfs_data", "Factory"), ("", "Unknown or incomplete")]
)
def test_ram_recovery_reports_on_flash_layout_without_enabling_factory_install(
    capsys, volume_15, expected
):
    status = router_status.show_status({
        "kernel": "6.6.144", "uid": "0", "board": "cudy,wr3600-v1",
        "firmware": "OpenWrt 24.10.8 wr3600-owrt-v2", "storage_mode": "ubi-maintenance-ram",
        "commit_1": "1", "commit_2": "1",
        "volume_3": "bootfs1", "volume_4": "rootfs1", "volume_5": "bootfs2",
        "volume_6": "rootfs2", "volume_10": "data", "volume_11": "defaults",
        "volume_15": volume_15,
    })
    output = capsys.readouterr().out
    assert f"Storage layout    {expected}\n" in output
    assert "Running slot      RAM\n" in output
    assert "Committed slot    1\n" in output
    assert not router_status.available_actions(status, "root")


def test_route_must_match_selected_adapter(monkeypatch):
    monkeypatch.setattr(
        router_status,
        "windows_json",
        lambda _: {
            "InterfaceIndex": 19,
            "InterfaceAlias": "Ethernet 2",
            "IPAddress": "192.168.11.2",
        },
    )
    router = ipaddress.IPv4Address("192.168.11.1")
    assert router_status.route_source(router, 19) == "192.168.11.2"
    with pytest.raises(ValueError, match="routes .* through Ethernet 2"):
        router_status.route_source(router, 58)


def test_probe_checks_host_key_and_leaves_password_prompt_to_ssh(monkeypatch, tmp_path):
    def run(command, **kwargs):
        assert "StrictHostKeyChecking=ask" in command
        assert command[command.index("-b") + 1] == "192.168.11.2"
        assert "stdin" not in kwargs and "input" not in kwargs
        assert "stderr" not in kwargs
        assert command[-1].startswith("sh -c ")
        return subprocess.CompletedProcess(
            command, 0, "banner\nWR3600_STATUS_V1\nuid\t0\nkernel\t6.12.112\n"
        )

    monkeypatch.setattr(router_status.shutil, "which", lambda _: "ssh.exe")
    monkeypatch.setattr(router_status.subprocess, "run", run)
    report = router_status.probe(
        ipaddress.IPv4Address("192.168.11.1"),
        2222,
        "root",
        "192.168.11.2",
        tmp_path / "known_hosts",
    )
    assert report == {"uid": "0", "kernel": "6.12.112"}


def test_ssh_login_failure_stops_before_installer_menu(
    monkeypatch, capsys, password_sessions
):
    answers = iter(["", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(sys, "argv", ["router_status.py"])
    monkeypatch.setattr(router_status, "choose_adapter", lambda: 19)
    monkeypatch.setattr(router_status, "route_source", lambda *a: "192.168.11.2")
    def reject(*args):
        assert args[-1] is password_sessions[-1]
        raise OSError("SSH authentication failed")

    monkeypatch.setattr(router_status, "probe", reject)
    monkeypatch.setattr(
        router_status,
        "choose_action",
        lambda _: pytest.fail("Menu opened after login failure"),
    )
    assert router_status.main() == 1
    assert "SSH authentication failed" in capsys.readouterr().err
    assert password_sessions[0].closed


def keep_factory_status(*, stock=False, committed="2", root=True):
    return router_status.RouterStatus(
        stock,
        not stock,
        "Keep Factory",
        "OpenWrt 25.12.6 wr3600-owrt-v9",
        "1" if stock else "2",
        committed,
        root,
    )


def test_actions_match_running_and_committed_slot():
    assert set(router_status.available_actions(keep_factory_status(), "root")) == {
        "stock",
        "update",
        "recovery-convert",
    }
    assert set(
        router_status.available_actions(keep_factory_status(committed="1"), "root")
    ) == {"stock", "commit"}
    assert set(
        router_status.available_actions(
            keep_factory_status(stock=True, committed="1"), "root"
        )
    ) == {"update", "trial", "commit", "restore", "recovery-from-stock"}
    assert not router_status.available_actions(keep_factory_status(root=False), "root")
    legacy = keep_factory_status()._replace(layout="Unsupported OpenWrt layout")
    assert not router_status.available_actions(legacy, "root")


def test_restored_factory_in_slot2_can_boot_slot1(monkeypatch, tmp_path):
    status = keep_factory_status(stock=True)._replace(layout="Factory", running="2", committed="2")
    assert router_status.available_actions(status, "root") == {
        "boot-stock-slot1": "Verify and boot factory slot 1",
    }
    assert not router_status.available_actions(status._replace(committed="1"), "root")
    monkeypatch.setattr(router_status, "backup_default", lambda *a, **k: tmp_path)
    answers = iter(["", "", "", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert router_status.installer_args("boot-stock-slot1", status) is None
    assert router_status.installer_args("boot-stock-slot1", status) == [
        "keep-factory", "boot-stock-slot1", "--backup", str(tmp_path),
    ]


def test_recovery_pilot_offers_only_the_boot_switch_for_each_phase():
    pilot = keep_factory_status()._replace(layout="OpenWrt + Recovery (trial)")
    assert list(router_status.available_actions(pilot, "root")) == [
        "recovery-finish", "stage-slot1-recovery", "boot-recovery-slot1",
    ]
    ram = pilot._replace(running="RAM", committed="1", storage_mode="ubi-maintenance-ram")
    assert list(router_status.available_actions(ram, "root")) == ["boot-openwrt-slot2"]
    fallback = pilot._replace(committed="1")
    assert list(router_status.available_actions(fallback, "root")) == ["boot-openwrt-slot2"]


@pytest.mark.parametrize("cancel_at", [None, "retry", "reboot"])
def test_recovery_update_waits_for_enter_and_offers_retry(
    tmp_path, monkeypatch, password_sessions, cancel_at,
):
    normal = keep_factory_status()._replace(layout="OpenWrt + Recovery", board_fingerprint="a" * 64)
    maintenance = normal._replace(running="RAM", committed="1", storage_mode="ubi-maintenance-ram")
    statuses = iter([normal, None, maintenance, normal])
    answers = iter([
        "", "", "", "", "q" if cancel_at == "reboot" else "",
        "q" if cancel_at == "retry" else "", "",
    ])
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    def probe(*args):
        status = next(statuses)
        if status is None:
            assert prompts[-1] == router_status.REBOOT_PROMPT
            raise OSError("SSH failed: Authentication failed.")
        return status

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(router_status, "local_recovery_password", lambda _: "recovery test password")
    monkeypatch.setattr(router_status, "route_source", lambda *_: "192.168.11.2")
    monkeypatch.setattr(router_status, "probe", probe)
    monkeypatch.setattr(router_status, "show_status", lambda status: status)
    menu = iter(["recovery-update", None])
    monkeypatch.setattr(router_status, "choose_action", lambda _: next(menu))
    archive = tmp_path / "update.tar"
    requested = ["recovery-openwrt", "recovery-update", "--archive", str(archive), "--backup", str(tmp_path)]
    monkeypatch.setattr(router_status, "installer_args", lambda *args: requested)
    calls = []
    monkeypatch.setattr(
        router_status, "public_install", lambda command, *, session: calls.append((command, session)),
    )
    router_status.connect_and_run(19, True)
    assert prompts[4] == router_status.REBOOT_PROMPT
    assert [command[1] for command, _ in calls] == [
        "boot-recovery-slot1", *(["recovery-update"] if cancel_at is None else []),
    ]
    if cancel_at == "reboot":
        assert len(password_sessions) == 1
        assert len(prompts) == 5
        return
    assert prompts[5] == router_status.RETRY_PROMPT
    assert password_sessions[1].password == "recovery test password"
    if cancel_at is None:
        assert prompts[6:] == [router_status.REBOOT_PROMPT]
        assert calls[1][0][:len(requested)] == requested
        assert calls[1][1] is password_sessions[2]
        assert password_sessions[2].password is None


def test_recovery_restore_automatically_reboots_through_recovery(
    tmp_path, monkeypatch, password_sessions,
):
    normal = keep_factory_status()._replace(layout="OpenWrt + Recovery", board_fingerprint="a" * 64)
    maintenance = normal._replace(running="RAM", committed="1", storage_mode="ubi-maintenance-ram")
    stock = normal._replace(stock=True, openwrt=False, running="1", committed="1", layout="Factory")
    statuses = iter([normal, maintenance, stock])
    answers = iter([""] * 6)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(router_status, "local_recovery_password", lambda _: None)
    monkeypatch.setattr(router_status, "route_source", lambda *_: "192.168.11.2")
    probed = []

    def probe(address, *args):
        probed.append(str(address))
        return next(statuses)

    monkeypatch.setattr(router_status, "probe", probe)
    monkeypatch.setattr(router_status, "show_status", lambda status: status)
    menu = iter(["recovery-restore", None])
    monkeypatch.setattr(router_status, "choose_action", lambda _: next(menu))
    requested = [
        "recovery-openwrt", "recovery-restore", "--backup", str(tmp_path / "factory-backup"),
        "--confirm-remove-openwrt", "--boot-checkpoint", str(tmp_path / "checkpoint"),
    ]
    monkeypatch.setattr(router_status, "installer_args", lambda *args: requested)
    calls = []
    monkeypatch.setattr(
        router_status, "public_install", lambda command, *, session: calls.append(command),
    )
    router_status.connect_and_run(19, True)
    assert calls[0][:4] == ["recovery-openwrt", "boot-recovery-slot1", "--backup", str(tmp_path / "checkpoint")]
    assert calls[1][:5] == requested[:5]
    assert "--boot-checkpoint" not in calls[1]
    assert probed == ["192.168.11.1", "192.168.11.1", "192.168.10.1"]
    assert len(password_sessions) == 3


def test_conversion_requires_explicit_stock_replacement(monkeypatch, tmp_path):
    monkeypatch.setattr(router_status, "prompt_path", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(router_status, "prompt_backup_path", lambda _=None: tmp_path)
    (tmp_path / "factory").mkdir()
    (tmp_path / "factory/backup-manifest.json").touch()
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert router_status.installer_args("recovery-convert", keep_factory_status()) is None
    monkeypatch.setattr("builtins.input", lambda _: "INSTALL RECOVERY")
    assert router_status.installer_args("recovery-convert", keep_factory_status()) == [
        "recovery-openwrt", "finalize-recovery-layout", "--backup", str(tmp_path), "--confirm-recovery-setup",
    ]


def test_backup_default_remembers_same_router_and_separates_factory_restore(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(router_status, "REPO", tmp_path)
    board = "a" * 64
    original = tmp_path / "backups/original"
    current = tmp_path / "backups/current"
    other = tmp_path / "backups/other"
    for folder, fingerprint, has_openwrt in (
        (original, board, False),
        (current, board, True),
        (other, "b" * 64, True),
    ):
        factory = folder / "factory"
        factory.mkdir(parents=True)
        (factory / "backup-manifest.json").write_text(
            json.dumps(
                {
                    "static_backups_verified": True,
                    "files": [
                        {"partition": "bdinfo", "verified": True, "sha256": fingerprint}
                    ],
                }
            )
        )
        ubi = {"ubi0_5": {"name": "bootfs2"}, "ubi0_6": {"name": "rootfs2"}}
        if has_openwrt:
            ubi["ubi0_16"] = {"name": "owrt_data"}
        (factory / "inventory.json").write_text(json.dumps({"ubi": ubi}))
    router_status.remember_backup(board, current)
    assert router_status.backup_default(board) == current
    assert router_status.backup_default(board, original=True) == original


def test_saved_paths_can_be_replaced_with_an_inaccessible_legacy_record(
    monkeypatch, tmp_path, capsys,
):
    monkeypatch.setattr(router_status, "REPO", tmp_path)
    board = "a" * 64
    name = f"{board}.txt"
    cache = tmp_path / router_status.PATH_CACHE
    cache.mkdir(parents=True)
    legacy = cache / name
    legacy.write_text(str(tmp_path / "old-backup"), encoding="utf-8")
    assert router_status.read_saved_path(name) == tmp_path / "old-backup"

    replace = Path.replace

    def replace_unless_legacy(source, target):
        if target == legacy:
            raise PermissionError("legacy record is inaccessible")
        assert source.parent == target.parent
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_unless_legacy)
    for label in ("first", "second"):
        backup = tmp_path / f"{label}-backup"
        release = tmp_path / f"{label}-release"
        release.mkdir()
        (release / "manifest.json").touch()
        router_status.remember_backup(board, backup, release)
        assert router_status.read_saved_path(name) == backup
        assert router_status.installed_release(board) == release

    assert legacy.read_text(encoding="utf-8") == str(tmp_path / "old-backup")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("confirm", [False, True])
def test_wizard_checks_stock_backup_before_offering_factory_restore(
    monkeypatch, tmp_path, confirm, password_sessions
):
    answers = iter(["", "", "", "", "RESTORE STOCK" if confirm else "", "q"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(router_status, "route_source", lambda *a: "192.168.11.2")
    probed = []
    monkeypatch.setattr(router_status, "probe", lambda *args: probed.append(args[-1]))
    monkeypatch.setattr(
        router_status,
        "show_status",
        lambda _: keep_factory_status(stock=True, committed="1"),
    )
    monkeypatch.setattr(router_status, "choose_action", lambda _: "restore")
    monkeypatch.setattr(router_status, "prompt_backup_path", lambda _: tmp_path)
    calls = []
    def install(command, *, session):
        assert session is probed[0]
        assert not session.closed
        calls.append(command)

    monkeypatch.setattr(router_status, "public_install", install)
    router_status.connect_and_run(19, actions_enabled=True)
    assert [call[1] for call in calls] == (
        ["restore-check", "restore"] if confirm else ["restore-check"]
    )
    if confirm:
        assert "--confirm-remove-openwrt" in calls[1]
    assert password_sessions[0].closed


@pytest.mark.parametrize("existing", [True, False])
def test_update_reconnects_to_stock_and_uses_its_verified_identity(
    monkeypatch, tmp_path, existing, password_sessions
):
    backup_dir = tmp_path / "backups/router-backup"
    if existing:
        (backup_dir / "factory").mkdir(parents=True)
        (backup_dir / "factory/backup-manifest.json").touch()
    backup_input = (
        str(Path("backups") / "router-backup") if existing else "router-backup"
    )
    answers = iter([
        "", "", "", "", "y", "",
        backup_input, "keep", "y", "q",
    ])
    statuses = iter(
        [keep_factory_status(), keep_factory_status(stock=True, committed="1")]
    )
    pins = []
    calls = []

    def probe(*args):
        pin = args[4]
        pin.write_text("verified host key")
        pins.append(str(pin))
        return next(statuses)

    def run(command, **kwargs):
        assert command[command.index("--known-hosts") + 1] == pins[-1]
        assert password_sessions[0].closed
        calls.append(command[2:])

    def install(command, *, session):
        assert command[command.index("--known-hosts") + 1] == pins[-1]
        assert session is password_sessions[1]
        assert not session.closed
        calls.append(command)

    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(router_status, "REPO", tmp_path)
    monkeypatch.setattr(router_status, "probe", probe)
    monkeypatch.setattr(router_status, "show_status", lambda status: status)
    monkeypatch.setattr(router_status, "route_source", lambda *args: "192.168.11.2")
    monkeypatch.setattr(router_status, "choose_action", lambda _: "update")
    monkeypatch.setattr(router_status, "prompt_path", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(router_status.subprocess, "run", run)
    monkeypatch.setattr(router_status, "public_install", install)
    router_status.connect_and_run(19, actions_enabled=True)
    assert len(set(pins)) == 2
    assert [call[:2] for call in calls] == [
        ["--to-stock", "--router"],
        ["keep-factory", "update"],
    ]
    assert "--reset-overlay" not in calls[-1]
    assert calls[-1][calls[-1].index("--backup") + 1] == str(backup_dir)
    assert ("--create-backup" in calls[-1]) is not existing
    assert "--offer-trial" in calls[-1]
    assert password_sessions[1].closed


@pytest.mark.parametrize("action", ["install-keep", "install-recovery"])
@pytest.mark.parametrize("use_key", [False, True])
def test_fresh_v9_factory_actions_stage_keep_factory(tmp_path, monkeypatch, action, use_key):
    status = keep_factory_status(stock=True, committed="1")._replace(layout="Factory")
    assert action in router_status.available_actions(status, "root")
    release = tmp_path / "v9"
    release.mkdir()
    (release / "manifest.json").write_text(json.dumps({"release": "wr3600-owrt-v9"}))
    backup = tmp_path / "new-backup"
    key = tmp_path / "test.pub"
    paths = iter([release, key] if use_key else [release])
    monkeypatch.setattr(router_status, "prompt_path", lambda *a, **k: next(paths))
    monkeypatch.setattr(router_status, "prompt_backup_path", lambda: backup)
    monkeypatch.setattr(router_status, "prepare_slot1_recovery", lambda *_: None)
    monkeypatch.setattr(router_status, "overlay_archive_tool", lambda: None)
    answers = iter(["y" if use_key else "", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert router_status.installer_args(action, status) == [
        "keep-factory", "install", "--release", str(release), "--backup", str(backup),
        "--password", *(["--openwrt-public-key", str(key)] if use_key else []),
    ]


@pytest.mark.parametrize("use_key", [False, True])
@pytest.mark.parametrize("cache_writable", [False, True])
def test_recovery_setup_resumes_after_reboot_and_reuses_paths(
    tmp_path, monkeypatch, password_sessions, use_key, cache_writable
):
    monkeypatch.setattr(router_status, "REPO", tmp_path)
    monkeypatch.setattr(router_status, "route_source", lambda *_: "192.168.10.2")
    release = tmp_path / "custom-v9"
    release.mkdir()
    (release / "manifest.json").write_text(json.dumps({"release": "wr3600-owrt-v9"}))
    backup = tmp_path / "new-backup"
    key = tmp_path / "owner"
    key.touch()
    public_key = key.with_suffix(".pub")
    public_key.touch()
    board = "a" * 64
    factory = keep_factory_status(stock=True, committed="1")._replace(layout="Factory")
    owrt = keep_factory_status()
    recovery = owrt._replace(
        layout="OpenWrt + Recovery (trial)", running="RAM", committed="1",
        storage_mode="ubi-maintenance-ram", ubi_free=67,
    )
    statuses = iter([
        factory, None, keep_factory_status(committed="1"),
        None, None, keep_factory_status(stock=True, committed="1"), owrt,
        recovery, owrt._replace(layout="OpenWrt + Recovery"),
    ])
    logins = []
    commands = []
    prompts = []
    answers = iter([
        "192.168.10.1", "", "22", "", "y" if use_key else "", "y", "",  # Stage and reboot.
        "",  # OpenWrt is still starting. Retry.
        "y", "",  # OpenWrt trial. Return to stock.
        "", "v",  # Keep the verified stock key on Enter, then request verification.
        "y", "",  # Commit from stock.
        "", "",  # Wait for recovery and the return to slot 2.
    ])
    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(router_status, "prepare_slot1_recovery", lambda *_: None)
    monkeypatch.setattr(router_status, "overlay_archive_tool", lambda: None)
    monkeypatch.setattr(router_status, "local_recovery_password", lambda _: None)
    monkeypatch.setattr(router_status, "factory_slot1_metadata", lambda _: None)
    monkeypatch.setattr(router_status, "factory_slot2", lambda _: None)
    monkeypatch.setattr(router_status, "static_backup", lambda *a, **k: f"{board}  bdinfo\n")
    menu_choices = iter(["install-recovery", None])
    monkeypatch.setattr(router_status, "choose_action", lambda _: next(menu_choices))
    paths = iter([release, public_key] if use_key else [release])
    monkeypatch.setattr(router_status, "prompt_path", lambda *a, **k: next(paths))
    folders = iter([backup])
    monkeypatch.setattr(router_status, "prompt_backup_path", lambda: next(folders))
    monkeypatch.setattr(
        router_status, "backup_matches", lambda folder, fingerprint, original: (
            folder == backup and fingerprint == board
        )
    )
    monkeypatch.setattr(router_status, "show_status", lambda status: status)
    if not cache_writable:
        def deny_replace(*args):
            raise PermissionError("cache is locked")

        monkeypatch.setattr(Path, "replace", deny_replace)

    def probe(address, port, username, source, known_hosts, identity, session):
        logins.append((str(address), port, identity))
        status = next(statuses)
        if str(address) == "192.168.10.1":
            if status is None:
                assert known_hosts.read_bytes() == b"original stock host key"
                assert not session.allow_new_host
                raise OSError("SSH host key does not match the verified key.")
            assert not known_hosts.exists()
            assert session.allow_new_host
            key = b"original stock host key" if status is factory else b"new stock host key"
            known_hosts.write_bytes(key)
        if status is None:
            raise ConnectionRefusedError("still booting")
        known_hosts.touch()
        return status._replace(board_fingerprint=board)

    def install(command, *, session):
        commands.append(command)
        if command[1] == "install":
            (backup / "factory").mkdir(parents=True)
            (backup / "factory/backup-manifest.json").touch()

    monkeypatch.setattr(router_status, "probe", probe)
    monkeypatch.setattr(router_status, "public_install", install)
    monkeypatch.setattr(
        router_status.subprocess, "run", lambda command, **k: commands.append(command[2:])
    )
    router_status.connect_and_run(19, actions_enabled=True)

    openwrt_key = key if use_key else None
    assert logins == [
        ("192.168.10.1", 22, None),
        ("192.168.11.1", 2222, openwrt_key),
        ("192.168.11.1", 2222, openwrt_key),
        ("192.168.10.1", 22, None),
        ("192.168.10.1", 22, None),
        ("192.168.10.1", 22, None),
        ("192.168.11.1", 2222, openwrt_key),
        ("192.168.11.1", 2222, None),
        ("192.168.11.1", 2222, openwrt_key),
    ]
    later = [["recovery-openwrt", step] for step in (
            "stage-slot1-recovery", "boot-recovery-slot1", "finalize-recovery-layout", "boot-openwrt-slot2",
    )]
    assert [command[:2] for command in commands] == [
        ["keep-factory", "install"], ["--to-stock", "--identity" if use_key else "--router"],
        ["keep-factory", "commit"], *later,
    ]
    assert commands[2][commands[2].index("--release") + 1] == str(release)
    assert commands[2][commands[2].index("--backup") + 1] == str(backup)
    assert prompts.count(router_status.RETRY_HOST_KEY_PROMPT) == 2
    if cache_writable:
        assert router_status.installed_release(board) == release


def test_incompatible_recovery_setup_returns_to_menu_before_requesting_a_backup(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"release": "wr3600-owrt-v8_r2"}))
    stock = keep_factory_status(stock=True, committed="1")._replace(layout="Factory")
    assert router_status.installer_args("install-recovery", stock, tmp_path) is None


@pytest.mark.parametrize("answer", ["0", "q"])
def test_recovery_menu_can_exit(monkeypatch, capsys, answer):
    status = keep_factory_status()._replace(layout="OpenWrt + Recovery")
    monkeypatch.setattr("builtins.input", lambda _: answer)
    assert router_status.choose_action(router_status.available_actions(status, "root")) is None
    assert "0. Exit" in capsys.readouterr().out


def test_recovery_factory_restore_checks_backup_before_confirmation(
    tmp_path, monkeypatch, capsys
):
    status = keep_factory_status()._replace(
        layout="OpenWrt + Recovery", board_fingerprint="a" * 64, storage_mode="ubi-maintenance-ram",
    )
    monkeypatch.setattr(
        router_status, "backup_default", lambda fingerprint, **kwargs: tmp_path
    )
    monkeypatch.setattr("builtins.input", lambda _: "")
    checked = []
    monkeypatch.setattr(
        router_status, "check_ab_factory_backup", lambda *args: checked.append(args)
    )
    monkeypatch.setattr(
        router_status, "factory_slot1_metadata", lambda factory: checked.append(factory)
    )
    assert router_status.installer_args("recovery-restore", status) is None
    assert checked == [(tmp_path, status.board_fingerprint), tmp_path / "factory"]
    output = capsys.readouterr().out
    assert "Restore replaces both slots with stock" in output


def test_ram_recovery_uses_the_private_half_of_the_selected_public_key(
    tmp_path, monkeypatch, capsys,
):
    private = tmp_path / "recovery key"
    public = private.with_suffix(".pub")
    public.touch()
    private.touch()
    missing = tmp_path / "public-only.pub"
    missing.touch()
    prompts = iter(["", str(missing), f'"{public}"', "", "", "y", "q"])
    monkeypatch.setattr("builtins.input", lambda _: next(prompts))
    monkeypatch.setattr(router_status, "route_source", lambda *_: "192.168.11.2")
    status = keep_factory_status()._replace(
        layout="OpenWrt + Recovery", storage_mode="ubi-maintenance-ram", committed="1", running="RAM",
    )
    used_keys = []

    def probe(*args):
        used_keys.append(args[-2])
        assert args[-1] is None
        return status

    monkeypatch.setattr(router_status, "probe", probe)
    monkeypatch.setattr(router_status, "show_status", lambda result: result)
    monkeypatch.setattr(router_status, "choose_action", lambda _: "boot-openwrt-slot2")
    monkeypatch.setattr(router_status, "prompt_backup_path", lambda _: tmp_path)
    calls = []
    monkeypatch.setattr(router_status.subprocess, "run", lambda command, **_: calls.append(command))
    router_status.connect_and_run(19, True)

    assert used_keys == [private]
    assert calls[0][calls[0].index("--identity") + 1] == str(private)
    assert "SSH private key was not found" in capsys.readouterr().out


def test_recovery_update_accepts_a_sysupgrade_archive(tmp_path, monkeypatch):
    archive = tmp_path / "cudy-wr3600-sysupgrade-candidate.tar"
    archive.touch()
    monkeypatch.setattr("builtins.input", lambda _: "y")
    monkeypatch.setattr(
        router_status, "prompt_path",
        lambda label, default, *, directory: Path(default) if not directory else None,
    )
    monkeypatch.setattr(router_status, "verify_recovery_archive", lambda _: None)
    monkeypatch.setattr(router_status, "recovery_checkpoint", lambda: tmp_path)
    status = keep_factory_status()._replace(layout="OpenWrt + Recovery")
    assert router_status.installer_args("recovery-update", status, tmp_path) == [
        "recovery-openwrt", "recovery-update", "--archive", str(archive), "--backup", str(tmp_path),
    ]
