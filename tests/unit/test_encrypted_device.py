# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the encrypted-device relation contract."""

import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import mock_open, patch

import pytest

import encrypted_device
from encrypted_device import (
    StableDevice,
    resolve_stable_block_device,
    validate_fresh_encryption_target,
    validate_mapper_block_device,
)


def test_resolve_stable_block_device_preserves_by_id_path():
    """A stable Juju attachment path is retained after block-device validation."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    with patch(
        "encrypted_device.os.stat",
        return_value=SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=2048),
    ):
        device = resolve_stable_block_device(path)

    assert device == StableDevice(path=path, rdev=2048)


def test_resolve_stable_block_device_finds_matching_by_id_path():
    """A non-stable Juju path is replaced with a matching by-id symlink."""
    attachment_path = "/dev/vdb"
    stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    device_stat = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=2048)

    with (
        patch("encrypted_device.glob.glob", return_value=[stable_path]),
        patch("encrypted_device.os.stat", return_value=device_stat),
    ):
        device = resolve_stable_block_device(attachment_path)

    assert device == StableDevice(path=stable_path, rdev=2048)


def test_validate_fresh_encryption_target_rejects_mounted_device():
    """A requesting charm never asks Vaultlocker to encrypt a mounted device."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    lsblk_output = json.dumps(
        {
            "blockdevices": [
                {
                    "path": path,
                    "mountpoints": ["/data"],
                }
            ]
        }
    )
    process = SimpleNamespace(stdout=lsblk_output)

    with patch("encrypted_device.subprocess.run", return_value=process):
        with pytest.raises(ValueError, match="mounted"):
            validate_fresh_encryption_target(path)


def test_validate_fresh_encryption_target_rejects_lower_block_device_layer():
    """A device with consumers is never offered for fresh encryption."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    lsblk_output = json.dumps(
        {
            "blockdevices": [
                {
                    "path": path,
                    "mountpoints": [None],
                    "children": [{"path": "/dev/mapper/used-by-lvm", "mountpoints": [None]}],
                }
            ]
        }
    )

    def run(command, **_kwargs):
        if command[0] == "lsblk":
            return SimpleNamespace(stdout=lsblk_output)
        return SimpleNamespace(stdout="/dev/vda")

    with (
        patch("encrypted_device.subprocess.run", side_effect=run),
        patch("builtins.open", mock_open(read_data="Filename\tType\tSize\tUsed\tPriority\n")),
    ):
        with pytest.raises(ValueError, match="lower block-device layer"):
            validate_fresh_encryption_target(path)


def test_validate_fresh_encryption_target_rejects_root_filesystem_device():
    """The root block device is never offered for destructive encryption."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    lsblk_output = json.dumps({"blockdevices": [{"path": path, "mountpoints": [None]}]})

    def run(command, **_kwargs):
        if command[0] == "lsblk":
            return SimpleNamespace(stdout=lsblk_output)
        return SimpleNamespace(stdout=path)

    with patch("encrypted_device.subprocess.run", side_effect=run):
        with pytest.raises(ValueError, match="root filesystem"):
            validate_fresh_encryption_target(path)


def test_validate_fresh_encryption_target_rejects_swap_device():
    """A swap device is never offered for destructive encryption."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    lsblk_output = json.dumps({"blockdevices": [{"path": path, "mountpoints": [None]}]})

    def run(command, **_kwargs):
        if command[0] == "lsblk":
            return SimpleNamespace(stdout=lsblk_output)
        return SimpleNamespace(stdout="/dev/vda")

    swaps = "Filename\tType\tSize\tUsed\tPriority\n{}\tpartition\t1\t0\t-2\n".format(path)
    with (
        patch("encrypted_device.subprocess.run", side_effect=run),
        patch("builtins.open", mock_open(read_data=swaps)),
    ):
        with pytest.raises(ValueError, match="swap"):
            validate_fresh_encryption_target(path)


def test_validate_fresh_target_requests_lsblk_tree_output():
    """Lower-layer detection requires NAME to preserve lsblk's device tree."""
    path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
    commands = []
    lsblk_output = json.dumps({"blockdevices": [{"path": path, "mountpoints": [None]}]})

    def run(command, **_kwargs):
        commands.append(command)
        if command[0] == "lsblk":
            return SimpleNamespace(stdout=lsblk_output)
        return SimpleNamespace(stdout="/dev/vda")

    with (
        patch("encrypted_device.subprocess.run", side_effect=run),
        patch("builtins.open", mock_open(read_data="Filename\tType\tSize\tUsed\tPriority\n")),
    ):
        validate_fresh_encryption_target(path)

    assert commands[0] == ["lsblk", "--json", "--output", "NAME,PATH,MOUNTPOINTS"]


LUKS_UUID = "b46066d6-92bd-4148-adeb-f1dc40d267bb"
OTHER_UUID = "1e88c390-73bd-4264-8c69-b80fd219ad80"
MAPPER_PATH = "/dev/mapper/crypt-test"
TARGET = StableDevice(path="/dev/disk/by-id/wwn-test", rdev=os.makedev(8, 16))


@pytest.fixture
def mapper_host(tmp_path, monkeypatch):
    """Model device nodes and sysfs for an active mapper tied to the target disk."""
    mapper = tmp_path / "253:0"
    (mapper / "dm").mkdir(parents=True)
    (mapper / "dm/uuid").write_text(
        f"CRYPT-LUKS2-{LUKS_UUID.replace('-', '')}-crypt-test\n", encoding="ascii"
    )
    slave = mapper / "slaves/sdb"
    slave.mkdir(parents=True)
    (slave / "dev").write_text("8:16\n", encoding="ascii")
    devices = {MAPPER_PATH: os.makedev(253, 0), TARGET.path: TARGET.rdev}
    host_stat = os.stat

    def stat_device(path, *args, **kwargs):
        if path in (MAPPER_PATH, TARGET.path):
            if path not in devices:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=devices[path])
        return host_stat(path, *args, **kwargs)

    monkeypatch.setattr(encrypted_device, "_SYS_DEV_BLOCK", tmp_path)
    with patch("encrypted_device.os.stat", side_effect=stat_device):
        yield mapper, devices


def test_validate_mapper_matches_disk_and_uuid(mapper_host):
    """Accept matching kernel state and an uncached LUKS signature on the raw device."""
    probe = SimpleNamespace(stdout=f"DEVNAME={TARGET.path}\nUUID={LUKS_UUID}\nTYPE=crypto_LUKS\n")
    with patch("encrypted_device.subprocess.run", return_value=probe) as run:
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)

    assert run.call_args.args[0] == ["blkid", "--probe", "--output", "export", "--", TARGET.path]


@pytest.mark.parametrize("signature", ["TYPE=ext4", f"TYPE=crypto_LUKS\nUUID={OTHER_UUID}"])
def test_validate_mapper_rejects_wrong_disk_signature(mapper_host, signature):
    """Stale mapper metadata cannot override the current signature on the raw disk."""
    with (
        patch("encrypted_device.subprocess.run", return_value=SimpleNamespace(stdout=signature)),
        pytest.raises(ValueError, match="backing device LUKS UUID"),
    ):
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)


@pytest.mark.parametrize(
    "dm_uuid", ["LVM-example", f"CRYPT-LUKS2-{OTHER_UUID.replace('-', '')}-crypt-test"]
)
def test_validate_mapper_rejects_wrong_mapper_uuid(mapper_host, dm_uuid):
    """A non-LUKS mapper or wrong active LUKS UUID is rejected before probing the disk."""
    mapper, _ = mapper_host
    (mapper / "dm/uuid").write_text(dm_uuid, encoding="ascii")
    with pytest.raises(ValueError, match="mapper LUKS UUID"):
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)


def test_validate_mapper_rejects_missing_mapper(mapper_host):
    """An unavailable mapper cannot be enrolled."""
    _, devices = mapper_host
    del devices[MAPPER_PATH]
    with pytest.raises(ValueError, match="inspect the mapper"):
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)


def test_validate_mapper_rechecks_requested_device_number(mapper_host):
    """A replacement behind the by-id path is rejected even if it now has a mapper."""
    mapper, devices = mapper_host
    devices[TARGET.path] = os.makedev(8, 32)
    (mapper / "slaves/sdb/dev").write_text("8:32", encoding="ascii")
    with pytest.raises(ValueError, match="requested device changed"):
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)
