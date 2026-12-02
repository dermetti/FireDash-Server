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
    try:
        with _Files.state_directory(etc, create=record) as state:
            if state is None:
                return None
            parent, owner = state
            with _Files.directory(parent, "safety", owner, create=record) as root:
                files = _Files(root, root, owner)
                try:
                    data = _decode(files.read(root, name, 512))
                except FileNotFoundError:
                    if not record:
                        return None
                    timestamp = _utc(datetime.now(UTC))
                    files.replace_file(name, _json({**identity, "acknowledged_at": timestamp}))
                    os.fsync(parent)
                    return timestamp
                try:
                    timestamp = _utc(_accepted_at(data.pop("acknowledged_at", None)))
                except EULAError:
                    raise EULAError("Invalid installer safety acknowledgment timestamp") from None
                if data != identity:
                    raise EULAError("Invalid installer safety acknowledgment evidence")
                os.fsync(root)
                os.fsync(parent)
                return timestamp
    except FileNotFoundError:
        if not record:
            return None
        raise EULAError("Could not save local installer safety acknowledgment") from None
    except OSError:
        raise EULAError("Protected installer safety evidence is inaccessible or unsafe") from None
