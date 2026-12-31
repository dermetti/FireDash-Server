<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# FireDash Server

FireDash Server is a self-hosted Django application for fire departments.
Administrators manage stations, personnel, vehicles and tablet installations.
They import reference data and publish signed, encrypted updates for authorized
tablets. Members can record privacy decisions in a separate portal. Tablets
can send corrections to department administrators and transfer encrypted
incident reports for time-limited recipient access.

## Get started

- **Operators** — [Install on Debian 13 amd64](docs/deployment.md) with
  systemd, Nginx, Gunicorn and PostgreSQL 17/PostGIS. Choose a
  [TLS mode](docs/tls-management.md) first. On an installed server start with
  `firedash help` and `sudo firedash status`. Review
  [backup and recovery](docs/operations.md#backup-and-restore) before updates.
- **Administrators** — [Set up the department and provision tablets](docs/administrator-guide.md).
  Review the [security boundaries](docs/security.md) before processing real data.
- **Developers** — [Set up a Linux checkout and run tests](docs/development.md),
  explore the [architecture](docs/architecture.md) or implement the
  [tablet API](docs/tablet-api.md).

Use the [documentation index](docs/README.md) for feature guides, integration
contracts and maintenance instructions.

## License and operational safety

FireDash Server is distributed under the [GNU Affero General Public License,
Version 3 (AGPL-3.0)](LICENSE). The FireDash Section 7 additional terms apply to
material identified by a source-file notice and covered by the relevant
copyright holders' authorization. Rights already granted for earlier copies
remain in effect.

- Section 7 additional terms ([German, authoritative](legal/AGPL-ADDITIONAL-TERMS.de.md), [English translation](legal/AGPL-ADDITIONAL-TERMS.en.md))
- [Legal notices](legal/LEGAL-NOTICES.md) on licensing, warranty and liability
- Operational safety information for all users ([German](legal/SAFETY-NOTICE.de.md), [English](legal/SAFETY-NOTICE.en.md))
- Voluntary supplementary End User Agreement ([German public template](legal/EULA.public.de.md), [English public template](legal/EULA.public.en.md))

You can exercise your AGPL rights without accepting the supplementary agreement.
FireDash Server is always licensed under AGPLv3 with the applicable Section 7
additional terms. The installer offers identical functionality with or without
the voluntary supplementary EULA. Explicit factual safety acknowledgment is
required before fresh installation and initial web administration use in both
modes.
See [installation and update commands](docs/deployment.md#standard-installation-and-updates).

The [legal information index](legal/README.md) explains the documents and lists
the release-local integrity hashes.
