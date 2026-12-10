#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Install the public WR3600 R77 firmware over root SSH with a password."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .cached_ssh import PasswordSession, run_ssh
    from .password_session import openssh_command
else:
    from cached_ssh import PasswordSession, run_ssh
    from password_session import openssh_command

HERE = Path(__file__).resolve().parent
MODES = ("keep-factory", "recovery-openwrt", "openwrt-ab")
OFFLINE_IDS = (3, 4, 10, 11, 15)
STATIC_NAMES = {"loader", "bdinfo", "bootfs1", "rootfs1", "uboot1", "uboot2"}
SHA256 = re.compile(r"[0-9a-f]{64}")
RELEASE = re.compile(r"wr3600-owrt-v8(?:_r[0-9]+)?")
OVERLAY_LEB = 126976
OVERLAY_TAR = HERE.parents[1] / ".work/router-tools/tar-arm"
V9_RELEASE_FOLDERS = ("v9-public-candidate-r2", "v9-public-candidate", "v9-ssh-overlay-slotfix", "v9-ssh-overlay")
AB_PLATFORM = HERE.parents[1] / "kernel/independent/openwrt/installed-25/lib/upgrade/platform.sh"


def overlay_archive_tool() -> Path:
    if OVERLAY_TAR.is_file():
        return OVERLAY_TAR
    for folder in V9_RELEASE_FOLDERS:
        bundle_dir = HERE.parents[1] / "releases" / folder
        tool = bundle_dir / "tar-arm"
        sums = bundle_dir / "SHA256SUMS"
        if tool.is_file() and sums.is_file():
            verify(
                f"{digest(tool)}  tar-arm" in sums.read_text(encoding="utf-8").splitlines(),
                "The release's overlay archive tool does not match SHA256SUMS",
            )
            return tool
    raise ValueError("Build the ARM archive tool with tools/build/build-overlay-tar.sh first")


@contextmanager
def progress(message: str, *, interval: float = 10):
    print(message, flush=True)
    stop = threading.Event()

    def dots() -> None:
        if stop.wait(interval):
            return
        print("Processing:.", end="", flush=True)
        while not stop.wait(interval):
            print(".", end="", flush=True)
        print(flush=True)

    worker = threading.Thread(target=dots, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def verify(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        h = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def bundle(folder: Path, *, allow_v9: bool = False) -> tuple[Path, Path, str, str]:
    manifest = json.loads((folder / "manifest.json").read_text())
    code = manifest.get("release", "")
    public = manifest.get("public") is True and bool(RELEASE.fullmatch(code))
    installed = (
        allow_v9
        and code == "wr3600-owrt-v9"
        and manifest.get("openwrt") == "25.12.6"
        and manifest.get("installation") == "installed candidate"
        and manifest.get("sysupgrade_layout") in ("OpenWrt A/B", "OpenWrt + Recovery")
        and manifest.get("slot2_geometry", "factory") == "factory"
    )
    verify(
        (public or installed)
        and manifest.get("board_revision") == "R77"
        and manifest.get("target") == "cudy,wr3600-v1"
        and manifest.get("validation") == "offline passed",
        "Expected a validated R77 release supported by this installer action",
    )
    boot = folder / f"{code}-bootfs.itb"
    root = folder / f"{code}-rootfs.squashfs"
    checksums = {}
    for line in (folder / "SHA256SUMS").read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  (.+)", line)
        verify(bool(match), "Invalid release checksum listing")
        checksum, name = match.groups()
        verify(name not in checksums, "Duplicate file in release checksum listing")
        checksums[name] = checksum
    for path, key, magic, limit in (
        (boot, "bootfs_bytes", bytes.fromhex("d00dfeed"), 28 * 126976),
        (root, "rootfs_bytes", b"hsqs", 112 * 126976),
    ):
        with path.open("rb") as stream:
            verify(stream.read(4) == magic, f"Invalid image format: {path.name}")
        verify(
            4 < path.stat().st_size == manifest.get(key) <= limit,
            f"Invalid image size: {path.name}",
        )
        verify(
            digest(path) == checksums.get(path.name), f"Checksum mismatch: {path.name}"
        )
    return boot, root, checksums[boot.name], checksums[root.name]


def calibration(folder: Path) -> bytes:
    files = json.loads((folder / "manifest.json").read_text())["files"]
    checksums = {row["file"]: row["sha256"] for row in files}
    for name in ("unit-base-mac.txt", "board-identity.txt", "96764SV1.nvm"):
        verify(
            digest(folder / name) == checksums.get(name),
            "Invalid factory capture checksum",
        )
    raw = (folder / "96764SV1.nvm").read_bytes()
    verify(1000 < len(raw) < 65536, "Unexpected calibration size")
    fields = {}
    for record in raw.rstrip(b"\0").split(b"\0"):
        key, sep, value = record.partition(b"=")
        verify(
            bool(key and sep) and all(32 <= byte <= 126 for byte in record),
            "Malformed calibration records",
        )
        fields[key] = value
    verify(
        fields.get(b"boardtype") == b"0x0acf" and fields.get(b"boardrev") == b"0x1104",
        "Calibration is for a different board",
    )
    base = (folder / "unit-base-mac.txt").read_text().strip().lower()
    verify(bool(re.fullmatch(r"[0-9a-f]{12}", base)), "Invalid factory base MAC")
    identity = dict(
        line.split("=", 1)
        for line in (folder / "board-identity.txt").read_text().splitlines()
        if "=" in line
    )
    addresses = (
        ":".join(base[i : i + 2] for i in range(0, 12, 2)),
        identity.get("sb/0/macaddr", "").lower(),
        identity.get("sb/1/macaddr", "").lower(),
    )
    verify(
        len(set(addresses)) == 3
        and all(
            re.fullmatch(r"[0-9a-f][02468ace](?::[0-9a-f]{2}){5}", addr)
            and addr != "00:00:00:00:00:00"
            for addr in addresses
        ),
        "Invalid factory radio or Ethernet MAC",
    )
    return (
        "\n".join((*addresses, hashlib.sha256(raw).hexdigest())) + "\n"
    ).encode() + raw


def static_backup(folder: Path, *, by_name: bool = False) -> str:
    report = json.loads((folder / "backup-manifest.json").read_text())
    verify(
        report.get("static_backups_verified") is True, "Factory backup is incomplete"
    )
    found = set()
    lines = []
    for row in report["files"]:
        name, file, device = row["partition"], row["file"], row["device"]
        verify(
            Path(file).name == file and bool(re.fullmatch(r"/dev/mtd\d+ro", device)),
            "Invalid factory backup entry",
        )
        verify(
            row["verified"] and digest(folder / file) == row["sha256"],
            "Saved factory backup checksum mismatch",
        )
        if name in STATIC_NAMES:
            found.add(name)
            lines.append(f"{row['sha256']}  {name if by_name else device}\n")
    verify(found == STATIC_NAMES, "Required factory backup files are missing")
    return "".join(lines)


def saved_checksums(path: Path, devices: tuple[str, ...]) -> str:
    value = path.read_text()
    lines = value.splitlines()
    verify(len(lines) == len(devices), "Invalid saved router checksums")
    for line, device in zip(lines, devices):
        fields = line.split()
        verify(
            len(fields) == 2
            and fields[1] == device
            and bool(SHA256.fullmatch(fields[0])),
            "Invalid saved router checksum",
        )
    return value


def factory_slot2(folder: Path) -> tuple[Path, Path, str, str, tuple[int, int]]:
    report = json.loads((folder / "backup-manifest.json").read_text())
    inventory = json.loads((folder / "inventory.json").read_text())["ubi"]
    verify(
        report.get("static_backups_verified") is True
        and not any(f"ubi0_{index}" in inventory for index in (16, 17, 18)),
        "Expected a verified backup taken before OpenWrt was installed",
    )
    payloads, hashes, sizes = [], [], []
    for index, name, kind, magic in (
        (5, "bootfs2", "static", bytes.fromhex("d00dfeed")),
        (6, "rootfs2", "dynamic", b"hsqs"),
    ):
        entries = [row for row in report["files"] if row["partition"] == name]
        verify(len(entries) == 1, f"Expected one factory {name} backup")
        entry = entries[0]
        volume = inventory[f"ubi0_{index}"]
        lebs, size = int(volume["reserved_ebs"]), int(volume["data_bytes"])
        verify(
            volume["name"] == name
            and volume["type"] == kind
            and int(volume["usable_eb_size"]) == 126976
            and 0 < lebs <= 1024
            and 4 < size <= lebs * 126976
            and (kind == "static" or size == lebs * 126976)
            and size == entry["expected_bytes"] == entry["received_bytes"]
            and Path(entry["file"]).name == entry["file"]
            and entry["verified"] is True
            and bool(SHA256.fullmatch(entry["sha256"])),
            f"Invalid factory {name} backup or saved UBI geometry",
        )
        payload = folder / entry["file"]
        with payload.open("rb") as stream:
            verify(stream.read(4) == magic, f"Invalid factory {name} image header")
        verify(
            payload.stat().st_size == size and digest(payload) == entry["sha256"],
            f"Factory {name} backup checksum mismatch",
        )
        payloads.append(payload)
        hashes.append(entry["sha256"])
        sizes.append(lebs)
    return payloads[0], payloads[1], hashes[0], hashes[1], (sizes[0], sizes[1])


def check_ab_factory_backup(backup: Path, board: str) -> dict[int, tuple[Path, str]]:
    """Verify the original slot images and the UBI volumes saved at conversion."""
    factory = backup / "factory"
    records = backup / "keep-factory-conversion"
    verify(SHA256.fullmatch(board) is not None, "The router identity is unavailable")
    static_report = static_backup(factory, by_name=True)
    static = {
        name: checksum
        for checksum, name in (line.split() for line in static_report.splitlines())
    }
    verify(static["bdinfo"] == board, "The factory backup belongs to a different router")
    boot2, root2, boot2_sha, root2_sha, (boot_blocks, root_blocks) = factory_slot2(factory)
    payloads = {
        5: (boot2, f"5 bootfs2 static {boot_blocks} {boot2.stat().st_size} {boot2_sha}"),
        6: (root2, f"6 rootfs2 dynamic {root_blocks} {root2.stat().st_size} {root2_sha}"),
    }
    if not (records / "offline.sha256").is_file():
        raise ValueError(f"No verified offline conversion backup in {records}")
    checksums = saved_checksums(
        records / "offline.sha256", tuple(f"/dev/ubi0_{index}" for index in OFFLINE_IDS)
    )
    inventory = json.loads((factory / "inventory.json").read_text())["ubi"]
    for line, index, name in zip(
        checksums.splitlines(), OFFLINE_IDS, ("bootfs1", "rootfs1", "data", "defaults", "rootfs_data")
    ):
        expected = line.split()[0]
        volume = inventory[f"ubi0_{index}"]
        size = int(volume["data_bytes"])
        blocks = int(volume["reserved_ebs"])
        kind = "static" if index == 3 else "dynamic"
        verify(
            volume["name"] == name and volume["type"] == kind
            and int(volume["usable_eb_size"]) == OVERLAY_LEB
            and 0 < blocks <= 1024 and 0 < size <= blocks * OVERLAY_LEB
            and (kind == "static" or size == blocks * OVERLAY_LEB),
            f"Invalid saved UBI geometry for {name}",
        )
        path = records / "offline" / f"ubi0_{index}.bin"
        verify(
            path.is_file() and path.stat().st_size == size and digest(path) == expected
            and (name not in static or expected == static[name]),
            f"Offline factory backup failed verification for {name}",
        )
        payloads[index] = (path, f"{index} {name} {kind} {blocks} {size} {expected}")
    return payloads


def ssh_command(args: argparse.Namespace) -> list[str] | PasswordSession:
    return getattr(args, "session", None) or openssh_command(
        args.router, args.port, args.known_hosts, args.identity
    )


def remote(
    ssh: list[str] | PasswordSession, command: str, data: bytes | None = None
) -> bytes:
    return run_ssh(ssh, command, input=data, check=True, timeout=1200).stdout


def put(ssh: list[str] | PasswordSession, source: Path, target: str) -> None:
    with source.open("rb") as handle:
        run_ssh(
            ssh,
            f"umask 077; cat > {target}",
            input=handle,
            timeout=1200,
            check=True,
        )


def backup(args: argparse.Namespace) -> None:
    args.backup.mkdir(parents=True, exist_ok=False)
    common = [
        "--host",
        args.router,
        "--port",
        str(args.port),
        "--known-hosts",
        str(args.known_hosts.resolve()),
    ]
    identity = args.identity
    storage_auth = ["--identity", str(identity)] if identity else ["--password-auth"]
    wifi_auth = ["--key", str(identity)] if identity else ["--password-auth"]
    storage_args = [
        *common, *storage_auth, "--out", str(args.backup / "factory"),
        "--backup-static", "--archive-config",
    ]
    wifi_args = [*common, *wifi_auth, "--output", str(args.backup / "wifi")]
    session = getattr(args, "session", None)
    if session is None:
        subprocess.run(
            [sys.executable, HERE.parent / "collect_storage_backup.py", *storage_args],
            check=True,
        )
        subprocess.run(
            [sys.executable, HERE.parent / "collect_wifi_factory.py", *wifi_args],
            check=True,
        )
    else:
        from collect_storage_backup import main as collect_storage
        from collect_wifi_factory import main as collect_wifi

        collect_storage(storage_args, session=session)
        collect_wifi(wifi_args, session=session)
    if (args.backup / "wifi" / "96764SV1.nvm").is_file():
        (args.backup / "device.bin").write_bytes(calibration(args.backup / "wifi"))
    else:
        print(
            "Factory calibration file unavailable. The public image will use wired access."
        )


def capture_offline(
    ssh: list[str] | PasswordSession, folder: Path, ids: tuple[int, ...] = OFFLINE_IDS
) -> str:
    folder.mkdir(exist_ok=True)
    lines = []
    for index in ids:
        device = f"/dev/ubi0_{index}"
        path = folder / f"ubi0_{index}.bin"
        if not path.exists():
            partial = path.with_suffix(".partial")
            with partial.open("wb") as stream:
                run_ssh(
                    ssh, f"cat {device}", stdout=stream, check=True, timeout=1200
                )
            partial.rename(path)
        size = int(remote(ssh, f"cat /sys/class/ubi/ubi0_{index}/data_bytes"))
        checksum = digest(path)
        verify(size > 0 and size == path.stat().st_size, "Offline backup size mismatch")
        verify(
            remote(ssh, f"sha256sum {device}").decode().split()[0] == checksum,
            "Offline backup checksum mismatch",
        )
        lines.append(f"{checksum}  {device}\n")
        print(f"Verified offline backup of {device} ({size} bytes).", flush=True)
    return "".join(lines)


def new_ram_workspace(ssh: list[str] | PasswordSession, name: str) -> str:
    work = f"/tmp/cudy-{name}-{secrets.token_hex(12)}"
    remote(ssh, f"umask 077; grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts && mkdir {work}")
    return work


def storage_recovery_image(repo: Path) -> Path:
    name = "wr3600-storage-recovery.itb"
    local = repo / ".work/storage-recovery-credentials" / name
    return local if local.is_file() else repo / "tools/recovery" / name


def slot1_recovery_directory(repo: Path, board: str) -> Path:
    verify(SHA256.fullmatch(board) is not None, "A verified router fingerprint is required for recovery setup")
    return repo / ".work/slot1-recovery" / board


def prepare_slot1_recovery(release: Path, board: str) -> None:
    template = release / "wr3600-storage-recovery-template.itb"
    root = release / "rootfs1.squashfs"
    if not root.is_file():
        verified_slot1_recovery(board=board)
        return

    directory = slot1_recovery_directory(HERE.parents[1], board)
    if not directory.exists():
        from embed_slot1_recovery import embed_recovery
        from package_storage_recovery import (
            fit_sections,
            sha512_crypt,
            update_recovery_fit,
        )

        sums = (release / "SHA256SUMS").read_text(encoding="ascii").splitlines()
        fit_data = template.read_bytes()
        root_data = root.read_bytes()
        for path, data in ((template, fit_data), (root, root_data)):
            verify(f"{hashlib.sha256(data).hexdigest()}  {path.name}" in sums,
                   f"Recovery asset checksum mismatch: {path.name}")
        verify(root_data[:4] == b"hsqs" and len(root_data) <= OVERLAY_LEB,
               "The recovery rootfs must fit in one UBI eraseblock")
        _, properties = fit_sections(fit_data)
        verify(
            properties.get((b"/configurations", b"default"), (0, b""))[1] == b"conf_lx_96764SV1\0"
            and (b"/configurations/conf_cudy_r77", b"ramdisk") in properties,
            "Expected the SDK recovery template with the emergency TFTP configuration",
        )
        with progress("Preparing a unique recovery image for this router"):
            password = secrets.token_urlsafe(32).encode("ascii")
            ram_image = update_recovery_fit(fit_data, sha512_crypt(password))
            boot_image = embed_recovery(ram_image)
            directory.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=directory.parent) as temp:
                staged = Path(temp) / "recovery"
                staged.mkdir(mode=0o700)
                images = {
                    "wr3600-storage-recovery.itb": ram_image,
                    "bootfs1.itb": boot_image,
                    "rootfs1.squashfs": root_data,
                }
                for name, data in images.items():
                    (staged / name).write_bytes(data)
                (staged / "password.txt").write_bytes(password + b"\n")
                source_sha = hashlib.sha256(ram_image).hexdigest()
                (staged / "SOURCE_SHA256").write_text(source_sha + "\n", encoding="ascii")
                (staged / "FORMAT").write_text("embedded-recovery-v1\n", encoding="ascii")
                (staged / "SHA256SUMS").write_text(
                    "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in images.items()),
                    encoding="ascii",
                )
                try:
                    staged.rename(directory)
                except OSError:
                    if not directory.is_dir():
                        raise
    verified_slot1_recovery(board=board)


def verified_slot1_recovery(
    ssh: list[str] | PasswordSession | None = None, *, board: str = "",
) -> tuple[tuple[Path, str], tuple[Path, str]]:
    repo = HERE.parents[1]
    directory = repo / ".work/slot1-recovery"
    if ssh is not None and any(child.is_dir() and SHA256.fullmatch(child.name) for child in directory.glob("*")):
        board = remote(ssh, "sha256sum /dev/mtd2ro | cut -d ' ' -f 1").decode("ascii").strip()
        verify(SHA256.fullmatch(board) is not None, "Could not identify the router for recovery")
    local = slot1_recovery_directory(repo, board) if board else None
    if local is not None and local.is_dir():
        directory = local
        source = directory / "wr3600-storage-recovery.itb"
    else:
        source = storage_recovery_image(repo)
    verify(
        (directory / "FORMAT").is_file()
        and (directory / "FORMAT").read_text().strip() == "embedded-recovery-v1"
        and (directory / "SOURCE_SHA256").is_file()
        and (directory / "SOURCE_SHA256").read_text().strip() == digest(source),
        "Prepare slot 1 recovery with the router status wizard and a supported release",
    )
    sums = (directory / "SHA256SUMS").read_text().splitlines()
    boot, root = (directory / name for name in ("bootfs1.itb", "rootfs1.squashfs"))
    boot_sha, root_sha = digest(boot), digest(root)
    verify(
        f"{boot_sha}  {boot.name}" in sums and f"{root_sha}  {root.name}" in sums,
        "The slot 1 recovery pair does not match SHA256SUMS",
    )
    return (boot, boot_sha), (root, root_sha)


def stage_slot1_recovery(
    ssh: list[str] | PasswordSession, backup: Path, *, confirmed: bool = False,
) -> None:
    (image, checksum), (root, root_sha) = verified_slot1_recovery(ssh)
    script = (HERE / "stage-slot1-recovery.sh").read_bytes().replace(b"\r\n", b"\n")
    command = [
        "sh", "-s", "--", "inspect", str(image.stat().st_size), checksum,
        str(root.stat().st_size), root_sha,
    ]
    output = remote(ssh, shlex.join(command), script)
    print(output.decode(), end="")
    with progress(f"Saving and verifying both OpenWrt slots and the boot records in {backup}"):
        backup.mkdir(parents=True, exist_ok=False)
        checksums = capture_offline(ssh, backup, (1, 2, 3, 4, 5, 6))
        (backup / "SHA256SUMS").write_text(checksums, encoding="ascii")
        (backup / "ubi-inventory.txt").write_bytes(remote(ssh, "ubinfo -a"))
    work = new_ram_workspace(ssh, "recovery-trial")
    try:
        with progress("Uploading and verifying the recovery FIT and SquashFS in RAM"):
            put(ssh, image, f"{work}/recovery.itb")
            put(ssh, root, f"{work}/rootfs1.squashfs")
            remote(ssh, f"cat > {work}/original.sha256", checksums.encode("ascii"))
            command[3] = "check"
            command.append(work)
            output = remote(ssh, shlex.join(command), script)
        verify(
            b"SLOT1_RECOVERY_PREFLIGHT_PASSED" in output.splitlines(),
            "The router did not confirm the slot 1 recovery preflight",
        )
        print("SLOT1_RECOVERY_PREFLIGHT_PASSED")
        print("Applying replaces slot 1. Slot 2 and its boot selection stay in place.")
        if not confirmed and input("Type STAGE RECOVERY to proceed: ").strip() != "STAGE RECOVERY":
            print("Recovery pilot cancelled.")
        else:
            command[3] = "apply"
            with progress("Writing slot 1 recovery and verifying slot 2"):
                output = remote(ssh, shlex.join(command), script)
            verify(
                b"SLOT1_RECOVERY_STAGED" in output.splitlines(),
                "The router did not confirm slot 1 recovery readback",
            )
            print("SLOT1_RECOVERY_STAGED")
            print("Slot 2 remains the boot default. See tools/recovery/README.md for the one-time boot test.")
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print(f"Keep the backup {backup}. Recovery pilot staging is in {work}.", file=sys.stderr)
        raise
    remote(ssh, f"rm -f {work}/recovery.itb {work}/rootfs1.squashfs {work}/original.sha256 && rmdir {work}")


def boot_recovery_slot(ssh: list[str] | PasswordSession, backup: Path, target: int) -> None:
    sums = saved_checksums(backup / "SHA256SUMS", tuple(f"/dev/ubi0_{i}" for i in range(1, 7)))
    hashes = {device: checksum for checksum, device in (line.split() for line in sums.splitlines())}
    records = {}
    for index in (1, 2):
        source = (backup / f"ubi0_{index}.bin").read_bytes()
        verify(
            len(source) == 1280 and hashlib.sha256(source).hexdigest() == hashes[f"/dev/ubi0_{index}"]
            and struct.unpack_from("<III", source) == (256, 256, zlib.crc32(source[12:264]))
            and source[12:24] == b"COMMITTED=2\0"
            and b"VALID=1,2" in source[12:264].split(b"\0"),
            f"Invalid saved slot 2 boot record {index}",
        )
        if target == 1:
            record = bytearray(source)
            record[22] = ord("1")
            struct.pack_into("<I", record, 8, zlib.crc32(record[12:264]))
            source = bytes(record)
        records[index] = source

    image_sums = f"{hashes['/dev/ubi0_5']}  /dev/ubi0_5\n"
    previous_root = backup / "ubi0_6.bin"
    root2_sha = hashes["/dev/ubi0_6"]
    verify(digest(previous_root) == root2_sha, "The slot 2 checkpoint rootfs failed verification")
    root_checks = [str(previous_root.stat().st_size), root2_sha]
    if target == 1:
        (_, recovery_sha), (root, root_sha) = verified_slot1_recovery(ssh)
        image_sums = f"{recovery_sha}  /dev/ubi0_3\n" + image_sums
        root_checks += [str(root.stat().st_size), root_sha]
    record_sums = "".join(
        f"{hashlib.sha256(record).hexdigest()}  metadata{index}.bin\n"
        for index, record in records.items()
    )
    files = {
        "images.sha256": image_sums.encode("ascii"),
        "boot.sha256": record_sums.encode("ascii"),
        **{f"metadata{index}.bin": record for index, record in records.items()},
    }
    work = new_ram_workspace(ssh, "recovery-boot")
    for name, data in files.items():
        remote(ssh, f"cat > {work}/{name}", data)
    script = (HERE / "boot-recovery-slot.sh").read_bytes().replace(b"\r\n", b"\n")
    with progress(f"Verifying the required images and selecting slot {target}"):
        result = remote(ssh, shlex.join(["sh", "-s", "--", str(target), work, *root_checks]), script)
    verify(
        f"RECOVERY_PILOT_BOOT_SLOT_{target}".encode() in result.splitlines(),
        "The router did not confirm the requested boot slot",
    )
    print(f"Slot {target} selected and verified. Rebooting.", flush=True)
    remote(ssh, "(sleep 2; reboot) </dev/null >/dev/null 2>&1 &")


def factory_slot1_metadata(factory: Path) -> dict[int, tuple[Path, str]]:
    entries = json.loads((factory / "backup-manifest.json").read_text())["files"]
    records = {}
    for index in (1, 2):
        name = f"metadata{index}"
        matches = [row for row in entries if row["partition"] == name]
        verify(len(matches) == 1, f"Expected one saved factory {name} record")
        entry = matches[0]
        filename = entry["file"]
        verify(Path(filename).name == filename, f"Invalid saved factory {name} path")
        path = factory / filename
        data = path.read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        verify(
            entry["verified"] is True and checksum == entry["sha256"]
            and len(data) == entry["expected_bytes"] == entry["received_bytes"] == 1280
            and struct.unpack_from("<III", data) == (256, 256, zlib.crc32(data[12:264]))
            and data[12:24] == b"COMMITTED=1\0"
            and b"VALID=1,2" in data[12:264].split(b"\0"),
            f"Saved factory {name} is not a verified slot 1 boot record",
        )
        records[index] = path, checksum
    return records


def restore_ab_factory(
    ssh: list[str] | PasswordSession, backup: Path, *, reboot: bool = False, confirmed: bool = False,
) -> bool:
    board = remote(ssh, "sha256sum /dev/mtd2ro | cut -d ' ' -f1").decode().strip()
    payloads = check_ab_factory_backup(backup, board)
    metadata = factory_slot1_metadata(backup / "factory")
    script = (HERE / "restore-ab-factory.sh").read_bytes().replace(b"\r\n", b"\n")
    inspection = remote(ssh, shlex.join(["sh", "-s", "--", "inspect", board]), script)
    capacity, ids = inspection.decode().splitlines()
    snapshot_ids = tuple(int(index) for index in ids.split())
    verify(
        snapshot_ids[:7] == (1, 2, 3, 4, 5, 6, 16)
        and snapshot_ids[7:] in ((), (17,), (18,), (17, 18)),
        "Invalid recovery inventory",
    )
    required = sum(path.stat().st_size for path, _ in payloads.values())
    free = remote(ssh, "df -Pk /tmp | awk 'END {print $4}'").decode().strip()
    verify(
        free.isdecimal() and int(free) * 1024 >= required + 8 * 1024 * 1024,
        "Insufficient space in RAM for all verified factory volumes",
    )
    print(f"RAM recovery verified. Reclaimable and free space: {int(capacity)} UBI eraseblocks.")
    snapshot = backup / f"openwrt-before-restore-{secrets.token_hex(4)}"
    with progress(f"Saving and verifying the current OpenWrt volumes in {snapshot}"):
        checksums = capture_offline(ssh, snapshot, snapshot_ids)
        (snapshot / "SHA256SUMS").write_text(checksums, encoding="ascii")
        (snapshot / "ubi-inventory.txt").write_bytes(remote(ssh, "ubinfo -a"))
    work = new_ram_workspace(ssh, "factory")
    order = (4, 3, 6, 5, 10, 11, 15)
    try:
        with progress("Uploading and verifying the factory volumes in RAM"):
            for index in order:
                put(ssh, payloads[index][0], f"{work}/ubi0_{index}.bin")
            for index, (path, _) in metadata.items():
                put(ssh, path, f"{work}/metadata{index}.bin")
            metadata_sums = "".join(
                f"{checksum}  metadata{index}.bin\n"
                for index, (_, checksum) in metadata.items()
            )
            remote(ssh, f"cat > {work}/metadata.sha256", metadata_sums.encode("ascii"))
            plan = "\n".join(payloads[index][1] for index in order) + "\n"
            remote(ssh, f"cat > {work}/volumes", plan.encode("ascii"))
            remote(ssh, f"cat > {work}/openwrt.sha256", checksums.encode("ascii"))
            command = ["sh", "-s", "--", "check", board, work]
            result = remote(ssh, shlex.join(command), script)
        verify(
            b"FACTORY_RESTORE_PREFLIGHT_PASSED" in result.splitlines(),
            "The router did not confirm the factory restore preflight",
        )
        print("Verified both factory slots and all factory data volumes in RAM.")
        print("Applying the restore also selects factory slot 1 as the boot slot.")
        print("Applying the restore replaces both OpenWrt slots and removes their overlay.")
        restored = confirmed or input("Type RESTORE STOCK to apply: ").strip() == "RESTORE STOCK"
        if not restored:
            print("Factory restore cancelled.")
        else:
            with progress("Writing factory volumes and verifying flash readback"):
                command[3] = "apply"
                result = remote(ssh, shlex.join(command), script)
            verify(
                {b"FACTORY_VOLUMES_RESTORED", b"FACTORY_SLOT1_COMMITTED"}
                <= set(result.splitlines()),
                "The router did not confirm both the factory volume readback and the slot 1 commit",
            )
            print(result.decode(errors="replace"), end="")
            print("Factory volumes verified and slot 1 selected.")
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print(f"Keep the router in RAM recovery. Staging: {work}. PC snapshot: {snapshot}.", file=sys.stderr)
        raise
    names = [f"ubi0_{index}.bin" for index in order] + [
        "volumes", "openwrt.sha256", "retained.sha256",
        "metadata1.bin", "metadata2.bin", "metadata.sha256",
    ]
    remote(ssh, shlex.join(["rm", "-f", *(f"{work}/{name}" for name in names)]))
    remote(ssh, shlex.join(["rmdir", work]))
    if restored:
        if reboot:
            print("Rebooting into factory slot 1.", flush=True)
            remote(ssh, "(sleep 2; reboot) </dev/null >/dev/null 2>&1 &")
        else:
            print("Reboot manually to test stock.")
    return restored


def expand_overlay(
    args: argparse.Namespace, ssh: list[str] | PasswordSession, *, reuse_snapshot: bool = False,
) -> None:
    script = (HERE / "expand-overlay.sh").read_bytes().replace(b"\r\n", b"\n")
    restore = args.action == "restore-overlay"
    raw = args.backup / "ubi0_16.bin"
    record = args.backup / "overlay.json"
    tar_sha = "-"
    if restore:
        snapshot = json.loads(record.read_text(encoding="utf-8"))
    else:
        fields = remote(ssh, "sh -s -- inspect", script).decode("ascii").split()
        verify(
            len(fields) == 3 and SHA256.fullmatch(fields[0]) is not None
            and all(value.isdecimal() for value in fields[1:]),
            "Invalid overlay inspection response",
        )
        board, old, target = fields
        if int(target) <= int(old):
            print("No free UBI space beyond the reserve. The overlay is already fully allocated.")
            return
        tar = overlay_archive_tool()
        tar_sha = digest(tar)
        if reuse_snapshot:
            snapshot = json.loads(record.read_text(encoding="utf-8"))
            verify(
                (snapshot["board"], snapshot["eraseblocks"]) == (board, int(old)),
                "The connected router does not match the saved overlay geometry",
            )
        else:
            args.backup.mkdir(parents=True, exist_ok=False)
            with progress(f"Saving and verifying the original overlay in {args.backup}"):
                checksum = capture_offline(ssh, args.backup, (16,)).split()[0]
            snapshot = {"board": board, "eraseblocks": int(old), "sha256": checksum}
            record.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    board = snapshot["board"]
    old = snapshot["eraseblocks"]
    checksum = snapshot["sha256"]
    verify(
        SHA256.fullmatch(board) is not None and type(old) is int and old > 0
        and raw.stat().st_size == old * OVERLAY_LEB
        and SHA256.fullmatch(checksum) is not None and digest(raw) == checksum,
        "The original overlay backup did not verify",
    )
    work = new_ram_workspace(ssh, "overlay")
    try:
        with progress("Uploading the verified overlay backup and recovery tools"):
            put(ssh, raw, f"{work}/original.bin")
            if not restore:
                put(ssh, tar, f"{work}/tar-arm")
        action = "restore" if restore else "expand"
        with progress("Restoring the overlay" if restore else "Migrating and verifying the enlarged overlay"):
            output = remote(
                ssh, shlex.join(["sh", "-s", "--", action, work, checksum, str(old), board, tar_sha]), script
            ).decode(errors="replace")
        marker = "OVERLAY_RESTORED" if restore else "OVERLAY_EXPANDED"
        verify(output.startswith(marker), "The router did not confirm the overlay operation")
        print(output, end="")
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print(f"Keep the verified overlay backup in {args.backup}. Router staging is in {work}.", file=sys.stderr)
        raise
    else:
        remote(
            ssh,
            f"rm -f {work}/original.bin {work}/tar-arm {work}/overlay.tar.gz {work}/check.tar.gz; "
            f"if [ -d {work}/overlay ]; then rmdir {work}/overlay; fi; rmdir {work}",
        )


def recovery_layout_command(ssh: list[str] | PasswordSession, action: str, work: str = "") -> bytes:
    (_, boot_sha), (root, root_sha) = verified_slot1_recovery(ssh)
    script = (HERE / "recovery-layout.sh").read_bytes().replace(b"\r\n", b"\n")
    command = ["sh", "-s", "--", action, boot_sha, root_sha, str(root.stat().st_size), work]
    return remote(ssh, shlex.join(command), script)


def save_recovery_factory_volumes(ssh: list[str] | PasswordSession, backup: Path) -> None:
    factory = backup / "factory"
    records = backup / "keep-factory-conversion"
    offline = records / "offline"
    offline.mkdir(parents=True, exist_ok=True)
    entries = json.loads((factory / "backup-manifest.json").read_text())["files"]
    checksums = []
    for index, name in ((3, "bootfs1"), (4, "rootfs1")):
        rows = [row for row in entries if row["partition"] == name]
        verify(len(rows) == 1, f"Missing or ambiguous factory {name} backup")
        row = rows[0]
        path = offline / f"ubi0_{index}.bin"
        if not path.exists():
            shutil.copyfile(factory / row["file"], path)
        verify(digest(path) == row["sha256"], f"Factory {name} backup checksum mismatch")
        checksums.append(f"{row['sha256']}  /dev/ubi0_{index}\n")
    checksums.append(capture_offline(ssh, offline, (10, 11, 15)))
    with (records / "offline.sha256").open("x", encoding="ascii") as report:
        report.write("".join(checksums))


def finalize_recovery_layout(
    ssh: list[str] | PasswordSession, backup: Path, *, confirmed: bool = False,
) -> None:
    result = recovery_layout_command(ssh, "inspect").decode("ascii").split()
    verify(
        len(result) >= 3 and SHA256.fullmatch(result[0]) is not None
        and all(field.isdecimal() for field in result[1:]),
        "Invalid recovery layout report",
    )
    board = result[0]
    old, target, *factory_ids = map(int, result[1:])
    verify(factory_ids == sorted(set(factory_ids)) and set(factory_ids) <= {10, 11, 15},
           "Unexpected factory volume inventory")
    factory = backup / "factory"
    static = static_backup(factory, by_name=True)
    verify(f"{board}  bdinfo\n" in static, "The factory backup belongs to a different router")
    factory_slot2(factory)
    factory_slot1_metadata(factory)
    overlay_archive_tool()
    print(f"Slot 2 target: bootfs 37 LEB, rootfs 129 LEB. Overlay: {old} -> {target} LEB.")
    if not confirmed and input("Type EXPAND RECOVERY LAYOUT to proceed: ").strip() != "EXPAND RECOVERY LAYOUT":
        print("Recovery layout change cancelled.")
        return

    record = backup / "keep-factory-conversion/offline.sha256"
    if not record.is_file():
        verify(factory_ids == [10, 11, 15], "A complete pre-conversion factory backup is required")
        with progress("Saving and verifying offline factory volumes"):
            save_recovery_factory_volumes(ssh, backup)
    payloads = check_ab_factory_backup(backup, board)
    snapshot = backup / f"before-recovery-layout-{secrets.token_hex(4)}"
    snapshot.mkdir()
    with progress(f"Saving OpenWrt and its overlay in {snapshot}"):
        checksums = capture_offline(ssh, snapshot, (1, 2, 3, 4, 5, 6, 16))
        (snapshot / "SHA256SUMS").write_text(checksums, encoding="ascii")
        (snapshot / "ubi-inventory.txt").write_bytes(remote(ssh, "ubinfo -a"))
        overlay_sha = checksums.splitlines()[-1].split()[0]
        (snapshot / "overlay.json").write_text(
            json.dumps({"board": board, "eraseblocks": old, "sha256": overlay_sha}) + "\n",
            encoding="utf-8",
        )
    factory_checksums = "".join(
        f"{payloads[index][1].split()[-1]}  /dev/ubi0_{index}\n" for index in factory_ids
    )
    work = new_ram_workspace(ssh, "recovery-layout")
    remote(ssh, f"cat > {work}/original.sha256", (checksums + factory_checksums).encode("ascii"))
    with progress("Verifying flash contents and resizing the firmware volumes"):
        result = recovery_layout_command(ssh, "apply", work)
    verify(b"RECOVERY_SLOT_VOLUMES_EXPANDED" in result.splitlines(),
           "The router did not confirm the new slot sizes")
    remote(ssh, f"rm -f {work}/original.sha256 && rmdir {work}")
    expand_overlay(argparse.Namespace(action="expand-overlay", backup=snapshot), ssh, reuse_snapshot=True)
    verify(b"RECOVERY_UPDATE_READY" in recovery_layout_command(ssh, "ready").splitlines(),
           "The router did not verify the completed recovery layout")
    print("RECOVERY_LAYOUT_COMPLETE. Reconnect or return to OpenWrt in slot 2.")


def verify_recovery_archive(archive: Path) -> tuple[bytes, bytes]:
    maximums = {
        "BOARD": 128, "SHA256SUMS": 1024,
        "bootfs.itb": 37 * OVERLAY_LEB, "rootfs.squashfs": 129 * OVERLAY_LEB,
    }
    try:
        with tarfile.open(archive, "r:") as tar:
            members = tar.getmembers()
            verify(len(members) == len(maximums) and {m.name for m in members} == maximums.keys(),
                   "Expected a WR3600 sysupgrade archive")
            files = {}
            for entry in members:
                verify(entry.isfile() and 0 < entry.size <= maximums[entry.name],
                       f"Invalid or oversized sysupgrade member: {entry.name}")
                with tar.extractfile(entry) as stream:
                    files[entry.name] = stream.read()
    except tarfile.TarError as error:
        raise ValueError("Invalid sysupgrade tar archive") from error
    verify(files["BOARD"].strip() == b"cudy,wr3600-v1 25.12", "Unexpected sysupgrade board")
    boot, root = files["bootfs.itb"], files["rootfs.squashfs"]
    verify(boot[:4] == bytes.fromhex("d00dfeed") and root[:4] == b"hsqs",
           "Invalid FIT or SquashFS header in sysupgrade")
    expected = {
        f"{hashlib.sha256(files[name]).hexdigest()}  {name}"
        for name in ("bootfs.itb", "rootfs.squashfs")
    }
    lines = files["SHA256SUMS"].decode("ascii").splitlines()
    verify(len(lines) == 2 and set(lines) == expected,
           "The sysupgrade payload checksums do not match")
    return boot, root


def update_from_recovery(ssh: list[str] | PasswordSession, archive: Path, backup: Path) -> None:
    boot, root = verify_recovery_archive(archive)
    old_sums = saved_checksums(backup / "SHA256SUMS", tuple(f"/dev/ubi0_{i}" for i in range(1, 7)))
    # Keep the known slot-2 boot records, even though recovery is currently committed.
    records = [backup / f"ubi0_{index}.bin" for index in (1, 2)]
    for path, line in zip(records, old_sums.splitlines()):
        verify(path.stat().st_size == 1280 and digest(path) == line.split()[0],
               "The slot 2 checkpoint boot records failed verification")
    verify(b"RECOVERY_UPDATE_READY" in recovery_layout_command(ssh, "ready").splitlines(),
           "The router is not ready to update from recovery")
    work = new_ram_workspace(ssh, "slot2-update")
    script = (HERE.parent / "update/write-slot2.sh").read_bytes().replace(b"\r\n", b"\n")
    try:
        with progress("Uploading and checking the slot 2 sysupgrade payloads"):
            for name, data in (("bootfs.itb", boot), ("rootfs.squashfs", root), ("write-slot2.sh", script)):
                remote(ssh, f"umask 077; cat > {work}/{name}", data)
            command = [
                "sh", f"{work}/write-slot2.sh", "check",
                hashlib.sha256(root).hexdigest(), hashlib.sha256(boot).hexdigest(), "-",
            ]
            result = remote(ssh, shlex.join(command))
        verify(b"WR3600_SLOT2_PREFLIGHT_PASSED" in result.splitlines(),
               "The router did not confirm the slot 2 update preflight")
        command[2] = "apply"
        with progress("Updating slot 2 and verifying flash readback"):
            result = remote(ssh, shlex.join(command))
        verify(b"WR3600_SLOT2_UPDATE_COMPLETE" in result.splitlines(),
               "The router did not confirm the slot 2 update")
        print(result.decode(errors="replace"), end="")
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        checkpoint = backup.parent / f"slot1-recovery-trial-{timestamp}-{secrets.token_hex(4)}-update"
        checkpoint.mkdir()
        for path in records:
            shutil.copyfile(path, checkpoint / path.name)
        with progress(f"Saving and verifying the updated slot 2 in {checkpoint}"):
            changed_sums = capture_offline(ssh, checkpoint, (5, 6))
            verify(digest(checkpoint / "ubi0_5.bin") == hashlib.sha256(boot).hexdigest(),
                   "The bootfs changed after update verification")
            with (checkpoint / "ubi0_6.bin").open("rb") as saved_root:
                verify(saved_root.read(len(root)) == root, "The rootfs changed after update verification")
            original_records = old_sums.splitlines(keepends=True)[:4]
            (checkpoint / "SHA256SUMS").write_text(
                "".join(original_records) + changed_sums, encoding="ascii",
            )
        boot_recovery_slot(ssh, checkpoint, 2)
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print("Stay in recovery if the update fails. You can retry it over SSH.", file=sys.stderr)
        raise


def update_ab(ssh: list[str] | PasswordSession, archive: Path) -> None:
    remote(
        ssh,
        "set -e; test \"$(id -u)\" = 0; "
        "grep -qx 'cudy,wr3600-v1' /tmp/sysinfo/board_name; "
        "grep -qx private-overlay /etc/cudy-storage-mode; "
        "test ! -e /tmp/cudy-overlay-maintenance; "
        "for index in 10 11 15; do test ! -e /sys/class/ubi/ubi0_\"$index\"; done; "
        "test \"$(cat /sys/class/ubi/ubi0_16/name)\" = owrt_data",
    )
    work = new_ram_workspace(ssh, "ab-update")
    target = f"{work}/sysupgrade.tar"
    checksum = digest(archive)
    runner = (HERE / "run-ab-sysupgrade.sh").read_bytes().replace(b"\r\n", b"\n")
    platform = AB_PLATFORM.read_bytes().replace(b"\r\n", b"\n")
    platform_sha = hashlib.sha256(platform).hexdigest()
    try:
        with progress(f"Uploading {archive.name} to the router"):
            put(ssh, archive, target)
            remote(ssh, f"umask 077; cat > {work}/upgrade.sh", runner)
            remote(ssh, f"umask 077; cat > {work}/platform.sh", platform)
        with progress("Verifying the archive and running sysupgrade --test"):
            output = remote(
                ssh, shlex.join(["sh", f"{work}/upgrade.sh", "check", checksum, platform_sha])
            )
        print(output.decode(errors="replace"), end="")
        remote(
            ssh,
            f"(sleep 2; sh {work}/upgrade.sh apply {checksum} {platform_sha}) "
            f"</dev/null >{work}/sysupgrade.log 2>&1 &",
        )
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print(f"Update staging remains in {work}.", file=sys.stderr)
        raise
    print(f"Sysupgrade queued. Reconnect after reboot to check the running slot. Log until reboot: {work}/sysupgrade.log")


def install(args: argparse.Namespace) -> None:
    ssh = ssh_command(args)
    if args.action == "prepare-overlay":
        overlay_archive_tool()
        script = (HERE / "queue-overlay-maintenance.sh").read_bytes().replace(b"\r\n", b"\n")
        kind = "key" if args.identity else "password"
        result = remote(ssh, shlex.join(["sh", "-s", "--", kind, str(args.port)]), script)
        verify(
            b"OVERLAY_MAINTENANCE_QUEUED" in result.splitlines(),
            "The router did not confirm the maintenance reboot request",
        )
        print("OpenWrt will reboot with a temporary RAM overlay for SSH maintenance.", flush=True)
        return
    if args.action in ("expand-overlay", "restore-overlay"):
        expand_overlay(args, ssh)
        return
    if args.action == "ab-update":
        update_ab(ssh, args.archive)
        return
    if args.action in ("ab-restore", "recovery-restore"):
        automatic = args.action == "recovery-restore"
        restore_ab_factory(ssh, args.backup, reboot=automatic, confirmed=automatic)
        return
    if args.action == "stage-slot1-recovery":
        stage_slot1_recovery(ssh, args.backup, confirmed=args.confirm_recovery_setup)
        return
    if args.action == "finalize-recovery-layout":
        finalize_recovery_layout(ssh, args.backup, confirmed=args.confirm_recovery_setup)
        return
    if args.action == "recovery-update":
        update_from_recovery(ssh, args.archive, args.backup)
        return
    if args.action in ("boot-recovery-slot1", "boot-openwrt-slot2"):
        boot_recovery_slot(ssh, args.backup, 1 if args.action == "boot-recovery-slot1" else 2)
        return
    if args.action == "boot-stock-slot1":
        factory = args.backup / "factory"
        checksums = static_backup(factory if factory.is_dir() else args.backup, by_name=True)
        work = new_ram_workspace(ssh, "factory-slot1")
        try:
            remote(ssh, f"umask 077; cat > {work}/factory.sha256", checksums.encode("ascii"))
            script = (HERE / "install-public.sh").read_bytes().replace(b"\r\n", b"\n")
            command = ["sh", "-s", "--", args.action, args.mode, "-", "0", "-", "0", "-", work]
            with progress("Verifying factory slot 1 and selecting it as the boot slot"):
                result = remote(ssh, shlex.join(command), script)
            verify(
                b"FACTORY_SLOT1_COMMITTED" in result.splitlines(),
                "The router did not confirm the factory slot 1 commit",
            )
        finally:
            remote(ssh, f"rm -f {work}/factory.sha256 && rmdir {work}")
        print("Factory slot 1 selected and verified. Rebooting.", flush=True)
        remote(ssh, "(sleep 2; reboot) </dev/null >/dev/null 2>&1 &")
        return
    if args.action == "reboot":
        remote(ssh, "(sleep 2; reboot) </dev/null >/dev/null 2>&1 &")
        return
    restoring = args.action in ("restore", "restore-check")
    allow_v9 = args.from_keep_factory or args.mode == "keep-factory"
    factory = args.backup / "factory"
    original_lebs = ()
    if restoring:
        if not factory.is_dir():
            factory = args.backup
        boot, root, boot_hash, root_hash, original_lebs = factory_slot2(factory)
    else:
        boot, root, boot_hash, root_hash = bundle(args.release, allow_v9=allow_v9)
    owner_key = None
    if args.openwrt_public_key and (
        args.action in ("backup", "stage") or args.reset_overlay is not None
    ):
        verify(
            boot.name == "wr3600-owrt-v9-bootfs.itb"
            or json.loads((args.release / "manifest.json").read_text()).get("ssh_handoff") is True,
            "The selected release does not support first-boot SSH key provisioning",
        )
        key = args.openwrt_public_key.read_bytes().strip().split()
        verify(
            len(key) >= 2 and key[0] == b"ssh-ed25519"
            and bool(re.fullmatch(rb"[A-Za-z0-9+/]{68}", key[1]))
            and base64.b64decode(key[1]).startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"),
            "Expected an OpenSSH Ed25519 public key",
        )
        owner_key = b" ".join(key[:2]) + b"\n"
    if args.from_keep_factory:
        verify(
            boot.name == "wr3600-owrt-v9-bootfs.itb",
            "Keep Factory conversion requires a supported OpenWrt A/B bundle",
        )
    data = args.backup / "device.bin"
    device_hash = digest(data) if not restoring and data.is_file() else "-"
    script = (HERE / "install-public.sh").read_bytes().replace(b"\r\n", b"\n")
    work = "/tmp/cudy-public-" + secrets.token_hex(12)
    metadata_devices = ("/dev/ubi0_1", "/dev/ubi0_2")

    def invoke(action: str) -> bytes:
        command = shlex.join(
            [
                "sh",
                "-s",
                "--",
                action,
                args.mode,
                boot_hash,
                str(boot.stat().st_size),
                root_hash,
                str(root.stat().st_size),
                device_hash,
                work,
                "1" if args.from_keep_factory else "0",
                *map(str, original_lebs),
            ]
        )
        return remote(ssh, command, script)

    if args.action in ("check", "backup", "stage", "update"):
        invoke("preflight")
    if args.action == "check":
        print("Public bundle and factory slot 1 preflight passed.")
        return
    if args.action == "backup":
        backup(args)
        return

    factory_hashes = (
        static_backup(factory, by_name=True) if restoring else static_backup(factory)
    )
    if device_hash != "-":
        verify(
            data.read_bytes() == calibration(args.backup / "wifi"),
            "Factory device bundle changed after backup",
        )
    if args.reset_overlay is not None:
        invoke("check-overlay")
        overlay_checksums = capture_offline(ssh, args.reset_overlay, (16,))
        report = args.reset_overlay / "SHA256SUMS"
        if report.exists():
            verify(
                report.read_text() == overlay_checksums, "Overlay backup record differs"
            )
        else:
            with report.open("x", encoding="ascii") as record:
                record.write(overlay_checksums)
    if args.action == "convert":
        records = args.backup
        if args.from_keep_factory:
            records = args.backup / "keep-factory-conversion"
            records.mkdir(exist_ok=True)
        commit_report = records / "committed.sha256"
        offline_devices = tuple(f"/dev/ubi0_{index}" for index in OFFLINE_IDS)
        offline_report = records / "offline.sha256"
        if not offline_report.exists():
            try:
                with progress("Checking the installed slot and factory volumes"):
                    snapshot = invoke("capture")
            except subprocess.CalledProcessError as error:
                raise ValueError(
                    "Conversion stopped before writing either slot. "
                    "See the read-only preflight error above."
                ) from error
            if args.from_keep_factory:
                if commit_report.exists():
                    verify(
                        commit_report.read_bytes() == snapshot,
                        "Slot 2 boot records changed since backup",
                    )
                else:
                    with commit_report.open("xb") as report:
                        report.write(snapshot)
                    saved_checksums(commit_report, metadata_devices)
            with progress(f"Backing up the offline factory volumes to {records / 'offline'}"):
                content = capture_offline(ssh, records / "offline")
            with offline_report.open("x", encoding="ascii") as record:
                record.write(content)
        count = len(commit_report.read_text().splitlines())
        verify(
            count == 2 or (count == 1 and not args.from_keep_factory),
            "Invalid slot 2 commit record",
        )
        committed = saved_checksums(commit_report, metadata_devices[:count])
        offline = saved_checksums(offline_report, offline_devices)
        for line, index in zip(offline.splitlines(), OFFLINE_IDS):
            verify(
                digest(records / "offline" / f"ubi0_{index}.bin") == line.split()[0],
                "Offline factory backup no longer verifies",
            )

    remote(
        ssh, f"umask 077; grep -q '^tmpfs /tmp tmpfs rw,' /proc/mounts && mkdir {work}"
    )
    try:
        remote(ssh, f"umask 077; cat > {work}/factory.sha256", factory_hashes.encode())
        if args.action in ("stage", "update", "convert", "restore"):
            with progress("Uploading the kernel and root filesystem"):
                put(ssh, boot, f"{work}/boot.itb")
                put(ssh, root, f"{work}/root.sq")
        if args.reset_overlay is not None:
            remote(
                ssh,
                f"umask 077; cat > {work}/overlay.sha256",
                overlay_checksums.encode(),
            )
        if owner_key is not None:
            remote(ssh, f"umask 077; cat > {work}/owner.pub", owner_key)
        if args.action in ("stage", "update") and device_hash != "-":
            put(ssh, data, f"{work}/device.bin")
        if args.action == "convert":
            remote(ssh, f"umask 077; cat > {work}/committed.sha256", committed.encode())
            remote(ssh, f"umask 077; cat > {work}/offline.sha256", offline.encode())
        if args.action == "convert":
            with progress("Writing and verifying slot 1 and finalizing the A/B layout"):
                output = invoke(args.action).decode(errors="replace")
        else:
            output = invoke(args.action).decode(errors="replace")
        print(output, end="")
        if args.action == "commit" and args.mode == "openwrt-ab":
            output = remote(
                ssh,
                "set -e; sha256sum /dev/ubi0_1; "
                "if [ -c /dev/ubi0_2 ]; then sha256sum /dev/ubi0_2; fi",
            )
            commit_report = args.backup / "committed.sha256"
            commit_report.write_bytes(output)
            saved_checksums(commit_report, metadata_devices[: len(output.splitlines())])
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print(
            f"Stopped with temporary files in {work}. A router reboot clears them.",
            file=sys.stderr,
        )
        raise
    else:
        run_ssh(
            ssh,
            f"for name in factory.sha256 boot.itb root.sq device.bin committed.sha256 "
            f"offline.sha256 overlay.sha256 owner.pub host.key access.bin; "
            f'do rm -f {work}/"$name"; done; rmdir {work}',
            check=True,
            timeout=30,
        )


def main(argv: list[str], *, session: PasswordSession | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument(
        "action",
        choices=(
            "install",
            "check",
            "backup",
            "stage",
            "update",
            "trial",
            "commit",
            "convert",
            "restore-check",
            "restore",
            "boot-stock-slot1",
            "reboot",
            "expand-overlay",
            "restore-overlay",
            "ab-update",
            "ab-restore",
            "stage-slot1-recovery",
            "finalize-recovery-layout",
            "recovery-update",
            "recovery-restore",
            "boot-recovery-slot1",
            "boot-openwrt-slot2",
            "prepare-overlay",
        ),
    )
    parser.add_argument("--release", type=Path)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--archive", type=Path, help="OpenWrt A/B sysupgrade tar archive")
    parser.add_argument(
        "--create-backup",
        action="store_true",
        help="Back up stock before updating, trial-booting, or committing slot 2",
    )
    parser.add_argument("--router", required=True)
    parser.add_argument("--port", type=int, default=2222)
    parser.add_argument("--password-auth", action="store_true", help=argparse.SUPPRESS)
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument(
        "--identity",
        type=Path,
        help="Use an OpenSSH private key for router SSH login",
    )
    auth.add_argument(
        "--password",
        action="store_true",
        help="Use OpenSSH password authentication (default)",
    )
    parser.add_argument("--known-hosts", required=True, type=Path)
    parser.add_argument("--confirm-trial-passed", action="store_true")
    parser.add_argument(
        "--offer-trial",
        action="store_true",
        help="Offer a one-time trial after updating",
    )
    parser.add_argument("--replace-factory", action="store_true")
    parser.add_argument("--confirm-remove-openwrt", action="store_true")
    parser.add_argument("--confirm-recovery-setup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--from-keep-factory", action="store_true")
    parser.add_argument("--reset-overlay", type=Path, metavar="BACKUP_FOLDER")
    parser.add_argument("--openwrt-public-key", type=Path)
    parser.add_argument(
        "--reboot",
        action="store_true",
        help="Reboot after a successful trial, commit, or overlay operation",
    )
    for index, argument in enumerate(argv):
        if argument.startswith("--password=") or (
            argument == "--password"
            and index + 1 < len(argv)
            and not argv[index + 1].startswith("-")
        ):
            parser.error(
                "Use --password by itself and enter the password at the prompt"
            )
    args = parser.parse_args(argv)
    args.session = session
    if not re.fullmatch(r"[0-9A-Za-z.-]+", args.router) or not 1 <= args.port <= 65535:
        parser.error("Invalid router address or port")
    if not args.known_hosts.is_file():
        parser.error("A verified known-hosts file is required")
    recovery_actions = (
        "stage-slot1-recovery",
        "finalize-recovery-layout", "recovery-update", "recovery-restore",
        "boot-recovery-slot1", "boot-openwrt-slot2",
    )
    if args.action in recovery_actions:
        if args.mode not in ("recovery-openwrt", "openwrt-ab") or args.release is not None:
            parser.error("Use recovery-openwrt without --release for this action")
    elif args.mode == "recovery-openwrt":
        parser.error("Choose an action supported by recovery-openwrt")
    elif args.action in ("expand-overlay", "restore-overlay", "ab-update", "ab-restore", "prepare-overlay"):
        if args.mode != "openwrt-ab" or args.release is not None:
            parser.error("Use openwrt-ab without --release for this action")
    elif args.action in ("restore", "restore-check", "boot-stock-slot1"):
        if args.mode != "keep-factory" or args.release is not None:
            parser.error(
                "Use keep-factory and the original backup instead of --release for this action"
            )
    elif args.release is None:
        parser.error("--release is required")
    if args.action in ("ab-update", "recovery-update"):
        if args.archive is None or args.archive.suffix.lower() != ".tar" or not args.archive.is_file():
            parser.error("An existing --archive pointing to a sysupgrade .tar is required")
        if args.action == "recovery-update" and args.backup is None:
            parser.error("--backup is required for a recovery update")
    elif args.archive is not None:
        parser.error("--archive requires ab-update")
    elif args.backup is None and args.action != "prepare-overlay":
        parser.error("--backup is required")
    if args.confirm_remove_openwrt != (args.action in ("restore", "recovery-restore")):
        parser.error("Full stock restore requires restore --confirm-remove-openwrt")
    if args.confirm_recovery_setup and args.action not in ("stage-slot1-recovery", "finalize-recovery-layout"):
        parser.error("--confirm-recovery-setup requires a recovery setup action")
    if args.action == "commit" and not args.confirm_trial_passed:
        parser.error(
            "Verify the trial boot before confirming it with --confirm-trial-passed"
        )
    if args.action == "convert" and (
        args.mode != "openwrt-ab" or not args.replace_factory
    ):
        parser.error("Conversion requires openwrt-ab and --replace-factory")
    if args.from_keep_factory and args.action != "convert":
        parser.error("--from-keep-factory requires openwrt-ab convert")
    if args.identity and not args.identity.is_file():
        parser.error("--identity requires a readable OpenSSH private key")
    if args.action == "update" and args.mode != "keep-factory":
        parser.error("The stock-side update requires keep-factory")
    if args.offer_trial and args.action != "update":
        parser.error("--offer-trial requires update")
    if args.create_backup and (
        args.mode != "keep-factory"
        or args.action not in ("update", "trial", "commit")
        or args.backup.exists()
    ):
        parser.error(
            "--create-backup requires a stock-side update, trial, or commit and a new backup folder"
        )
    if args.reset_overlay is not None and (
        args.mode != "keep-factory"
        or args.action != "update"
    ):
        parser.error("An overlay reset requires keep-factory update")
    if args.openwrt_public_key and args.reset_overlay is None and (
        args.mode != "keep-factory" or args.action not in ("install", "stage")
    ):
        parser.error("--openwrt-public-key requires a fresh Keep Factory install or an overlay reset")
    if args.reboot and args.action not in ("trial", "commit", "expand-overlay", "restore-overlay", "prepare-overlay"):
        parser.error("--reboot requires trial, commit, or an overlay operation")
    if args.action == "install":
        if args.backup.exists():
            parser.error("Install requires a new backup directory")
        actions = ("backup", "stage", "trial", "reboot")
    elif args.create_backup:
        actions = ("backup", args.action) + (("reboot",) if args.reboot else ())
    else:
        actions = (args.action, "reboot") if args.reboot else (args.action,)

    def run_actions() -> None:
        for action in actions:
            install(argparse.Namespace(**(vars(args) | {"action": action})))
        if args.openwrt_public_key is None and (
            args.action in ("install", "stage") or args.reset_overlay is not None
        ):
            print(
                "On the first OpenWrt boot, open LuCI over wired LAN. In System > Administration, "
                "set the root password and enable SSH password authentication and root password "
                "login on port 2222. Then reconnect using the OpenWrt password."
            )
        if args.offer_trial:
            print(
                "Slot 2 is verified. Stock remains the default until you commit a successful trial."
            )
            print("  1. Trial-boot the updated OpenWrt now (reboot once)")
            print("  0. Keep stock running")
            choice = input("Next step [0]: ").strip() or "0"
            while choice not in ("0", "1"):
                print("Choose 1 to trial-boot or 0 to keep stock running.")
                choice = input("Next step [0]: ").strip() or "0"
            if choice == "1":
                trial = vars(args) | {
                    "reset_overlay": None,
                    "openwrt_public_key": None,
                    "create_backup": False,
                }
                install(argparse.Namespace(**(trial | {"action": "trial"})))
                install(argparse.Namespace(**(trial | {"action": "reboot"})))

    try:
        run_actions()
    except KeyboardInterrupt:
        parser.exit(130)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        parser.exit(1, f"Install stopped: {error}\n")
    return 0
