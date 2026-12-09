# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Host-side validation helpers for Vaultlocker-backed devices."""

import glob
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

_BY_ID = Path("/dev/disk/by-id")
_SYS_DEV_BLOCK = Path("/sys/dev/block")
_LUKS_DM_UUID = re.compile(r"CRYPT-LUKS[12]-([0-9a-fA-F]{32})-.+")


@dataclass(frozen=True)
class StableDevice:
    """A validated block device identified by a stable /dev/disk/by-id path."""

    path: str
    rdev: int


def resolve_stable_block_device(device_path: str) -> StableDevice:
    """Validate a stable block-device path from Juju storage metadata."""
    device_stat = os.stat(device_path)
    if not stat.S_ISBLK(device_stat.st_mode):
        raise ValueError(f"{device_path} is not a block device")

    candidate = Path(device_path)
    if candidate.parent == _BY_ID and candidate.name != "..":
        return StableDevice(path=str(candidate), rdev=device_stat.st_rdev)

    for stable_path in sorted(glob.glob(str(_BY_ID / "*"))):
        try:
            stable_stat = os.stat(stable_path)
        except OSError:
            continue
        if stat.S_ISBLK(stable_stat.st_mode) and stable_stat.st_rdev == device_stat.st_rdev:
            return StableDevice(path=stable_path, rdev=device_stat.st_rdev)

    raise ValueError(f"No stable /dev/disk/by-id path found for {device_path}")


def validate_fresh_encryption_target(device_path: str) -> None:
    """Check that a raw target is unused and has no detected data before formatting."""
    target_path = os.path.realpath(device_path)
    target = _find_block_device(_lsblk_block_devices(), target_path)
    if target is None:
        raise ValueError("could not find device in lsblk output")
    if any(target.get("mountpoints") or []):
        raise ValueError("device is mounted")
    if target.get("children"):
        raise ValueError("device is used as a lower block-device layer")
    root_source = _root_source()
    if root_source and os.path.realpath(root_source) == target_path:
        raise ValueError("device backs the root filesystem")
    if any(os.path.realpath(source) == target_path for source in _swap_sources()):
        raise ValueError("device is used as swap")
    _validate_empty_signatures(target_path)
    _validate_zeroed_metadata(target_path)


def _validate_empty_signatures(device_path: str) -> None:
    """Reject known storage signatures without invoking a write operation."""
    try:
        probe = subprocess.run(
            ["wipefs", "--no-act", "--json", "--", device_path],
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
        signatures = json.loads(probe.stdout)["signatures"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("could not inspect storage signatures") from exc
    if not isinstance(signatures, list):
        raise ValueError("could not inspect storage signatures")
    if signatures:
        raise ValueError("device contains existing storage signatures")


def _validate_zeroed_metadata(device_path: str) -> None:
    """Read common metadata locations, including secondary BlueStore labels."""
    try:
        with open(device_path, "rb", buffering=0) as disk:
            size = disk.seek(0, os.SEEK_END)
            if size <= 0:
                raise ValueError("could not determine block-device size")
            # Like MicroCeph's raw disk admission, sample common metadata offsets.
            # BlueStore may keep backup labels at 1, 10, 100 and 1000 GiB.
            offsets = (0, 4096, 65536, 1048576, *(n * 1024**3 for n in (1, 10, 100, 1000)))
            for offset in (*offsets, max(0, size - 4096)):
                if offset >= size:
                    continue
                length = min(4096, size - offset)
                data = os.pread(disk.fileno(), length, offset)
                if len(data) != length:
                    raise ValueError("could not read block-device metadata")
                if data != bytes(length):
                    raise ValueError("device contains non-zero data in a metadata region")
    except OSError as exc:
        raise ValueError("could not read block-device metadata") from exc


def _lsblk_block_devices() -> list[dict]:
    """Return lsblk's nested device tree or report an unusable host inspection."""
    try:
        process = subprocess.run(
            ["lsblk", "--json", "--output", "NAME,PATH,MOUNTPOINTS"],
            capture_output=True,
            check=True,
            text=True,
        )
        return json.loads(process.stdout)["blockdevices"]
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError, KeyError) as exc:
        raise ValueError("could not inspect block-device usage") from exc


def _root_source() -> str:
    """Return the source backing the root filesystem."""
    try:
        return subprocess.run(
            ["findmnt", "--noheadings", "--output", "SOURCE", "/"],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("could not inspect root filesystem") from exc


def _swap_sources() -> list[str]:
    """Return the paths registered as swap devices."""
    try:
        with open("/proc/swaps", encoding="utf-8") as swaps:
            return [line.split()[0] for line in swaps.readlines()[1:] if line.split()]
    except OSError as exc:
        raise ValueError("could not inspect swap devices") from exc


def _find_block_device(blockdevices: list[dict], target_path: str) -> dict | None:
    """Find a device by its resolved path in nested lsblk JSON output."""
    for device in blockdevices:
        path = device.get("path")
        if path and os.path.realpath(path) == target_path:
            return device
        found = _find_block_device(device.get("children") or [], target_path)
        if found is not None:
            return found
    return None


def validate_mapper_block_device(mapper_path: str, target: StableDevice, luks_uuid: str) -> None:
    """Verify that the active LUKS mapper and on-disk header match the request."""
    if Path(mapper_path).parent != Path("/dev/mapper"):
        raise ValueError("mapper_path is not under /dev/mapper")
    expected_uuid = UUID(luks_uuid)

    try:
        mapper_stat = os.stat(mapper_path)
        if not stat.S_ISBLK(mapper_stat.st_mode):
            raise ValueError("mapper_path is not a block device")

        target_stat = os.stat(target.path)
        if not stat.S_ISBLK(target_stat.st_mode) or target_stat.st_rdev != target.rdev:
            raise ValueError("the requested device changed during Vaultlocker provisioning")

        mapper = _SYS_DEV_BLOCK / _device_number(mapper_stat.st_rdev)
        dm_uuid = (mapper / "dm/uuid").read_text(encoding="ascii").strip()
        match = _LUKS_DM_UUID.fullmatch(dm_uuid)
        if match is None or UUID(hex=match[1]) != expected_uuid:
            raise ValueError("active mapper LUKS UUID does not match the Vaultlocker result")

        slaves = list((mapper / "slaves").iterdir())
        if len(slaves) != 1 or _slave_device_number(slaves[0]) != _device_number(target.rdev):
            raise ValueError("the mapper is not backed by the requested device")

        _validate_luks_header(target.path, expected_uuid)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("could not inspect the mapper or its backing device") from exc


def _device_number(rdev: int) -> str:
    """Return the kernel's major:minor spelling for a device number."""
    return f"{os.major(rdev)}:{os.minor(rdev)}"


def _slave_device_number(slave: Path) -> str:
    """Read the major:minor of a mapper dependency from sysfs."""
    return (slave / "dev").read_text(encoding="ascii").strip()


def _validate_luks_header(target_path: str, expected_uuid: UUID) -> None:
    """Probe the raw device without trusting cached udev or blkid data."""
    probe = subprocess.run(
        ["blkid", "--probe", "--output", "export", "--", target_path],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    fields = dict(line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line)
    if fields.get("TYPE") != "crypto_LUKS" or fields.get("UUID", "").lower() != str(expected_uuid):
        raise ValueError("backing device LUKS UUID does not match the Vaultlocker result")
