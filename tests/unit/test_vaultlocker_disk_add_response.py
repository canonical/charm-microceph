# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Test the daemon response boundary for Vaultlocker disk-add retries."""

from unittest.mock import MagicMock

import pytest

from microceph_client import ClusterService, DiskAddRejected, RemoteException

MAPPER = "/dev/mapper/crypt-disk"


@pytest.mark.parametrize(
    "metadata",
    [{"report": []}, {"report": [{"path": "/dev/mapper/other", "report": "Failure"}]}],
    ids=["missing-report", "rejection-for-another-disk"],
)
def test_unmatched_disk_add_response_is_ambiguous(metadata):
    """Only a definitive result for the requested device can authorize retry."""
    session = MagicMock()
    session.request.return_value.json.return_value = {"type": "sync", "metadata": metadata}
    with pytest.raises(RemoteException) as exc:
        ClusterService(session, "http+unix://socket").add_osd(MAPPER)

    assert not isinstance(exc.value, DiskAddRejected)


def test_disk_add_validation_error_is_definitive():
    """A daemon validation failure confirms add did not start."""
    session = MagicMock()
    session.request.return_value.json.return_value = {
        "type": "sync",
        "metadata": {"validation_error": "unit is not eligible for OSDs"},
    }
    with pytest.raises(DiskAddRejected, match="unit is not eligible"):
        ClusterService(session, "http+unix://socket").add_osd(MAPPER)
