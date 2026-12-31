<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Dataset ingestion

FireDash imports canonical operational data through a preview-and-confirm workflow.  Use **Add one** for a single record or **Import many** for a file/package; both follow the same rules.

`input -> validation -> preview -> confirmation -> canonical database mutation -> affected scopes marked dirty -> existing publication pipeline`

An applied import does **not** directly create a DatasetPublication, ciphertext, signature, HPKE grant, or SignedManifest.  Those are later produced by the normal protected publication pipeline.

Each preview is bound to the exact staged upload SHA-256 and the canonical state observed during validation.  Confirmation rechecks both.  A changed/missing upload or stale preview must be recreated; confirmation is atomic and applies at most once.  Preview can be cancelled without changing canonical data.

Department Administrators can work only in their department; they may import personnel for any active station in that department.  Audit records retain safe batch metadata and counts, not raw personnel/PDF content.  Staged uploads are private. Personnel and phonebook imports release personal staging data on terminal completion or when the preview expires. Other imports keep their configured staging periods.

Fire Plans and KLGV support a single PDF with form metadata or a ZIP with
its required manifest and declared PDFs at the root. A Fire Plan uses its
nonblank External ID or, when absent, its exact trimmed address. Filenames
identify transport members. A blank optional metadata field preserves curated
metadata. Review coordinate differences in preview. Deactivation requires an
explicit action. KLGV tablet distribution requires the department feature to be
enabled.

Personnel add/update never offboards someone or ends an assignment due to
absence. New people require an explicit active home station. An omitted or
blank optional `email` preserves an existing address.
Correct any Station identifier that also matches a retired Station and create
a new preview. Imports cannot reactivate it or alter its historical identity.

## Versioned input formats

- [Hydrants v1](formats/hydrants-v1.md)
- [Personnel v1](formats/personnel-v1.md)
- [Fire Plans v1](formats/fire-plans-v1.md)
- [KLGV Plans v1](formats/klgv-plans-v1.md)
- [Stations and Vehicles v1](formats/station-vehicles-v1.md)

## Import formats versus generated delivery

Versioned files above describe administrator input, not tablet ciphertext.
Hydrants support CSV/GeoJSON Merge only (manual Add one uses the same service);
absence does not deactivate. Personnel and Station/Vehicle CSV use staged Upsert.
Phonebook CSV uses required columns
`first_name,last_name,organization_unit,function,phone_number,scope` and optional
`personal_email` for the individually assigned official email of a named contact.
A blank or omitted address preserves existing values on update. Address conflicts
appear in the existing duplicate review and authentication-linked corrections
use the [protected address correction](administrator-guide.md#correct-an-address-or-restore-access). Functional contacts can omit
names and email as before. Start staged Upsert with the downloadable
[phonebook template](../apps/ingestion/static/ingestion/templates/phonebook-v1.csv).
Fire Plan/KLGV ZIP manifests are transport input and never become the tablet
publication format. Fire Plans also accept one PDF with form metadata; all PDFs
still pass the isolated sanitizer. Use exact column sets from the linked versioned
specifications/templates and review errors before applying.

System administrators upload one curated UTF-8
`dangerous_goods_v1.json`, preview validation, then explicitly apply. The validator
requires `dataset_type:dangerous_goods`, schema 1, compact publication profile,
consistent counts, unique goods IDs, four-digit UN strings, valid ADR/ERI references and
placard catalog semantics (7X means exactly 7A/7B/7C). Validated original bytes
are retained verbatim, not normalized or enriched with invented classifications.
It publishes once as an explicitly exposed SYSTEM encrypted-JSON dataset;
Department administrators consume it read-only. The detailed
[Dangerous Goods wire/validation contract](tablet-api.md#dangerous-goods-dangerous_goods-artifact_format-json)
is separate from global Vehicle Rescue Guides URL configuration.

Current generated dataset schemas/formats are listed in the
[Tablet API inventory](tablet-api.md#document-snapshot-caching-and-supported-dataset-inventory).
All four document datasets are schema-2 `document-manifest-v2`; JSON/GeoJSON
reference datasets use their own schema versions, including schema 2 for station personnel. The retained
[PDF bundle v1 specification](formats/pdf-bundle-v1.md) is historical compatibility
only, with no active production registry delivery or administrator intake path.
The [adoption HPKE v1 contract](formats/adoption-hpke-v1.md) remains active and
independent of document-generation schema versions.
