# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Bounded binary envelope; the agreement identity remains the shared canonical identity."""

import base64
import binascii
import json

from deploy.lib.eula import AssembledAgreementSet, EULAError, require
from deploy.lib.eula_artifacts import ARTIFACT_LIMITS, agreement_artifacts, reconstruct_agreements

PAYLOAD_LIMIT = 2 * 1024 * 1024


def encode_evidence(agreements: AssembledAgreementSet) -> bytes:
    payload = json.dumps(
        {
            name: base64.b64encode(raw).decode("ascii")
            for name, raw in agreement_artifacts(agreements).items()
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    require(len(payload) <= PAYLOAD_LIMIT, "Agreement evidence exceeds the storage limit")
    return payload


def _unique(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate evidence artifact")
        value[key] = item
    return value


def decode_evidence(payload: bytes) -> AssembledAgreementSet:
    try:
        require(
            type(payload) is bytes and 0 < len(payload) <= PAYLOAD_LIMIT,
            "Invalid evidence envelope size",
        )
        encoded = json.loads(payload, object_pairs_hook=_unique)
        require(
            type(encoded) is dict and encoded.keys() == ARTIFACT_LIMITS.keys(),
            "Incomplete agreement evidence",
        )
        artifacts = {}
        for name, limit in ARTIFACT_LIMITS.items():
            value = encoded[name]
            require(
                type(value) is str and len(value) <= 4 * ((limit + 2) // 3),
                "Invalid evidence artifact size",
            )
            raw = base64.b64decode(value, validate=True)
            require(0 < len(raw) <= limit, "Invalid evidence artifact size")
            artifacts[name] = raw
        agreements = reconstruct_agreements(artifacts)
        require(encode_evidence(agreements) == payload, "Noncanonical evidence envelope")
        return agreements
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, binascii.Error):
        raise EULAError("Invalid retained agreement evidence; verification unavailable") from None
