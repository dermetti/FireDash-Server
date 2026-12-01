# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Pure exact-byte artifacts shared by filesystem and departmental evidence."""

from deploy.lib.eula import (
    DOCUMENT_LIMIT,
    LANGUAGES,
    MANIFEST_LIMIT,
    PUBLIC_KEY_LIMIT,
    SIGNATURE_LIMIT,
    TEMPLATE_LIMIT,
    AssembledAgreementSet,
    VerifiedDocument,
    VerifiedDocumentSet,
    assemble_agreement_set,
    parse_manifest,
    require,
    sha256,
    validate_public_key,
)

ARTIFACT_LIMITS = {
    "manifest.json": MANIFEST_LIMIT,
    "provider-signing.pub": PUBLIC_KEY_LIMIT,
    **{f"EULA.public.{lang}.md": TEMPLATE_LIMIT for lang in LANGUAGES},
    **{f"PROVIDER.{lang}.md": DOCUMENT_LIMIT for lang in LANGUAGES},
    **{f"PROVIDER.{lang}.md.minisig": SIGNATURE_LIMIT for lang in LANGUAGES},
    **{f"EULA.{lang}.md": TEMPLATE_LIMIT + DOCUMENT_LIMIT for lang in LANGUAGES},
}


def agreement_artifacts(agreements: AssembledAgreementSet) -> dict[str, bytes]:
    source = agreements.provenance
    artifacts = {
        "manifest.json": source.manifest_bytes,
        "provider-signing.pub": source.public_key_bytes,
        "EULA.de.md": agreements.german.content,
        "EULA.en.md": agreements.english.content,
    }
    for document in source.documents:
        lang = document.language
        artifacts[f"EULA.public.{lang}.md"] = document.template
        artifacts[f"PROVIDER.{lang}.md"] = document.provider
        artifacts[f"PROVIDER.{lang}.md.minisig"] = document.signature
    for name, limit in ARTIFACT_LIMITS.items():
        content = artifacts[name]
        require(type(content) is bytes and 0 < len(content) <= limit, "Invalid EULA evidence bytes")
    return artifacts


def reconstruct_agreements(artifacts: dict[str, bytes]) -> AssembledAgreementSet:
    raw_manifest = artifacts["manifest.json"]
    manifest = parse_manifest(raw_manifest)
    key = artifacts["provider-signing.pub"]
    validate_public_key(key, manifest.key_id)
    documents = tuple(
        VerifiedDocument(
            lang,
            artifacts[f"EULA.public.{lang}.md"],
            artifacts[f"PROVIDER.{lang}.md"],
            artifacts[f"PROVIDER.{lang}.md.minisig"],
        )
        for lang in LANGUAGES
    )
    agreements = assemble_agreement_set(
        VerifiedDocumentSet(
            manifest, sha256(raw_manifest), sha256(key), documents, raw_manifest, key
        )
    )
    require(
        agreement_artifacts(agreements) == artifacts,
        "Retained EULA bytes differ from reconstructed bytes",
    )
    return agreements
