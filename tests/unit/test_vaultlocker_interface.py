# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Smoke-test the wire contract consumed by this charm's vendored library."""

import json

import pytest
from vaultlocker_interfaces.encrypted_device import (
    DeviceRequest,
    DeviceResult,
    parse_device_results,
    serialize_device_requests,
)

TARGET = "/dev/disk/by-id/device-a"
MAPPER = "/dev/mapper/crypt-a"
LUKS_UUID = "b46066d6-92bd-4148-adeb-f1dc40d267bb"


def test_fresh_request_wire_format():
    """The principal publishes a device identity and no secret fields."""
    assert json.loads(serialize_device_requests([DeviceRequest(target=TARGET)])) == {TARGET: {}}


def test_provider_result_wire_format():
    """A provider publishes the mapper and UUID keyed by the original target."""
    raw = json.dumps({TARGET: {"mapper_path": MAPPER, "luks_uuid": LUKS_UUID}})
    assert parse_device_results(raw) == [DeviceResult(TARGET, MAPPER, LUKS_UUID)]


def test_duplicate_provider_targets_are_not_silently_overwritten():
    """The consumer must never allow ambiguous JSON to select a mapper."""
    result = json.dumps({"mapper_path": MAPPER, "luks_uuid": LUKS_UUID})
    with pytest.raises(ValueError, match="duplicate fields"):
        parse_device_results(f'{{"{TARGET}": {result}, "{TARGET}": {result}}}')
