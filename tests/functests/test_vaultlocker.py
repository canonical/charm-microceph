# Copyright 2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Provision external LUKS OSDs, reconnect Vaultlocker and verify boot recovery."""

import json
import logging
from pathlib import Path
from shlex import quote
from uuid import uuid4

import jubilant

from tests import helpers
from tests.functests.conftest import APP_NAME, VM_CONSTRAINTS
from tests.helpers import lxd

logger = logging.getLogger(__name__)
UNIT = "microceph/0"
ENDPOINTS = ("microceph:encrypted-device", "vaultlocker:encrypted-device")
RADOS = "sudo timeout 30 microceph.rados -p scratch"


def _authorize_vault(juju: jubilant.Juju):
    status = juju.wait(
        lambda s: "initialize Vault" in s.get_units("vault")["vault/0"].workload_status.message,
        error=jubilant.any_error,
    )
    address = status.get_units("vault")["vault/0"].public_address
    # Keep the unseal key on the disposable Vault machine. Only Vault gets
    # access to the temporary authorization secret.
    token = juju.cli(
        "ssh",
        "vault/0",
        "sudo python3 -",
        address,
        stdin="""
import json, ssl, sys, urllib.request
context = ssl.create_default_context(cafile="/var/snap/vault/common/certs/ca.pem")
def put(path, **params):
    url = f"https://{sys.argv[1]}:8200/v1/sys/{path}"
    req = urllib.request.Request(url, data=json.dumps(params).encode(), method="PUT")
    return json.load(urllib.request.urlopen(req, context=context, timeout=30))
init = put("init", secret_shares=1, secret_threshold=1)
assert not put("unseal", key=init["keys"][0])["sealed"]
print(init["root_token"])
""",
    )
    secret = juju.add_secret("vault-init", {"token": token.strip()})
    try:
        juju.grant_secret(secret, "vault")
        juju.run("vault/0", "authorize-charm", {"secret-id": secret.unique_identifier})
    finally:
        juju.remove_secret(secret)


def _relation(juju, unit, endpoint="encrypted-device"):
    output = juju.cli("show-unit", unit, "--endpoint", endpoint, "--format=json")
    (relation,) = json.loads(output)[unit]["relation-info"]
    return relation


def _requests(juju, locker):
    data = _relation(juju, locker)["related-units"][UNIT]["data"]
    return json.loads(data.get("device_requests", "{}"))


def _disk_ids(juju, results):
    """Bind each provider result to a real header, open mapper and configured OSD."""
    output = juju.ssh(UNIT, "sudo microceph disk list --host-only --json")
    disks = json.loads(output)["ConfiguredDisks"]
    osds = {disk["path"]: disk["osd"] for disk in disks}
    assert len(disks) == len(osds) == len(results) == 2
    for target, result in results.items():
        assert target.startswith("/dev/disk/by-id/")
        mapper = result["mapper_path"]
        assert mapper.startswith("/dev/mapper/") and mapper in osds
        uuid = juju.ssh(UNIT, "sudo cryptsetup luksUUID", quote(target)).strip()
        assert uuid and uuid == result["luks_uuid"]
        backing = juju.ssh(UNIT, "lsblk -nsrpo PATH", quote(mapper))
        raw = juju.ssh(UNIT, "readlink -e", quote(target)).strip()
        assert raw in backing.splitlines()
    return osds


def _check_reconnect(juju, locker, results):
    original = _relation(juju, UNIT)["relation-id"]
    vault_id = _relation(juju, locker, "vault-kv")["relation-id"]
    osds = _disk_ids(juju, results)

    # Require both replicas on this single host for the write and subsequent reads.
    ceph = "sudo microceph.ceph osd"
    juju.ssh(UNIT, ceph, "crush rule create-replicated scratch default osd")
    juju.ssh(UNIT, ceph, "pool create scratch 8 8 replicated scratch")
    juju.ssh(UNIT, ceph, "pool set scratch size 2")
    juju.ssh(UNIT, ceph, "pool set scratch min_size 2")
    payload = uuid4().hex
    juju.cli("ssh", UNIT, f"{RADOS} put original -", stdin=payload)
    assert juju.ssh(UNIT, f"{RADOS} get original -") == payload

    juju.remove_relation(*ENDPOINTS)
    juju.wait(
        lambda s: not s.apps[APP_NAME].relations.get("encrypted-device")
        and "Vaultlocker relation removed" in s.get_units(APP_NAME)[UNIT].workload_status.message,
        error=jubilant.any_error,
    )
    juju.integrate(*ENDPOINTS)

    def blocked(status):
        unit = status.get_units(APP_NAME)[UNIT]
        return (
            unit.is_blocked
            and "Vaultlocker relation changed" in unit.workload_status.message
            and jubilant.all_active(status, "vaultlocker")
            and jubilant.all_agents_idle(status, APP_NAME, "vaultlocker")
        )

    status = juju.wait(blocked, error=jubilant.any_error)
    (locker,) = status.get_units("vaultlocker")
    assert _relation(juju, locker)["relation-id"] != original
    assert _relation(juju, locker, "vault-kv")["relation-id"] == vault_id
    assert _requests(juju, locker) == {}

    boot = "cat /proc/sys/kernel/random/boot_id"
    before = juju.ssh(UNIT, boot).strip()
    assert before
    juju.ssh(UNIT, "sudo systemd-run --quiet --on-active=5s /usr/bin/systemctl reboot")

    def recovered(status):
        try:
            after = juju.ssh(UNIT, boot, ssh_options=("-o", "ConnectTimeout=5")).strip()
            if not after or after == before:
                return False
            return juju.ssh(UNIT, f"{RADOS} get original -") == payload
        except jubilant.CLIError:
            return False

    juju.wait(recovered, timeout=600, delay=5, successes=1)
    assert _disk_ids(juju, results) == osds
    juju.wait(blocked, error=jubilant.any_error)
    assert _requests(juju, locker) == {}


def test_vaultlocker_osds(juju: jubilant.Juju, microceph_charm: Path):
    """Both encryption paths must survive provider reconnection and a cold mapper start."""
    juju.deploy(
        microceph_charm,
        APP_NAME,
        config={"snap-channel": "tentacle/candidate", "osd-encryption-provider": "vaultlocker"},
        constraints=VM_CONSTRAINTS,
    )
    juju.deploy("vault", channel="2.0/stable", revision=748, base="ubuntu@24.04")
    juju.deploy(
        "vaultlocker", channel="latest/edge", revision=14, config={"snap-channel": "latest/edge"}
    )
    juju.integrate("vault:vault-kv", "vaultlocker:vault-kv")
    juju.integrate(*ENDPOINTS)
    with helpers.fast_forward(juju):
        _authorize_vault(juju)
        helpers.wait_for_apps(juju, APP_NAME, "vaultlocker", "vault", timeout=1800)

    logger.info("Installed snaps: %s", juju.ssh(UNIT, "snap list microceph vaultlocker"))
    (locker,) = juju.status().get_units("vaultlocker")
    # Juju's LXD block provider uses loop volumes. Give the scratch volume a
    # persistent by-id alias based on its backing inode, independent of loop number.
    rule = (
        'KERNEL=="loop*", ATTR{loop/backing_file}=="*/volume-*", '
        'ENV{ID_LOOP_BACKING_INODE}!="", SYMLINK+="disk/by-id/juju-$env{ID_LOOP_BACKING_INODE}"'
    )
    juju.cli("ssh", UNIT, "sudo tee /etc/udev/rules.d/99-juju-osd.rules", stdin=rule + "\n")
    juju.ssh(UNIT, "sudo udevadm control --reload")
    juju.cli("add-storage", UNIT, "osd-standalone=loop,4G")
    helpers.assert_osd_count(juju, APP_NAME, expected_osds=1)
    (attached,) = _requests(juju, locker)
    assert attached.startswith("/dev/disk/by-id/juju-")

    instance = lxd.get_instance_id(juju, APP_NAME, UNIT)
    pool = lxd.get_lxd_storage_pool()
    volume = f"osd-{juju.status().model.name}"
    existing = set(lxd.list_disks(juju, UNIT))
    lxd.create_and_attach_volume(pool, volume, instance, size="4GiB")
    try:
        disk = lxd.wait_for_disk(juju, UNIT, size_pattern="4G", existing_disks=existing)
        action = juju.run(UNIT, "add-osd", {"device-id": disk, "encrypt": True})
        assert "pending" in action.results["result"]
        helpers.assert_osd_count(juju, APP_NAME, expected_osds=2)
        helpers.wait_for_apps(juju, APP_NAME, "vaultlocker")
        data = _relation(juju, UNIT)["related-units"][locker]["data"]
        results = json.loads(data["device_results"])
        assert attached in results
        assert _requests(juju, locker) == {target: {} for target in results}
        _check_reconnect(juju, locker, results)
    finally:
        lxd.cleanup_volume(pool, volume, instance)
