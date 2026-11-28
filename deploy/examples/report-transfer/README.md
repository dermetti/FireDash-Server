<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Report Transfer deployment

Report Transfer is installed automatically by the standard installer. Do not
install separate drop-ins or example units. Authoritative definitions are:

- `deploy/systemd/fire-backend.service`
- `deploy/systemd/fire-backend.tmpfiles.conf`
- `deploy/systemd/fire-report-expiry.service`
- `deploy/systemd/fire-report-expiry.timer`

See `docs/deployment.md` for preservation, backups, upgrades and diagnostics.
The exact former example web drop-in is retired automatically; mixed or
conflicting overrides fail closed for explicit administrator reconciliation.
