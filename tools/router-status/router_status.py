#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check router status and show the available installer actions."""

import argparse
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory, mkstemp
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
BOOT_ENDPOINTS = {
    "stock": (ipaddress.IPv4Address("192.168.10.1"), 2222),
    "openwrt": (ipaddress.IPv4Address("192.168.11.1"), 2222),
    "recovery": (ipaddress.IPv4Address("192.168.11.1"), 2222),
}
INSTALL_ACTIONS = ("install-keep", "install-recovery")
RECOVERY_MODE = "recovery-openwrt"
PATH_CACHE = Path(".work/router-status")
REBOOT_PROMPT = "Press Enter when the router is available again after reboot, or q to cancel: "
RETRY_PROMPT = "Press Enter to retry or q to cancel: "
RETRY_HOST_KEY_PROMPT = "Press Enter to retry, v to verify a new SSH host key, or q to cancel: "
sys.path.insert(0, str(REPO / "tools"))

from install.cached_ssh import PasswordSession
from install.public_install import (
    V9_RELEASE_FOLDERS,
    check_ab_factory_backup,
    digest,
    factory_slot1_metadata,
    factory_slot2,
    overlay_archive_tool,
    prepare_slot1_recovery,
    progress,
    slot1_recovery_directory,
    static_backup,
    storage_recovery_image,
    verify_recovery_archive,
)
from install.public_install import main as public_install

ADAPTERS = """
$connected = @(Get-NetIPInterface -AddressFamily IPv4 -ConnectionState Connected)
$addresses = @(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred |
    Where-Object { $_.InterfaceIndex -in $connected.InterfaceIndex -and $_.IPAddress -notlike '127.*' } |
    Select-Object InterfaceIndex, InterfaceAlias, IPAddress, PrefixLength)
ConvertTo-Json -InputObject $addresses -Compress
"""


def windows_json(script: str) -> object:
    encoding = "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            encoding + script,
        ],
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=20,
    )
    return json.loads(result.stdout)


def choose_adapter() -> int:
    adapters: dict[int, tuple[str, list[str]]] = {}
    for row in windows_json(ADAPTERS):
        name, addresses = adapters.setdefault(
            row["InterfaceIndex"], (row["InterfaceAlias"], [])
        )
        addresses.append(f"{row['IPAddress']}/{row['PrefixLength']}")
    if not adapters:
        raise ValueError("No connected Windows adapter has an IPv4 address.")
    print("\nConnected Windows adapters")
    interfaces = list(adapters)
    for number, (name, addresses) in enumerate(adapters.values(), 1):
        print(f"  {number}. {name} ({', '.join(addresses)})")
    choice = input("Adapter number: ").strip()
    if not choice.isdecimal() or not 1 <= int(choice) <= len(interfaces):
        raise ValueError("Choose one of the listed adapter numbers.")
    return interfaces[int(choice) - 1]


def route_source(address: ipaddress.IPv4Address, adapter: int) -> str:
    route = windows_json(f"""
$source = Find-NetRoute -RemoteIPAddress '{address}' |
    Where-Object {{ $_.CimClass.CimClassName -eq 'MSFT_NetIPAddress' }} |
    Select-Object -First 1 InterfaceIndex, InterfaceAlias, IPAddress
ConvertTo-Json -InputObject $source -Compress
""")
    if not route:
        raise ValueError(f"Windows has no IPv4 route to {address}.")
    if route["InterfaceIndex"] != adapter:
        raise ValueError(
            f"Windows routes {address} through {route['InterfaceAlias']}. Choose that adapter or check the cable and IPv4 settings."
        )
    if route["IPAddress"] == str(address):
        raise ValueError("The router address is assigned to this PC.")
    return str(ipaddress.IPv4Address(route["IPAddress"]))


def openssh_probe(
    address: ipaddress.IPv4Address,
    port: int,
    username: str,
    source: str,
    known_hosts: Path,
    identity: Path | None,
    command: str,
) -> str:
    ssh = shutil.which("ssh.exe")
    if ssh is None:
        raise ValueError("Windows OpenSSH Client (ssh.exe) was not found on PATH.")
    print("\nVerify the SSH host fingerprint before accepting it.", flush=True)
    auth = ["-i", str(identity), "-o", "IdentitiesOnly=yes",
            "-o", "PreferredAuthentications=publickey"] if identity else [
        "-o", "PreferredAuthentications=keyboard-interactive,password", "-o", "PubkeyAuthentication=no",
    ]
    ssh_options = [
        ssh,
        "-4",
        "-F",
        os.devnull,
        "-T",
        "-b",
        source,
        "-p",
        str(port),
        "-o",
        "ConnectTimeout=8",
        "-o",
        "NumberOfPasswordPrompts=1",
        *auth,
        "-o",
        "StrictHostKeyChecking=ask",
        "-o",
        "GlobalKnownHostsFile=none",
        "-o",
        f'UserKnownHostsFile="{known_hosts.as_posix()}"',
        "-l",
        username,
        str(address),
    ]
    return subprocess.run(
        [*ssh_options, command],
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ).stdout


def probe(
    address: ipaddress.IPv4Address,
    port: int,
    username: str,
    source: str,
    known_hosts: Path,
    identity: Path | None = None,
    session: PasswordSession | None = None,
) -> dict[str, str]:
    command = "sh -c " + shlex.quote((HERE / "probe.sh").read_text(encoding="utf-8"))
    if session is None:
        output = openssh_probe(address, port, username, source, known_hosts, identity, command)
    else:
        result = session.run(command, timeout=30, check=True)
        output = result.stdout.decode("utf-8", errors="replace")
    lines = output.splitlines()
    if "WR3600_STATUS_V1" not in lines:
        raise ValueError("The SSH server did not return a router status report.")
    fields = {}
    for line in lines[lines.index("WR3600_STATUS_V1") + 1 :]:
        key, separator, value = line.partition("\t")
        if separator and re.fullmatch(r"[a-z0-9_]+", key):
            fields[key] = "".join(char for char in value if char.isprintable())
    if not fields.get("kernel") or not fields.get("uid", "").isdecimal():
        raise ValueError("The SSH server returned an incomplete router status report.")
    return fields


class RouterStatus(NamedTuple):
    stock: bool
    openwrt: bool
    layout: str
    firmware: str
    running: str
    committed: str
    root: bool
    board_fingerprint: str = ""
    storage_mode: str = ""
    ubi_free: int | None = None


def show_status(fields: dict[str, str]) -> RouterStatus:
    stock = fields.get("kernel") == "4.19.294" and fields.get("stock_slot") in (
        "1",
        "2",
    )
    openwrt = bool(fields.get("firmware")) and fields.get("board") == "cudy,wr3600-v1"
    storage_mode = fields.get("storage_mode", "")
    recovery_ram = storage_mode == "ubi-maintenance-ram" and fields.get("board") == "cudy,wr3600-v1"
    free = fields.get("ubi_free", "")
    factory_volumes = {10: "data", 11: "defaults", 15: "rootfs_data"}
    slot_volumes = {3: "bootfs1", 4: "rootfs1", 5: "bootfs2", 6: "rootfs2"}
    layout = "Unknown or incomplete"
    if (stock or openwrt or recovery_ram) and all(
        fields.get(f"volume_{i}") == name for i, name in slot_volumes.items()
    ):
        factory = all(
            fields.get(f"volume_{i}") == name for i, name in factory_volumes.items()
        )
        overlay = fields.get("volume_16") == "owrt_data"
        if overlay and fields.get("rootfs1_lebs") == "1":
            finalized = (
                not any(fields.get(f"volume_{i}") for i in factory_volumes)
                and fields.get("bootfs2_lebs") == "37" and fields.get("rootfs2_lebs") == "129"
                and free.isdecimal() and int(free) <= 8
            )
            layout = "OpenWrt + Recovery" if finalized else "OpenWrt + Recovery (trial)"
        elif factory and overlay:
            layout = "Keep Factory"
        elif (
            factory
            and (stock or recovery_ram)
            and not any(fields.get(f"volume_{i}") for i in (16, 17, 18))
        ):
            layout = "Factory"
        elif (
            (openwrt or recovery_ram)
            and overlay
            and not any(fields.get(f"volume_{i}") for i in factory_volumes)
        ):
            layout = "Unsupported OpenWrt layout"

    slots = {"/dev/ubiblock0_4": "1", "/dev/ubiblock0_6": "2"}
    running = {
        slots.get(fields.get(key, "")) for key in ("mounted_root", "boot_root")
    } - {None}
    if stock:
        running.add(fields["stock_slot"])
    commits = {fields.get(key) for key in ("commit_1", "commit_2", "stock_commit")} & {
        "1",
        "2",
    }
    running_slot = next(iter(running)) if len(running) == 1 else "Unknown"
    if recovery_ram:
        running_slot = "RAM"
    both_records = fields.get("commit_1") in ("1", "2") and fields.get("commit_2") in (
        "1",
        "2",
    )
    committed = "Unknown"
    if len(commits) > 1:
        committed = "Conflicting boot records"
    elif commits and (
        both_records or stock and fields.get("stock_commit") in ("1", "2")
    ):
        committed = next(iter(commits))

    firmware = fields.get("firmware") or ("Cudy stock firmware" if stock else "Unknown")
    model = fields.get("model") or fields.get("board") or "Unknown"
    revision = fields.get("boardrev", "")
    if stock and revision == "0x1104":
        revision += " (R77)"
    elif openwrt and not revision:
        revision = "R77 firmware target"
    print(f"\nModel             {model}")
    print(f"Board revision    {revision or 'Unknown'}")
    print(f"Firmware          {firmware}")
    print(f"Kernel            {fields['kernel']}")
    print(f"Running slot      {running_slot}")
    print(f"Committed slot    {committed}")
    print(f"Storage layout    {layout}")
    if storage_mode == "ubi-maintenance-ram":
        print("Boot mode         Storage recovery (RAM)")
    if layout.startswith("OpenWrt + Recovery"):
        available = fields.get("overlay_available_kib", "")
        if available.isdecimal():
            print(f"Overlay available {int(available) / 1024:.1f} MiB")
        if free.isdecimal():
            print(f"Unallocated UBI   {int(free)} eraseblocks")
    print(f"Root SSH access   {'Yes' if fields['uid'] == '0' else 'No'}")
    fingerprint = fields.get("board_fingerprint", "")
    return RouterStatus(
        stock,
        openwrt,
        layout,
        firmware,
        running_slot,
        committed,
        fields["uid"] == "0",
        fingerprint if re.fullmatch(r"[a-f0-9]{64}", fingerprint) else "",
        storage_mode,
        int(free) if free.isdecimal() else None,
    )


def available_actions(status: RouterStatus, username: str) -> dict[str, str]:
    if not status.root or username != "root":
        return {}
    if status.layout == "Factory" and status.stock and status.running == status.committed == "1":
        return {
            "install-keep": "Install OpenWrt and keep factory firmware",
            "install-recovery": "Install Recovery + OpenWrt",
        }
    if status.layout == "Factory" and status.stock and status.running == status.committed == "2":
        return {"boot-stock-slot1": "Verify and boot factory slot 1"}
    if status.layout.startswith("OpenWrt + Recovery"):
        finalized = status.layout == "OpenWrt + Recovery"
        if status.storage_mode == "ubi-maintenance-ram" and status.committed == "1":
            if finalized:
                return {
                    "recovery-update": "Update OpenWrt in slot 2",
                    "recovery-restore": "Restore factory stock from backup",
                    "boot-openwrt-slot2": "Return to OpenWrt in slot 2",
                }
            if status.ubi_free is not None:
                return {
                    "finalize-recovery-layout": "Expand slot 2 and usable flash",
                    "boot-openwrt-slot2": "Return to OpenWrt in slot 2",
                }
            return {"boot-openwrt-slot2": "Return to OpenWrt in slot 2"}
        if status.openwrt and status.running == "2" and status.committed == "1":
            return {"boot-openwrt-slot2": "Set working slot 2 as default"}
        if status.openwrt and status.running == status.committed == "2":
            if finalized:
                return {
                    "recovery-update": "Update OpenWrt through recovery",
                    "boot-recovery-slot1": "Boot recovery in slot 1",
                    "recovery-restore": "Restore factory stock",
                }
            return {
                "recovery-finish": "Finish Recovery + OpenWrt setup",
                "stage-slot1-recovery": "Stage or repair slot 1 recovery",
                "boot-recovery-slot1": "Boot recovery in slot 1 (SSH pilot)",
            }
        return {}
    if status.layout != "Keep Factory":
        return {}
    if status.stock and status.running == status.committed == "1":
        return {
            "update": "Update OpenWrt in slot 2 from stock",
            "trial": "Trial-boot slot 2",
            "commit": "Commit a verified slot-2 trial",
            "restore": "Remove OpenWrt and restore original factory firmware",
            "recovery-from-stock": "Convert Keep Factory to Recovery + OpenWrt",
        }
    if status.openwrt and status.running == "2" and status.committed in ("1", "2"):
        actions = {"stock": "Boot stock in slot 1"}
        if status.committed == "1":
            actions["commit"] = "Confirm the OpenWrt trial in slot 2"
        else:
            actions["update"] = "Boot stock to update OpenWrt"
            if status.firmware == "OpenWrt 25.12.6 wr3600-owrt-v9":
                actions["recovery-convert"] = "Convert to Recovery + OpenWrt"
        return actions
    return {}


def choose_action(actions: dict[str, str]) -> str | None:
    if not actions:
        print("\nNo actions for this router state in this version of the wizard.")
        return None
    print("\nAvailable actions")
    choices = list(actions)
    for number, label in enumerate(actions.values(), 1):
        print(f"  {number}. {label}")
    exit_number = "0"
    print(f"  {exit_number}. Exit")
    while True:
        choice = input(f"Action [{exit_number}]: ").strip() or exit_number
        if choice.lower() in (exit_number, "q"):
            return None
        if choice.isdecimal() and 1 <= int(choice) <= len(choices):
            return choices[int(choice) - 1]
        print("Choose one of the listed action numbers.")


def prompt_path(label: str, default: str = "", *, directory: bool = True) -> Path:
    hint = f" [{default}]" if default else ""
    value = input(f"{label}{hint}: ").strip().strip('"') or default
    if not value:
        raise ValueError(f"{label} is required.")
    path = (REPO / Path(value).expanduser()).resolve()
    exists = path.is_dir() if directory else path.is_file()
    if not exists:
        raise ValueError(f"{label} was not found: {path}")
    return path


def backup_matches(folder: Path, fingerprint: str, original: bool) -> bool:
    factory = folder / "factory"
    if original and not factory.is_dir():
        factory = folder
    try:
        report = json.loads(
            (factory / "backup-manifest.json").read_text(encoding="utf-8")
        )
        if not report.get("static_backups_verified") or not any(
            row.get("partition") == "bdinfo"
            and row.get("verified") is True
            and row.get("sha256") == fingerprint
            for row in report.get("files", [])
        ):
            return False
        if original:
            ubi = json.loads((factory / "inventory.json").read_text(encoding="utf-8"))[
                "ubi"
            ]
            return (
                ubi.get("ubi0_5", {}).get("name") == "bootfs2"
                and ubi.get("ubi0_6", {}).get("name") == "rootfs2"
                and not any(f"ubi0_{index}" in ubi for index in (16, 17, 18))
            )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
    return True


def read_saved_path(name: str) -> Path | None:
    cache = REPO / PATH_CACHE
    for folder in (cache / "paths", cache):
        try:
            value = (folder / name).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if value:
            return Path(value)
    return None


def backup_default(
    fingerprint: str, *, original: bool = False, offline: bool = False
) -> Path | None:
    if not fingerprint:
        return None
    if not original:
        saved = read_saved_path(f"{fingerprint}.txt")
        if saved is not None and backup_matches(saved, fingerprint, original=False):
            return saved
    candidates = []
    for manifest in (REPO / "backups").rglob("backup-manifest.json"):
        factory = manifest.parent
        folder = factory.parent if factory.name == "factory" else factory
        if offline and not (folder / "keep-factory-conversion/offline.sha256").is_file():
            continue
        if backup_matches(folder, fingerprint, original):
            candidates.append((manifest.stat().st_mtime, folder))
    return max(candidates)[1] if candidates else None


def remember_backup(fingerprint: str, folder: Path, release: Path | None = None) -> None:
    if not fingerprint:
        return
    # Older records may have retained a private Windows ACL after being moved.
    cache = REPO / PATH_CACHE / "paths"
    paths = {f"{fingerprint}.txt": folder}
    if release is not None:
        paths[f"{fingerprint}.release.txt"] = release
    try:
        cache.mkdir(parents=True, exist_ok=True)
        for name, path in paths.items():
            descriptor, temporary_name = mkstemp(dir=cache)
            temporary = Path(temporary_name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as record:
                    record.write(str(path))
                temporary.replace(cache / name)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as error:
        print(f"Could not save the selected paths for the next run: {error}", file=sys.stderr)


def prompt_backup_path(default: Path | None = None) -> Path:
    hint = f" [{default}]" if default is not None else ""
    value = (
        input(f"Backup name or path (names go under backups){hint}: ")
        .strip()
        .strip('"')
    )
    if not value:
        if default is not None:
            return default
        raise ValueError("A backup name or path is required.")
    path = Path(value).expanduser()
    if not path.anchor and len(path.parts) == 1:
        path = Path("backups") / path
    return (REPO / path).resolve()


def default_release() -> Path:
    for folder in V9_RELEASE_FOLDERS:
        release = REPO / "releases" / folder
        if (release / "manifest.json").is_file() and (release / "SHA256SUMS").is_file():
            return release
    return REPO / "releases/v9"


def installed_release(fingerprint: str) -> Path:
    if fingerprint:
        path = read_saved_path(f"{fingerprint}.release.txt")
        if path is not None and path.is_absolute() and (path / "manifest.json").is_file():
            return path
    default = default_release()
    if (default / "manifest.json").is_file():
        return default
    return prompt_path("Exact release folder for the image in slot 2", "releases/v9")


def optional_openwrt_key() -> list[str]:
    if input("Provision an OpenSSH Ed25519 public key for the first OpenWrt login? [y/N]: ").strip().lower() != "y":
        return []
    key = prompt_path("OpenSSH Ed25519 public key file", directory=False)
    return ["--openwrt-public-key", str(key)]


def ssh_identity_path(path: Path) -> Path:
    key = path.expanduser().resolve()
    if key.suffix.lower() == ".pub":
        if not key.is_file():
            raise ValueError(f"SSH public key was not found: {key}")
        key = key.with_suffix("")
    if not key.is_file():
        raise ValueError(f"SSH private key was not found: {key}")
    return key


def prompt_ssh_identity(default: Path | None) -> Path | None:
    hint = f"{default}, p for password" if default else "password login"
    while True:
        value = input(f"SSH key file (.pub accepted) [{hint}]: ").strip().strip('"')
        if not value:
            return default
        if value.lower() == "p":
            return None
        try:
            return ssh_identity_path(REPO / Path(value).expanduser())
        except ValueError as error:
            print(error)


def recovery_checkpoint() -> Path:
    default = max(
        (path for path in (REPO / "backups").glob("slot1-recovery-trial-*")
         if (path / "SHA256SUMS").is_file()),
        default=None,
    )
    print("Select the checkpoint backup created while staging or updating slot 2.")
    return prompt_backup_path(default)


def recovery_password_file(board: str) -> Path:
    if board:
        directory = slot1_recovery_directory(REPO, board)
        if directory.is_dir():
            return directory / "password.txt"
    return REPO / ".work/storage-recovery-credentials/password.txt"


def local_recovery_password(board: str) -> str | None:
    password_file = recovery_password_file(board)
    directory = REPO / ".work/storage-recovery-credentials"
    try:
        if password_file.parent != directory or (
            (directory / "image.sha256").read_text().strip() == digest(storage_recovery_image(REPO))
        ):
            return password_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        pass
    return None


def recovery_setup_checkpoint() -> Path:
    return REPO / "backups" / datetime.now().strftime("slot1-recovery-trial-%Y%m%d-%H%M%S")


def installer_args(
    action: str, status: RouterStatus, release_override: Path | None = None,
    previous_paths: tuple[Path, Path] | None = None,
) -> list[str] | None:
    if action == "boot-stock-slot1":
        default = backup_default(status.board_fingerprint, original=True, offline=True)
        if default is None:
            default = backup_default(status.board_fingerprint, original=True)
        backup = prompt_backup_path(default)
        if input("Verify the original slot 1 and reboot into it? [y/N]: ").strip().lower() == "y":
            return ["keep-factory", "boot-stock-slot1", "--backup", str(backup)]
        return None

    if action == "stage-slot1-recovery":
        prepare_slot1_recovery(release_override or default_release(), status.board_fingerprint)
        return [RECOVERY_MODE, "stage-slot1-recovery", "--backup", str(recovery_setup_checkpoint())]

    if action == "recovery-from-stock":
        default = backup_default(status.board_fingerprint, original=True)
        backup = prompt_backup_path(default)
        if not backup_matches(backup, status.board_fingerprint, original=True):
            raise ValueError("Select the original factory backup for this router.")
        overlay_archive_tool()
        release = release_override or installed_release(status.board_fingerprint)
        print("The wizard will trial-boot OpenWrt in slot 2, then replace stock and expand storage after confirmation.")
        if input("Type INSTALL RECOVERY to proceed: ").strip() != "INSTALL RECOVERY":
            return None
        prepare_slot1_recovery(release_override or default_release(), status.board_fingerprint)
        return [
            "keep-factory", "trial", "--reboot", "--release", str(release),
            "--backup", str(backup), "--password",
        ]

    if action in ("recovery-convert", "recovery-finish"):
        default = backup_default(status.board_fingerprint, original=True)
        print("Select the original factory backup from before OpenWrt was first installed.")
        backup = prompt_backup_path(default)
        if action == "recovery-convert":
            print("This will replace stock with recovery in slot 1 and expand slot 2 and the user overlay.")
        else:
            print("This will expand slot 2 and the user overlay, and save and remove any remaining factory data volumes.")
        checkpoint = recovery_checkpoint() if action == "recovery-finish" else None
        if input("Type INSTALL RECOVERY to proceed: ").strip() != "INSTALL RECOVERY":
            return None
        return [
            RECOVERY_MODE, "finalize-recovery-layout", "--backup", str(backup),
            "--confirm-recovery-setup", *(["--boot-checkpoint", str(checkpoint)] if checkpoint else []),
        ]

    if action == "finalize-recovery-layout":
        default = backup_default(status.board_fingerprint, original=True)
        print("Select the original factory backup from before OpenWrt was first installed.")
        return [RECOVERY_MODE, action, "--backup", str(prompt_backup_path(default))]

    if action in ("boot-recovery-slot1", "boot-openwrt-slot2"):
        backup = recovery_checkpoint()
        destination = "recovery in slot 1" if action == "boot-recovery-slot1" else "OpenWrt in slot 2"
        if input(f"Verify the images and reboot into {destination}? [y/N]: ").strip().lower() == "y":
            return [RECOVERY_MODE, action, "--backup", str(backup)]
        return None

    if action == "recovery-restore":
        default = backup_default(status.board_fingerprint, original=True, offline=True)
        if default is None:
            default = backup_default(status.board_fingerprint, original=True)
        try:
            backup = prompt_backup_path(default)
            with progress(f"Checking factory and offline conversion backups in {backup}"):
                check_ab_factory_backup(backup, status.board_fingerprint)
                factory_slot1_metadata(backup / "factory")
        except (OSError, ValueError, TypeError, KeyError) as error:
            print(f"Factory recovery backup check failed: {error}")
            return None
        checkpoint = recovery_checkpoint() if status.storage_mode != "ubi-maintenance-ram" else None
        print("Restore replaces both slots with stock and removes the OpenWrt overlay.")
        if input("Type RESTORE STOCK to proceed: ").strip() != "RESTORE STOCK":
            return None
        return [RECOVERY_MODE, action, "--backup", str(backup), "--confirm-remove-openwrt",
                *(["--boot-checkpoint", str(checkpoint)] if checkpoint else [])]

    if action == "recovery-update":
        folder = release_override or default_release()
        archives = list(folder.glob("cudy-wr3600-sysupgrade-*.tar"))
        default = str(archives[0]) if len(archives) == 1 else ""
        archive = prompt_path("OpenWrt sysupgrade .tar file", default, directory=False)
        verify_recovery_archive(archive)
        backup = recovery_checkpoint()
        if input("Update slot 2 through recovery and reboot? [y/N]: ").strip().lower() == "y":
            return [RECOVERY_MODE, action, "--archive", str(archive), "--backup", str(backup)]
        return None

    if not status.stock and action in ("stock", "update", "commit"):
        if action == "commit":
            print("OpenWrt booted from slot 2. The wizard briefly boots factory firmware to commit it.")
            prompt = "Did the OpenWrt trial work? Continue to commit slot 2? [y/N]: "
        else:
            prompt = "Reboot into factory firmware now? [y/N]: "
        if input(prompt).strip().lower() != "y":
            return None
        return ["--to-stock"]

    if action in INSTALL_ACTIONS:
        release = release_override or prompt_path("OpenWrt release folder", str(default_release()))
        if action == "install-recovery":
            manifest = json.loads((release / "manifest.json").read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or manifest.get("release") != "wr3600-owrt-v9":
                print("Choose a compatible OpenWrt release for this installation or select Keep Factory.")
                return None
        print("Choose a new backup folder for this factory installation.")
        backup = prompt_backup_path()
        if backup.exists():
            raise ValueError(f"Fresh install requires a new backup folder: {backup}")
        key = optional_openwrt_key()
        print("The installer will back up stock, write slot 2, and reboot for a one-time trial.")
        if key:
            print("Save the printed OpenWrt host fingerprint for the first key-based SSH login.")
        else:
            print("Set the root password and enable SSH password login in LuCI before reconnecting.")
        if action == "install-recovery":
            overlay_archive_tool()
            print("After you confirm the OpenWrt trial, the wizard will replace stock in slot 1 and expand the user overlay.")
        if input("Start the install and trial? [y/N]: ").strip().lower() != "y":
            return None
        if action == "install-recovery":
            prepare_slot1_recovery(release, status.board_fingerprint)
        return ["keep-factory", "install", "--release", str(release), "--backup", str(backup),
                "--password", *key]

    if action == "restore":
        print(
            "Select the original factory backup from before OpenWrt was first installed."
        )
        backup = prompt_backup_path(
            backup_default(status.board_fingerprint, original=True)
        )
        if not backup.is_dir():
            raise ValueError(
                "Full restore requires an existing pre-install factory backup."
            )
        return ["keep-factory", "restore-check", "--backup", str(backup), "--password"]

    if release_override is not None:
        release = release_override
    elif action == "update":
        release = prompt_path("Release folder", str(default_release()))
    elif previous_paths is not None and (previous_paths[0] / "manifest.json").is_file():
        release = previous_paths[0]
    else:
        release = installed_release(status.board_fingerprint)
    backup = None
    if previous_paths is not None and backup_matches(
        previous_paths[1], status.board_fingerprint, original=False
    ):
        backup = previous_paths[1]
    backup = backup or backup_default(status.board_fingerprint) or prompt_backup_path()
    create_backup = not backup.exists()
    if create_backup and not status.stock:
        raise ValueError(
            f"No backup at {backup}. Select an existing same-router backup or boot stock to make one."
        )
    if not create_backup and not (backup / "factory/backup-manifest.json").is_file():
        raise ValueError(
            f"No installer backup at {backup}. Choose an existing installer backup or a new name."
        )
    print(f"Release folder: {release}")
    print(f"Backup folder: {backup}")
    if create_backup:
        print(
            "The installer will verify a backup before writing. It will contain the current OpenWrt slot."
        )
    bundle = ["--release", str(release), "--backup", str(backup), "--password"]
    if create_backup:
        bundle.append("--create-backup")
    if action == "trial":
        if input("Reboot for a one-time OpenWrt trial? [y/N]: ").strip().lower() == "y":
            return ["keep-factory", "trial", "--reboot", *bundle]
        return None
    if action == "commit":
        if (
            input("Did the trial boot and wired access both work? [y/N]: ")
            .strip()
            .lower()
            == "y"
        ):
            return [
                "keep-factory",
                "commit",
                "--confirm-trial-passed",
                "--reboot",
                *bundle,
            ]
        return None

    if action != "update":
        raise ValueError(f"Unsupported action: {action}")
    print("Keep the overlay for compatible updates. Choose reset for a major OpenWrt upgrade.")
    overlay = (
        input("Overlay settings, keep or reset [keep]: ").strip().lower() or "keep"
    )
    reset = []
    if overlay == "reset":
        backup_path = (
            input("Folder for the verified OpenWrt overlay backup: ").strip().strip('"')
        )
        if not backup_path:
            raise ValueError("An overlay backup folder is required for reset.")
        reset = [
            "--reset-overlay",
            str((REPO / Path(backup_path).expanduser()).resolve()),
            *optional_openwrt_key(),
        ]
    elif overlay != "keep":
        raise ValueError("Choose keep or reset for the OpenWrt overlay.")
    print(f"Update slot 2 from {release}. Overlay choice: {overlay}.")
    if input("Write the selected release to slot 2? [y/N]: ").strip().lower() != "y":
        return None
    return [
        "keep-factory",
        "update",
        "--offer-trial",
        *bundle,
        *reset,
    ]


def connect_and_run(
    adapter: int, actions_enabled: bool, identity: Path | None = None,
    release_override: Path | None = None,
) -> None:
    address, port = BOOT_ENDPOINTS["openwrt"]
    username = "root"
    endpoints = BOOT_ENDPOINTS.copy()
    stock_identity = identity
    recovery_identity = None
    pending = None
    next_firmware = None
    after_commit = None
    pending_recovery: list[str] | None = None
    setup_factory: Path | None = None
    setup_checkpoint: Path | None = None
    last_board = ""
    paths_by_board: dict[str, tuple[Path, Path]] = {}
    reconnect = False
    check_final_slot = False
    use_cached_password = True
    reverify_host_key = False
    passwords: dict[tuple[str, ipaddress.IPv4Address, int], str] = {}
    host_keys: dict[tuple[str, ipaddress.IPv4Address, int], bytes] = {}
    while True:
        if not reconnect:
            address = ipaddress.IPv4Address(
                input(f"Router IPv4 address [{address}]: ").strip() or address
            )
        stock_endpoint = next_firmware == "stock" or (
            next_firmware is None and address == endpoints["stock"][0]
        )
        if next_firmware == "recovery":
            login_key = recovery_identity
        else:
            login_key = stock_identity if stock_endpoint else identity
        if not reconnect:
            login_key = prompt_ssh_identity(login_key)
            port = int(input(f"SSH port [{port}]: ").strip() or port)
        if not 1 <= port <= 65535:
            raise ValueError("SSH port must be between 1 and 65535.")
        if not reconnect:
            username = input(f"SSH username [{username}]: ").strip() or username
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", username):
            raise ValueError("Enter a valid SSH username.")
        with ExitStack() as stack:
            temp = stack.enter_context(TemporaryDirectory(prefix="wr3600-status-"))
            known_hosts = Path(temp) / "known_hosts"
            auth_endpoint = (next_firmware or "", address, port)
            host_key = None
            if reconnect and next_firmware != "recovery" and not reverify_host_key:
                host_key = host_keys.get(auth_endpoint)
            reverify_host_key = False
            if host_key is not None:
                known_hosts.write_bytes(host_key)
            session = None
            password = None
            try:
                source = route_source(address, adapter)
                if reconnect and use_cached_password and login_key is None:
                    password = passwords.get(auth_endpoint)
                    if next_firmware == "recovery" and password is None:
                        password = local_recovery_password(last_board)
                if actions_enabled and login_key is None:
                    session = PasswordSession(
                        str(address), port, username, known_hosts, source=source,
                        allow_new_host=host_key is None, password=password,
                    )
                    stack.callback(session.close)
                status = show_status(
                    probe(address, port, username, source, known_hosts, login_key, session)
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                if next_firmware is None:
                    raise
                if password is not None and "authentication" in str(error).lower():
                    passwords.pop(auth_endpoint, None)
                    use_cached_password = False
                reason = (
                    f"exit {error.returncode}; see the SSH error above"
                    if isinstance(error, subprocess.CalledProcessError)
                    else str(error)
                )
                print(f"SSH reconnect to {address}:{port} failed ({reason}).", file=sys.stderr)
                retry_prompt = RETRY_HOST_KEY_PROMPT if host_key is not None else RETRY_PROMPT
                answer = input(retry_prompt).strip().lower()
                if answer == "q":
                    return
                reverify_host_key = host_key is not None and answer == "v"
                continue
            waiting_for_recovery = next_firmware == "recovery" and not (
                status.storage_mode == "ubi-maintenance-ram"
                and status.layout.startswith("OpenWrt + Recovery") and status.committed == "1"
            )
            waiting_for_openwrt = next_firmware == "openwrt" and status.storage_mode == "ubi-maintenance-ram"
            waiting_for_final = check_final_slot and (
                (next_firmware == "openwrt" and not (
                    status.openwrt and status.running == status.committed == "2"
                    and status.layout == "OpenWrt + Recovery"
                ))
                or (next_firmware == "stock" and not (
                    status.stock and status.running == status.committed == "1"
                ))
            )
            if waiting_for_recovery or waiting_for_openwrt or waiting_for_final:
                print(f"The router has not entered the expected {next_firmware} boot state.")
                if input(RETRY_PROMPT).strip().lower() == "q":
                    return
                continue
            reconnect = False
            check_final_slot = False
            use_cached_password = True
            next_firmware = None
            if last_board and status.board_fingerprint != last_board:
                pending = None
                after_commit = None
                pending_recovery = None
                setup_factory = None
                setup_checkpoint = None
                passwords.clear()
                host_keys.clear()
            last_board = status.board_fingerprint
            if status.stock:
                current_firmware = "stock"
                stock_identity = login_key
                endpoints["stock"] = (address, port)
            elif status.storage_mode == "ubi-maintenance-ram":
                current_firmware = "recovery"
                recovery_identity = login_key
                endpoints["recovery"] = (address, port)
            elif status.openwrt:
                current_firmware = "openwrt"
                identity = login_key
                endpoints["openwrt"] = (address, port)
            else:
                current_firmware = ""
            if current_firmware:
                endpoint = (current_firmware, address, port)
                if known_hosts.is_file():
                    host_keys[endpoint] = known_hosts.read_bytes()
                password = session.authenticated_password() if session is not None else None
                if password is not None:
                    passwords[endpoint] = password
            if not actions_enabled:
                return
            if status.storage_mode == "ubi-maintenance-ram" and status.layout == "Factory":
                print("\nReboot into factory firmware to install OpenWrt.")
                return
            while True:
                actions = available_actions(status, username)
                if (
                    pending_recovery is not None and pending_recovery[1] in actions
                    and status.storage_mode == "ubi-maintenance-ram"
                ):
                    action, arguments = pending_recovery[1], pending_recovery
                    print(f"\n{actions[action]}")
                    pending_recovery = None
                    break
                action = (
                    pending
                    if pending in actions
                    else choose_action(actions)
                )
                pending = None
                if action is None:
                    return
                print(f"\n{actions[action]}")
                if action == "recovery-convert" and setup_factory is not None:
                    arguments = [
                        RECOVERY_MODE, "finalize-recovery-layout", "--backup", str(setup_factory),
                        "--confirm-recovery-setup",
                    ]
                else:
                    arguments = installer_args(
                        action, status, release_override, paths_by_board.get(status.board_fingerprint)
                    )
                if arguments is not None:
                    break
            booting_stock = arguments == ["--to-stock"]
            entering_recovery = action in (
                "recovery-update", "recovery-restore", "recovery-convert", "recovery-finish",
            ) and (
                status.storage_mode != "ubi-maintenance-ram"
            )
            auth = ["--identity", str(login_key)] if login_key else []
            if entering_recovery:
                pending_recovery = arguments
                if action == "recovery-convert":
                    backup = Path(arguments[arguments.index("--backup") + 1])
                    factory = backup / "factory"
                    if (
                        not status.board_fingerprint
                        or f"{status.board_fingerprint}  bdinfo\n" not in static_backup(factory, by_name=True)
                    ):
                        raise ValueError("The original factory backup belongs to a different router.")
                    factory_slot2(factory)
                    factory_slot1_metadata(factory)
                    prepare_slot1_recovery(release_override or default_release(), status.board_fingerprint)
                    overlay_archive_tool()
                    setup_checkpoint = recovery_setup_checkpoint()
                    arguments = [RECOVERY_MODE, "stage-slot1-recovery", "--backup", str(setup_checkpoint),
                                 "--confirm-recovery-setup"]
                else:
                    if action in ("recovery-restore", "recovery-finish"):
                        checkpoint_arg = arguments.index("--boot-checkpoint")
                        backup = arguments[checkpoint_arg + 1]
                        pending_recovery = arguments[:checkpoint_arg]
                        if action == "recovery-finish":
                            setup_checkpoint = Path(backup)
                    else:
                        backup = arguments[arguments.index("--backup") + 1]
                    arguments = [RECOVERY_MODE, "boot-recovery-slot1", "--backup", backup]
            if action in ("install-recovery", "recovery-from-stock"):
                setup_factory = Path(arguments[arguments.index("--backup") + 1])
            if login_key:
                arguments = [argument for argument in arguments if argument != "--password"]
                arguments += ["--identity", str(login_key)]
            connection = [
                "--router",
                str(address),
                "--port",
                str(port),
                "--known-hosts",
                str(known_hosts),
            ]
            def run_installer(
                command: list[str],
                address=address,
                source=source,
                connection=connection,
                session=session,
            ) -> None:
                current_source = route_source(address, adapter)
                if session is None or command[0] == "--to-stock":
                    if session is not None:
                        session.close()
                    installer = [sys.executable, str(REPO / "tools/install/cudy-install.py")]
                    subprocess.run([*installer, *command, *connection], cwd=REPO, check=True)
                elif current_source != source:
                    raise ValueError("The selected adapter's source address changed during the SSH session.")
                else:
                    public_install([*command, *connection], session=session)

            run_installer(arguments)
            completing_recovery_setup = action == "finalize-recovery-layout" and setup_checkpoint is not None
            if action == "recovery-convert":
                run_installer([RECOVERY_MODE, "boot-recovery-slot1", "--backup", str(setup_checkpoint), *auth])
            elif completing_recovery_setup:
                run_installer([RECOVERY_MODE, "boot-openwrt-slot2", "--backup", str(setup_checkpoint), *auth])
                setup_factory = None
                setup_checkpoint = None
            if action == "restore":
                print(
                    "Restore will replace slot 2 with stock and erase OpenWrt settings."
                )
                if input("Type RESTORE STOCK to proceed: ").strip() == "RESTORE STOCK":
                    run_installer(
                        [
                            "keep-factory",
                            "restore",
                            *arguments[2:],
                            "--confirm-remove-openwrt",
                        ]
                    )
            elif "--release" in arguments and "--backup" in arguments:
                release_path = Path(arguments[arguments.index("--release") + 1])
                backup_path = Path(arguments[arguments.index("--backup") + 1])
                if status.board_fingerprint:
                    paths_by_board[status.board_fingerprint] = (release_path, backup_path)
                remember_backup(status.board_fingerprint, backup_path, release_path)
            if action in INSTALL_ACTIONS or "--reset-overlay" in arguments:
                identity = None
                if "--openwrt-public-key" in arguments:
                    public_key = Path(arguments[arguments.index("--openwrt-public-key") + 1])
                    candidate = public_key.with_suffix("")
                    if public_key.suffix.lower() == ".pub" and candidate.is_file():
                        identity = candidate
                    else:
                        print("For the trial login, run the wizard with --identity and the matching private key.")
            if booting_stock or action == "boot-stock-slot1":
                next_firmware = "stock"
                if action in ("commit", "update"):
                    pending = action
            elif action in INSTALL_ACTIONS:
                next_firmware = "openwrt"
                after_commit = "recovery-convert" if action == "install-recovery" else None
                if after_commit:
                    pending = "commit"
            elif action == "recovery-from-stock":
                next_firmware = "openwrt"
                pending = "commit"
                after_commit = "recovery-convert"
            elif action in ("trial", "commit"):
                next_firmware = "openwrt"
                if action == "commit":
                    print("After reboot, connect to committed OpenWrt in slot 2.")
                    pending, after_commit = after_commit, None
            elif action == "boot-recovery-slot1" or entering_recovery:
                next_firmware = "recovery"
                print(f"For recovery password login, use {recovery_password_file(status.board_fingerprint)}.")
            elif completing_recovery_setup or action in ("boot-openwrt-slot2", "recovery-update"):
                next_firmware = "openwrt"
            elif action == "recovery-restore":
                next_firmware = "stock"
        if next_firmware is not None:
            address, port = endpoints[next_firmware]
            check_final_slot = completing_recovery_setup or action in ("recovery-update", "recovery-restore")
            reconnect = True
            prompt = REBOOT_PROMPT
        else:
            prompt = "Press Enter to check router status again, or q to cancel: "
        if input(prompt).strip().lower() == "q":
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--actions", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument(
        "--status-only",
        dest="actions",
        action="store_false",
        help="Show the router status and exit",
    )
    parser.set_defaults(actions=True)
    parser.add_argument("--identity", type=Path, help="Default SSH key file (private key or its .pub file)")
    parser.add_argument("--release", type=Path, help="Use this release folder for installer actions")
    args = parser.parse_args()
    try:
        identity = ssh_identity_path(args.identity) if args.identity else None
        if args.release is not None and not (args.release / "manifest.json").is_file():
            raise ValueError(f"Release manifest was not found in {args.release}.")
        connect_and_run(
            choose_adapter(), args.actions,
            identity,
            args.release.resolve() if args.release else None,
        )
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 130
    except subprocess.CalledProcessError as error:
        program = Path(error.cmd[0]).name.lower() if isinstance(error.cmd, list) else error.cmd
        stage = {"SSH command": "SSH", "ssh.exe": "SSH", "powershell.exe": "Windows network check"}.get(
            program, "Installer"
        )
        print(
            f"{stage} failed (exit {error.returncode}). See the message above.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"Router status stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
