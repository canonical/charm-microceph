<a href="https://charmhub.io/microceph">
    <img alt="" src="https://charmhub.io/microceph/badge.svg" />
</a>
<br>
<a href="https://charmhub.io/microceph">
  <img alt="" src="https://charmhub.io/static/images/badges/en/charmhub-black.svg" />
</a>

# Overview

A charming way to deploy the microceph snap.

[MicroCeph](https://snapcraft.io/microceph) is a lightweight way to deploy Ceph cluster in
reliable and resilient distributed storage.

The microceph charm deploys the microceph snap and can scale out to form a
Ceph cluster with [Juju](https://juju.is/).

# Usage

Please visit [charmhub](https://charmhub.io/microceph) for documentation and instructions
on consuming charmed MicroCeph.

## Availability zones

The charm configures MicroCeph with Juju availability zones (AZs)
during cluster bootstrap. When the model provider exposes an AZ for a
unit, Juju sets `JUJU_AVAILABILITY_ZONE`; the charm passes that value
to MicroCeph. MicroCeph then uses the AZ as a CRUSH failure domain so
replicas can be distributed across zones when OSDs are added.

There is no charm configuration option required for this. Place the
MicroCeph units in the desired Juju zones when deploying or scaling
the application to enable this functionality.

AZ support is enabled only for clusters bootstrapped or adopted with a MicroCeph
snap that supports `--availability-zone`. Clusters upgraded from a charm or snap
that did not use AZ support are not converted retroactively, and later joining
units will not mix AZ and non-AZ membership.

You can verify the resulting topology after adding OSDs with:

```bash
juju status
juju ssh microceph/0 -- sudo microceph.ceph osd tree
```

## OSD device configuration

The charm can automatically enroll OSDs based on a declarative match expression.
Set the `osd-devices` config option with a DSL expression that the MicroCeph snap
uses to find block devices on each unit. 

Note: for safety reasons the matching is additive only. That is,
changes in this config option will only ever add new OSDs, existing
OSDs will never be removed as a result of config changes (or clearing
of configs).

For full DSL details, see the MicroCeph reference documentation:
https://canonical-microceph.readthedocs-hosted.com/latest/reference/commands/disk/#dsl-based-device-selection

Examples:

```
juju config microceph osd-devices="or(eq(@type,'nvme'), eq(@type,'nvme-subsystem'))"
juju config microceph osd-devices="and(eq(@type,'ssd'), ge(@size,100GiB))"
juju config microceph osd-devices="eq(@devnode,'/dev/sdb')"
```

Note: use the exact values reported by `microceph disk list`. On some
systems NVMe drives are reported as `nvme-subsystem` (not `nvme`).

To control device enrollment behavior, set `device-add-flags`:

- `wipe:osd` wipes non-pristine devices before enrollment.
- `encrypt:osd` enables encryption for matched devices.

Example:

```
juju config microceph device-add-flags="wipe:osd,encrypt:osd"
```

## RGW role-managed placement

With the existing `role-managed` setting enabled, a `gateway` role assignment with `workload-params.flavors: ["rgw"]` starts RGW on that member. The MicroCeph snap must advertise `declarative-placement` and `placement-rgw`; the charm keeps routing Traefik to the gateways the snap reports running. RGW serves plaintext on port 80 behind Traefik, and `enable-rgw` is ignored while placement is role-managed.

Every role-managed placement update waits until all explicitly named targets have both a hostname and confirmed MicroCeph membership, including updates with no RGW assignments. If any target is not ready, the charm reports Waiting and defers reconciliation without replacing the current policy; it never drops an unready destination and submits the remaining changes. This prevents an RGW or NFS move from submitting the old host's removal without its replacement, and applies the same readiness requirement to control and storage assignments. Every confirmed peer join retries the whole update, while peers not named in it do not block progress.

One unready requested target therefore delays other changes in the same update. This guarantees a complete policy request, not atomic service handover or zero downtime.

The bootstrap or adoption unit publishes the same membership marker as joining peers, so subsequent leaders can still place services on it. Older seed units publish their stored membership on the next peer-relation change.

To stop RGW, keep the unit assigned but remove its gateway role or switch to another valid gateway flavor without `rgw`. Omitting a unit from the assignment snapshot or removing the provider does not change its running services; while role-managed mode remains active, an unmentioned unit cannot enroll new OSDs. The same placement policy reconciles control and storage roles alongside RGW and NFS gateway assignments.

Traefik routing is covered by event-driven Harness unit tests (`tox -e py3`) that inspect the actual relation configuration across placement and observed-service transitions. They verify that unready replacements do not displace running gateways, periodic updates follow observed service changes, and unreadable snap status preserves the last route while confirmed absence clears stale backends. This validates the charm's relation contract without deploying Kubernetes or Traefik; it does not exercise proxy traffic.

The RGW functional scenario selects `tentacle/edge` directly in its `snap_channel` fixture, both locally and in CI:

```bash
tox -e functional -- -k rgw_role_lifecycle
```

Missing `declarative-placement` or `placement-rgw` capabilities fail the scenario rather than skip it.

The lifecycle test waits for observed RGW start, explicit stop, and restart, then checks that removing the provider preserves the running gateway. It also checks that control services and the enrolled OSD survive these transitions.

## Vaultlocker OSD encryption

When related to a Vaultlocker subordinate that implements the OS116
`encrypted-device` contract, the charm can use Vaultlocker for fresh LUKS
creation and key escrow. MicroCeph only publishes stable device identities and
consumes the returned mapper path; it does not receive Vault credentials or
keys.

Before enabling this mode, select a MicroCeph snap that includes the
[external LUKS admission and OSD startup retry fixes](https://github.com/canonical/microceph/pull/929).
The charm checks the installed snap for the bundled `wipefs` probe and OSD
startup retry loop before publishing a fresh request. For example, amd64
revision 2201 includes both changes. Revision 1904 lacks them.

Enable this mode before attaching OSD storage:

```bash
juju integrate microceph:encrypted-device vaultlocker:encrypted-device
juju config microceph osd-encryption-provider=vaultlocker
juju add-storage microceph/0 osd-standalone=<storage-provider-spec>
```

The initial implementation supports fresh encryption of Juju-attached
`osd-standalone` storage and direct block-device `add-osd` requests. For a
direct device, use its stable by-id path and request encryption explicitly:

```bash
juju run microceph/0 add-osd \
  device-id=/dev/disk/by-id/wwn-0x5000c500aabbcc01 encrypt=true
```

Vaultlocker-backed `add-osd` is asynchronous: the action reports a pending
request, and MicroCeph enrolls the returned mapper after Vaultlocker publishes
its result. In Vaultlocker mode, `add-osd` rejects unencrypted devices,
`loop-spec`, and `wipe`; it also rejects `osd-devices`, `device-add-flags`,
WAL/DB devices, and existing-LUKS enrollment. MicroCeph validates the target
is stable, unmounted, not swap or root storage, and not a lower block-device
layer before publishing a request. It refuses configured OSD devices, devices
with storage signatures, and devices with non-zero data in sampled metadata
regions. A clean sample is not proof that the whole device is empty: only
offer dedicated, unused storage for fresh LUKS formatting. Keep it exclusively
assigned to the unit while the request is outstanding. Vaultlocker can act
later, for example when Vault becomes available. Detaching Juju storage
withdraws the request even if OSD cleanup fails. Withdrawal cannot cancel
formatting already underway. Direct action disks have no Juju detach event.

Before enrollment, MicroCeph checks that the requested disk backs the active
mapper and that both LUKS UUIDs match the result. In role-managed mode, the
unit must have the `storage` role to publish or enroll new requests.

A missing matching result means Vaultlocker has not completed safely; investigate
its unit status and logs rather than falling back to native `--encrypt`. If
MicroCeph explicitly rejects an OSD add, the charm can retry once the cause is
corrected and no disk record remains. If the add times out or its result is
unknown, the charm blocks that request without issuing a second add or treating
a provisional disk record as success. The charm records add intent and confirmed
outcomes independently of Juju's hook commit, so an interrupted hook can recover
a recorded success without submitting the add again. Inspect the MicroCeph daemon
logs and OSD state before attempting manual recovery of an unknown request. A
mapper that becomes available later is rechecked on `update-status`.

Do not switch the provider back to `none` or remove and recreate the integration
while Vaultlocker-managed storage remains. Recreating the integration assigns a
new relation ID. The charm stays blocked and sends no old requests, even for
the same application. An open mapper cannot establish whether Vaultlocker can
still retrieve the original key and unlock the disk at boot. Clearing the block
safely requires Vaultlocker to verify key access and boot registration for the
original LUKS UUID without formatting the device.

The strictly confined Vaultlocker snap owns boot-time unlock through its Pebble
service; MicroCeph does not create legacy `vaultlocker-decrypt@` systemd units.
Removing a request or relation does not decrypt the device or remove its
Vault-managed key.

## Terraform module

A reusable Terraform + Terragrunt module for deploying the `microceph` charm can be found in `terraform/microceph/`. See the module README for usage instructions.

## Building the charm

Build natively on the target architecture; cross-building with the `uv` plugin can
package dependencies for the wrong architecture. Ubuntu 24.04 builds remain amd64-only.
Ubuntu 26.04 builds cover amd64, arm64, s390x and ppc64el:

```bash
# Run on an arm64 host with LXD configured and Charmcraft >= 4.1 installed.
charmcraft pack -v --use-lxd --platform ubuntu-26.04-arm64
```

CI uses `.github/workflows/build.yaml` for both PR builds and releases. It builds each
platform on a matching runner, validates the complete five-charm set (including manifest
bases and native ELF architectures), then collects them into the `charms` artifact.
Publishing remains a single job targeting `tentacle/edge`. The deployment integration
suite remains on amd64; the additional architectures initially have build and artifact
validation coverage only.

## Sunbeam end-to-end test

The repository also carries an attached-model Sunbeam test flow for the self-hosted CI runner and local reproduction. Sunbeam bootstraps the model and deploys the `microceph` application; the pytest suite attaches to that existing model, refreshes the app to the local charm, and exercises the post-refresh workflow:

```bash
./tests/scripts/bootstrap_sunbeam.sh
cp ~/artifacts/microceph_ubuntu-24.04-amd64.charm .
tox -e sunbeam -- --sunbeam-model sunbeam-controller:admin/openstack-machines
```

For a one-command local wrapper, use `./tests/scripts/run_sunbeam_e2e.sh` after placing the charm artifact at `./microceph_ubuntu-24.04-amd64.charm`.
