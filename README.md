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

## Minor snap upgrades

Run `juju run microceph/leader cluster-snap-refresh` to refresh the MicroCeph snap
without changing `snap-channel` or lifting the automatic refresh hold.

The action refreshes the leader first, then hands off to the existing rolling
upgrade process. The action can finish before the peers do. Each unit refreshes
to the revision available in the channel when its turn comes.

Before refreshing, each unit shows **Waiting** if it needs to wait for `HEALTH_OK`
(up to 5 minutes). It then shows **Maintenance** while refreshing and verifying
Ceph recovery (up to 15 minutes for three consecutive healthy checks). Recovery
within either window lets the rollout continue automatically.

If a check times out or the refresh fails, the affected unit shows **Blocked** and
no later unit starts. Fix the underlying problem, wait for `HEALTH_OK`, then rerun
`cluster-snap-refresh` on the leader to retry the paused unit without revisiting
units that completed their turns. Use `juju status` and the unit logs to monitor
progress. Avoid scaling the cluster or manually refreshing snaps during the rollout.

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
juju config microceph osd-devices="eq(@type,'nvme')"
juju config microceph osd-devices="and(eq(@type,'ssd'), ge(@size,100GiB))"
juju config microceph osd-devices="eq(@devnode,'/dev/sdb')"
```

To control device enrollment behavior, set `device-add-flags`:

- `wipe:osd` wipes non-pristine devices before enrollment.
- `encrypt:osd` enables encryption for matched devices.

Example:

```
juju config microceph device-add-flags="wipe:osd,encrypt:osd"
```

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

