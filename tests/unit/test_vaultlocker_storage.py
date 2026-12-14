# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for Vaultlocker-backed OSD storage."""

import json
import os
import stat
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import ops_sunbeam.test_utils as test_utils
import yaml
from ops.model import ActiveStatus, BlockedStatus, WaitingStatus
from ops_sunbeam.guard import BlockedExceptionError
from requests.exceptions import ReadTimeout
from unit import testbase
from vaultlocker_interfaces.encrypted_device import DeviceResult

import charm
from encrypted_device import StableDevice
from microceph_client import DiskAddRejected


def test_encrypted_device_endpoint_is_provided_to_vaultlocker():
    """The MicroCeph principal provides this relation to the Vaultlocker requirer."""
    metadata = yaml.safe_load(Path("metadata.yaml").read_text(encoding="utf-8"))

    assert metadata["provides"]["encrypted-device"] == {
        "interface": "encrypted-device",
        "optional": True,
        "limit": 1,
        "scope": "container",
    }
    assert "encrypted-device" not in metadata["requires"]


class TestVaultlockerStorage(testbase.TestBaseCharm):
    """Tests for encrypted-device reconciliation of attached OSD storage."""

    PATCHES = ["subprocess"]

    def setUp(self):
        super().setUp(charm, self.PATCHES)
        agent = TemporaryDirectory()
        self.addCleanup(agent.cleanup)
        self._test_charm_dir = Path(agent.name) / "charm"
        self._test_charm_dir.mkdir()
        self.snap = Path(agent.name) / "snap"
        (self.snap / "bin").mkdir(parents=True)
        (self.snap / "bin/wipefs").touch()
        (self.snap / "commands").mkdir()
        (self.snap / "commands/osd.start").write_text("retry_pending=true")
        snap = patch("microceph._MICROCEPH_SNAP", self.snap)
        snap.start()
        self.addCleanup(snap.stop)
        self._start_harness()
        disks = patch("storage.microceph.list_disk_cmd", return_value={"ConfiguredDisks": []})
        disks.start()
        self.addCleanup(disks.stop)

    def _start_harness(self):
        """Start a fresh hook context in the same unit-agent filesystem."""
        with open("config.yaml", "r") as config_file:
            config_data = config_file.read()
        with open("metadata.yaml", "r") as metadata_file:
            metadata = metadata_file.read()
        self.harness = test_utils.get_harness(
            testbase._MicroCephCharm,
            container_calls=self.container_calls,
            charm_config=config_data,
            charm_metadata=metadata,
        )
        self.addCleanup(self.harness.cleanup)
        self.harness.framework.charm_dir = self._test_charm_dir
        self.harness.begin()
        self.storage = self.harness.charm.storage
        self.ready_for_service = patch.object(
            self.harness.charm, "ready_for_service", return_value=True
        ).start()
        self.addCleanup(self.ready_for_service.stop)

    def _add_vaultlocker_relation(self) -> int:
        relation_id = self.harness.add_relation("encrypted-device", "vaultlocker")
        self.harness.add_relation_unit(relation_id, "vaultlocker/0")
        return relation_id

    def _add_joined_vaultlocker_relation(self):
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        return relation_id

    def _request_direct_encryption(self, *targets):
        event = MagicMock(params={"device-id": ",".join(targets), "encrypt": True, "wipe": False})
        self.storage._add_osd_action(event)
        return event

    def test_broken_vaultlocker_relation_blocks_managed_storage(self):
        """A removed provider cannot complete or safely replace active requests."""
        relation_id = self._add_vaultlocker_relation()
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": "/dev/disk/by-id/wwn-0x5000c500aabbcc01",
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "requested",
            }
        }

        self.harness.remove_relation(relation_id)

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert (
            status.message == "Vaultlocker relation removed while encrypted OSD storage is managed"
        )

    def test_final_detach_and_disabling_clears_removed_relation_status(self):
        """A resolved Vaultlocker Blocked status cannot survive returning to native storage."""
        relation_id = self._add_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/test-disk", 2048)
        storage_name = self.harness.add_storage("osd-standalone", attach=False)[0]
        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]) as attached,
            patch.object(self.storage, "juju_storage_get", return_value=target.path),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            attached.return_value = [storage_name]
            self.harness.attach_storage(storage_name)
            assert storage_name in self.storage._stored.vaultlocker_devices
            self.harness.remove_relation(relation_id)
            assert isinstance(self.storage.storage_status.status, BlockedStatus)

            self.harness.detach_storage(storage_name)
            attached.return_value = []
            self.harness.update_config({"osd-encryption-provider": "none"})

        assert not self.storage._stored.vaultlocker_devices
        assert isinstance(self.storage.storage_status.status, ActiveStatus)

    def test_disabling_vaultlocker_with_managed_osd_storage_blocks(self):
        """An existing Vaultlocker OSD cannot be silently mixed with native enrollment."""
        self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "phase": "enrolled",
                "luks_uuid": "a1",
            }
        }

        self.harness.update_config({"osd-encryption-provider": "none"})

        status = self.storage.storage_config_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == (
            "Cannot disable vaultlocker OSD encryption while Vaultlocker-managed OSD storage exists"
        )

    def test_native_config_does_not_clear_unrelated_storage_failure(self):
        """Clearing Vaultlocker state must not hide a native storage failure."""
        unrelated = BlockedStatus("Storage detached; provide replacement")
        self.storage.storage_status.set(unrelated)
        self.storage._on_config_changed_osd_devices(MagicMock())
        assert self.storage.storage_status.status == unrelated

    def test_unknown_osd_encryption_provider_blocks(self):
        """A typo must not silently fall back to unencrypted OSD enrollment."""
        self.harness.update_config({"osd-encryption-provider": "vaultlokcer"})

        status = self.storage.storage_config_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Invalid osd-encryption-provider: vaultlokcer"

    def test_osd_devices_is_rejected_before_normalization_in_vaultlocker_mode(self):
        """Vaultlocker mode never invokes the native OSD-device discovery path."""
        self._add_vaultlocker_relation()

        with patch.object(self.storage, "_normalize_storage_config") as normalize:
            self.harness.update_config(
                {
                    "osd-encryption-provider": "vaultlocker",
                    "osd-devices": "eq(@type,'ssd')",
                }
            )

        status = self.storage.storage_config_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "osd-devices is not supported with vaultlocker OSD encryption"
        normalize.assert_not_called()

    def test_correcting_vaultlocker_configuration_clears_config_block(self):
        """A corrected config must not leave a stale storage-config status."""
        self._add_vaultlocker_relation()
        with patch.object(self.storage, "_fetch_filtered_storages", return_value=[]):
            self.harness.update_config(
                {"osd-encryption-provider": "vaultlocker", "osd-devices": 'eq(@type,"nvme")'}
            )
            assert isinstance(self.storage.storage_config_status.status, BlockedStatus)
            self.harness.update_config({"osd-devices": ""})

        assert isinstance(self.storage.storage_config_status.status, ActiveStatus)
        assert isinstance(self.storage.storage_status.status, ActiveStatus)

    def test_device_add_flags_are_rejected_in_vaultlocker_mode(self):
        """Config-driven native-encryption flags cannot be silently ignored."""
        self._add_vaultlocker_relation()

        self.harness.update_config(
            {
                "osd-encryption-provider": "vaultlocker",
                "device-add-flags": "encrypt:osd",
            }
        )

        status = self.storage.storage_config_status.status
        assert isinstance(status, BlockedStatus)
        assert (
            status.message == "device-add-flags is not supported with vaultlocker OSD encryption"
        )

    def test_wal_db_configuration_is_rejected_in_vaultlocker_mode(self):
        """Vaultlocker v0 cannot safely provision MicroCeph WAL or DB devices."""
        self._add_vaultlocker_relation()

        with patch.object(self.storage, "_normalize_storage_config") as normalize:
            self.harness.update_config(
                {
                    "osd-encryption-provider": "vaultlocker",
                    "wal-devices": "eq(@type,'ssd')",
                    "wal-size": "20GiB",
                }
            )

        status = self.storage.storage_config_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "WAL/DB storage is not supported with vaultlocker OSD encryption"
        normalize.assert_not_called()

    def test_add_osd_with_invalid_vaultlocker_config_does_not_publish(self):
        """Do not authorize formatting when the charm would refuse the result."""
        relation_id = self._add_joined_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/test-disk", 2048)
        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
        ):
            self.harness.update_config(
                {"osd-encryption-provider": "vaultlocker", "wal-devices": 'eq(@type,"nvme")'}
            )
            assert isinstance(self.storage.storage_config_status.status, BlockedStatus)
            action = self._request_direct_encryption(target.path)

        data = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert json.loads(data.get("device_requests", "{}")) == {}
        action.fail.assert_called_once_with(
            "WAL/DB storage is not supported with vaultlocker OSD encryption"
        )
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_requests_vaultlocker_encryption(self):
        """An encrypted direct-device action publishes an asynchronous request."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb,/dev/vdc",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }
        stable_devices = [
            StableDevice(path="/dev/disk/by-id/wwn-0x5000c500aabbcc01", rdev=2048),
            StableDevice(path="/dev/disk/by-id/wwn-0x5000c500aabbcc02", rdev=4096),
        ]

        with (
            patch("storage.resolve_stable_block_device", side_effect=stable_devices * 2),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        relation_data = self.harness.get_relation_data(relation_id, self.harness.charm.unit.name)
        assert json.loads(relation_data["device_requests"]) == {
            stable_device.path: {} for stable_device in stable_devices
        }
        event.set_results.assert_called_once_with(
            {
                "result": [
                    {
                        "request-path": stable_devices[0].path,
                        "spec": "/dev/vdb",
                        "status": "pending",
                    },
                    {
                        "request-path": stable_devices[1].path,
                        "spec": "/dev/vdc",
                        "status": "pending",
                    },
                ]
            }
        )
        event.fail.assert_not_called()
        add_osd_cmd.assert_not_called()
        assert isinstance(self.storage.storage_status.status, WaitingStatus)

    def test_add_osd_action_reports_existing_completed_request(self):
        """Retrying an action reports completion rather than another pending request."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            f"{self.storage.vaultlocker_action_prefix}{stable_path}": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "enrolled",
                "mapper_path": "/dev/mapper/crypt-a1b2c3d4",
                "luks_uuid": "a1b2c3d4",
                "source": "add-osd",
            }
        }
        relation = self.harness.model.get_relation("encrypted-device")
        relation.data[self.harness.model.unit]["device_requests"] = json.dumps({stable_path: {}})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }

        with (
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        event.set_results.assert_called_once_with(
            {
                "result": [
                    {
                        "request-path": stable_path,
                        "spec": "/dev/vdb",
                        "status": "enrolled",
                    }
                ]
            }
        )
        event.fail.assert_not_called()
        add_osd_cmd.assert_not_called()

    def test_add_osd_action_rejects_unencrypted_device_in_vaultlocker_mode(self):
        """Vaultlocker mode cannot silently fall back to a raw-device OSD."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": False,
            "encrypt": False,
        }
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"

        with (
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        message = "add-osd requires encrypt=true with vaultlocker OSD encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_rejects_loop_spec_in_vaultlocker_mode(self):
        """Loop devices cannot provide the stable identity required by the relation."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": None,
            "loop-spec": "4G,3",
            "wipe": False,
            "encrypt": True,
        }

        with patch("storage.microceph.add_osd_cmd") as add_osd_cmd:
            self.storage._add_osd_action(event)

        message = "loop-spec is not supported with vaultlocker OSD encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_rejects_wipe_in_vaultlocker_mode(self):
        """Vaultlocker fresh encryption does not expose the native wipe operation."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": True,
            "encrypt": True,
        }
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"

        with (
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        message = "wipe is not supported with vaultlocker OSD encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_requires_device_id_in_vaultlocker_mode(self):
        """A Vaultlocker request needs a concrete block device identity."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": None,
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }

        with patch("storage.microceph.add_osd_cmd") as add_osd_cmd:
            self.storage._add_osd_action(event)

        message = "device-id is required with vaultlocker OSD encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_requires_vaultlocker_relation(self):
        """The asynchronous action cannot proceed without a provider to consume it."""
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }

        with patch("storage.microceph.add_osd_cmd") as add_osd_cmd:
            self.storage._add_osd_action(event)

        message = "Vaultlocker relation is required for vaultlocker OSD encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_reports_unsafe_target(self):
        """A failed local preflight does not leave an asynchronous action request behind."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"

        with (
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch(
                "storage.validate_fresh_encryption_target",
                side_effect=ValueError("device is mounted"),
            ),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        message = "OSD storage is not safe for Vaultlocker encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_rejects_duplicate_device_in_one_batch(self):
        """A direct-device batch cannot publish the same underlying device twice."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb,/dev/vdc",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }
        stable_device = StableDevice(
            path="/dev/disk/by-id/wwn-0x5000c500aabbcc01",
            rdev=2048,
        )

        with (
            patch("storage.resolve_stable_block_device", return_value=stable_device),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        message = "add-osd includes the same block device more than once"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_rolls_back_partial_request_batch(self):
        """One invalid device does not publish another device from the same action."""
        self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb,/dev/vdc",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }
        stable_paths = [
            StableDevice(path="/dev/disk/by-id/wwn-0x5000c500aabbcc01", rdev=2048),
            StableDevice(path="/dev/disk/by-id/wwn-0x5000c500aabbcc02", rdev=4096),
        ]

        with (
            patch("storage.resolve_stable_block_device", side_effect=stable_paths * 2),
            patch(
                "storage.validate_fresh_encryption_target",
                side_effect=[None, ValueError("device is mounted")],
            ),
            patch("storage.microceph.add_osd_cmd") as add_osd_cmd,
        ):
            self.storage._add_osd_action(event)

        message = "OSD storage is not safe for Vaultlocker encryption"
        event.set_results.assert_called_once_with({"message": message})
        event.fail.assert_called_once_with(message)
        add_osd_cmd.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices

    def test_add_osd_action_result_enrolls_returned_mapper(self):
        """A matching result completes an asynchronous add-osd request once."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        with patch.object(self.storage, "_clean_stale_osd_data"):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        mapper_path = "/dev/mapper/crypt-a1b2c3d4"
        event = MagicMock()
        event.params = {
            "device-id": "/dev/vdb",
            "loop-spec": None,
            "wipe": False,
            "encrypt": True,
        }

        with (
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
        ):
            self.storage._add_osd_action(event)

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt") as ensure_dm_crypt,
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
            patch.object(self.storage, "_save_vaultlocker_osd_data"),
        ):
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {
                    "device_results": json.dumps(
                        {
                            stable_path: {
                                "mapper_path": mapper_path,
                                "luks_uuid": "a1b2c3d4",
                            }
                        }
                    )
                },
            )

        ensure_dm_crypt.assert_called_once_with()
        enroll_disks.assert_called_once_with(mapper_path)
        request = next(iter(self.storage._stored.vaultlocker_devices.values()))
        assert request["phase"] == "enrolled"
        assert request["mapper_path"] == mapper_path

    def test_ambiguous_add_does_not_block_a_second_device(self):
        """Keep reconciling healthy results when another published disk add times out."""
        relation_id = self._add_joined_vaultlocker_relation()
        first = StableDevice("/dev/disk/by-id/disk-a", 2048)
        second = StableDevice("/dev/disk/by-id/disk-b", 4096)
        mapper_a, mapper_b = "/dev/mapper/crypt-a", "/dev/mapper/crypt-b"
        disks = {"ConfiguredDisks": []}

        def add_mapper(path):
            if path == mapper_a:
                raise ReadTimeout()
            assert path == mapper_b
            disks["ConfiguredDisks"].append({"path": path, "osd": 0})

        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch(
                "storage.resolve_stable_block_device",
                side_effect={first.path: first, second.path: second}.__getitem__,
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.list_disk_cmd", return_value=disks),
            patch("storage.microceph.enroll_vaultlocker_mapper", side_effect=add_mapper) as add,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self._request_direct_encryption(first.path, second.path).fail.assert_not_called()
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {
                    "device_results": json.dumps(
                        {
                            first.path: {"mapper_path": mapper_a, "luks_uuid": "a1"},
                            second.path: {"mapper_path": mapper_b, "luks_uuid": "b1"},
                        }
                    )
                },
            )
            self.harness.charm.on.update_status.emit()

        assert add.call_args_list == [call(mapper_a), call(mapper_b)]
        requests = self.storage._stored.vaultlocker_devices
        assert requests[f"add-osd:{first.path}"]["phase"] != "enrolled"
        assert requests[f"add-osd:{second.path}"]["phase"] == "enrolled"
        assert self.storage._stored.osd_data[0] == {"disk": f"add-osd:{second.path}"}
        assert isinstance(self.storage.storage_status.status, BlockedStatus)

    def test_stale_mapper_result_does_not_enroll_action_device(self):
        """An open mapper for another disk must not complete a direct-device request."""
        target_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        mapper_path = "/dev/mapper/crypt-test"
        luks_uuid = "b46066d6-92bd-4148-adeb-f1dc40d267bb"
        request = {"request_path": target_path, "rdev": os.makedev(8, 16), "phase": "requested"}
        result = DeviceResult(target_path, mapper_path, luks_uuid)
        host_devices = {
            target_path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 16)),
            mapper_path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(253, 0)),
        }
        host_stat = os.stat

        def stat_device(path, *args, **kwargs):
            if path in host_devices:
                return host_devices[path]
            return host_stat(path, *args, **kwargs)

        with TemporaryDirectory() as directory:
            sysfs = Path(directory)
            mapper = sysfs / "253:0"
            (mapper / "dm").mkdir(parents=True)
            (mapper / "dm/uuid").write_text(
                f"CRYPT-LUKS2-{luks_uuid.replace('-', '')}-crypt-test\n", encoding="ascii"
            )
            slave = mapper / "slaves/sdc"
            slave.mkdir(parents=True)
            (slave / "dev").write_text("8:32\n", encoding="ascii")

            with (
                patch("encrypted_device._SYS_DEV_BLOCK", sysfs),
                patch("encrypted_device.os.stat", side_effect=stat_device),
                patch("storage.microceph.ensure_dm_crypt") as ensure_dm_crypt,
                patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
                patch.object(self.storage, "_save_vaultlocker_osd_data"),
            ):
                with self.assertRaisesRegex(BlockedExceptionError, "requested device"):
                    self.storage._consume_vaultlocker_result(
                        f"add-osd:{target_path}", request, result
                    )

        assert request["phase"] == "requested"
        ensure_dm_crypt.assert_not_called()
        enroll_disks.assert_not_called()

    def _attach_scratch_disk(self):
        """Attach a dedicated blank disk using the real storage and relation events."""
        relation = self._add_vaultlocker_relation()
        storage = self.harness.add_storage("osd-standalone")[0]
        target = StableDevice("/dev/disk/by-id/scratch", 2048)
        attached = self.enterContext(
            patch.object(self.storage, "juju_storage_list", return_value=[])
        )
        self.enterContext(patch.object(self.storage, "juju_storage_get", return_value=target.path))
        self.enterContext(patch("storage.resolve_stable_block_device", return_value=target))
        self.enterContext(patch("storage.validate_fresh_encryption_target"))
        self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
        attached.return_value = [storage]
        self.harness.attach_storage(storage)
        return relation, storage, target

    def test_attachment_requires_external_luks_support(self):
        """An older snap must not leave a format request or a staged record."""
        (self.snap / "bin/wipefs").unlink()
        relation, _, _ = self._attach_scratch_disk()
        data = self.harness.get_relation_data(relation, self.harness.model.unit.name)
        assert not json.loads(data.get("device_requests", "{}"))
        assert not self.storage._stored.vaultlocker_devices
        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert "external LUKS" in status.message

    def test_action_requires_osd_boot_retry(self):
        """Admission alone is insufficient if a late mapper strands the OSD."""
        (self.snap / "commands/osd.start").write_text("sleep infinity")
        relation = self._add_joined_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/scratch", 2048)
        with (
            patch.object(self.storage, "juju_storage_list", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            event = self._request_direct_encryption(target.path)

        data = self.harness.get_relation_data(relation, self.harness.model.unit.name)
        assert not json.loads(data.get("device_requests", "{}"))
        assert not self.storage._stored.vaultlocker_devices
        assert "external LUKS" in event.fail.call_args.args[0]

    def test_detach_with_unreadable_checkpoint_revokes_request_across_retries(self):
        """A damaged journal requires recovery, never another format request."""
        relation, storage, target = self._attach_scratch_disk()
        data = self.harness.get_relation_data(relation, self.harness.model.unit.name)
        assert json.loads(data["device_requests"]) == {target.path: {}}
        with patch("storage.read_checkpoint", side_effect=OSError):
            self.harness.detach_storage(storage)
        assert json.loads(data["device_requests"]) == {}
        assert "checkpoint" in self.storage.storage_status.status.message
        with (
            patch.object(self.storage, "juju_storage_list", return_value=[]),
            patch("storage.microceph.enroll_vaultlocker_mapper") as add,
        ):
            self.harness.update_relation_data(relation, "vaultlocker/0", {"device_results": "{}"})
            self.harness.charm.on.update_status.emit()

        assert json.loads(data["device_requests"]) == {}
        assert self.storage._stored.vaultlocker_devices[storage]["request_path"] == target.path
        assert isinstance(self.storage.storage_status.status, BlockedStatus)
        add.assert_not_called()

    def test_failed_osd_removal_revokes_request_but_keeps_recovery_state(self):
        """A removal failure must not authorize the provider to reuse the disk."""
        relation = self._add_vaultlocker_relation()
        storage = "osd-standalone/0"
        target = "/dev/disk/by-id/scratch"
        self.storage._stored.osd_data = {0: {"disk": storage}}
        self.storage._stored.vaultlocker_devices = {
            storage: {"request_path": target, "relation_id": relation, "phase": "enrolled"}
        }
        data = self.harness.get_relation_data(relation, self.harness.model.unit.name)
        self.harness.update_relation_data(
            relation, self.harness.model.unit.name, {"device_requests": json.dumps({target: {}})}
        )
        event = MagicMock()
        event.storage.full_id = storage
        with (
            patch("storage.utils.is_departing", return_value=False),
            patch(
                "storage.microceph.remove_disk_cmd", side_effect=CalledProcessError(1, "remove")
            ),
        ):
            self.storage._on_storage_detaching(event)

        assert json.loads(data["device_requests"]) == {}
        assert self.storage._stored.osd_data[0]["disk"] == storage
        assert self.storage._stored.vaultlocker_devices[storage]["phase"] == "enrolled"
        assert isinstance(self.storage.storage_status.status, BlockedStatus)

    def test_detaching_pending_storage_withdraws_vaultlocker_request(self):
        """Detaching before a result withdraws the uncompleted request."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "requested",
            },
            "osd-standalone/1": {
                "request_path": f"{stable_path}-unpublished",
                "rdev": 2049,
                "relation_id": relation_id,
                "phase": "requested",
            },
        }
        relation = self.harness.charm.model.get_relation("encrypted-device")
        relation.data[self.harness.charm.unit]["device_requests"] = json.dumps({stable_path: {}})
        event = MagicMock()
        event.storage.full_id = "osd-standalone/0"

        with patch.object(self.storage, "remove_osd") as remove_osd:
            self.storage._on_storage_detaching(event)

        assert "osd-standalone/0" not in self.storage._stored.vaultlocker_devices
        relation_data = self.harness.get_relation_data(relation_id, self.harness.charm.unit.name)
        assert json.loads(relation_data["device_requests"]) == {}
        remove_osd.assert_not_called()

    def test_add_osd_publishes_only_its_new_request_and_previously_published_requests(self):
        """An unrelated action cannot authorize a staged Juju attachment."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        staged = StableDevice("/dev/disk/by-id/staged", 2048)
        action = StableDevice("/dev/disk/by-id/action", 4096)
        published = "/dev/disk/by-id/published"
        relation = self.harness.model.get_relation("encrypted-device")
        event = MagicMock(params={"device-id": action.path, "encrypt": True, "wipe": False})

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=action),
            patch("storage.validate_fresh_encryption_target") as preflight,
            patch("storage.microceph.list_disk_cmd", return_value={"ConfiguredDisks": []}),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            relation.data[self.harness.model.unit]["device_requests"] = json.dumps({published: {}})
            self.storage._stored.vaultlocker_devices = {
                "osd-standalone/0": {
                    "request_path": staged.path,
                    "rdev": staged.rdev,
                    "relation_id": relation_id,
                    "phase": "requested",
                },
                "osd-standalone/1": {
                    "request_path": published,
                    "rdev": 8192,
                    "relation_id": relation_id,
                    "phase": "requested",
                },
            }
            self.storage._add_osd_action(event)

        event.fail.assert_not_called()
        preflight.assert_called_once_with(action.path)
        databag = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert json.loads(databag["device_requests"]) == {action.path: {}, published: {}}

    def test_failed_attachment_batch_does_not_leave_unpublished_requests(self):
        """A blocked second attachment cannot leave a publishable first request behind."""
        relation_id = self._add_vaultlocker_relation()
        devices = [StableDevice(f"/dev/disk/by-id/disk-{i}", 2048 + i) for i in range(2)]

        def check_target(path):
            if path == devices[1].path:
                raise ValueError("device is mounted")

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0", "osd-standalone/1"],
            ),
            patch.object(
                self.storage,
                "juju_storage_get",
                side_effect=lambda storage_id, **_: devices[int(storage_id[-1])].path,
            ),
            patch(
                "storage.resolve_stable_block_device",
                side_effect={d.path: d for d in devices}.__getitem__,
            ),
            patch("storage.validate_fresh_encryption_target", side_effect=check_target),
            patch("storage.microceph.list_disk_cmd", return_value={"ConfiguredDisks": []}),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})

        assert isinstance(self.storage.storage_status.status, BlockedStatus)
        assert not self.storage._stored.vaultlocker_devices
        databag = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert "device_requests" not in databag

    def test_add_osd_rejects_an_already_configured_microceph_device(self):
        """A raw device already registered as an OSD cannot be offered for LUKS formatting."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        disk = StableDevice("/dev/disk/by-id/configured", 2048)
        event = MagicMock(params={"device-id": disk.path, "encrypt": True, "wipe": False})
        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=disk),
            patch("storage.validate_fresh_encryption_target"),
            patch(
                "storage.microceph.list_disk_cmd",
                return_value={"ConfiguredDisks": [{"path": disk.path, "osd": 0}]},
            ),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.storage._add_osd_action(event)

        event.fail.assert_called_once_with("OSD storage is already configured in MicroCeph")
        assert not self.storage._stored.vaultlocker_devices
        databag = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert json.loads(databag["device_requests"]) == {}

    def test_add_osd_rejects_changed_device_at_publication(self):
        """A by-id path changing after staging must not authorize the replacement device."""
        relation_id = self._add_vaultlocker_relation()
        test_utils.add_complete_peer_relation(self.harness)
        self.harness.charm.peers.interface.state.joined = True
        path = "/dev/disk/by-id/test-disk"
        event = MagicMock(params={"device-id": path, "encrypt": True, "wipe": False})
        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch(
                "storage.resolve_stable_block_device",
                side_effect=[StableDevice(path, 2048), StableDevice(path, 4096)],
            ),
            patch("storage.validate_fresh_encryption_target") as preflight,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.storage._add_osd_action(event)

        event.fail.assert_called_once()
        assert "changed" in event.fail.call_args.args[0]
        preflight.assert_not_called()
        assert not self.storage._stored.vaultlocker_devices
        data = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert json.loads(data["device_requests"]) == {}

    def test_detach_does_not_publish_old_requests_on_replacement_relation(self):
        """Detaching a disk never transfers other old requests to a new provider."""
        old_relation_id = self._add_vaultlocker_relation()
        self.harness.remove_relation(old_relation_id)
        new_relation_id = self.harness.add_relation("encrypted-device", "replacement")
        self.harness.add_relation_unit(new_relation_id, "replacement/0")
        storage_name = "osd-standalone/0"
        other_storage = "osd-standalone/1"
        self.storage._stored.vaultlocker_devices = {
            key: {
                "request_path": f"/dev/disk/by-id/disk-{index}",
                "rdev": 2048 + index,
                "relation_id": old_relation_id,
                "phase": "requested",
            }
            for index, key in enumerate((storage_name, other_storage))
        }
        event = MagicMock()
        event.storage.full_id = storage_name

        self.storage._on_storage_detaching(event)

        assert set(self.storage._stored.vaultlocker_devices) == {other_storage}
        relation_data = self.harness.get_relation_data(
            new_relation_id, self.harness.charm.unit.name
        )
        assert "device_requests" not in relation_data

    def test_detaching_incomplete_enrollment_withdraws_vaultlocker_request(self):
        """A storage detach stops a request even after mapper enrollment started."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "enrolling",
                "mapper_path": "/dev/mapper/crypt-a1",
                "luks_uuid": "a1",
            }
        }
        relation = self.harness.charm.model.get_relation("encrypted-device")
        relation.data[self.harness.charm.unit]["device_requests"] = json.dumps({stable_path: {}})
        event = MagicMock()
        event.storage.full_id = "osd-standalone/0"

        with (
            patch.object(self.storage, "_get_vaultlocker_mapper_osd_id", return_value=None),
            patch.object(self.storage, "remove_osd") as remove_osd,
        ):
            self.storage._on_storage_detaching(event)

        assert "osd-standalone/0" not in self.storage._stored.vaultlocker_devices
        relation_data = self.harness.get_relation_data(relation_id, self.harness.charm.unit.name)
        assert json.loads(relation_data["device_requests"]) == {}
        remove_osd.assert_not_called()

    def test_detaching_unmapped_completed_osd_recovers_its_osd_number(self):
        """A crash before local state save cannot strand a mapper-backed OSD."""
        storage_name = "osd-standalone/0"
        self.storage._stored.vaultlocker_devices = {
            storage_name: {
                "request_path": "/dev/disk/by-id/wwn-0x5000c500aabbcc01",
                "rdev": 2048,
                "phase": "enrolled",
                "mapper_path": "/dev/mapper/crypt-a1",
                "luks_uuid": "a1",
            }
        }
        event = MagicMock()
        event.storage.full_id = storage_name

        with (
            patch("storage.utils.is_departing", return_value=False),
            patch.object(self.storage, "_get_vaultlocker_mapper_osd_id", return_value=5),
            patch.object(self.storage, "remove_osd") as remove_osd,
        ):
            self.storage._on_storage_detaching(event)

        remove_osd.assert_called_once_with(5)
        assert storage_name not in self.storage._stored.vaultlocker_devices

    def test_force_detach_withdraws_completed_vaultlocker_request(self):
        """Forced OSD removal cannot leave a stale Vaultlocker request behind."""
        storage_name = "osd-standalone/0"
        self.storage._stored.osd_data = {5: {"disk": storage_name}}
        self.storage._stored.vaultlocker_devices = {
            storage_name: {
                "request_path": "/dev/disk/by-id/wwn-0x5000c500aabbcc01",
                "rdev": 2048,
                "phase": "enrolled",
                "luks_uuid": "a1",
            }
        }
        event = MagicMock()
        event.storage.full_id = storage_name
        safety_error = CalledProcessError(
            returncode=1,
            cmd=["microceph", "disk", "remove"],
            stderr="need at least 3 OSDs",
        )

        with (
            patch("storage.utils.is_departing", return_value=False),
            patch.object(self.storage, "remove_osd", side_effect=[safety_error, None]),
        ):
            self.storage._on_storage_detaching(event)

        assert storage_name not in self.storage._stored.vaultlocker_devices

    def test_attached_storage_publishes_fresh_vaultlocker_request(self):
        """Vaultlocker mode publishes an empty request and waits for its result."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.storage._on_osd_standalone_attached(MagicMock())

        relation_data = self.harness.get_relation_data(relation_id, self.harness.charm.unit.name)
        assert json.loads(relation_data["device_requests"]) == {stable_path: {}}
        enroll_disks.assert_not_called()
        assert isinstance(self.storage.storage_status.status, WaitingStatus)

    def test_vaultlocker_reconciliation_respects_storage_role(self):
        """Eligibility gates publication and async completion, not just entry points."""
        relation_id = self._add_vaultlocker_relation()
        storage_name = "osd-standalone/0"
        target = StableDevice(path="/dev/disk/by-id/osd", rdev=2048)
        mapper_path = "/dev/mapper/crypt-test"
        result_data = json.dumps({target.path: {"mapper_path": mapper_path, "luks_uuid": "a1"}})

        with (
            patch.object(
                self.harness.charm, "is_unit_storage_eligible", return_value=False
            ) as eligible,
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[storage_name]),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll,
            patch.object(self.storage, "_save_vaultlocker_osd_data"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            databag = self.harness.get_relation_data(relation_id, self.harness.charm.unit.name)
            assert "device_requests" not in databag
            assert not self.storage._stored.vaultlocker_devices

            eligible.return_value = True
            self.storage._on_config_changed_osd_devices(MagicMock())
            assert self.storage._stored.vaultlocker_devices[storage_name]["phase"] == "requested"

            eligible.return_value = False
            self.harness.update_relation_data(
                relation_id, "vaultlocker/0", {"device_results": result_data}
            )
            enroll.assert_not_called()
            assert self.storage._stored.vaultlocker_devices[storage_name]["phase"] == "requested"

            eligible.return_value = True
            self.storage._on_config_changed_osd_devices(MagicMock())

        enroll.assert_called_once_with(mapper_path)
        assert self.storage._stored.vaultlocker_devices[storage_name]["phase"] == "enrolled"

    def test_matching_vaultlocker_result_enrolls_returned_mapper(self):
        """Enrollment waits for a published request and uses the returned mapper."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        mapper_path = "/dev/mapper/crypt-a1b2c3d4"
        self.harness.update_relation_data(
            relation_id,
            "vaultlocker/0",
            {
                "device_results": json.dumps(
                    {stable_path: {"mapper_path": "/dev/mapper/stale", "luks_uuid": "stale"}}
                )
            },
        )

        phase_when_dm_crypt_is_prepared = []

        def record_dm_crypt_phase():
            phase_when_dm_crypt_is_prepared.append(
                self.storage._stored.vaultlocker_devices["osd-standalone/0"]["phase"]
            )

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch(
                "storage.microceph.ensure_dm_crypt",
                side_effect=record_dm_crypt_phase,
            ) as ensure_dm_crypt,
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
            patch.object(self.storage, "_save_vaultlocker_osd_data") as save_osd_data,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            enroll_disks.assert_not_called()
            data = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
            assert json.loads(data["device_requests"]) == {stable_path: {}}
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {
                    "device_results": json.dumps(
                        {stable_path: {"mapper_path": mapper_path, "luks_uuid": "a1b2c3d4"}}
                    )
                },
            )

        ensure_dm_crypt.assert_called_once_with()
        assert phase_when_dm_crypt_is_prepared == ["requested"]
        enroll_disks.assert_called_once_with(mapper_path)
        save_osd_data.assert_called_once_with("osd-standalone/0", mapper_path)
        request = self.storage._stored.vaultlocker_devices["osd-standalone/0"]
        assert request["phase"] == "enrolled"
        assert request["relation_id"] == relation_id
        assert request["mapper_path"] == mapper_path
        assert request["luks_uuid"] == "a1b2c3d4"

    def test_changed_completed_vaultlocker_result_blocks(self):
        """A completed request is immutable and cannot be remapped by the provider."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "enrolled",
                "mapper_path": "/dev/mapper/crypt-a1",
                "luks_uuid": "a1",
            }
        }
        self.storage._stored.osd_data = {5: {"disk": "osd-standalone/0"}}
        self.harness.update_relation_data(
            relation_id,
            self.harness.model.unit.name,
            {"device_requests": json.dumps({stable_path: {}})},
        )
        self.harness.update_relation_data(
            relation_id,
            "vaultlocker/0",
            {
                "device_results": json.dumps(
                    {
                        stable_path: {
                            "mapper_path": "/dev/mapper/crypt-b2",
                            "luks_uuid": "b2",
                        }
                    }
                )
            },
        )

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_mapper_block_device"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Vaultlocker changed a completed device result"

    def _restart_after_interrupted_add(self, *, daemon_replied):
        """Recreate the harness from committed state after an interrupted add hook."""
        relation_id = self._add_joined_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/test-disk", 2048)
        mapper = "/dev/mapper/crypt-test"
        request_key = f"add-osd:{target.path}"
        config = {"osd-encryption-provider": "vaultlocker"}
        result = {
            "device_results": json.dumps({target.path: {"mapper_path": mapper, "luks_uuid": "a1"}})
        }
        disks = {"ConfiguredDisks": []}
        already_submitted = False

        def add_mapper(path):
            nonlocal already_submitted
            if already_submitted:
                raise DiskAddRejected("device already has a pending or configured add")
            already_submitted = True
            if not daemon_replied:
                raise SystemExit("hook terminated before the daemon replied")
            disks["ConfiguredDisks"].append({"path": path, "osd": 0})

        with (
            patch("storage.StorageHandler._fetch_filtered_storages", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.list_disk_cmd", return_value=disks),
            patch("storage.microceph.enroll_vaultlocker_mapper", side_effect=add_mapper) as add,
        ):
            self.harness.update_config(config)
            self._request_direct_encryption(target.path).fail.assert_not_called()
            published = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
            self.harness.framework.commit()
            handle = self.storage._stored._data.handle.path
            with (
                patch.object(self.storage, "_save_vaultlocker_osd_data", side_effect=SystemExit),
                self.assertRaises(SystemExit),
            ):
                self.harness.update_relation_data(relation_id, "vaultlocker/0", result)
            snapshot = self.harness.framework._storage.load_snapshot(handle)
            assert snapshot["vaultlocker_devices"][request_key]["phase"] == "requested"

            self._start_harness()
            with self.harness.hooks_disabled():
                assert self._add_joined_vaultlocker_relation() == relation_id
                self.harness.update_config(config)
                self.harness.update_relation_data(
                    relation_id, self.harness.model.unit.name, published
                )
                self.harness.update_relation_data(relation_id, "vaultlocker/0", result)
                self.storage._stored.vaultlocker_devices = snapshot["vaultlocker_devices"]
            self.harness.charm.on.update_status.emit()
            self.harness.charm.on.update_status.emit()

        add.assert_called_once_with(mapper)
        return self.storage._stored.vaultlocker_devices[request_key]

    def test_interrupted_add_without_daemon_reply_is_not_submitted_again(self):
        """Without definitive success, a restarted hook must not replay the add."""
        request = self._restart_after_interrupted_add(daemon_replied=False)
        assert request["phase"] != "enrolled"
        assert not self.storage._stored.osd_data
        assert isinstance(self.storage.storage_status.status, BlockedStatus)

    def test_interrupted_hook_after_success_recovers_osd_without_submitting_again(self):
        """Recover a confirmed add even if Juju has not committed the hook state."""
        request = self._restart_after_interrupted_add(daemon_replied=True)
        assert request["phase"] == "enrolled"
        assert self.storage._stored.osd_data[0] == {"disk": "add-osd:/dev/disk/by-id/test-disk"}
        assert isinstance(self.storage.storage_status.status, ActiveStatus)

    def test_detach_recovers_confirmed_add_from_an_interrupted_hook(self):
        """Detach must find the OSD even when Juju still has the pre-add request state."""
        relation_id = self._add_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/test-disk", 2048)
        mapper = "/dev/mapper/crypt-test"
        name = self.harness.add_storage("osd-standalone", attach=False)[0]
        result = {
            "device_results": json.dumps({target.path: {"mapper_path": mapper, "luks_uuid": "a1"}})
        }
        disks = {"ConfiguredDisks": []}

        def add_mapper(path):
            disks["ConfiguredDisks"].append({"path": path, "osd": 0})

        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]) as attached,
            patch.object(self.storage, "juju_storage_get", return_value=target.path),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.list_disk_cmd", return_value=disks),
            patch("storage.microceph.enroll_vaultlocker_mapper", side_effect=add_mapper),
            patch("storage.utils.is_departing", return_value=False),
            patch.object(self.storage, "remove_osd") as remove_osd,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            attached.return_value = [name]
            self.harness.attach_storage(name)
            before = dict(self.storage._stored.vaultlocker_devices[name])
            with (
                patch.object(self.storage, "_save_vaultlocker_osd_data", side_effect=SystemExit),
                self.assertRaises(SystemExit),
            ):
                self.harness.update_relation_data(relation_id, "vaultlocker/0", result)
            self.storage._stored.vaultlocker_devices[name] = before
            self.harness.detach_storage(name)

        remove_osd.assert_called_once_with(0)
        assert name not in self.storage._stored.vaultlocker_devices
        databag = self.harness.get_relation_data(relation_id, self.harness.model.unit.name)
        assert json.loads(databag["device_requests"]) == {}

    def test_disk_add_does_not_start_without_a_durable_checkpoint(self):
        """If the unit cannot record disk-add intent, do not submit a mutation."""
        relation_id = self._add_joined_vaultlocker_relation()
        target = StableDevice("/dev/disk/by-id/test-disk", 2048)
        result = {
            "device_results": json.dumps(
                {target.path: {"mapper_path": "/dev/mapper/crypt-test", "luks_uuid": "a1"}}
            )
        }
        with (
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.resolve_stable_block_device", return_value=target),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as add,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self._request_direct_encryption(target.path).fail.assert_not_called()
            # The persistent unit directory must exist before an add can be recorded.
            self.harness.framework.charm_dir = self._test_charm_dir / "missing" / "charm"
            self.harness.update_relation_data(relation_id, "vaultlocker/0", result)

        add.assert_not_called()
        assert (
            self.storage._stored.vaultlocker_devices[f"add-osd:{target.path}"]["phase"]
            == "requested"
        )
        assert isinstance(self.storage.storage_status.status, BlockedStatus)
        assert "checkpoint" in self.storage.storage_status.status.message

    def test_confirmed_vaultlocker_disk_add_failure_can_retry(self):
        """Only an explicit rejection lets an absent OSD be enrolled on a later hook."""
        target = "/dev/disk/by-id/disk"
        mapper = "/dev/mapper/crypt-test"
        name = f"add-osd:{target}"
        request = {"request_path": target, "rdev": 2048, "phase": "requested"}
        result = DeviceResult(target, mapper, "a1")
        session = MagicMock()
        response = session.request.return_value
        response.json.side_effect = [
            {"type": "sync", "metadata": {"report": [{"path": mapper, "report": "Failure"}]}},
            {"type": "sync", "metadata": {"report": [{"path": mapper, "report": "Success"}]}},
        ]

        with (
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("microceph._is_block_device_enrollable", return_value=True),
            patch("microceph_client.Session", return_value=session),
            patch("storage.microceph.enroll_disks_as_osds") as native_enroll,
            patch(
                "storage.microceph.list_disk_cmd",
                side_effect=[
                    {"ConfiguredDisks": [{"path": mapper, "osd": 0}]},
                    {"ConfiguredDisks": []},
                    {"ConfiguredDisks": [{"path": mapper, "osd": 0}]},
                ],
            ),
        ):
            with self.assertRaisesRegex(BlockedExceptionError, "rejected"):
                self.storage._consume_vaultlocker_result(name, request, result)
            assert request["phase"] == "enrollment-rejected"
            with self.assertRaisesRegex(BlockedExceptionError, "disk record remains"):
                self.storage._consume_vaultlocker_result(name, request, result)
            assert request["phase"] == "enrollment-rejected"
            assert not self.storage._stored.osd_data

            self.storage._consume_vaultlocker_result(name, request, result)

        assert request["phase"] == "enrolled"
        assert self.storage._stored.osd_data[0] == {"disk": name}
        assert session.request.call_count == 2
        native_enroll.assert_not_called()
        assert session.request.call_args.kwargs["method"] == "post"
        assert session.request.call_args.kwargs["url"].endswith("/1.0/disks")
        assert session.request.call_args.kwargs["json"] == {
            "path": [mapper],
            "encrypt": False,
            "wipe": False,
        }

    def test_vaultlocker_disk_add_timeout_does_not_adopt_provisional_record(self):
        """An unknown add must not retry or trust a disk row that may be rolled back."""
        target = "/dev/disk/by-id/disk"
        mapper = "/dev/mapper/crypt-test"
        name = f"add-osd:{target}"
        request = {"request_path": target, "rdev": 2048, "phase": "requested"}
        result = DeviceResult(target, mapper, "a1")
        session = MagicMock()
        session.request.side_effect = ReadTimeout()

        with (
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("microceph._is_block_device_enrollable", return_value=True),
            patch("microceph_client.Session", return_value=session),
            patch(
                "storage.microceph.list_disk_cmd", return_value={"ConfiguredDisks": []}
            ) as disks,
        ):
            for _ in range(2):
                with self.assertRaisesRegex(BlockedExceptionError, "outcome is unknown"):
                    self.storage._consume_vaultlocker_result(name, request, result)
            disks.return_value = {"ConfiguredDisks": [{"path": mapper, "osd": 5}]}
            with self.assertRaisesRegex(BlockedExceptionError, "outcome is unknown"):
                self.storage._consume_vaultlocker_result(name, request, result)
            disks.return_value = {"ConfiguredDisks": []}
            with self.assertRaisesRegex(BlockedExceptionError, "outcome is unknown"):
                self.storage._consume_vaultlocker_result(name, request, result)

        assert request["phase"] == "enrolling"
        session.request.assert_called_once()
        assert not self.storage._stored.osd_data

    def test_vaultlocker_confirmed_success_can_recover_unreadable_osd_listing(self):
        """A successful add is durable even if the lookup fails before saving the OSD ID."""
        target = "/dev/disk/by-id/disk"
        mapper = "/dev/mapper/crypt-test"
        name = f"add-osd:{target}"
        request = {"request_path": target, "rdev": 2048, "phase": "requested"}
        result = DeviceResult(target, mapper, "a1")
        with (
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as add,
            patch(
                "storage.microceph.list_disk_cmd",
                side_effect=[
                    CalledProcessError(1, ["microceph", "disk", "list"]),
                    {"ConfiguredDisks": [{"path": mapper, "osd": 5}]},
                ],
            ),
        ):
            with self.assertRaises(CalledProcessError):
                self.storage._consume_vaultlocker_result(name, request, result)
            assert request["phase"] == "add-succeeded"
            self.storage._consume_vaultlocker_result(name, request, result)

        add.assert_called_once_with(mapper)
        assert request["phase"] == "enrolled"
        assert self.storage._stored.osd_data[5] == {"disk": name}

    def test_unsafe_fresh_target_blocks_vaultlocker_request(self):
        """Verify that the charm rejects unsafe local storage before publishing a request."""
        self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch(
                "storage.validate_fresh_encryption_target",
                side_effect=ValueError("device is mounted"),
            ),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "OSD storage is not safe for Vaultlocker encryption"
        assert not self.storage._stored.vaultlocker_devices

    def test_missing_stable_device_identity_blocks_vaultlocker_request(self):
        """Reject a Juju attachment that cannot be safely named in relation data."""
        self._add_vaultlocker_relation()

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                side_effect=ValueError("no stable by-id path"),
            ),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "OSD storage does not have a stable /dev/disk/by-id identity"
        assert not self.storage._stored.vaultlocker_devices

    def test_duplicate_vaultlocker_device_request_blocks(self):
        """Reject a second Juju storage attachment that resolves to the same device."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "requested",
            }
        }

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/1"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdc"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(
                    path="/dev/disk/by-id/wwn-0x5000c500aabbcc02",
                    rdev=2048,
                ),
            ),
            patch("storage.validate_fresh_encryption_target"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "The same block device is already requested through Vaultlocker"

    def test_changed_vaultlocker_relation_blocks_managed_storage(self):
        """Returning to the same app must not transfer pending or ambiguous requests."""
        original = self._add_joined_vaultlocker_relation()
        first = StableDevice("/dev/disk/by-id/pending", 2048)
        second = StableDevice("/dev/disk/by-id/unknown", 2049)
        result = json.dumps(
            {second.path: {"mapper_path": "/dev/mapper/crypt-test", "luks_uuid": "a1"}}
        )
        with (
            patch.object(self.storage, "juju_storage_list", return_value=[]),
            patch(
                "storage.resolve_stable_block_device",
                side_effect={first.path: first, second.path: second}.__getitem__,
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.validate_mapper_block_device"),
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.enroll_vaultlocker_mapper", side_effect=ReadTimeout) as add,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self._request_direct_encryption(first.path, second.path).fail.assert_not_called()
            self.harness.update_relation_data(
                original, "vaultlocker/0", {"device_results": result}
            )
            self.harness.remove_relation(original)
            replacement = self._add_vaultlocker_relation()
            self.harness.update_relation_data(
                replacement, "vaultlocker/0", {"device_results": result}
            )
            self.harness.charm.on.update_status.emit()
            retry = self._request_direct_encryption(first.path)

        data = self.harness.get_relation_data(replacement, self.harness.model.unit.name)
        assert not json.loads(data.get("device_requests", "{}"))
        add.assert_called_once_with("/dev/mapper/crypt-test")
        requests = self.storage._stored.vaultlocker_devices
        assert requests[f"add-osd:{first.path}"]["phase"] == "requested"
        assert requests[f"add-osd:{second.path}"]["phase"] == "enrolling"
        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Vaultlocker relation changed while OSD storage is managed"
        retry.fail.assert_called_once_with(status.message)

    def test_changed_attachment_identity_blocks_pending_vaultlocker_request(self):
        """A stable symlink that now resolves to another disk is never reused."""
        relation, _, target = self._attach_scratch_disk()
        data = self.harness.get_relation_data(relation, self.harness.model.unit.name)
        assert json.loads(data["device_requests"]) == {target.path: {}}
        replacement = StableDevice(target.path, 4096)
        with patch("storage.resolve_stable_block_device", return_value=replacement):
            self.harness.charm.on.update_status.emit()
        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Juju storage attachment changed during Vaultlocker provisioning"
        assert json.loads(data["device_requests"]) == {}

        self.harness.charm.on.update_status.emit()
        assert json.loads(data["device_requests"]) == {}
        assert isinstance(self.storage.storage_status.status, BlockedStatus)

    def test_completed_result_remains_persisted_when_provider_data_is_temporarily_empty(self):
        """A later empty result map does not repeat or forget completed enrollment."""
        relation_id = self._add_vaultlocker_relation()
        storage_name = "osd-standalone/0"
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        request = {
            "request_path": stable_path,
            "rdev": 2048,
            "relation_id": relation_id,
            "phase": "enrolled",
            "mapper_path": "/dev/mapper/crypt-a1b2c3d4",
            "luks_uuid": "a1b2c3d4",
        }
        self.storage._stored.vaultlocker_devices = {storage_name: request}
        self.storage._stored.osd_data = {5: {"disk": storage_name}}
        unit = self.harness.model.unit.name
        with self.harness.hooks_disabled():
            self.harness.update_relation_data(
                relation_id, unit, {"device_requests": json.dumps({stable_path: {}})}
            )
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {
                    "device_results": json.dumps(
                        {
                            stable_path: {
                                "mapper_path": request["mapper_path"],
                                "luks_uuid": request["luks_uuid"],
                            }
                        }
                    )
                },
            )

        with (
            patch(
                "storage.microceph.list_disk_cmd",
                return_value={"ConfiguredDisks": [{"path": request["mapper_path"], "osd": 5}]},
            ),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[storage_name]),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {"device_results": "{}"},
            )

        assert self.storage._stored.vaultlocker_devices[storage_name] == request
        assert self.storage._stored.osd_data == {5: {"disk": storage_name}}
        data = self.harness.get_relation_data(relation_id, unit)
        assert json.loads(data["device_requests"]) == {stable_path: {}}
        assert isinstance(self.storage.storage_status.status, ActiveStatus)
        enroll_disks.assert_not_called()

    def test_unavailable_mapper_is_retried_on_update_status(self):
        """Unlocking a mapper locally is enough to resume without a new relation value."""
        relation_id = self._add_vaultlocker_relation()
        storage_name = "osd-standalone/0"
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        mapper_path = "/dev/mapper/crypt-a1b2c3d4"
        result_data = json.dumps(
            {
                stable_path: {
                    "mapper_path": mapper_path,
                    "luks_uuid": "a1b2c3d4",
                }
            }
        )

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[storage_name]),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch(
                "storage.validate_mapper_block_device",
                side_effect=[ValueError("mapper is not ready"), None],
            ) as validate_mapper,
            patch("storage.microceph.ensure_dm_crypt"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
            patch.object(self.storage, "_save_vaultlocker_osd_data"),
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {"device_results": result_data},
            )
            assert self.storage._stored.vaultlocker_devices[storage_name]["phase"] == "requested"
            assert isinstance(self.storage.storage_status.status, BlockedStatus)
            enroll_disks.assert_not_called()

            with patch.object(self.harness.charm, "is_unit_storage_eligible", return_value=False):
                self.harness.charm.on.update_status.emit()
                validate_mapper.assert_called_once()
                enroll_disks.assert_not_called()

            self.harness.charm.on.update_status.emit()
            # Once complete, subsequent status ticks should do no storage work.
            self.harness.charm.on.update_status.emit()

        assert validate_mapper.call_count == 2
        enroll_disks.assert_called_once_with(mapper_path)
        assert self.storage._stored.vaultlocker_devices[storage_name]["phase"] == "enrolled"

    def test_unsupported_vaultlocker_result_field_is_rejected(self):
        """The shared contract rejects provider fields unknown to this version."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.storage._stored.vaultlocker_devices = {
            "osd-standalone/0": {
                "request_path": stable_path,
                "rdev": 2048,
                "relation_id": relation_id,
                "phase": "requested",
            }
        }

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(self.storage, "_fetch_filtered_storages", return_value=[]),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.harness.update_relation_data(
                relation_id,
                "vaultlocker/0",
                {
                    "device_results": json.dumps(
                        {
                            stable_path: {
                                "mapper_path": "/dev/mapper/crypt-a1b2c3d4",
                                "luks_uuid": "a1b2c3d4",
                                "status": "ready",
                            }
                        }
                    )
                },
            )

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Invalid Vaultlocker device result"
        enroll_disks.assert_not_called()

    def test_invalid_vaultlocker_result_blocks_without_enrolling_osd(self):
        """Verify that the charm does not consume an incomplete Vaultlocker result."""
        relation_id = self._add_vaultlocker_relation()
        stable_path = "/dev/disk/by-id/wwn-0x5000c500aabbcc01"
        self.harness.update_relation_data(
            relation_id,
            "vaultlocker/0",
            {"device_results": json.dumps({stable_path: {"luks_uuid": "a1b2c3d4"}})},
        )

        with (
            patch.object(self.storage, "_clean_stale_osd_data"),
            patch.object(
                self.storage,
                "_fetch_filtered_storages",
                return_value=["osd-standalone/0"],
            ),
            patch.object(self.storage, "juju_storage_get", return_value="/dev/vdb"),
            patch(
                "storage.resolve_stable_block_device",
                return_value=StableDevice(path=stable_path, rdev=2048),
            ),
            patch("storage.validate_fresh_encryption_target"),
            patch("storage.microceph.enroll_vaultlocker_mapper") as enroll_disks,
        ):
            self.harness.update_config({"osd-encryption-provider": "vaultlocker"})
            self.storage._on_osd_standalone_attached(MagicMock())

        status = self.storage.storage_status.status
        assert isinstance(status, BlockedStatus)
        assert status.message == "Invalid Vaultlocker device result"
        enroll_disks.assert_not_called()
