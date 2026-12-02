# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Identity and complete text of the trusted, release-local safety notices."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from deploy.lib.eula import EULAError, read_release_file, read_release_inputs, require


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


LICENSE_DOCUMENTS = {
    "agpl": "../LICENSE",
    "de": "AGPL-ADDITIONAL-TERMS.de.md",
    "en": "AGPL-ADDITIONAL-TERMS.en.md",
}


def read_licensing_information(legal_dir: Path) -> tuple[dict[str, bytes], dict[str, str]]:
    require(not legal_dir.is_symlink(), "Trusted legal directory must not be a symlink")
    documents = {
        key: read_release_file(legal_dir / path, 64 * 1024)
        for key, path in LICENSE_DOCUMENTS.items()
    }
    for content in documents.values():
        content.decode("utf-8")
    return documents, {
        "version": "AGPLv3",
        **{f"sha256_{key}": sha256(content).hexdigest() for key, content in documents.items()},
    }


def supplementary_decision_identity(legal_dir: Path) -> str | None:
    """Identify an approved release's complete trusted inputs without provider access."""
    try:
        manifest, raw, key, _ = read_release_inputs(legal_dir)
        if (
            manifest.status == "approved"
            and manifest.authoritative_language == "de"
            and manifest.effective_date <= datetime.now(UTC).date().isoformat()
        ):
            return sha256(raw + key).hexdigest()
    except (OSError, ValueError):
        pass
    return None
