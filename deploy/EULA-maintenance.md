<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# EULA release maintenance and verification

The application review and departmental evidence integration is documented in
[Departmental legal evidence](EULA-departmental-evidence.md). Runtime review uses
the same trusted release inputs, verification and canonical assembly rules.

`deploy.lib.eula.assemble_agreement_set()` consumes only the immutable result of
`verify_document_set()`. It performs no I/O and returns both complete agreements
in memory, or raises `EULAError` without returning a partial set. Its frozen
`AssembledAgreementSet` exposes `german` and `english` (each with `content` bytes and
`sha256`), `canonical_bytes`, `agreement_set_sha256`, agreement metadata, and the
original verified input set as `provenance`. Content and provenance are excluded
from the assembled result's representation. Do not log their contents explicitly.

Assembly removes exactly the specified notice and its two LF characters, then
replaces the entire terminal Annex B placeholder block. All other template bytes
and all provider bytes remain unchanged. Annex A fields remain unfilled. The
agreement identity uses schema 1, agreement version, agreement revision, provider
revision, and both assembled language hashes. Canonical JSON uses sorted keys,
compact separators, ASCII escaping, UTF-8 encoding and no trailing newline.
Provenance is retained separately and is not part of that identity.

Provider signatures authenticate the provider documents. They do not sign the
assembled agreements or establish the identity or authority of a representative.
The Python result types are internal interfaces: constructing one manually is
not cryptographic verification. Fresh review obtains provenance from
`verify_document_set()`. Projection repair verifies the retained evidence
against trusted release inputs.

## Accepted evidence projections

On an established installation, normal installer maintenance can restore the
application-readable accepted document pair and private confirmation identity
from the exact retained bundle named by current status. The installer verifies
the retained signatures against trusted release-local inputs. It keeps the original UUID and date
and requires no provider download, renewed acceptance or operator identity
entry. Current factual acknowledgments are reused. If verification or
publication fails, maintenance can continue and the affected document or
scope confirmation page reports the problem. Use the existing interactive
evidence recovery workflow when the retained bundle or trusted status needs
operator attention. See [infrastructure evidence](EULA-evidence.md#application-readable-infrastructure-status).

## Approved Revision 3 comparison

This is an explicit maintainer operation, separate from automated tests. On a
controlled Linux host, use a trusted FireDash release checkout with the unchanged
release-local legal inputs, Python 3.11 or later, Debian-packaged Minisign, and
curl 8.4 or later. Run from that checkout's root. This procedure intentionally
retrieves the four manifest-pinned provider files over HTTPS. It uses temporary
storage for verification, assembles only in memory, and prints hashes and fixed
status labels. It writes no complete agreements and requires no signing key.
Do not enable debugging that captures local variables or dump result objects.

```bash
python3 - <<'PY'
from pathlib import Path
from deploy.lib.eula import EULAError, verify_document_set, assemble_agreement_set

try:
    result = assemble_agreement_set(verify_document_set(Path("legal")))
except EULAError:
    raise SystemExit("Verification or assembly failed") from None

if (result.agreement_version, result.agreement_revision, result.provider_revision) != (
    "1.0-beta", 3, 1
):
    raise SystemExit("Reference comparison requires agreement 1.0-beta revision 3, provider revision 1")

if result.provenance.manifest.status != "approved":
    raise SystemExit("Reference comparison requires an approved agreement")

expected = {
    "de": "d2ba7f36392eccf63e7b6b27b91ff845cf654575c9d70623c40fe7ec6af6409e",
    "en": "828153dfad9bf33618d7830bf6e27d1ddce37cd7c05c1a5fb4af74c82cdb17ef",
    "set": "34fbea5a0b478d05fbf24b857ea8ad2c787b79621ace24c2470ef6909755528e",
}
actual = {
    "de": result.german.sha256,
    "en": result.english.sha256,
    "set": result.agreement_set_sha256,
}
for name, value in actual.items():
    status = "MATCH" if value == expected[name] else "MISMATCH"
    print(f"{name}: {value} {status}")
raise SystemExit(0 if actual == expected else 1)
PY
```

These reference hashes are comparison data for this approved revision, not
constants in the general assembly algorithm or additions to the manifest.
Do not replace trusted inputs, normalize bytes, or bypass verification to resolve
a mismatch. Investigate the trusted release and assembly rules instead.

## Future legal revisions

1. Increment the agreement revision whenever contractual wording changes.
   Update the public templates together and verify the German authoritative
   text and English translation against the approved wording. Increment the
   provider revision when the provider identification changes. Record both
   revisions in the release-local manifest.
2. For each new provider revision, publish both provider documents and both
   detached Minisign signatures at new immutable, revision-specific URLs on
   `https://firedash-web.mjblab.de`. Preserve the exact published bytes at the
   old URLs. Signing and publication are separate owner-controlled operations.
   The current verifier requires `/legal/<agreement-version>/PROVIDER.<language>.md`
   and the corresponding `.minisig` URLs. Before a provider-only revision
   needs a separate path under the same agreement version, review and test a
   narrowly scoped extension of the manifest and download URL validation that
   preserves the old paths and the single origin. Keep the current release's
   pinned URLs intact.
3. Pin the exact SHA-256 for each public template and provider document in the
   release-local manifest. Check each language's document and signature URL,
   the Minisign key ID and the release-local public key. Use `draft` until
   formal approval. Set `approved` only after approval and check the intended
   effective date as a UTC calendar date. Drafts and future-effective
   agreements permit preview only. Check eligibility on both sides of the
   effective-date boundary with synthetic fixtures.
4. Independently calculate the expected German and English assembled hashes
   and canonical agreement-set hash from the approved exact bytes and the
   assembly and canonical JSON rules above. Use an independent calculation
   of the assembled bytes and digest, then compare the three references with
   the production verifier and assembler in an owner-controlled session.
   Record hashes and revision metadata while keeping provider content and
   complete agreements out of the checkout, release archives and test fixtures.
5. Verify that a new agreement identity or changed trust context cannot
   inherit earlier acceptance. Establish acceptance for the new release by
   fresh manual review and confirmation. Preserve all existing evidence and
   keep installation, updates and recovery available without the supplementary EULA. See
   [historical applicability and repair](EULA-evidence.md#historical-validation-applicability-and-repair).

## Historical Revision 2 references

These owner-verified values apply only to agreement version `1.0-beta`, agreement
revision `2`, provider revision `1`, with the approved Revision 2 templates. They
do not apply to the current Revision 3 inputs.

| Complete agreement / identity | Historical SHA-256 |
|---|---|
| German | `15188bd7ab716abccfccb5981f8066a966a7de82d4746464f5ef1274279e1aa1` |
| English | `7de85b1cd3c45716e62e0f8108c269b95c84ed102997d5bf3a292e229116f1d9` |
| Canonical agreement set | `38bf58bd49fd8f70fcb64d46f7d7a77c548ef9b27853b0cbee91ee549cb61b56` |

## Automated validation

Automated assembly tests use synthetic identities, literal golden documents and
independently calculated hashes. They do not download provider documents or add
complete real agreements to the repository. Native automated checks exercise
Minisign, loopback HTTPS and Unix filesystem protections with synthetic inputs.

## E.10 production validation checklist

Use a disposable or explicitly authorized Debian 13 amd64 systemd host and
reviewed release SHA. Keep scenario snapshots so fresh-install runs start
pristine and the upgrade and recovery runs share a known installed baseline.
Use [the installer commands](../docs/deployment.md#standard-installation-and-updates)
and keep test data and reports free of representative details.

- **Live Revision 3 comparison.** In a separate owner-controlled maintainer
  session, run the [approved comparison](#approved-revision-3-comparison)
  against the trusted Revision 3 release. Verify both provider documents and
  both signatures. Compare the German, English and canonical SHA-256 values.
  Report only hashes and fixed verification results.
- **Preview and interactive acceptance.** Preview into a new private directory.
  Verify both Markdown files, digest JSON, modes and ownership, and confirm
  application state and acceptance evidence were untouched. Install
  interactively, verify German and English presentation, and complete manual
  acceptance with authorized test details. Confirm the root-owned evidence
  directory and bundle directories are 0700 and files 0600. Check that an
  unprivileged account cannot access the evidence. Keep the UUID for the next
  checks and confirm ordinary diagnostics contain no identity data.
- **Installation and update matrix.** Exercise both unselected legal modes
  under AGPLv3 with applicable Section 7 terms. Confirm exact document menus,
  distinct factual acknowledgments, bilingual review without a terminal export
  action, persistent accepted and declined choices, and identical operation.
  Repeat with an unchanged update and isolated changes to safety, license terms
  and an approved/effective EULA. Check prompts against the changed inputs.
  Verify protected preparation for a fresh unattended installation and that the
  explicit alternative is provider-independent.
- **Evidence and later acceptance.** With provider access blocked, explicitly
  confirm the actual operator and verify unchanged retained signatures locally.
  Confirm the existing UUID remains valid. Exercise later optional acceptance,
  exact accepted-document viewing and retention of earlier evidence.
- **Web onboarding and status.** Verify that infrastructure acknowledgment
  appears in system Legal and attention and is collected through the installer.
  Exercise department first use, a new administrator of a covered department,
  changes to each identity, explicit decline, later acceptance and station
  personal safety acknowledgment. Test stale forms, direct POSTs, role/tenant
  isolation, CSRF, reauthentication, Overview and header counts, and that
  exact accepted documents are never substituted. Verify the integrated pages
  at 1440 × 900, 1024 × 768, 500 × 844 and about 375px wide.
- **Provider outage and recovery.** During the outage, verify that a fresh
  supplementary request fails before application changes and does not fall
  back automatically. Use the explicit option without the supplementary EULA and exercise established
  maintenance and recovery without renewed acceptance, including a run without
  a controlling terminal and without a mode. Check that existing evidence
  stays intact and that the expected release and application health are
  restored. Use the [deployment verifier](../docs/deployment.md) after updates
  and recovery and the [UUID repair procedure](EULA-evidence.md#historical-validation-applicability-and-repair)
  if persistence was interrupted.
