<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Isolated legal-mode selection and agreement preview

`deploy.lib.eula_modes.parse_legal_mode(args)` takes a sequence containing only
the legal-mode tokens and returns a frozen `LegalModeRequest`.

| Tokens | Mode | Result from `run_legal_mode(request, legal_dir)` |
|---|---|---|
| Empty sequence | Unspecified | `None`, leaving resolution to future installer integration |
| `--eula-preview DIR` | Preview | `PreviewOutcome` containing the export directory |
| `--eula-interactive` | Manual supplementary acceptance | `AcceptanceOutcome` with status `accepted`, `declined` or `cancelled` |
| `--eula-agpl-only` | AGPL-only | `AGPLOnlyOutcome` containing the local German and English safety notice bytes |

These are arguments for the isolated Python interface. `deploy/install.sh`
does not accept them. The parser raises `EULAError` for conflicts, duplicates,
missing arguments, invalid path syntax and unsupported arguments. Supply the
preview directory as a separate absolute-path token. Hashes, authorization files,
environment variables and generic confirmation flags cannot convey consent.

The caller supplies the trusted release-local `legal_dir`. The preview and
interactive modes call `verify_document_set()` followed by
`assemble_agreement_set()`. Verification, assembly, ineligibility and export
errors propagate as failures. An interactive decline or cancellation returns a
nonacceptance outcome. Selecting the AGPL-only route requires an explicit request
through this interface.

## Agreement preview

Preview exports exact verified and assembled bytes as `EULA.de.md` and
`EULA.en.md`, and includes the UTF-8 JSON file `EULA-digests.json`. The summary
contains the following fields.

| Field | Value |
|---|---|
| `schema_version` | Preview summary schema, currently integer `1` |
| `agreement_version` | Version string |
| `agreement_revision` | Agreement revision integer |
| `provider_revision` | Provider revision integer |
| `effective_date` | ISO calendar date (`YYYY-MM-DD`) |
| `status` | `approved` or `draft`, as declared in the trusted release manifest |
| `authoritative_language` | `de` |
| `assembled_sha256` | Object containing the `de` and `en` SHA-256 digests |
| `agreement_set_sha256` | SHA-256 of the canonical agreement-set identity defined in [EULA maintenance](EULA-maintenance.md) |

The digest strings use lowercase hexadecimal. The summary is informational.
Preview runs without a terminal and collects no identity or acceptance
evidence. A correctly verified draft or future-effective agreement can be
previewed. Only approved agreements that are already effective can be accepted.
Unknown statuses and invalid documents fail verification or assembly.

All three files use the [secure export rules](#explicit-document-export).
A failure writing the JSON summary also removes the incomplete agreement export.

## AGPL-only mode

The isolated outcome makes both approved local [safety notices](../legal/README.md)
available to the caller for presentation and retention. It requires only those
local files, with no provider retrieval, Minisign execution, terminal, identity
collection or supplementary acceptance evidence. The AGPL and applicable
Section 7 terms govern the AGPL-only route. This interface makes no changes to
software functionality, installation or upgrade behavior.

## Manual interactive acceptance

`deploy.lib.eula_acceptance.run_interactive_acceptance(agreements)` accepts the
immutable `AssembledAgreementSet` returned by the existing verified assembly
workflow. It does not retrieve documents, integrate with the installer or write
acceptance records. Production interaction uses `/dev/tty`, never piped stdin.
Tests can inject `Terminal(reader, writer)` and an aware datetime clock callable.

Eligibility reuses manifest schema validation and deterministic assembly to check
metadata, provenance and all hashes, requires approved status, German authority
and an effective date no later than the UTC system date. The system clock is not
independently trusted time. The workflow trusts the internal verification result;
manually constructing Python dataclasses does not authenticate documents.

Both complete languages are available through the review menu before proceeding.
Provider identification and safety warnings are displayed. Documents are plain
text without pagers, shell commands or HTML rendering. UTF-8 and unsafe terminal
controls are checked before display. Presentation does not alter agreement bytes.
The complete selected Annex A statement is extracted from those bytes, including
all ten acknowledgments and five unfilled fields. Reviewing or scrolling alone
never creates acceptance.

Example German interaction, after reviewing the agreements:

```text
Sprache: [Enter]
Auswahl: 4
Betreiberorganisation: Beispielorganisation e. V.
Vor- und Nachname: Alex Beispiel
Funktion: Leitung
Vertretungsbefugnis: JA
[Identität, Vereinbarungsidentität und vollständige Anlage A werden angezeigt]
Bestätigung: AKZEPTIEREN
```

Example English interaction:

```text
Language: en
Selection: 4
Operating Organization: Example Organization
First and last name: Alex Example
Role: Operations Manager
Representation authority: YES
[Identity, agreement identity and complete Annex A are displayed]
Confirmation: ACCEPT
```

These are abbreviated examples with synthetic identities, not contractual text.
Authority must be confirmed separately, including for hosting providers accepting
on another organization's behalf. The workflow explains local evidentiary retention
and the data protection responsibilities in § 14(7–8) before requesting identity.
Identity and authority remain self-declared. There is no additional GDPR consent
checkbox. At final confirmation, `K` (German) or `C` (English) permits correction
and requires a new authority confirmation. EOF or Ctrl-C cancels. The workflow
runs on the main thread, handles ordinary termination signals for export cleanup,
and restores prior signal handlers. Decline leaves
AGPL rights intact; the equally functional AGPL-only installer route is future work.

An accepted `AcceptanceOutcome` has `status="accepted"` and an immutable
`AcceptanceRecord` in `acceptance`. That record contains a UUID, all three declared
identity fields, the authority and Annex A confirmations, agreement metadata,
both language hashes, agreement-set hash, UTC `accepted_at`, presentation language
and `acceptance_method="interactive"`. Its `agreements` reference retains the exact
bytes and verified provenance. Identity, document contents and signatures are
excluded from default representations. Do not explicitly log them or dump locals.

Declined and cancelled outcomes have no record, identity, acceptance timestamp or
affirmative confirmations. Each successful call creates a separate record; no
single-organization-per-installation assumption is made. Every new agreement-set
identity requires fresh manual acceptance. A future protected
recorder can associate this result with an explicitly requested software ref and
resolved release commit SHA. This stage neither invents that metadata nor stores
records, audit logs, customer acceptance or runtime licensing restrictions.

## Explicit document export

Menu option 3 and preview export exact bytes as `EULA.de.md` and `EULA.en.md`
into a **new**, explicitly selected absolute directory outside the source
checkout. Preview also exports the digest summary. On Unix,
descriptor-relative operations reject symlink ancestors and existing destinations.
The immediate parent must belong to the current user and must not be writable by
other users. Directory permissions are 0700 and file creation permissions 0600.
Ordinary failures and Python interruptions remove files created by the failed
export. Export errors permit another attempt from the menu. Filesystem cleanup
errors require inspecting the selected destination. Platforms lacking the required
Unix protections fail closed. Export is an explicit retention option, not automatic
agreement or acceptance storage.

Native `/dev/tty` operation, Unix permissions and symlink behavior require Linux
validation. Automated tests use synthetic provider documents and identity details;
they never retrieve actual provider documents.
