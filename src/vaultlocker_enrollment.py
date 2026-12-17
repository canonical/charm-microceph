# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Durable checkpoints for Vaultlocker disk adds, independent of Juju hook commit."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

_CHECKPOINT_PHASES = {"enrolling", "enrollment-rejected", "add-succeeded"}


def read_checkpoint(path: Path) -> dict[str, str] | None:
    """Return a valid disk-add checkpoint, or None if no add has started."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or set(data) != {"phase", "mapper_path", "luks_uuid"}
        or not all(isinstance(value, str) and value for value in data.values())
        or data["phase"] not in _CHECKPOINT_PHASES
    ):
        raise ValueError("invalid Vaultlocker disk-add checkpoint")
    return data


def write_checkpoint(path: Path, checkpoint: dict[str, str]) -> None:
    """Commit a non-secret disk-add checkpoint before proceeding with the hook."""
    # The unit's agent directory survives hook failure and charm refresh. Juju
    # serializes hooks for the unit; replace the file rather than updating in place.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        temporary_path = Path(tmp.name)
        try:
            json.dump(checkpoint, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
