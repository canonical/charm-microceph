#!/usr/bin/env python3

# Copyright 2023 Canonical Ltd.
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


"""Microceph Operator Charm.

This charm deploys and manages microceph.
"""

import json
import logging
import os
import subprocess
from pathlib import Path
from socket import gethostname
from subprocess import CalledProcessError, TimeoutExpired
from typing import List, Optional

import netifaces
import ops.framework
import ops_sunbeam.charm as sunbeam_charm
import ops_sunbeam.guard as sunbeam_guard
import ops_sunbeam.relation_handlers as sunbeam_rhandlers
from charms.ceph_mon.v0 import ceph_cos_agent
from charms.operator_libs_linux.v2 import snap
from charms.role_distributor.v0.role_assignment import RoleAssignmentRequirer, UnitRoleAssignment
from ops.main import main
from ops.model import ActiveStatus, BlockedStatus
from requests.exceptions import HTTPError

import ceph
import cluster
import maintenance
import microceph
import utils
from ceph_nfs import CephNfsProviderHandler
from ceph_rgw import CEPH_RGW_READY_RELATION, CephRgwProviderHandler
from microceph_adopt_ceph import AdoptCephRequiresHandler
from microceph_client import ClusterServiceUnavailableException, UnrecognizedClusterConfigOption
from microceph_remote import MicroCephRemoteHandler
from radosgw import RadosGWHandler
from relation_handlers import (
    CephClientProviderHandler,
    CephMdsProviderHandler,
    CephRadosGWProviderHandler,
    MicroClusterNewNodeEvent,
    MicroClusterNodeAddedEvent,
    MicroClusterPeerHandler,
    UpgradeNodeDoneEvent,
    UpgradeNodeRequestEvent,
    collect_peer_data,
    get_nfs_space_address,
)
from storage import StorageHandler

logger = logging.getLogger(__name__)
CACERT_FILE = "/usr/local/share/ca-certificates/receive-keystone-ca-bundle.crt"
MAX_PG_PER_OSD = 400
PUBLIC_NETWORK_CONFIG = "ceph-public-network"
CLUSTER_NETWORK_CONFIG = "ceph-cluster-network"
DECLARATIVE_PLACEMENT_CAPABILITY = "declarative-placement"
PLACEMENT_RGW_CAPABILITY = "placement-rgw"


class SafeRoleAssignmentRequirer(RoleAssignmentRequirer):
    """Subclass of RoleAssignmentRequirer to safely handle edge cases."""

    def _read_assignment(self, relation: ops.Relation):
        remote_app = relation.app
        if remote_app is None:
            return None
        raw = relation.data[remote_app].get("assignments")
        if raw is None:
            return None
        try:
            assignments_map = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Malformed assignments JSON in Provider App databag")
            return None

        if not isinstance(assignments_map, dict):
            logger.warning("Assignments JSON is not a dictionary")
            return None

        unit_entry = assignments_map.get(self._charm.unit.name)
        if unit_entry is None:
            return None

        if not isinstance(unit_entry, dict):
            logger.warning("Unit entry in assignments map is not a dictionary")
            return None

        return UnitRoleAssignment.from_dict(unit_entry)

    def _on_relation_changed(self, event: ops.RelationChangedEvent) -> None:
        # Check if the "assignments" data key exists at all.
        remote_app = event.relation.app
        if remote_app is not None:
            raw = event.relation.data[remote_app].get("assignments")
            if raw is not None:
                try:
                    assignments_map = json.loads(raw)
                except json.JSONDecodeError:
                    assignments_map = None

                # If assignments_map is a dictionary but our unit's specific entry
                # has been removed/disappeared, we treat it as a role revocation event.
                if (
                    isinstance(assignments_map, dict)
                    and self._charm.unit.name not in assignments_map
                ):
                    logger.info(
                        "Unit entry has disappeared from the assignments map. Emitting revoked."
                    )
                    self.on.role_assignment_revoked.emit(event.relation)
                    return

        assignment = self._read_assignment(event.relation)
        if assignment is not None:
            self.on.role_assignment_changed.emit(
                event.relation,
                assignment.status,
                assignment.roles,
                assignment.message,
                assignment.workload_params,
            )


class MicroCephCharm(sunbeam_charm.OSBaseOperatorCharm):
    """Charm the service."""

    _state = ops.framework.StoredState()
    service_name = "microceph"
    storage = None  # StorageHandler

    def __init__(self, framework: ops.framework.Framework) -> None:
        """Run constructor."""
        super().__init__(framework)

        # Initialise Modules.
        self.storage = StorageHandler(self)
        self.cluster_nodes = cluster.ClusterNodes(self)
        self.cluster_upgrades = cluster.ClusterUpgrades(self)
        self.maintenance = maintenance.Maintenance(self)
        self.rgw = RadosGWHandler(self)
        self.cos_agent = ceph_cos_agent.CephCOSAgentProvider(
            self,
            refresh_cb=microceph.cos_agent_refresh_cb,
            departed_cb=microceph.cos_agent_departed_cb,
            is_ready_cb=self.ready_for_service,
            mgr_config_set_cb=microceph.cos_agent_mgr_config_set_cb,
            is_mgr_available_cb=microceph.cos_agent_is_mgr_available_cb,
        )

        self.role_assignment = SafeRoleAssignmentRequirer(self, "role-assignment")

        # Initialise handlers for events.
        self.framework.observe(self.on.install, self._on_install)
        self.framework.observe(self.on.stop, self._on_stop)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(self.on.set_pool_size_action, self._set_pool_size_action)
        self.framework.observe(
            self.on.cluster_snap_refresh_action, self._on_cluster_snap_refresh_action
        )
        self.framework.observe(self.on.peers_relation_created, self._on_peer_relation_created)
        self.framework.observe(self.on["peers"].relation_departed, self._on_peer_relation_departed)
        self.framework.observe(
            self.role_assignment.on.role_assignment_changed,
            self._on_role_assignment_changed,
        )
        self.framework.observe(
            self.role_assignment.on.role_assignment_revoked,
            self._on_role_assignment_revoked,
        )

    def _on_install(self, event: ops.framework.EventBase) -> None:
        config = self.model.config.get
        cmd = [
            "snap",
            "install",
            "microceph",
            "--channel",
            config("snap-channel"),
        ]
        utils.run_cmd(cmd, timeout=900)

        cmd = ["sudo", "snap", "alias", "microceph.ceph", "ceph"]
        utils.run_cmd(cmd)

        try:
            snap.SnapCache()["microceph"].hold()
        except Exception:
            logger.exception("Failed to hold microceph refresh: ")

        self.channel = self.model.config.get("snap-channel")

    def _is_benign_cluster_remove_error(self, error: CalledProcessError | TimeoutExpired) -> bool:
        """Return True if a cluster-remove failure is safe to ignore during teardown."""
        stderr = error.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        else:
            stderr = str(stderr)

        if "Cannot leave a cluster with 1 members" in stderr:
            return True

        if "not found in dqlite or database" in stderr:
            return True

        if "cluster member" in stderr.lower() and "not found" in stderr.lower():
            return True

        return False

    def _on_stop(self, event: ops.StopEvent):
        """Removes departing unit from the MicroCeph cluster forcefully."""
        hostname = gethostname()

        # Whole-application teardown: when the entire application is removed quorum
        # can be lost if nodes race - skip cleanup
        if utils.is_departing(self.app, context="stop"):
            logger.info("Application is being removed; skipping cluster removal for %s", hostname)
            return

        try:
            if microceph.cluster_member_count() <= 1:
                logger.info("Skipping cluster removal for last MicroCeph member %s", hostname)
                return
        except Exception as e:
            logger.warning("Could not determine MicroCeph cluster size during stop: %s", e)

        self._remove_self(hostname)

    def _remove_self(self, hostname: str) -> None:
        """Forcefully remove this host from the cluster, tolerating benign errors."""
        try:
            microceph.remove_cluster_member(hostname, is_force=True)
        except (CalledProcessError, TimeoutExpired) as e:
            if self._is_benign_cluster_remove_error(e):
                logger.info("Ignoring benign cluster removal error during stop: %s", e.stderr)
                return

            # NOTE: Depending upon the state of the cluster, forcefully removing
            # a host may result in errors even if the request was successful.
            if microceph.is_cluster_member(hostname):
                raise e

    def _on_update_status(self, event: ops.framework.EventBase) -> None:
        """Update status event handler."""
        if utils.is_departing(self.app):
            logger.info("Application is being removed; skipping update-status")
            return

        snap_chan = self.model.config.get("snap-channel")
        # Cleanup can run on all units, including units that are no longer leader.
        self._clear_resolved_upgrade_blocked_status(snap_chan)

        if not self.unit.is_leader():
            logger.debug(f"Unit {self.unit.name} is not leader, skipping rgw readiness update")
            return

        self._reconcile_pending_upgrade(snap_chan)

        if not self.ready_for_service():
            logger.debug("Microceph not ready for service, skipping rgw readiness update")
            return

        if self.role_managed_enabled():
            # Gateways can start, fail or be removed after the policy PUT,
            # so follow the observed placement between reconciles.
            self._refresh_traefik_route()

        if not self.model.relations.get(CEPH_RGW_READY_RELATION):
            logger.debug("No ceph-rgw-ready relation, skipping rgw readiness update")
            return

        self.ceph_rgw.set_readiness_on_related_units()

    def _on_cluster_snap_refresh_action(self, event: ops.ActionEvent) -> None:
        """Start the existing rolling snap upgrade on the current channel."""
        if not self.unit.is_leader():
            event.fail("Run this action on the leader unit")
            return

        upgrades = self.cluster_upgrades
        # Check bootstrap readiness here; the rollout waits separately for Ceph health.
        if not upgrades.peer_int.peers_rel or not self.is_leader_ready():
            event.fail("MicroCeph is not ready for a refresh")
            return
        plan = upgrades.peer_int.get_upgrade_info()
        if (plan and not plan.get("retry-token")) or (
            not plan and upgrades.upgrade_requested(self.model.config["snap-channel"])
        ):
            event.fail("A MicroCeph snap upgrade is already pending")
            return

        try:
            if plan:
                upgrades.retry_refresh(plan)
            else:
                upgrades.init_upgrade(upgrades.channel, action=True)
        except sunbeam_guard.BlockedExceptionError as e:
            event.fail(e.msg)

    def _reconcile_pending_upgrade(self, snap_chan: str) -> None:
        """Retry pending upgrade checks on leader when an upgrade is still pending."""
        if not self.cluster_upgrades.upgrade_requested(snap_chan):
            return

        if not self.ready_for_service():
            logger.debug(
                "Microceph not ready for service, skipping pending upgrade reconciliation"
            )
            return

        with sunbeam_guard.guard(self, "Checking pending charm upgrades"):
            self.handle_config_leader_charm_upgrade()

        self._clear_resolved_upgrade_blocked_status(snap_chan)

    def _clear_resolved_upgrade_blocked_status(self, snap_chan: str) -> None:
        """Clear stale blocked status once a gated upgrade has recovered."""
        status = self.status.status
        if not isinstance(status, BlockedStatus):
            return

        if not status.message.startswith(
            (
                cluster.UPGRADE_HEALTH_BLOCKED_MSG_PREFIX,
                cluster.UPGRADE_SNAP_QUERY_BLOCKED_MSG_PREFIX,
            )
        ):
            return

        if self.cluster_upgrades.upgrade_requested(snap_chan):
            logger.debug("Upgrade still pending, keeping blocked upgrade status")
            return

        logger.info("Clearing stale blocked upgrade status, no upgrade pending anymore")
        self.status.set(ActiveStatus(""))

    def _on_peer_relation_created(self, event: ops.framework.EventBase) -> None:
        logging.debug(f"Peer relation created: {event}")
        self.peers.set_unit_data(collect_peer_data(self.model))

    def _on_peer_relation_departed(self, event: ops.framework.EventBase) -> None:
        self.handle_traefik_ready(event)

    def configure_charm(self, event: ops.framework.EventBase) -> None:
        """Reconcile the charm, unless the application is being torn down.

        A departing unit must not reconcile: the cluster loses quorum during
        teardown, so the cluster calls made here would error or hang. Gating the
        main reconcile entry point keeps a departing unit inert.

        Config checks run here rather than in _on_config_changed so every
        reconcile path re-enforces them: relation handlers call configure_charm
        directly, and finishing a reconcile sets the unit active, which would
        otherwise silently clear the blocked status of a unit whose config is
        still in violation.
        """
        if utils.is_departing(self.app):
            logger.info("Application is being removed; skipping reconcile")
            return
        try:
            self.check_configs()
        except sunbeam_guard.BlockedExceptionError as e:
            logger.warning("Charm is blocked: %s", e.msg)
            self.status.set(e.to_status())
            return
        super().configure_charm(event)

    def check_configs(self) -> None:
        """Validate config options and enforce the immutable ones.

        Runs on every unit, so a violation blocks the whole application rather
        than only the leader.

        :raises BlockedExceptionError: on a malformed subnet, or on a change to
            an option that cannot be applied after bootstrap.
        """
        self._check_immutable_config(
            "namespace-projects", self.model.config.get("namespace-projects"), "deployment"
        )
        # Validate both network options on every unit, so a malformed subnet
        # blocks before any cluster operation is attempted.
        self._get_network_config(CLUSTER_NETWORK_CONFIG)
        public_net = self._get_network_config(PUBLIC_NETWORK_CONFIG)
        # microceph cannot set public_network on a bootstrapped cluster, so a
        # post-bootstrap change can only be reported, never applied. The
        # OPTION VALUE consumed at bootstrap ("" when the space-subnet
        # fallback was used) is recorded by the bootstrap and adopt paths;
        # any later change to the option blocks — including setting it to
        # the subnet in effect, which the charm cannot verify against a
        # running cluster.
        # Compare as a set: subnet order is a microceph address-selection
        # priority, but reordering an unchanged set is not a network change.
        self._check_immutable_config(
            PUBLIC_NETWORK_CONFIG,
            public_net,
            "bootstrap",
            normalize=lambda value: set(utils.split_space_or_comma(value)),
        )

    def _check_immutable_config(self, key: str, current, applied_at: str, normalize=None) -> None:
        """Block if an immutable config option differs from its recorded value.

        :param current: the option's current value, canonicalised the same way
            as the recorded one.
        :param applied_at: when the recorded value was fixed, for the message.
        :param normalize: optional transform applied to both sides before
            comparing, for values with more than one equivalent spelling.
        :raises BlockedExceptionError: if a value was recorded and differs.
        """
        recorded = self.leader_get(key)
        if recorded is None:
            return
        applied = json.loads(recorded)
        if normalize is None:
            changed = applied != current
        else:
            changed = normalize(applied) != normalize(current)
        if changed:
            raise sunbeam_guard.BlockedExceptionError(
                f"Config {key} cannot be changed after {applied_at}, revert to {applied!r}"
            )

    def configure_unit(self, event: ops.framework.EventBase) -> None:
        """Run configuration on this unit."""
        super().configure_unit(event)
        self._handle_receive_ca_cert(event)

    def _on_config_changed(self, event: ops.framework.EventBase) -> None:
        with sunbeam_guard.guard(self, "Checking configs"):
            if not self.is_valid_placement_directive(self.model.config.get("enable-rgw")):
                raise sunbeam_guard.BlockedExceptionError("Improper value for config enable-rgw")

            # check_configs also runs inside configure_charm, so every
            # reconcile path re-enforces it. Calling it here first lets a
            # violation bail out of this guard before the peer-data publish
            # below, so a later failure there cannot replace the specific
            # blocked message with a generic one.
            self.check_configs()
            self.configure_charm(event)

            # Refresh peer data on config-changed so binding-derived addresses
            # (e.g. nfs-address) are published or cleared as config changes,
            # without waiting for a peers relation event.
            if self.model.get_relation("peers"):
                self.peers.set_unit_data(collect_peer_data(self.model))

    def _handle_receive_ca_cert(self, event: ops.framework.EventBase) -> None:
        contexts = self.contexts()
        cacert_path = Path(CACERT_FILE)
        if getattr(contexts.receive_ca_cert, "ca_bundle", None):
            cacert_in_bytes = contexts.receive_ca_cert.ca_bundle.encode()
            if cacert_path.exists():
                cert_from_file = cacert_path.read_bytes()
                if cert_from_file == cacert_in_bytes:
                    # CA Cert already exists with same content
                    logger.debug("CA cert exists with same content")
                    return

            # Write CACert if file does not exist or ca cert content is modified
            logger.debug("Write CA Cert file to /usr/local/share/ca-certificates/")
            cacert_path.write_bytes(contexts.receive_ca_cert.ca_bundle.encode())
            cacert_path.chmod(0o640)
        else:
            try:
                cacert_path.unlink()
            except FileNotFoundError:
                # No CA Cert file to unlink
                # No need to run update-ca-certificates
                logger.debug("No CA Cert to delete, ignore")
                return

        try:
            logger.debug("Running update-ca-certificates to update the certs")
            subprocess.run(["update-ca-certificates"], check=True)
            if self.rgw_requested():
                self.configure_rgw_service(event)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            raise sunbeam_guard.BlockedExceptionError("Updating CA Certificates failed")

    def role_managed_enabled(self) -> bool:
        """Check if role-managed mode is enabled."""
        return bool(self.model.config.get("role-managed", False))

    def is_unit_storage_eligible(self):
        """Check if the local unit is eligible for OSD enrollment."""
        if not self.role_managed_enabled():
            return True

        assignment = self.role_assignment.get_assignment()
        if not assignment:
            return False

        if assignment.status != "assigned":
            return False

        return "storage" in (assignment.roles or [])

    def rgw_requested(self) -> bool:
        """Check if RGW should run anywhere in the cluster.

        Without role-managed mode this is the enable-rgw config. With it, RGW
        is requested while any unit holds the rgw gateway flavor or any member
        still runs a gateway. An unreadable placement status counts as
        requested, so a transient API error never strips the RGW configs.
        """
        if not self.role_managed_enabled():
            return self.model.config.get("enable-rgw") == "*"

        if self._desired_rgw_units():
            return True

        observed = self._observed_rgw_frontends()
        return observed is None or bool(observed)

    @staticmethod
    def _assignment_wants_rgw(assignment: UnitRoleAssignment) -> bool:
        """Check if an assignment places an RGW gateway on its unit."""
        if assignment.status != "assigned" or "gateway" not in (assignment.roles or []):
            return False
        flavors = (assignment.workload_params or {}).get("flavors")
        return isinstance(flavors, list) and "rgw" in flavors

    def _desired_rgw_units(self) -> set:
        """Unit names the role-assignment relation asks to run RGW."""
        try:
            assignments = self._get_role_assignments() or {}
        except (TypeError, ValueError):
            return set()
        return {
            unit_name
            for unit_name, assignment in assignments.items()
            if self._assignment_wants_rgw(assignment)
        }

    def _observed_rgw_frontends(self) -> Optional[dict]:
        """Map members running RGW to their applied frontend, or None if unknown."""
        try:
            status = microceph.Client.from_socket().cluster.get_placement()
        except Exception as e:
            logger.warning("Could not read placement status: %s", e)
            return None

        return {
            observed["member"]: observed.get("rgw_frontend") or {}
            for observed in status.get("observed") or []
            if observed.get("rgw")
        }

    def is_valid_placement_directive(self, directive: str) -> bool:
        """Check if placement directive is valid or not."""
        supported_directives = ["*", ""]
        return directive in supported_directives

    def _set_pool_size_action(self, event: ops.framework.EventBase) -> None:
        """Set the size for one or more pools."""
        pools = event.params.get("pools")
        size = event.params.get("size")

        try:
            microceph.set_pool_size(pools, size)
            event.set_results({"status": "success"})
        except subprocess.CalledProcessError:
            logger.warning("Failed to set new pool size")
            event.set_results({"message": "set-pool-size failed"})
            event.fail()

    @property
    def channel(self) -> str:
        """Get the saved snap channel."""
        c = self.peers.get_app_data("channel")
        if c:
            return c
        # return default channel if not set.
        return self.model.config["snap-channel"]

    @channel.setter
    def channel(self, value: str) -> None:
        if self.unit.is_leader():
            logger.debug(f"Setting channel on peers rel: {value}")
            self.peers.set_app_data({"channel": value})

    @property
    def rgw_port(self):
        """Port used for RGW service."""
        return 80

    @property
    def service_endpoints(self):
        """Describe the swift/s3 service endpoints."""
        ingress_url = None
        try:
            if self.traefik_route_rgw and self.traefik_route_rgw.ready:
                scheme = self.traefik_route_rgw.interface.scheme
                external_host = self.traefik_route_rgw.interface.external_host
                ingress_url = f"{scheme}://{external_host}"
        except (AttributeError, KeyError):
            pass

        if not ingress_url:
            return []

        namespace_projects = self.leader_get("namespace-projects")
        if namespace_projects and json.loads(namespace_projects):
            swift_url = f"{ingress_url}/swift/v1/AUTH_$(project_id)s"
        else:
            swift_url = f"{ingress_url}/swift/v1"

        return [
            {
                "service_name": "swift",
                "type": "object-store",
                "description": "Object Store service",
                "internal_url": swift_url,
                "public_url": swift_url,
                "admin_url": f"{ingress_url}/swift/v1",
            },
            {
                "service_name": "s3",
                "type": "s3",
                "description": "s3 service",
                "internal_url": f"{ingress_url}",
                "public_url": f"{ingress_url}",
                "admin_url": f"{ingress_url}",
            },
        ]

    def _get_hostname_to_public_address_map(self) -> dict:
        """Map member names (hostnames) to unit public addresses."""
        addresses = {}
        unit_to_hostname = self._get_unit_to_hostname_map()
        binding = self.model.get_binding("public")
        if binding and binding.network.bind_address:
            addresses[unit_to_hostname[self.unit.name]] = str(binding.network.bind_address)

        peers = self.model.get_relation("peers")
        if peers:
            for unit in peers.units:
                hostname = unit_to_hostname.get(unit.name)
                address = peers.data[unit].get("public-address")
                if hostname and address:
                    addresses[hostname] = address
        return addresses

    @staticmethod
    def _rgw_backend_url(address: str, port: int) -> str:
        """Format public IPv4 or IPv6 addresses as Traefik backend URLs."""
        host = f"[{address}]" if ":" in address else address
        return f"http://{host}:{port}"

    def _role_managed_rgw_servers(self) -> Optional[List[dict]]:
        """Traefik backends for the members the snap reports running RGW.

        Returns None when the placement status cannot be read, so the
        caller keeps the current route instead of publishing no backends.
        """
        frontends = self._observed_rgw_frontends()
        if frontends is None:
            return None

        addresses = self._get_hostname_to_public_address_map()
        servers = []
        for member, frontend in sorted(frontends.items()):
            address = addresses.get(member)
            if not address:
                logger.warning("No public address for RGW member %s", member)
                continue
            if frontend.get("ssl") and not frontend.get("port"):
                logger.warning("RGW on %s serves TLS only; not routed by traefik", member)
                continue
            # A gateway started before the snap recorded frontends has no
            # rgw_frontend; it runs on the default plaintext port.
            port = frontend.get("port") or self.rgw_port
            servers.append({"url": self._rgw_backend_url(address, port)})
        return servers

    @property
    def traefik_config(self) -> Optional[dict]:
        """Config to publish to traefik, or None if the RGW backends are unknown."""
        model = self.model.name
        app = "rgw"

        router_cfg = {
            f"juju-{model}-{app}-router": {
                "rule": "PathPrefix(`/`)",
                "service": f"juju-{model}-{app}-service",
                "entryPoints": ["web"],
            },
            f"juju-{model}-{app}-router-tls": {
                "rule": "PathPrefix(`/`)",
                "service": f"juju-{model}-{app}-service",
                "entryPoints": ["websecure"],
                "tls": {},
            },
        }

        if self.role_managed_enabled():
            rgw_lb_servers = self._role_managed_rgw_servers()
            if rgw_lb_servers is None:
                return None
        else:
            # Note: Currently rgw, mon services are enabled on all storage nodes.
            # So get RGW IPs from mon ip addresses
            # https://github.com/canonical/microceph/issues/368
            # Get host key value from all units
            ips = self.peers.get_all_unit_values(key="public-address", include_local_unit=True)
            # ips = microceph.get_mon_public_addresses()
            rgw_lb_servers = [{"url": f"http://{ip}:{self.rgw_port}"} for ip in ips]
        health_check = {"path": "/swift/healthcheck", "scheme": "http"}
        service_cfg = {
            f"juju-{model}-{app}-service": {
                "loadBalancer": {"servers": rgw_lb_servers, "healthCheck": health_check}
            },
        }

        config = {
            "http": {
                "routers": router_cfg,
                "services": service_cfg,
            },
        }
        return config

    def get_relation_handlers(self, handlers=None) -> List[sunbeam_rhandlers.RelationHandler]:
        """Relation handlers for the service."""
        handlers = handlers or []

        relation_handlers = {
            "adopt-ceph": (
                "adopt_ceph",
                lambda: AdoptCephRequiresHandler(self, "adopt-ceph", self.handle_ceph_adopt),
            ),
            "remote-provider": (
                "remote_provider",
                lambda: MicroCephRemoteHandler(self, "remote-provider", self.handle_rh_cb_noop),
            ),
            "remote-requirer": (
                "remote_requirer",
                lambda: MicroCephRemoteHandler(self, "remote-requirer", self.handle_rh_cb_noop),
            ),
            "peers": (
                "peers",
                lambda: MicroClusterPeerHandler(
                    self,
                    "peers",
                    self.configure_charm,
                    "peers" in self.mandatory_relations,
                ),
            ),
            "ceph": (
                "ceph",
                lambda: CephClientProviderHandler(self, "ceph", self.handle_rh_cb_noop),
            ),
            "radosgw": (
                "radosgw",
                lambda: CephRadosGWProviderHandler(self, self.handle_rh_cb_noop),
            ),
            "mds": (
                "mds",
                lambda: CephMdsProviderHandler(self, self.handle_rh_cb_noop),
            ),
            "ceph-nfs": (
                "ceph_nfs",
                lambda: CephNfsProviderHandler(self, "ceph-nfs", self.handle_rh_cb_noop),
            ),
            CEPH_RGW_READY_RELATION: (
                "ceph_rgw",
                lambda: CephRgwProviderHandler(self, CEPH_RGW_READY_RELATION),
            ),
            "traefik-route-rgw": (
                "traefik_route_rgw",
                lambda: sunbeam_rhandlers.TraefikRouteHandler(
                    self,
                    "traefik-route-rgw",
                    self.handle_traefik_ready,
                    "traefik-route-rgw" in self.mandatory_relations,
                ),
            ),
            "identity-service": (
                "id_svc",
                lambda: sunbeam_rhandlers.IdentityServiceRequiresHandler(
                    self,
                    "identity-service",
                    self.configure_charm,
                    self.service_endpoints,
                    self.model.config["region"],
                    "identity-service" in self.mandatory_relations,
                ),
            ),
        }

        for relation_name, (attr_name, handler_factory) in relation_handlers.items():
            if self.can_add_handler(relation_name, handlers):
                logger.debug(f"Adding relation handler for {relation_name}")
                try:
                    handler = handler_factory()
                    setattr(self, attr_name, handler)
                    handlers.append(handler)
                    if relation_name == "peers":
                        handler.upgrade_callback = self.upgrade_dispatch
                except AttributeError:
                    if relation_name == "identity-service":
                        logger.exception(
                            f"Application config `region` not set, skipping {relation_name} relation handler"
                        )
                    else:
                        raise

        # calling the superclass method to get any additional handlers not set by the charm.
        handlers = super().get_relation_handlers(handlers)
        return handlers

    def ready_for_service(self) -> bool:
        """Check if service is ready or not."""
        if not microceph.is_ready():
            logger.warning("microceph snap not ready for service yet.")
            return False

        # ready for service if leader has been announced.
        if not self.is_leader_ready():
            logger.warning("Leader not marked ready yet")
            return False

        logger.debug("microceph operator is ready for service")
        return True

    def _lookup_system_interfaces(self, mon_hosts: list) -> str:
        """Looks up available addresses on the machine and returns addr if found in mon_hosts."""
        if not mon_hosts:
            return ""

        for intf in netifaces.interfaces():
            addrs = netifaces.ifaddresses(intf)

            # check ipv4 addresses
            for addr in addrs.get(netifaces.AF_INET, []):
                if addr["addr"] in mon_hosts:
                    return addr["addr"]

            # check ipv6 addresses.
            for addr in addrs.get(netifaces.AF_INET6, []):
                if addr["addr"] in mon_hosts:
                    return addr["addr"]

        # return empty string if none found.
        return ""

    def get_ceph_info_from_configs(self, service_name, caps=None) -> dict:
        """Update ceph info from configuration."""
        # public address should be updated once config public-network is supported.
        # get_mon_addresses() cross-checks the live monmap so the published list
        # never advertises a dead mon.
        public_addrs = utils.get_mon_addresses()
        logger.debug(
            "get_ceph_info_from_configs(%s): mon addresses = %s",
            service_name,
            public_addrs,
        )
        return {
            "auth": "cephx",
            "ceph-public-address": self._lookup_system_interfaces(public_addrs),
            "ceph-mon-public-addresses": public_addrs,
            "key": ceph.get_named_key(name=service_name, caps=caps),
        }

    def upgrade_dispatch(self, event: ops.framework.EventBase) -> None:
        """Dispatch upgrade events."""
        logger.debug(f"Dispatch upgrade: {self.unit.name}, {event}")
        dispatch = {
            UpgradeNodeRequestEvent: self.cluster_upgrades.upgrade_node_request,
            UpgradeNodeDoneEvent: self.cluster_upgrades.upgrade_node_done,
        }
        hdlr = dispatch.get(type(event))
        if not hdlr:
            logger.debug(f"Unhandled event: {event}")
            return
        with sunbeam_guard.guard(self, "Upgrading"):
            hdlr(event)

    def configure_app_leader(self, event: ops.framework.EventBase) -> None:
        """Configure the leader unit."""
        logger.debug(f"Configure leader for {event.__repr__}")
        if not self.is_leader_ready():
            if self.model.config.get("wait-to-adopt"):
                logger.info("skipping configure until microceph adopts a remote ceph cluster")
                return

            logger.debug("Bootstrapping MicroCeph cluster")
            self.bootstrap_cluster(event)
            # Record in the same hook that bootstrapped, so the baseline is
            # the option value bootstrap consumed ("" when it fell back to
            # the space subnet), not whatever the option reads as by the
            # time a later hook happens to run.
            self._record_applied_public_network()

        # Handle post bootstrap
        self._handle_post_bootstrap_config(event)

    def _handle_post_bootstrap_config(self, event: ops.framework.EventBase) -> None:
        """Run the post-bootstrap config handlers shared by all bootstrap paths.

        Both configure_app_leader and handle_ceph_adopt must run these; keeping
        one list stops the two paths drifting apart.
        """
        self.handle_config_leader_set_ready()
        self.handle_config_leader_cluster_network(event)
        self.handle_config_leader_ceph_pool_pgs(event)
        self.handle_config_rgw_service(event)
        self.handle_config_leader_charm_upgrade()
        self.handle_config_leader_new_node(event)
        self._reconcile_placement(event)

    def _get_role_assignments(self):
        """Fetch and parse OS106 assignments from the role-assignment relation."""
        relation = self.model.get_relation("role-assignment")
        if not relation:
            return None

        provider_app_data = relation.data.get(relation.app)
        if not provider_app_data:
            return None

        assignments_json = provider_app_data.get("assignments")
        if not assignments_json:
            return None

        try:
            assignments = json.loads(assignments_json)
        except (TypeError, ValueError, json.JSONDecodeError) as e:
            logger.error("Malformed role-assignment assignments data: %s", e)
            raise

        if not isinstance(assignments, dict):
            logger.warning("Assignments must be a dictionary")
            return None

        ret = {}
        for unit_name, assignment in assignments.items():
            if not isinstance(assignment, dict):
                logger.warning("Assignment for %s must be a dictionary", unit_name)
                return None
            ret[unit_name] = UnitRoleAssignment.from_dict(assignment)

        return ret

    def _get_unit_to_hostname_map(self) -> dict:
        """Map Juju unit names to hostnames (member names) using peer relation."""
        unit_map = {self.unit.name: gethostname()}
        peers = self.model.get_relation("peers")
        if peers:
            for unit in peers.units:
                hostname = peers.data[unit].get(unit.name)
                if hostname:
                    unit_map[unit.name] = hostname
        return unit_map

    def _parse_assignment(self, assignment, unit_name, unit_to_address):
        """Fetch and parse RGW and NFS placements for a gateway role."""
        roles = assignment.roles
        if "gateway" not in roles:
            return False, []

        workload_params = assignment.workload_params or {}
        flavors = workload_params.get("flavors")
        if not isinstance(flavors, list) or not flavors:
            logger.warning("Gateway role assigned but 'flavors' is missing or invalid")
            return False, []

        rgw = "rgw" in flavors
        nfs = []

        if "nfs" in flavors:
            nfs_cluster_id = workload_params.get("nfs-cluster-id")
            if isinstance(nfs_cluster_id, str) and nfs_cluster_id:
                bind_address = unit_to_address.get(unit_name) or ""
                if bind_address:
                    nfs.append(
                        {
                            "group_id": "role-" + nfs_cluster_id,
                            "bind_address": bind_address,
                        }
                    )
                else:
                    logger.warning("Unresolved NFS bind address")
            else:
                logger.warning("Invalid NFS assignment: %s" % workload_params)

        return rgw, nfs

    def _get_unit_to_address_map(self) -> dict:
        """Map Juju unit names to NFS or public addresses (bind addresses) using peer relation."""
        unit_to_address = {}

        # Local unit address resolution
        nfs_addr = get_nfs_space_address(self.model)
        if nfs_addr:
            unit_to_address[self.unit.name] = nfs_addr
        else:
            binding = self.model.get_binding("public")
            if binding:
                unit_to_address[self.unit.name] = str(binding.network.bind_address)

        # Peer units address resolution
        peers = self.model.get_relation("peers")
        if peers:
            for unit in peers.units:
                # Prefer the peer's advertised nfs-address, then public-address
                addr = peers.data[unit].get("nfs-address") or peers.data[unit].get(
                    "public-address"
                )
                if addr:
                    unit_to_address[unit.name] = addr
        return unit_to_address

    def _build_placement_policy_members(
        self,
        assignments: dict,
        unit_to_hostname: dict,
        unit_to_address: dict,
        rgw_supported: bool,
    ) -> dict:
        """Build the complete policy after every target passes the readiness gate."""
        members = {}
        for unit_name, assignment in assignments.items():
            hostname = unit_to_hostname[unit_name]

            roles = assignment.roles
            status = assignment.status

            # Default values.
            control, storage, rgw, nfs = (False, False, False, [])

            if status == "assigned":
                control = "control" in roles
                storage = "storage" in roles
                rgw, nfs = self._parse_assignment(assignment, unit_name, unit_to_address)

            members[hostname] = {
                "control": control,
                "storage_eligible": storage,
                "rgw": self._rgw_placement(rgw) if rgw_supported else rgw,
                "nfs": nfs,
            }
        return members

    def _delete_placement_policy(self) -> None:
        """Clear active placement policy from the snap."""
        logger.info("role-managed disabled; clearing any active placement policy from the snap")
        try:
            client = microceph.Client.from_socket()
            client.cluster.delete_placement()
        except Exception as e:
            logger.error("Failed to delete/clear placement policy from the snap: %s", e)

    def _check_assignments_frozen(self, assignments: dict) -> bool:
        """Check if any assignment is in a pending or error state."""
        for unit_name, assignment in assignments.items():
            status = assignment.status
            if status in ("pending", "error"):
                logger.info(
                    "Role-assignment for %s is '%s'; freezing placement policy until assigned.",
                    unit_name,
                    status,
                )
                return True
        return False

    def _apply_placement_policy(
        self, policy: dict, event: ops.framework.EventBase, fatal=True
    ) -> None:
        """Apply placement policy to the snap."""
        try:
            client = microceph.Client.from_socket()
            client.cluster.apply_placement(policy)
            logger.info("Successfully applied role-managed placement policy: %s", policy)
        except Exception as e:
            logger.error("Failed to apply role-managed placement policy to the snap: %s", e)
            if not fatal:
                return
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                "waiting for microceph snap API to apply placement policy"
            )

    def _get_placement_unit_to_hostname_map(
        self, assignments: dict, event: ops.framework.EventBase
    ) -> dict:
        """Resolve eligible targets, waiting until every requested member is known."""
        unit_to_hostname = self._get_unit_to_hostname_map()
        # A peer can advertise its hostname before joining MicroCeph. Every role
        # needs both signals, not just RGW. The local member is already bootstrapped
        # before placement runs; peers must explicitly confirm their membership.
        joined_units = {self.unit.name}
        peers = self.model.get_relation("peers")
        if peers:
            joined_units.update(
                unit.name for unit in peers.units if peers.data[unit].get("joined") == "true"
            )
        eligible_units = {
            unit_name: hostname
            for unit_name, hostname in unit_to_hostname.items()
            if unit_name in joined_units
        }
        waiting_units = assignments.keys() - eligible_units.keys()
        if waiting_units:
            # Treat the update as one batch across all roles. Omitting an unready
            # NFS replacement, for example, could remove NFS from its old host
            # without including its destination. Preserve the complete current
            # policy until every explicitly requested target is ready.
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                "waiting for placement members: " + ", ".join(sorted(waiting_units))
            )
        return eligible_units

    def _reconcile_placement(self, event: ops.framework.EventBase) -> None:
        """Reconcile control, storage, and gateway placement, including RGW frontend intent."""
        if not self.unit.is_leader():
            return

        if not self.role_managed_enabled():
            self._delete_placement_policy()
            return

        # Check if relation is completely gone (Deliberate administrative removal)
        relation = self.model.get_relation("role-assignment")
        if relation is None:
            logger.warning(
                "role-assignment relation is gone; standing down placement to secure lockdown"
            )
            try:
                self._apply_placement_policy({"mode": "reconcile", "members": {}}, event, False)
            except Exception:
                raise sunbeam_guard.BlockedExceptionError(
                    "Failed to set placement policy; manual override needed"
                )
            return

        logger.info("Reconciling role-managed placement policy")
        try:
            assignments = self._get_role_assignments()
        except (TypeError, ValueError, json.JSONDecodeError) as e:
            logger.warning("Malformed assignments JSON: %s", e)
            self.status.set(BlockedStatus("Malformed role-assignment assignments data"))
            return

        # Check if relation exists but data is temporarily missing (Transient flap)
        if assignments is None:
            logger.warning(
                "Active role-assignment relation has empty/missing assignment data; freezing placement policy to prevent disruption."
            )
            return

        if self._check_assignments_frozen(assignments):
            return

        rgw_supported = (
            self._check_placement_capabilities(assignments, event) if assignments else False
        )
        unit_to_hostname = self._get_placement_unit_to_hostname_map(assignments, event)

        unit_to_address = self._get_unit_to_address_map()

        members = self._build_placement_policy_members(
            assignments, unit_to_hostname, unit_to_address, rgw_supported
        )
        policy = {"mode": "reconcile", "members": members}
        self._apply_placement_policy(policy, event)
        self._refresh_traefik_route()

    def _on_role_assignment_changed(self, event):
        """Handle role-assignment changed event."""
        self.configure_charm(event)
        self.storage._on_config_changed_osd_devices(event)

    def _on_role_assignment_revoked(self, event):
        """Handle role-assignment revoked event."""
        self.configure_charm(event)
        self.storage._on_config_changed_osd_devices(event)

    def _rgw_placement(self, enabled: bool) -> dict:
        """Build the RGW object of a member's placement entry."""
        if not enabled:
            return {"enabled": False}
        # TLS is terminated at the traefik ingress, so the gateway serves
        # plaintext on the port traefik routes to.
        return {"enabled": True, "ssl": False, "port": self.rgw_port}

    def _get_snap_capabilities(self, event: ops.framework.EventBase) -> List[str]:
        """List the capability markers of the local snap."""
        try:
            return microceph.Client.from_socket().cluster.get_capabilities()
        except ClusterServiceUnavailableException as e:
            logger.warning("Could not read snap capabilities: %s", e)
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                "waiting for microceph snap API to read capabilities"
            )
        except HTTPError as e:
            if getattr(e.response, "status_code", None) == 404:
                # Snaps older than CE142 have no capabilities endpoint.
                return []
            logger.warning("Could not read snap capabilities: %s", e)
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                "waiting for microceph snap API to read capabilities"
            ) from e
        except ValueError as e:
            logger.warning("Invalid snap capabilities response: %s", e)
            return []

    def _check_placement_capabilities(
        self, assignments: dict, event: ops.framework.EventBase
    ) -> bool:
        """Require RGW-capable snaps only when a gateway is requested."""
        capabilities = self._get_snap_capabilities(event)
        wants_rgw = any(
            self._assignment_wants_rgw(assignment) for assignment in assignments.values()
        )
        if wants_rgw and DECLARATIVE_PLACEMENT_CAPABILITY not in capabilities:
            raise sunbeam_guard.BlockedExceptionError(
                "microceph snap does not support role-managed placement"
            )

        rgw_supported = PLACEMENT_RGW_CAPABILITY in capabilities
        if wants_rgw and not rgw_supported:
            raise sunbeam_guard.BlockedExceptionError(
                "microceph snap does not support RGW placement"
            )
        return rgw_supported

    def configure_app_non_leader(self, event: ops.framework.EventBase) -> None:
        """Configure the non leader unit."""
        super().configure_app_non_leader(event)

        logger.debug(f"Configure non leader for {event.__repr__}")
        # MicroClusterNodeAddedEvent triggered only when token is present.
        if isinstance(event, MicroClusterNodeAddedEvent):
            self.cluster_nodes.join_node_to_cluster(event)

        if not self.peers.interface.state.joined:
            # deferral not needed as join token is not yet received.
            raise sunbeam_guard.WaitingExceptionError("waiting to join cluster")

        # Gate active status on the local microceph daemon being fully
        # bootstrapped. ``microceph cluster join`` returns as soon as the
        # dqlite membership is recorded, but the Ceph services (mon/mgr/mds)
        # are started asynchronously and the daemon reports "Daemon not yet
        # initialized" until they are up. Without this gate the unit is marked
        # active before it can actually serve requests. The event is deferred
        # so readiness is re-checked on a later hook; ``join_node_to_cluster``
        # short-circuits on retry so the join is never re-issued.
        # https://github.com/canonical/charm-microceph/issues/80
        if not microceph.is_ready():
            logger.info("microceph daemon not ready after join, deferring")
            event.defer()
            raise sunbeam_guard.WaitingExceptionError("waiting for microceph daemon to bootstrap")

        # Proceed with post join activities
        self.handle_config_rgw_service(event)

    def _get_space_subnet(self, space: str):
        """Get the first available subnet in the network space."""
        space_nets = self.model.get_binding(binding_key=space).network.interfaces
        if space_nets:
            return space_nets[0].subnet

    def _get_network_config(self, option: str) -> str:
        """Fetch and validate a network config option, as a comma-delimited string.

        :param option: ceph-public-network or ceph-cluster-network
        :raises BlockedExceptionError: if any subnet in the option is malformed.
            A bad entry blocks rather than being skipped, so a typo can never
            silently bootstrap the cluster onto a subset of the intended networks.
        """
        value = self.model.config.get(option) or ""
        if not value:
            return ""

        try:
            networks = utils.parse_networks(value)
        except ValueError as e:
            raise sunbeam_guard.BlockedExceptionError(f"Invalid config {option}: {e}")

        return ",".join(networks)

    def _get_bootstrap_params(self) -> dict:
        """Fetch bootstrap parameters."""
        micro_ip = cluster_net = public_net = ""
        snap_channel = snap.SnapCache()["microceph"].channel

        if "quincy" in snap_channel:
            # some quincy snap revisions do not support network configuration.
            # Judge the options by their parsed value, like everywhere else,
            # so whitespace-only input still counts as unset.
            if self._get_network_config(PUBLIC_NETWORK_CONFIG) or self._get_network_config(
                CLUSTER_NETWORK_CONFIG
            ):
                # Block rather than silently bootstrap without the requested
                # networks: the recorded baseline would claim they were applied.
                raise sunbeam_guard.BlockedExceptionError(
                    f"neither {PUBLIC_NETWORK_CONFIG} nor {CLUSTER_NETWORK_CONFIG} are "
                    "supported on quincy snap channels, unset them"
                )
            logger.warning("Juju spaces incompatible with quincy revision snaps")
            return {}

        availability_zone = os.environ.get("JUJU_AVAILABILITY_ZONE", "")

        # Read config outside the try block: the `finally: return` below would
        # swallow the BlockedExceptionError raised on a malformed subnet.
        public_net_cfg = self._get_network_config(PUBLIC_NETWORK_CONFIG)
        cluster_net_cfg = self._get_network_config(CLUSTER_NETWORK_CONFIG)

        try:
            # Public Network: operator config wins, else the leader's space subnet.
            public_net = public_net_cfg or self._get_space_subnet(space="public") or ""
            # Cluster Network
            cluster_net = cluster_net_cfg or self._get_space_subnet(space="cluster") or ""
            # MicroCeph IP
            micro_ip = self.model.get_binding(binding_key="admin").network.bind_address

            logger.info(
                {
                    "snap-channel": snap_channel,
                    "public_net": public_net,
                    "cluster_net": cluster_net,
                    "micro_ip": micro_ip,
                    "availability_zone": availability_zone,
                }
            )
        except ops.model.ModelError as e:
            logger.exception(e)
        finally:
            return {
                "public_net": format(public_net),
                "cluster_net": format(cluster_net),
                "micro_ip": format(micro_ip),
                "availability_zone": availability_zone,
            }

    def adopt_cluster(self, fsid, mon_hosts, admin_key):
        """Bootstrap Microceph cluster using external ceph cluster."""
        try:
            network_params = self._get_bootstrap_params()
            applied = microceph.adopt_ceph_cluster(
                fsid=fsid,
                mon_hosts=mon_hosts,
                admin_key=admin_key,
                micro_ip=network_params.get("micro_ip", ""),
                public_net=network_params.get("public_net", ""),
                cluster_net=network_params.get("cluster_net", ""),
                availability_zone=network_params.get("availability_zone", ""),
            )
            self.peers.interface.mark_joined()
            if applied.get("availability_zone"):
                self.peers.set_app_data({"cluster_uses_az": "true"})
            # Same-hook baseline recording, as in the bootstrap path.
            self._record_applied_public_network()
            logger.debug("microceph bootstrapped successfully via adopt-ceph")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            if "Unable to initialize cluster: Database is online" in str(e.stderr):
                logger.info("microceph is already bootstrapped, ignore failure.")
                self.peers.interface.mark_joined()
                # A retry of the hook that adopted but died before recording:
                # record now, or handle_config_leader_set_ready's upgrade
                # fallback would stamp "" and block the unchanged option.
                self._record_applied_public_network()
                return

            logger.exception("microceph adopt failed:")
            raise

    def bootstrap_cluster(self, event: ops.framework.EventBase) -> None:
        """Bootstrap microceph cluster."""
        try:
            params = self._get_bootstrap_params()
            applied = microceph.bootstrap_cluster(**params)
            logger.debug(f"Successfully bootstrapped with params {params}")
            self.peers.interface.mark_joined()
            if applied.get("availability_zone"):
                self.peers.set_app_data({"cluster_uses_az": "true"})
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.warning(e.stderr)
            error_already_exists = "Unable to initialize cluster: Database is online"
            error_socket_not_exists = "dial unix /var/snap/microceph/common/state/control.socket: connect: no such file or directory"

            if error_socket_not_exists in e.stderr:
                event.defer()
                raise sunbeam_guard.WaitingExceptionError("waiting for snap")

            if error_already_exists not in e.stderr:
                raise e
            self.peers.interface.mark_joined()

    def remove_rgw_configs(self, event: ops.framework.EventBase) -> None:
        """Remove RGW configs."""
        if not self.unit.is_leader():
            logger.debug("Not a leader unit, skipping setting rgw config")
            return

        configs = [
            "rgw_keystone_url",
            "rgw_keystone_admin_user",
            "rgw_keystone_admin_password",
            "rgw_keystone_admin_domain",
            "rgw_keystone_admin_project",
            "rgw_keystone_accepted_roles",
            "rgw_keystone_accepted_admin_roles",
            "rgw_keystone_token_cache_size",
            "rgw_keystone_verify_ssl",
            "rgw_keystone_service_token_enabled",
            "rgw_keystone_service_token_accepted_roles",
            "rgw_s3_auth_use_keystone",
            "rgw_swift_account_in_url",
            "rgw_keystone_implicit_tenants",
            "rgw_swift_versioning_enabled",
        ]

        logger.info("Removing RGW Cluster configs")
        microceph.delete_cluster_configs(configs)

    def configure_rgw_service(self, event: ops.framework.EventBase) -> None:
        """Configure RGW service."""
        if not self.unit.is_leader():
            logger.debug("Not a leader unit, skipping setting rgw config")
            return

        configs = {}
        contexts = self.contexts()
        if self.id_svc.ready:
            try:
                configs = {
                    "rgw_keystone_url": self.id_svc.interface.internal_auth_url.removesuffix("v3"),
                    "rgw_keystone_admin_user": self.id_svc.interface.service_user_name,
                    "rgw_keystone_admin_password": self.id_svc.interface.service_password,
                    "rgw_keystone_admin_domain": self.id_svc.interface.service_domain_name,
                    "rgw_keystone_admin_project": self.id_svc.interface.service_project_name,
                    "rgw_keystone_accepted_roles": "Member,member",
                    "rgw_keystone_accepted_admin_roles": f"{self.id_svc.interface.admin_role},ResellerAdmin",
                    "rgw_keystone_token_cache_size": "500",
                    "rgw_keystone_service_token_enabled": str(True).lower(),
                    "rgw_keystone_service_token_accepted_roles": self.id_svc.interface.admin_role,
                    "rgw_s3_auth_use_keystone": str(True).lower(),
                    "rgw_swift_versioning_enabled": str(True).lower(),
                }

                namespace_projects = self.leader_get("namespace-projects")
                if namespace_projects and json.loads(namespace_projects):
                    configs.update(
                        {
                            "rgw_swift_account_in_url": str(True).lower(),
                            "rgw_keystone_implicit_tenants": str(True).lower(),
                        }
                    )

                if getattr(contexts.receive_ca_cert, "ca_bundle", None):
                    configs["rgw_keystone_verify_ssl"] = str(True).lower()
                else:
                    configs["rgw_keystone_verify_ssl"] = str(False).lower()

                logger.info("Updating RGW Cluster configs")
                microceph.update_cluster_configs(configs)
            except (AttributeError, KeyError) as e:
                logger.warning(f"Not configuring rgw: {str(e)}")
        else:
            self.remove_rgw_configs(event)

    def _update_service_endpoints(self):
        try:
            if self.id_svc.update_service_endpoints:
                logger.debug("Updating service endpoints after ingress relation changed")
                self.id_svc.update_service_endpoints(self.service_endpoints)
        except (AttributeError, KeyError) as e:
            # Ignore AttributeError and KeyError as the exceptions are raised
            # if integration with identity_service is not yet set.
            logger.warning(f"Identity service relation not integrated: {str(e)}")

    def handle_traefik_ready(self, event: ops.framework.EventBase):
        """Handle Traefik route ready callback."""
        if utils.is_departing(self.app):
            logger.debug("Application is being removed; skipping traefik route update")
            return

        if not self.unit.is_leader():
            logger.debug("Not a leader unit, not updating traefik route config")
            return

        if self._refresh_traefik_route():
            if self.traefik_route_rgw.ready:
                if self.rgw_requested():
                    self.configure_rgw_service(event)
                self._update_service_endpoints()

    def _refresh_traefik_route(self) -> bool:
        """Submit the RGW route to traefik; return whether the relation is ready."""
        if not self.unit.is_leader():
            return False

        if not (self.traefik_route_rgw and self.traefik_route_rgw.interface.is_ready()):
            return False

        config = self.traefik_config
        if config is None:
            logger.warning("RGW backends unknown; keeping the current traefik route")
        else:
            logger.debug("Sending traefik config for rgw interface")
            self.traefik_route_rgw.interface.submit_to_traefik(config=config)
        return True

    def post_config_setup(self):
        """Configuration steps after services have been setup."""
        super().post_config_setup()

    # Callbacks for relation handlers
    def handle_ceph_adopt(self, event) -> None:
        """Callback for interface ceph-admin."""
        # Handle post bootstrap
        logger.debug(f"Handle ceph adopt for {event.__repr__}")
        if self.is_leader_ready():
            logger.debug("Leader already configured, ignoring adopt request")
            return

        # Mark unit as bootstrapped (required for bootstrapped() check)
        self._state.unit_bootstrapped = True
        # The post-bootstrap handlers report retryable conditions by raising
        # waiting/blocked; configure_charm runs them under the base class's
        # guard, so run them under one here too, or a raise would error the
        # hook (and the active statuses below must not paper over it).
        with sunbeam_guard.guard(self, "Adopting existing Ceph cluster"):
            self._handle_post_bootstrap_config(event)
            self.cos_agent._on_refresh(event)
            # Clear any blocked status and set to active (similar to configure_charm)
            self.bootstrap_status.set(ActiveStatus())
            self.status.set(ActiveStatus("charm is ready"))

    def handle_rh_cb_noop(self, event) -> None:
        """Callback for interface ceph."""
        # add a logger debug print for the event name and noop
        logger.debug(f"Callback for {event.relation.name} interface, (noop)")

    # Helpers for charm configuration logic
    def handle_config_leader_set_ready(self):
        """Configure leader as ready."""
        logger.debug("Configuring leader as ready")
        self.set_leader_ready()
        if self.leader_get("namespace-projects") is None:
            self.leader_set(
                {"namespace-projects": json.dumps(self.model.config.get("namespace-projects"))}
            )
        if self.leader_get(PUBLIC_NETWORK_CONFIG) is None:
            # The bootstrap and adopt paths record the value they consumed, so
            # reaching here means the cluster was bootstrapped by a charm
            # revision that predates the option and nothing was ever applied.
            # Record "" (not the current config): a value set only after such
            # an upgrade must block rather than masquerade as applied, since
            # microceph cannot change public_network on a running cluster.
            self.leader_set({PUBLIC_NETWORK_CONFIG: json.dumps("")})

    def _record_applied_public_network(self) -> None:
        """Record the public network consumed at bootstrap, for check_configs.

        First write wins: the baseline must keep describing what bootstrap
        consumed even when this is re-run by a retried hook or a repeated
        event after the option changed. A retry that reaches this only via
        the "already bootstrapped" swallow can still record a value newer
        than the one bootstrap really consumed if the option changed while
        the unit sat in error; the true value is unrecoverable then, and the
        current config is the closest available approximation.

        Recorded as JSON so an unset option ("") stays distinguishable from a
        key that was never written, which peer data cannot express.
        """
        if self.leader_get(PUBLIC_NETWORK_CONFIG) is not None:
            return
        self.leader_set(
            {PUBLIC_NETWORK_CONFIG: json.dumps(self._get_network_config(PUBLIC_NETWORK_CONFIG))}
        )

    def handle_config_leader_cluster_network(self, event: ops.framework.EventBase) -> None:
        """Apply the configured cluster network to the running cluster.

        Unlike public_network, cluster_network can be set on a bootstrapped
        cluster, so it is reconciled on every config-changed rather than only at
        bootstrap. When the value changed, microceph restarts the affected
        services (the momentary service disruption the config option warns
        about).

        The last value this handler applied is tracked in peer data: an
        unchanged option is a no-op without touching the daemon, clearing the
        option after it was set reverts the cluster network to the fallback
        subnet (the leader's subnet in the cluster space), and an option that
        was never set leaves whatever bootstrap applied untouched.

        A pending change that cannot be applied yet defers AND raises waiting:
        the defer gets the event re-delivered, and the raise stops the
        reconcile from ending in active, which would misreport a cluster whose
        requested network is not in effect (the caller's guard turns the raise
        into a waiting status).
        """
        configured = self._get_network_config(CLUSTER_NETWORK_CONFIG)
        recorded = self.leader_get(CLUSTER_NETWORK_CONFIG)
        applied = json.loads(recorded) if recorded else ""

        if configured == applied:
            # Nothing to reconcile. Returning before any daemon call also
            # keeps a steady-state reconcile independent of transient daemon
            # unavailability.
            logger.debug("Cluster network config unchanged, nothing to reconcile")
            return

        cluster_net = configured
        if not configured:
            subnet = self._get_space_subnet(space="cluster")
            if subnet is None:
                # Possibly a transient binding-resolution gap: retry on a
                # later hook rather than silently abandoning the revert.
                event.defer()
                raise sunbeam_guard.WaitingExceptionError(
                    f"No subnet in the cluster space, revert of cluster network {applied} pending"
                )
            cluster_net = str(subnet)
            logger.info(f"Cluster network cleared, reverting to fallback subnet {cluster_net}")

        if not self.ready_for_service():
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                f"MicroCeph not ready, update of cluster network to {cluster_net} pending"
            )

        logger.debug(f"Configuring cluster network {cluster_net}")
        try:
            microceph.update_cluster_configs({"cluster_network": cluster_net})
        except ClusterServiceUnavailableException as e:
            logger.warning(str(e))
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                f"Cluster service unavailable, update of cluster network to {cluster_net} pending"
            )
        except UnrecognizedClusterConfigOption as e:
            # Not transient: the running microceph rejects the option, so
            # deferring would retry forever. Block until the operator unsets.
            raise sunbeam_guard.BlockedExceptionError(
                f"microceph rejected cluster_network ({e}), unset {CLUSTER_NETWORK_CONFIG}"
            )
        self.leader_set({CLUSTER_NETWORK_CONFIG: json.dumps(configured)})

    def handle_config_leader_ceph_pool_pgs(self, event) -> None:
        """Configure Ceph."""
        logger.debug("Configuring ceph pool replication and pgs")
        if not self.ready_for_service():
            event.defer()
            return

        try:
            default_rf = int(self.model.config.get("default-pool-size"))
        except (TypeError, ValueError) as e:
            logger.error("Invalid value for 'default-pool-size': %s", e)
            raise sunbeam_guard.BlockedExceptionError(
                "Invalid configuration: 'default-pool-size' must be an integer"
            )

        try:
            microceph.set_pool_size("", default_rf)

            # NOTE(utkarshbhatthere): Smaller sunbeam clusters with 3 nodes (and OSDs) and
            # data pools (bulk) for glance, cinder-ceph, gnocchi, rgw, etc will always
            # exhaust the max limit of 250 per OSD. Having a larger limit is preferable
            # over decreasing min_pg for all the pools because the later will reduce distribution
            # in larger clusters.
            ceph.ceph_config_set("global", "mon_max_pg_per_osd", str(MAX_PG_PER_OSD))
        except subprocess.CalledProcessError as e:
            if "unknown command" in e.stderr:
                # Instead of checking for Reef+ in the channel, we run the
                # command and then check against the error message. If the
                # above string is found, then the command isn't present
                # in microceph. Note that we only fail if the replication
                # factor isn't 3, as that is the default, and we run this
                # method on configuration changes.
                if default_rf != 3:
                    event.set_results(
                        {"message": "cannot set pool size: command not supported by microceph"}
                    )
                    event.fail()
                return
            # set-rf is idempotent and this handler re-runs on every
            # config-changed, so a transient failure here (typically the
            # daemon restarting mid snap-upgrade) is retried on a later hook
            # instead of leaving the leader permanently blocked with no
            # further event to recover it.
            # https://github.com/canonical/charm-microceph/issues/358
            logger.warning("Failed to set pool replication factor, deferring: %s", e)
            event.defer()
            raise sunbeam_guard.WaitingExceptionError(
                "waiting for microceph daemon to set pool replication factor"
            )

    def handle_config_rgw_service(self, event: ops.framework.EventBase) -> None:
        """Enable/Disable RGW service."""
        logger.debug("Configuring RGW service")
        try:
            if self.role_managed_enabled():
                # The placement policy owns every gateway in role-managed
                # mode. A local enable or disable would be silently undone
                # by the next policy PUT, so only the cluster-wide RGW
                # configs are handled here.
                if self.model.config.get("enable-rgw"):
                    logger.warning("enable-rgw is ignored while role-managed is enabled")
                if self.rgw_requested():
                    self.configure_rgw_service(event)
                else:
                    self.remove_rgw_configs(event)
                self.handle_traefik_ready(event)
                return

            enabled = microceph.is_rgw_enabled(gethostname())
            logger.info(f"Microceph RGW enabled: {enabled}")
            if self.model.config.get("enable-rgw") == "*":
                self.configure_rgw_service(event)
                if not enabled:
                    logger.info("Enabling RGW service")
                    microceph.enable_rgw()
            else:
                if enabled:
                    logger.info("Disabling RGW service")
                    microceph.disable_rgw()
                self.remove_rgw_configs(event)

            # Update traefik lb members
            self.handle_traefik_ready(event)
        except ClusterServiceUnavailableException as e:
            logger.warning(str(e))
            event.defer()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.warning(e.stderr)
            raise e

    def handle_config_leader_charm_upgrade(self) -> None:
        """Handle Charm upgrade events."""
        logger.debug("Handling charm upgrade configuration")
        snap_chan = self.model.config.get("snap-channel")

        if self.cluster_upgrades.upgrade_requested(snap_chan):
            if self.cluster_upgrades.peer_int.get_upgrade_info():
                return
            ok, msg = self.cluster_upgrades.can_upgrade_charm_payload(snap_chan)
            if not ok:
                raise sunbeam_guard.BlockedExceptionError(msg)
            self.cluster_upgrades.init_upgrade(snap_chan)

    def handle_config_leader_new_node(self, event: ops.framework.EventBase) -> None:
        """Handle new node configuration."""
        logger.debug("Handling new node configuration")
        if isinstance(event, MicroClusterNewNodeEvent):
            logger.debug(f"Generating join token for {event.unit.name}")
            self.cluster_nodes.add_node_to_cluster(event)


if __name__ == "__main__":  # pragma: no cover
    main(MicroCephCharm)
