# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Identity and complete text of the trusted, release-local safety notices."""

import re
from hashlib import sha256
from pathlib import Path

from deploy.lib.eula import EULAError, read_release_file, require


def read_safety_notices(legal_dir: Path) -> tuple[dict[str, bytes], dict[str, str]]:
    require(not legal_dir.is_symlink(), "Trusted legal directory must not be a symlink")
    notices = {}
    hashes = {}
    revisions = set()
    for language in ("de", "en"):
        content = read_release_file(legal_dir / f"SAFETY-NOTICE.{language}.md", 64 * 1024)
        match = re.search(r"^\*\*Revision:\*\* ([1-9][0-9]{0,17})\r?$", content.decode(), re.M)
        if not match:
            raise EULAError("Invalid safety notice revision")
        revisions.add(match[1])
        notices[language] = content
        hashes[f"sha256_{language}"] = sha256(content).hexdigest()
    require(len(revisions) == 1, "The German and English safety notice revisions differ")
    return notices, {"revision": revisions.pop(), **hashes}


def notice_fingerprint(identity: dict[str, str]) -> str:
    return ":".join(identity[field] for field in ("revision", "sha256_de", "sha256_en"))
