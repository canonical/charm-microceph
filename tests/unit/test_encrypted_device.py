# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the encrypted-device relation contract."""

import json
import os
import stat
from subprocess import CalledProcessError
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


@pytest.mark.parametrize(
    "aliases", [[], ["/dev/disk/by-id/wwn-test"]], ids=["no-link", "real-link"]
)
def test_resolve_dot_segments_does_not_accept_volatile_device_path(aliases):
    """A raw device spelled with a by-id prefix still needs a genuine by-id link."""
    path = "/dev/disk/by-id/../../sdb"
    device_stat = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=2048)
    with (
        patch("encrypted_device.os.stat", return_value=device_stat),
        patch("encrypted_device.glob.glob", return_value=aliases),
    ):
        if aliases:
            assert resolve_stable_block_device(path) == StableDevice(aliases[0], 2048)
        else:
            with pytest.raises(ValueError, match="No stable"):
                resolve_stable_block_device(path)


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
        patch("encrypted_device._validate_empty_signatures"),
        patch("encrypted_device._validate_zeroed_metadata"),
    ):
        validate_fresh_encryption_target(path)

    assert commands[0] == ["lsblk", "--json", "--output", "NAME,PATH,MOUNTPOINTS"]


@pytest.fixture
def unused_raw_disk(tmp_path, monkeypatch):
    """Model an unmounted raw disk while keeping content reads real and harmless."""
    disk = tmp_path / "raw-disk"
    with disk.open("wb") as raw:
        raw.truncate(2 * 1024**3)
    monkeypatch.setattr(
        encrypted_device,
        "_lsblk_block_devices",
        lambda: [{"path": str(disk), "mountpoints": [None]}],
    )
    monkeypatch.setattr(encrypted_device, "_root_source", lambda: "/dev/root")
    monkeypatch.setattr(encrypted_device, "_swap_sources", lambda: [])
    return disk


def test_fresh_target_rejects_storage_signatures(unused_raw_disk):
    """A nonempty signature list blocks formatting even on unmounted storage."""
    probe = SimpleNamespace(stdout='{"signatures": [{"type": "ext4"}]}')
    with (
        patch("encrypted_device.subprocess.run", return_value=probe),
        pytest.raises(ValueError, match="existing storage signatures"),
    ):
        validate_fresh_encryption_target(str(unused_raw_disk))


@pytest.mark.parametrize("offset", [0, 1024**3])
def test_fresh_target_rejects_nonzero_metadata_regions(unused_raw_disk, offset):
    """Existing data in the primary or a secondary Ceph metadata region blocks use."""
    with unused_raw_disk.open("r+b") as disk:
        disk.seek(offset)
        disk.write(b"existing data")
    probe = SimpleNamespace(stdout='{"signatures": []}')
    with (
        patch("encrypted_device.subprocess.run", return_value=probe),
        pytest.raises(ValueError, match="contains non-zero data"),
    ):
        validate_fresh_encryption_target(str(unused_raw_disk))


def test_fresh_target_accepts_zero_disk_after_read_only_probe(unused_raw_disk):
    """An unused, zeroed device is accepted when the signature probe succeeds."""
    probe = SimpleNamespace(stdout='{"signatures": []}')
    with patch("encrypted_device.subprocess.run", return_value=probe) as run:
        validate_fresh_encryption_target(str(unused_raw_disk))
    assert run.call_args.args[0] == ["wipefs", "--no-act", "--json", "--", str(unused_raw_disk)]


@pytest.mark.parametrize("stdout", ["not-json", "{}", '{"signatures": null}'])
def test_fresh_target_rejects_unusable_signature_output(unused_raw_disk, stdout):
    """An invalid probe output never authorizes a format."""
    with (
        patch("encrypted_device.subprocess.run", return_value=SimpleNamespace(stdout=stdout)),
        pytest.raises(ValueError, match="could not inspect storage signatures"),
    ):
        validate_fresh_encryption_target(str(unused_raw_disk))


def test_fresh_target_rejects_signature_probe_failure(unused_raw_disk):
    """A signature tool error is not proof that the device is empty."""
    with (
        patch("encrypted_device.subprocess.run", side_effect=CalledProcessError(1, ["wipefs"])),
        pytest.raises(ValueError, match="could not inspect storage signatures"),
    ):
        validate_fresh_encryption_target(str(unused_raw_disk))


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


def test_mapper_backed_by_another_disk_is_rejected(mapper_host):
    """Matching UUIDs cannot authorize a mapper backed by a different device."""
    mapper, _ = mapper_host
    (mapper / "slaves/sdb/dev").write_text("8:32", encoding="ascii")
    with pytest.raises(ValueError, match="not backed by the requested device"):
        validate_mapper_block_device(MAPPER_PATH, TARGET, LUKS_UUID)
