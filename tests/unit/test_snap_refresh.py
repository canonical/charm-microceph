# Copyright 2026 Canonical Ltd.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

"""Tests for the same-channel rollout trigger."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import ops_sunbeam.test_utils as test_utils
import pytest
from charms.operator_libs_linux.v2 import snap
from ops.model import BlockedStatus, MaintenanceStatus, WaitingStatus
from ops.testing import ActionFailed
from unit import testbase

import charm
from ceph import CephHealth


class TestSnapRefresh(testbase.TestBaseCharm):
    def setUp(self):
        super().setUp(charm, [])
        self.harness = test_utils.get_harness(
            testbase._MicroCephCharm,
            container_calls=self.container_calls,
            charm_config=Path("config.yaml").read_text(),
            charm_metadata=Path("metadata.yaml").read_text(),
            charm_actions=Path("actions.yaml").read_text(),
        )
        self.addCleanup(self.harness.cleanup)
        self.harness.begin()
        self.unit_charm = self.harness.charm
        with self.harness.hooks_disabled():
            self.harness.set_leader()
            self.relation = self.harness.add_relation("peers", self.unit_charm.app.name)
            self.harness.update_config({"snap-channel": "squid/stable"})
            self.unit_charm.channel = "squid/stable"
            self.unit_charm.peers.set_leader_ready()
        self.peers = self.unit_charm.cluster_upgrades.peer_int
        self.installed = self.enterContext(patch("cluster.snap.SnapCache"))
        self.microceph = self.installed.return_value.__getitem__.return_value
        self.microceph.revision = "2136"
        self.store = self.enterContext(patch("cluster.microceph.get_snap_info"))
        self.store.return_value = {"channels": {"squid/stable": {"revision": "2136"}}}
        self.health = self.enterContext(patch("cluster.CephStatus"))
        self.health.return_value.ceph_health.return_value = (CephHealth.Ok, "")
        self.enterContext(
            patch("cluster.subprocess.run", side_effect=subprocess.CalledProcessError(1, "pgrep"))
        )
        self.enterContext(patch("cluster.tenacity.nap.time.sleep"))

    def test_action_refreshes_leader_then_queues_peers_on_the_unchanged_channel(self):
        with self.harness.hooks_disabled():
            self.harness.add_relation_unit(self.relation, "microceph/2")
            self.harness.add_relation_unit(self.relation, "microceph/1")

        # Even if snapd finds nothing to refresh on the leader, peers still get their turn.
        self.harness.run_action("cluster-snap-refresh")

        self.microceph.ensure.assert_called_once_with(
            snap.SnapState.Present, channel="squid/stable"
        )
        self.store.assert_not_called()
        plan = self.peers.get_upgrade_info()
        self.assertTrue(plan["retry-token"])
        self.assertEqual(plan["nodes"], ["microceph/1", "microceph/2"])
        self.assertEqual(plan["channel"], "squid/stable")
        self.assertNotIn("revision", plan)

    def test_single_unit_refresh_does_not_publish_an_empty_plan(self):
        self.harness.run_action("cluster-snap-refresh")

        self.microceph.ensure.assert_called_once()
        self.assertIsNone(self.peers.get_app_data("upgrade-info"))

    def test_nonleader_cannot_start_refresh(self):
        with self.harness.hooks_disabled():
            self.harness.set_leader(False)
        with pytest.raises(ActionFailed, match="leader unit"):
            self.harness.run_action("cluster-snap-refresh")
        self.microceph.ensure.assert_not_called()

    def test_unhealthy_cluster_cannot_start_refresh(self):
        self.health.return_value.ceph_health.return_value = (CephHealth.Warn, "degraded")
        with patch("cluster.UPGRADE_PREFLIGHT_TIMEOUT", 1, create=True):
            with pytest.raises(ActionFailed, match="before.*HEALTH_WARN"):
                self.harness.run_action("cluster-snap-refresh")
        self.microceph.ensure.assert_not_called()
        self.assertIsInstance(self.unit_charm.unit.status, BlockedStatus)

    def test_action_does_not_replace_a_pending_rollout(self):
        self.peers.set_upgrade_info("pending", "squid/stable", ["microceph/1"])
        plan = self.peers.get_upgrade_info()

        with pytest.raises(ActionFailed, match="upgrade is already pending"):
            self.harness.run_action("cluster-snap-refresh")
        self.microceph.ensure.assert_not_called()
        self.assertEqual(self.peers.get_upgrade_info(), plan)

    def test_action_refuses_to_run_with_a_pending_channel_change(self):
        with self.harness.hooks_disabled():
            self.harness.update_config({"snap-channel": "tentacle/stable"})

        with pytest.raises(ActionFailed, match="upgrade is already pending"):
            self.harness.run_action("cluster-snap-refresh")
        self.microceph.ensure.assert_not_called()

    def test_leader_refresh_failure_does_not_queue_peers(self):
        with self.harness.hooks_disabled():
            self.harness.add_relation_unit(self.relation, "microceph/1")
        self.microceph.ensure.side_effect = snap.SnapError("refresh failed")

        with pytest.raises(ActionFailed, match="refresh failed"):
            self.harness.run_action("cluster-snap-refresh")
        self.assertFalse(self.peers.get_upgrade_info())

    def _peer_plan(self):
        with self.harness.hooks_disabled():
            self.harness.set_leader(False)
        return {
            "nonce": "refresh",
            "retry-token": "first",
            "channel": "squid/stable",
            "nodes": ["microceph/0", "microceph/2"],
        }

    def _publish(self, plan, **extra):
        self.harness.update_relation_data(
            self.relation, self.unit_charm.app.name, {"upgrade-info": json.dumps(plan), **extra}
        )

    def _ack(self):
        return self.harness.get_relation_data(self.relation, self.unit_charm.unit.name).get(
            "upgrade-done"
        )

    def test_peer_waits_for_transient_warn_before_refreshing(self):
        plan = self._peer_plan()
        health = self.health.return_value.ceph_health

        def recovering(**kwargs):
            if health.call_count == 1:
                self.microceph.ensure.assert_not_called()
                return CephHealth.Warn, "OSD restarting"
            if health.call_count == 2:
                self.microceph.ensure.assert_not_called()
                self.assertIsInstance(self.unit_charm.unit.status, WaitingStatus)
            return CephHealth.Ok, ""

        health.side_effect = recovering
        self.microceph.ensure.side_effect = lambda *args, **kwargs: self.assertIsInstance(
            self.unit_charm.unit.status, MaintenanceStatus
        )
        self._publish(plan)
        self.microceph.ensure.assert_called_once()
        self.assertEqual(self._ack(), "refresh")
        self.assertEqual(self.unit_charm.cluster_upgrades.status.status.name, "active")

    def test_timed_out_peer_is_blocked_until_explicitly_retried(self):
        plan = self._peer_plan()
        health = self.health.return_value.ceph_health
        health.side_effect = [(CephHealth.Warn, "OSD down"), *([(CephHealth.Ok, "")] * 4)]
        with patch("cluster.UPGRADE_PREFLIGHT_TIMEOUT", 1, create=True):
            self._publish(plan)
        self.microceph.ensure.assert_not_called()
        self.assertIsNone(self._ack())
        self.assertIsInstance(self.unit_charm.unit.status, BlockedStatus)
        self.assertIn("OSD down", self.unit_charm.unit.status.message)
        self.assertIn("cluster-snap-refresh", self.unit_charm.unit.status.message)

        health.side_effect = None
        self.unit_charm.on.update_status.emit()
        self._publish(plan, unrelated="change")
        self.microceph.ensure.assert_not_called()
        self.assertIsInstance(self.unit_charm.unit.status, BlockedStatus)

        health.return_value = CephHealth.Warn, "OSD still down"
        with patch("cluster.UPGRADE_PREFLIGHT_TIMEOUT", 1):
            self._publish(dict(plan, **{"retry-token": "second"}))
        self.microceph.ensure.assert_not_called()
        self.assertIn("OSD still down", self.unit_charm.unit.status.message)

        health.return_value = CephHealth.Ok, ""
        self._publish(dict(plan, **{"retry-token": "third"}))
        self.microceph.ensure.assert_called_once()
        self.assertEqual(self._ack(), "refresh")

    def test_post_refresh_requires_three_consecutive_healthy_checks(self):
        plan = self._peer_plan()
        health = self.health.return_value.ceph_health
        health.side_effect = [
            (CephHealth.Ok, ""),  # preflight
            (CephHealth.Ok, ""),
            (CephHealth.Warn, "OSD restarting"),
            (CephHealth.Ok, ""),
            (CephHealth.Ok, ""),
            (CephHealth.Ok, ""),
        ]
        self._publish(plan)
        self.assertEqual(health.call_count, 6)
        self.assertEqual(self._ack(), "refresh")

    def test_post_refresh_timeout_keeps_peer_queued(self):
        plan = self._peer_plan()
        self.health.return_value.ceph_health.side_effect = [
            (CephHealth.Ok, ""),
            (CephHealth.Warn, "OSDs recovering"),
        ]
        with patch("cluster.UPGRADE_RECOVERY_TIMEOUT", 1, create=True):
            self._publish(plan)
        self.microceph.ensure.assert_called_once()
        self.assertIsNone(self._ack())
        self.assertIsInstance(self.unit_charm.unit.status, BlockedStatus)
        self.assertIn("after snap refresh", self.unit_charm.unit.status.message)

    def test_failed_peer_retries_once_per_signal_and_does_not_repeat_after_ack(self):
        plan = self._peer_plan()
        self.microceph.ensure.side_effect = [snap.SnapError("refresh failed"), None]
        self._publish(plan)
        self.assertIsNone(self._ack())
        self.assertIsInstance(self.unit_charm.unit.status, BlockedStatus)
        self._publish(plan, unrelated="change")
        self.microceph.ensure.assert_called_once()

        self._publish(dict(plan, **{"retry-token": "second"}))
        self.assertEqual(self._ack(), "refresh")
        self._publish(dict(plan, **{"retry-token": "third"}))
        self.assertEqual(self.microceph.ensure.call_count, 2)

    def test_rerun_resumes_peer_queue_without_replacing_its_nonce(self):
        with self.harness.hooks_disabled():
            for unit in ("microceph/1", "microceph/2"):
                self.harness.add_relation_unit(self.relation, unit)
        self._publish(
            {
                "nonce": "refresh",
                "retry-token": "first",
                "channel": "squid/stable",
                "nodes": ["microceph/1", "microceph/2"],
            }
        )
        first_plan = self.peers.get_upgrade_info()
        self.harness.run_action("cluster-snap-refresh")

        retried_plan = self.peers.get_upgrade_info()
        self.assertNotEqual(retried_plan.pop("retry-token"), first_plan.pop("retry-token"))
        self.assertEqual(retried_plan, first_plan)
        self.microceph.ensure.assert_not_called()

        self.harness.update_relation_data(
            self.relation, "microceph/1", {"upgrade-done": "refresh"}
        )
        next_plan = self.peers.get_upgrade_info()
        self.assertEqual(next_plan["nonce"], "refresh")
        self.assertEqual(next_plan["nodes"], ["microceph/2"])
        self.assertIn("retry-token", next_plan)

    def test_rerun_can_resume_a_queued_unit_that_became_leader(self):
        plan = self._peer_plan()
        self.microceph.ensure.side_effect = snap.SnapError("refresh failed")
        self._publish(plan)
        self.assertIsNone(self._ack())

        with self.harness.hooks_disabled():
            self.harness.add_relation_unit(self.relation, "microceph/2")
            self.harness.set_leader(True)
        self.microceph.ensure.side_effect = None
        self.harness.run_action("cluster-snap-refresh")
        self.assertEqual(self.microceph.ensure.call_count, 2)
        self.assertEqual(self._ack(), "refresh")
        self.assertEqual(self.peers.get_upgrade_info()["nodes"], ["microceph/2"])
