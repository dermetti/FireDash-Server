<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Installer legal modes and agreement preview

Pass one of these options to `deploy/install.sh`. Stage 0 forwards the option
to the resolved release. Stage 1 holds the installer lock while it checks the
checkout and exact release-local legal inputs. Preview runs before protected
configuration and host state checks. Installation legal selection follows
those read-only checks and precedes configuration prompts, TLS, pending
configuration, bootstrap, release construction and maintenance.

| Installer argument | Behavior |
|---|---|
| `--eula-preview DIR` | Export a verified preview to a new absolute directory and exit |
| `--prepare-safety-acknowledgment` | Show the local notices on the controlling terminal, require explicit acknowledgment, record it for the target host and exit |
| `--eula-interactive` | Review and manually accept the supplementary EULA, or explicitly confirm the actual operator and validate applicable local EULA evidence |
| `--eula-agpl-only` | Proceed under AGPLv3 with the applicable Section 7 additional terms, without the supplementary EULA. Fresh installation still requires safety acknowledgment |

FireDash is always licensed under AGPLv3 with the applicable Section 7 additional
terms. The two equally functional choices are that license basis plus the
voluntary supplementary EULA (recommended), or that same basis without the
supplementary EULA. The installer does not preselect either. Its menus provide
complete local copies of AGPLv3 and the German and English additional terms.
German is authoritative. Only the supplementary EULA requires express
contractual acceptance.

The installer shows the complete approved notice in the selected presentation
language and offers both versions from the notice menu. For safety or licensing
information, type `BESTÄTIGEN` in German or `ACKNOWLEDGE` in English after
taking note of the information. An operator can prepare the
same current notice interactively on the target host before running unattended
with `--eula-agpl-only`. The 0700 directory `/etc/fire-backend/safety` contains
root-owned 0600 records identifying the revision, both exact hashes and the UTC
acknowledgment time. Earlier identities remain recorded. Quiet mode retains
required prompts.

Interactive installation and updates ask for missing or changed safety or
licensing information and for a decision on a missing or newly approved and
effective supplementary identity. The license information menu offers the
full AGPLv3 and both Section 7 documents before factual acknowledgment.
The installer displays the matching revision from both Section 7 documents.
Displaying a document returns to the menu. The installer immediately saves
explicit licensing acknowledgment in root-only local evidence. Cancellation,
decline and deployment or activation failure leave that acknowledgment in place.
A release-only change with current
records prompts for nothing. A currently applicable legacy acceptance
supplies its actual acceptance date and supplementary decision. Missing
factual records still require acknowledgment. An established installation can update or recover
unattended with missing records. The explicit path without the supplementary
EULA requires no provider verification. With prepared safety evidence it
supports fresh unattended installation. Interactive acknowledgment of licensing
information can follow when the operator next runs the installer.

The agreement review menu shows version, revision and verification information,
then offers complete German or English text, deliberate acceptance, decline or
cancellation. Provider identification appears within Annex B. Copy text from
the terminal or use web downloads. Maintainers can still export verified
bilingual files using `--eula-preview`.

A failed, declined or cancelled explicit supplementary EULA request stops that
run. When reviewing after an unflagged installation choice, an interactive
decline allows a separate explicit choice to continue without the EULA.
Declining a new agreement preserves earlier acceptance evidence.

See [standard installation and updates](../docs/deployment.md#standard-installation-and-updates)
for commands and [local evidence](EULA-evidence.md) for storage and repair.

## Declaring the infrastructure operating model

On an interactive installation, the installer uses the selected presentation
language to ask whether the infrastructure is provided solely for the operator's
own department or also for organizationally separate departments. The operator
must select **1** or **2**. Enter alone leaves the choice open. This declaration
establishes the initial operating context. Supplementary acceptance still
requires separate manual consent and an explicit declaration of representation
authority for the infrastructure provider's organization.

Preview, explicit `--eula-agpl-only` and unattended maintenance leave the initial
model unconfigured if no previous declaration exists. On a later interactive
installer run an established installation may declare the model or explicitly
choose **0** to decide later. Once recorded, the installer retains the
declaration without asking on routine updates. The target release determines
the agreement in effect. If the installer has a projected acceptance for an
incompatible release, it explains that fresh manual consent is needed to
establish acceptance for the target release. For earlier installations it
assesses applicable historical evidence when the operator requests reuse.

A system administrator can designate the provider's own department in
**Departments**, either during creation or from an existing department's detail
page. The designation records an organizational relationship. To have an
applicable infrastructure acceptance cover that department, the administrator
must separately confirm that the department belongs to the actual legal
organization represented in the selected infrastructure acceptance and is in
scope. The confirmation shows the recorded legal organization, representative
and position as declared at acceptance, together with the original date and
time, agreement version and revision, and acceptance UUID. A different
acceptance UUID requires a new scope confirmation. If the identity is
unavailable, the infrastructure operator must verify the retained evidence and
restore its local projection before any new confirmation.
**Overview** links to the designated department when confirmation is due.

An installation declared as self-hosted may add guest departments at any time.
The declaration and the own-department association are retained. Each guest
makes an independent legal decision. When providing infrastructure to another
organization, review the applicable responsibilities under § 16a.

## Provider retrieval and outages

Preview and every fresh acceptance, including acceptance of a new revision,
retrieve both provider documents and detached signatures from the sole
supported origin, `https://firedash-web.mjblab.de`. The trusted release supplies
the public templates, pinned URLs and provider hashes, and Minisign public key.
Fresh acceptance has no local import, offline bundle, mirror, alternative URL
or persistent download cache. Retained evidence can validate an applicable
existing acceptance offline and cannot source a new acceptance. See
[historical validation](EULA-evidence.md#historical-validation-applicability-and-repair).

If the provider is unavailable, preview and fresh acceptance are unavailable.
Cancel or explicitly choose the option without the supplementary EULA on a separate installer run if the
supplementary request failed. Established updates and recovery remain available
without new terms. An explicit supplementary request never falls back
automatically. See the [installer commands and troubleshooting](../docs/deployment.md#provider-availability-and-recovery).

The independent safety notices apply regardless of installation route.
Operators should test independent fallback arrangements before operational use,
document organizational operational approval, and repeat risk-based testing
beyond the beta phase. The supplementary agreement documents responsibilities
for accepting organizations. Acceptance itself does not certify any of these
operational steps. See the [safety notices](../legal/README.md#operational-safety-information).

## Python interface

`deploy.lib.eula_modes.parse_legal_mode(args)` takes a sequence containing only
the legal-mode tokens and returns a frozen `LegalModeRequest`.

| Tokens | Mode | Result from `run_legal_mode(request, legal_dir)` |
|---|---|---|
| Empty sequence | Unspecified | `None`, leaving resolution to the installer |
| `--eula-preview DIR` | Preview | `PreviewOutcome` containing the export directory |
| `--eula-interactive` | Manual supplementary acceptance | `AcceptanceOutcome` with status `accepted`, `declined` or `cancelled` |
| `--eula-agpl-only` | AGPLv3 with applicable Section 7 terms, without the supplementary EULA | `AGPLOnlyOutcome` containing the local German and English safety notice bytes |

The parser raises `EULAError` for conflicts, duplicates, missing arguments,
invalid path syntax and unsupported arguments. Supply the
preview directory as a separate absolute-path token. Hashes, authorization files,
environment variables and generic confirmation flags cannot convey consent.

The interactive licensing acknowledgment offers **L**, **D** and **E** to
view AGPLv3 and the German and English Section 7 terms. The subsequent
supplementary agreement selection offers **1** to open the existing EULA
review, **2** to continue without the agreement, and **0** to cancel.

The caller supplies the trusted release-local `legal_dir`. The preview and
interactive modes call `verify_document_set()` followed by
`assemble_agreement_set()`. Verification, assembly, ineligibility and export
errors propagate as failures. An interactive decline or cancellation returns a
nonacceptance outcome. Selecting the option without the supplementary EULA requires an explicit request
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
Choose a preview destination outside FireDash installation and evidence state.
A failure writing the JSON summary also removes the incomplete agreement export.

## Manual interactive acceptance

`deploy.lib.eula_acceptance.run_interactive_acceptance(agreements)` accepts the
immutable `AssembledAgreementSet` returned by the existing verified assembly
workflow. Installer preflight retrieves the verified documents before calling
it. Production interaction uses `/dev/tty`, never piped stdin.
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
and restores prior signal handlers. Decline leaves AGPL rights intact.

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
identity requires fresh manual acceptance. The installer persists the
successful outcome in the [local evidence store](EULA-evidence.md) with the
resolved release commit and any explicitly supplied ref. Preview and installation without the supplementary EULA
selection leave historical acceptance and the current reference unchanged.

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

Automated tests use synthetic provider documents and identity details. The
[production validation checklist](EULA-maintenance.md#e10-production-validation-checklist)
covers the live comparison and native Debian installation workflows.
