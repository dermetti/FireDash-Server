<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# FireDash documentation

Start with the task you need to complete. Each linked guide owns the subject
described here. Check the implementation for runtime behavior and preserve
binding requirements when reporting a discrepancy.

## Department and system administrators

- [Administrator guide](administrator-guide.md) covers roles, settings, personnel,
  consent, tablet adoption and publishing from the web interface.
- [Dataset ingestion](dataset-ingest.md) indexes import templates and validation.
  [File libraries](file-libraries.md) explains quotas, Explorer and file delivery.
- [Privacy](privacy-consent-domain.md) defines identity, declarations, evidence
  and deletion. [Feedback](feedback.md) covers department tickets.
  [Report Transfer](report-transfer.md) covers recipients and report access.
  [Transactional email](transactional-email.md) defines sender and message rules.

## Server operators

1. Check [deployment](deployment.md) for host requirements, installation,
   upgrade and rollback. Use [TLS management](tls-management.md) for certificate
   modes, renewal, TLS recovery and managed hostname changes.
2. Look up settings and defaults in [configuration](configuration.md).
3. Use [operations](operations.md) for the administration CLI, service checks,
   monitoring, key rotation, backups, restore and troubleshooting.
   See [security](security.md) for incident response and the
   [Report Transfer unit inventory](../deploy/examples/report-transfer/README.md) for service ownership.

## Tablet and integration developers

- [Tablet API](tablet-api.md) owns request semantics, installation states,
  synchronization, errors and the [dataset inventory](tablet-api.md#document-snapshot-caching-and-supported-dataset-inventory).
  Use the [adoption byte contract](formats/adoption-hpke-v1.md) and
  [versioned formats](formats/). [PDF bundle v1](formats/pdf-bundle-v1.md)
  remains a compatibility reference.
- Use [Report Transfer](report-transfer.md) with the [example report](examples/report-document-v1.json)
  and the separate [feedback profile](feedback.md). For generated schemas
  see [development](development.md#local-tests-and-quality-checks).

## Server developers and security reviewers

- [Architecture](architecture.md) maps components and data flows.
  [Security](security.md) owns access and isolation controls.
  [Cryptographic architecture](FireDash_Cryptographic_Architecture.md)
  identifies active mechanisms and approval boundaries.
- [UI style guide](FireDash_UI_Styleguide.md) defines interface conventions.
  [Development](development.md) covers local setup, tests, [migration evidence](migrations/)
  and CI. [Acceptance](acceptance.md) separates automated, browser, device
  and installed-host checks.

## Contributors and maintainers

- Follow the [documentation guide](documentation-guide.md) and
  [license and safety information](../README.md#license-and-operational-safety).
  Read the contributor agreement in [German](../legal/CLA.de.md) or
  [English](../legal/CLA.en.md).
- Review [production dependencies](production-dependencies.md) and
  [frontend dependencies](frontend-dependencies.md) when changing packages.
  [Dependency security](dependency-security.md) covers monitoring and advisory decisions.
