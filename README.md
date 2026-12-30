<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# FireDash Server

FireDash Server is the secure reference-data service for fire departments. It
distributes authorized departmental and station reference datasets to tablets.
It also accepts encrypted, structured report submissions from authenticated
tablets. Report Transfer temporarily stores encrypted JSON/JPEG packages and
provides controlled recipient access through a Magic-Link report portal,
separately from publication and reference-data ingestion.

The service is a Django 5.2 and Django REST Framework application backed by
PostgreSQL/PostGIS. Gunicorn runs behind Nginx, and hardened systemd services
run the publication and PDF-sanitisation boundaries on Debian LXC hosts.

After installation, use the [FireDash administration CLI](docs/operations.md#administration-cli).
Start with `firedash help`, `sudo firedash status` and `sudo firedash backup status`.
For routine upgrades, run `sudo firedash update`. Start a [managed HTTP-01 hostname change](docs/tls-management.md#migrate-a-managed-http-01-hostname)
with `sudo firedash domain check --to https://new.example.org`. Migration prepares backups automatically.

Start here:

- [Documentation index](docs/README.md)
- [Architecture](docs/architecture.md)
- [Cryptographic architecture and approval status](docs/FireDash_Cryptographic_Architecture.md)
- [Report Transfer](docs/report-transfer.md)
- [Development](docs/development.md)
- [Deployment](docs/deployment.md)

Only development and test profiles expose the generated API schema at
`/api/v1/schema/`, with interactive documentation at `/api/v1/docs/`.
Install the development requirements for local Swagger. Production keeps
offline schema generation and excludes the Swagger and DRF browser assets
from static delivery. See [upgrade and recovery](docs/deployment.md#static-asset-activation).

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
