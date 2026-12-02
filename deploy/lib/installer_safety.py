# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Local installer evidence, independent of supplementary agreement evidence."""

import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from deploy.lib.eula import EULAError
from deploy.lib.eula_evidence import _accepted_at, _decode, _json, _utc
from deploy.lib.eula_evidence_fs import _Files
from deploy.lib.safety_notice import notice_fingerprint


def installer_acknowledgment(
    etc: Path, identity: dict[str, str], *, record: bool = False
) -> str | None:
    """Read or publish the current identity while stage 1 holds the installer lock."""
    name = sha256(notice_fingerprint(identity).encode("ascii")).hexdigest() + ".json"
    return _acknowledgment(etc, "safety", name, identity, record=record)


def installer_licensing_acknowledgment(
    etc: Path, identity: dict[str, str], *, record: bool = False, original: str | None = None
) -> str | None:
    """Reuse the actual date from a trusted status projection during migration."""
    name = sha256(_json(identity)).hexdigest() + ".json"
    return _acknowledgment(etc, "licensing", name, identity, record=record, original=original)


def _acknowledgment(
    etc: Path,
    kind: str,
    name: str,
    identity: dict[str, str],
    *,
    record: bool,
    original: str | None = None,
) -> str | None:
    create = record or original is not None
    try:
        with _Files.state_directory(etc, create=create) as state:
            if state is None:
                return None
            parent, owner = state
            with _Files.directory(parent, kind, owner, create=create) as root:
                files = _Files(root, root, owner)
                try:
                    data = _decode(files.read(root, name, 512))
                except FileNotFoundError:
                    if not create:
                        return None
                    timestamp = (
                        _utc(_accepted_at(original)) if original else _utc(datetime.now(UTC))
                    )
                    files.replace_file(name, _json({**identity, "acknowledged_at": timestamp}))
                    os.fsync(parent)
                    return timestamp
                try:
                    timestamp = _utc(_accepted_at(data.pop("acknowledged_at", None)))
                except EULAError:
                    raise EULAError(f"Invalid installer {kind} acknowledgment timestamp") from None
                if data != identity:
                    raise EULAError(f"Invalid installer {kind} acknowledgment evidence")
                os.fsync(root)
                os.fsync(parent)
                return timestamp
    except FileNotFoundError:
        if not create:
            return None
        raise EULAError(f"Could not save local installer {kind} acknowledgment") from None
    except OSError:
        raise EULAError(f"Protected installer {kind} evidence is inaccessible or unsafe") from None
