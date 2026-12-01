# Copyright 2024 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""The cluster module manages cluster-wide operations."""

import json
import logging
import subprocess
import time
import uuid
from socket import gethostname
from typing import Tuple

import ops.charm
import ops_sunbeam.compound_status as compound_status
import ops_sunbeam.guard as sunbeam_guard
import tenacity
from charms.operator_libs_linux.v2 import snap
from ops.model import ActiveStatus, BlockedStatus, MaintenanceStatus, WaitingStatus

import charm
import microceph
import relation_handlers
import utils
from ceph import CephHealth, CephStatus

logger = logging.getLogger(__name__)
UPGRADE_HEALTH_BLOCKED_MSG_PREFIX = "Cannot upgrade, ceph health not ok"
UPGRADE_SNAP_QUERY_BLOCKED_MSG_PREFIX = "Cannot upgrade, unable to query snap store via snapd"
UPGRADE_PREFLIGHT_TIMEOUT = 5 * 60
UPGRADE_RECOVERY_TIMEOUT = 15 * 60
UPGRADE_HEALTH_POLL_INTERVAL = 8
REFRESH_RETRY_HINT = "Fix the problem and rerun cluster-snap-refresh on the leader."


class ClusterNodes(ops.framework.Object):
    """ClusterNodes manages adding and joining nodes to the microceph cluster."""

    def __init__(self, charm: "charm.MicroCephCharm"):
        super().__init__(charm, "cluster-nodes")
        self.charm = charm

    def add_node_to_cluster(self, event: ops.framework.EventBase) -> None:
        """Add node to microceph cluster."""
        logging.debug(f"Adding node to cluster: {event}")
        if not event.unit:
            logger.error("Add node triggered without unit information.")
            return
        # get hostname using unit name.
        hostnames = self.charm.peers.get_all_unit_values(
            key=event.unit.name, include_local_unit=True
        )
        logging.debug(f"Hostnames for {event}: {hostnames}")
        if not hostnames:
            logging.info(f"No hostname found for: {event}")
            return

        cmd = ["microceph", "cluster", "add", hostnames[0]]
        try:
            out = utils.run_cmd(cmd)
            token = out.strip()
            self.charm.peers.set_app_data({f"{event.unit.name}.join_token": token})
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.warning(e.stderr)
            # MicroCeph renamed the table from internal_token_records to
            # core_token_records in the squid release. Handle both.
            if "UNIQUE constraint failed" not in e.stderr or "token_records.name" not in e.stderr:
                raise e

    def join_node_to_cluster(self, event: ops.framework.EventBase) -> None:
        """Join node to microceph cluster."""
        if not event.unit:
            logger.warning("Add node triggered for without unit information.")
            return

        if self.charm.peers.interface.state.joined is True:
            logger.info("Unit has already joined the cluster")
            return

        logger.debug(f"Adding {event.unit.name} to cluster.")
        token = self.charm.peers.get_app_data(f"{event.unit.name}.join_token")
        if not token:
            raise sunbeam_guard.BlockedExceptionError(f"join token not found for {gethostname()}")

        params = self.charm._get_bootstrap_params()
        # Only pass --availability-zone if the cluster was bootstrapped with
        # AZ support.  Mixing AZ and non-AZ nodes is not allowed, so if the
        # flag is absent (older cluster or bootstrap without AZ) we suppress it.
        if not self.charm.peers.get_app_data("cluster_uses_az"):
            params["availability_zone"] = ""

        try:
            microceph.join_cluster(token=token, **params)
            self.charm.peers.interface.state.joined = True
            self.charm.peers.set_unit_data({"joined": json.dumps(True)})
            logger.debug("Joined cluster successfully.")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.warning(e.stderr)
            raise e


class ClusterUpgrades(ops.framework.Object):
    """ClusterUpgrades manages snap upgrades across the cluster."""

    charm = None
    _stored = ops.framework.StoredState()

    def __init__(self, charm: "charm.MicroCephCharm"):
        super().__init__(charm, "cluster-upgrade")
        self.charm = charm
        self._stored.set_default(refresh_attempt="")
        self.status = compound_status.Status("snap-refresh")
        self.charm.status_pool.add(self.status)

    @property
    def peer_int(self):
        """Get the peer interface."""
        return self.charm.peers.interface

    @property
    def channel(self) -> str:
        """Get the snap channel."""
        return self.charm.channel

    @channel.setter
    def channel(self, value: str) -> None:
        self.charm.channel = value

    @property
    def track(self) -> str:
        """Get the snap track."""
        c = self.channel
        if not self.channel:
            c = self.model.config["snap-channel"]
        return c.split("/")[0]

    def upgrade_requested(self, chan: str) -> bool:
        """Check if a snap upgrade was requested."""
        logger.debug(f"Requested, current channel: {chan}, {self.channel}")
        return self.channel != chan

    def can_upgrade_charm_payload(self, snap_chan: str) -> Tuple[bool, str]:
        """Check if snap can be upgraded."""
        try:
            allowed = microceph.can_upgrade_snap(self.track, snap_chan.split("/")[0])
        except (snap.SnapAPIError, OSError) as e:
            # The track lookup through snapd failed: snapd could not reach the
            # store or the store proxy, returned an API error, is down, or timed
            # out. Refuse for now instead of failing the hook; update-status
            # retries the check while the upgrade is pending.
            msg = f"{UPGRADE_SNAP_QUERY_BLOCKED_MSG_PREFIX}: {type(e).__name__}: {e}"
            logger.warning(msg)
            return False, msg
        if not allowed:
            msg = f"Cannot upgrade from {self.channel} to {snap_chan}"
            logger.warning(msg)
            return False, msg
        return self.check_upgrade_health()

    def check_upgrade_health(self) -> Tuple[bool, str]:
        """Check whether Ceph is healthy enough to start an upgrade."""
        health, det = CephStatus().ceph_health()
        if health != CephHealth.Ok:
            msg = f"{UPGRADE_HEALTH_BLOCKED_MSG_PREFIX}: {health}, {det}"
            logger.warning(msg)
            return False, msg
        return True, ""

    def perform_upgrade(self, channel: str, *, action: bool = False) -> None:
        """Perform the snap upgrade on this node and report action rollout status."""
        try:
            self._perform_upgrade(channel, action=action)
        except (
            sunbeam_guard.BlockedExceptionError,
            snap.Error,
            OSError,
            subprocess.SubprocessError,
        ) as e:
            if not action:
                raise
            reason = e.msg if isinstance(e, sunbeam_guard.BlockedExceptionError) else str(e)
            msg = f"Snap refresh paused: {reason}. {REFRESH_RETRY_HINT}"
            logger.warning("%s", msg)
            self.status.set(BlockedStatus(msg))
            raise sunbeam_guard.BlockedExceptionError(msg) from e
        if action:
            self.status.set(ActiveStatus())

    def _perform_upgrade(self, channel: str, *, action: bool) -> None:
        node = self.model.unit.name
        logger.debug(f"Upgrading {node} to {channel}")

        # Check if any of the non-service commands are running
        # Upgrading while a non-service command is running fails; checking
        # this here so we can return a meaningful error message
        cmds_pat = r"/snap/microceph/.*/(microceph|ceph|rados|rbd)"
        try:
            # As some of these are Python scripts we need to check against the
            # full command line
            subprocess.run(["pgrep", "-f", cmds_pat], check=True)
            msg = "Cannot upgrade, one of microceph|ceph|rados|rbd commands is running"
            logger.warning(msg)
            raise sunbeam_guard.BlockedExceptionError(msg)
        except subprocess.CalledProcessError:
            # pgrep didn't find the command and returned non-zero
            logger.debug("check running programs: none running")

        # TODO(peter) possibly set noout, noin for cases where upgrades take longer

        mc_snap = snap.SnapCache()["microceph"]
        self._wait_for_health(before=True, report_wait=action)
        if action:
            self.status.set(MaintenanceStatus("Refreshing MicroCeph and checking Ceph health"))
        mc_snap.ensure(snap.SnapState.Present, channel=channel)
        self._wait_for_health(before=False)
        logger.debug(f"Upgrade on {node} to {channel} done")

    def _wait_for_health(self, *, before: bool, report_wait: bool = False) -> None:
        """Wait for one healthy probe before a refresh and three in a row after it."""
        timeout = UPGRADE_PREFLIGHT_TIMEOUT if before else UPGRADE_RECOVERY_TIMEOUT
        deadline = time.monotonic() + timeout
        required = 1 if before else 3
        consecutive = 0
        phase = "before" if before else "after"
        last_unhealthy = "no unhealthy result, but not enough healthy probes"

        @tenacity.retry(
            wait=tenacity.wait_fixed(UPGRADE_HEALTH_POLL_INTERVAL),
            stop=tenacity.stop_before_delay(timeout),
            retry=tenacity.retry_if_result(lambda healthy: not healthy),
        )
        def poll_ok():
            nonlocal consecutive, last_unhealthy
            probe_timeout = max(
                1, min(UPGRADE_HEALTH_POLL_INTERVAL, int(deadline - time.monotonic()))
            )
            health, detail = CephStatus().ceph_health(timeout=probe_timeout)
            if health == CephHealth.Ok:
                consecutive += 1
            else:
                consecutive = 0
                last_unhealthy = f"{health}, {detail}"
                if report_wait:
                    waiting = WaitingStatus(
                        f"Waiting for Ceph health before snap refresh: {health}"
                    )
                    if self.status.status != waiting:
                        self.status.set(waiting)
            return consecutive >= required

        try:
            poll_ok()
        except tenacity.RetryError as e:
            raise sunbeam_guard.BlockedExceptionError(
                f"{UPGRADE_HEALTH_BLOCKED_MSG_PREFIX} {phase} snap refresh: "
                f"timed out waiting for HEALTH_OK (last unhealthy result: {last_unhealthy})"
            ) from e

    def init_upgrade(self, snap_chan: str, *, action: bool = False):
        """Kick off the snap upgrade."""
        logger.debug(f"Preparing upgrade from {self.channel} to {snap_chan}")

        # Don't record a channel change if the leader couldn't complete its turn.
        self.perform_upgrade(snap_chan, action=action)
        self.channel = snap_chan

        # Publish the remaining rollout on the peer relation.
        nonce = str(uuid.uuid4())
        peers = self.peer_int.all_joined_units()
        upgrade_nodes = sorted([u.name for u in peers])
        logger.debug(f"Upgrade init: {upgrade_nodes}, {snap_chan}, {nonce}")
        if upgrade_nodes:
            self.peer_int.set_upgrade_info(
                nonce, snap_chan, upgrade_nodes, nonce if action else None
            )

    def retry_refresh(self, plan: dict) -> None:
        """Wake the current turn without invalidating in-flight acknowledgements."""
        self.peer_int.set_upgrade_info(
            plan["nonce"], plan["channel"], plan["nodes"], str(uuid.uuid4())
        )
        # The queued unit may since have become leader and won't see its own write.
        if plan["nodes"][0] == self.model.unit.name:
            self._run_queued_upgrade(plan["nonce"])

    def _run_queued_upgrade(self, nonce: str) -> None:
        plan = self.peer_int.get_upgrade_info()
        node = self.model.unit.name
        if not plan or plan["nonce"] != nonce or plan["nodes"][0] != node:
            return

        unit_data = self.peer_int.peers_rel.data[self.model.unit]
        if unit_data.get("upgrade-done") != nonce:
            token = plan.get("retry-token")
            if token:
                attempt = f"{nonce}:{token}"
                if self._stored.refresh_attempt == attempt:
                    return
                self._stored.refresh_attempt = attempt
            self.perform_upgrade(plan["channel"], action=bool(token))
            self.peer_int.on.upgrade_done.emit(node=node, channel=plan["channel"], nonce=nonce)
        if self.model.unit.is_leader():
            self.peer_int.advance_upgrade(plan)

    def upgrade_node_request(self, event: relation_handlers.UpgradeNodeRequestEvent):
        """Handle upgrade request for this node."""
        if event.node != self.model.unit.name:
            return
        try:
            self._run_queued_upgrade(event.nonce)
        except sunbeam_guard.BlockedExceptionError:
            if not self.peer_int.get_upgrade_info().get("retry-token"):
                raise
            # perform_upgrade already set the dedicated status for the action rollout.

    def upgrade_node_done(self, event: relation_handlers.UpgradeNodeDoneEvent):
        """Signal upgrade done for this node."""
        logger.debug(f"Handle upgrade done {event.nonce}")
        self.peer_int.set_unit_data({"upgrade-done": event.nonce})
