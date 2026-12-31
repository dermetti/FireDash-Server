<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Deployment

**Downgrade compatibility for privacy publications.** New
publications use `firedash-privacy-portal-v2`. Before downgrading, verify that
the target release supports every stored snapshot format. Older releases with
only v1 support may fail to read or verify v2 publications and their evidence.
Keep a v2-capable release when v2 snapshots exist. Preserve original snapshots
and digests unchanged.

- For a new host start with [first installation](#first-installation).
- For updates check [rollback prerequisites](#activation-and-rollback-prerequisites),
  [tablet compatibility](#personnel-schema-2-tablet-rollout) and
  [backup readiness](#application-backup-readiness) before using the [installer](#standard-installation-and-updates).
- For a running installation use [operations](operations.md),
  [configuration](configuration.md) and [TLS management](tls-management.md).

## Supported target

Deploy supported releases to a Debian 13 amd64 host with PostgreSQL 17/PostGIS,
Nginx, Gunicorn, and systemd. Releases are immutable under
`/srv/firedash/releases/<sha>` and `/srv/firedash/current` points at the active
release. Do not edit a deployed release in place.

The convergent installer creates accounts, directories, PostgreSQL roles,
environment files, credentials, Nginx configuration, systemd units, static
assets, and migrations. Re-running it must repair the intended state without
depending on a prior partial run. Run the deployment verifier after every
installation or upgrade.

The installer provisions the private monitoring state directory and verifies
the Nginx monitoring location and limits. Upgrades and repeated installation
preserve the current credential. Fresh and replacement hosts start disabled
until a system administrator provisions a token. See
[monitoring operations](operations.md#application-health-api) for recovery
and backup behavior.

The Bash installer emits `firedash:` progress to stdout and warnings/errors to
stderr. Retain sanitized output and service journals. Choose the certificate
mode in [TLS management](tls-management.md#modes-and-ownership) before running
the installer.

## First installation

1. Confirm the [host requirements](#supported-target), root access, working DNS
   and the intended public HTTPS origin. Choose the [certificate mode](tls-management.md#modes-and-ownership).
2. Follow [standard installation](#standard-installation-and-updates) from a
   trusted terminal. Have the initial administrator details ready. Read the
   safety notice and choose the licensing path during setup.
3. Check the reported release and verifier results. Use the private setup URL
   to complete [administrator setup](administrator-guide.md#administrator-accounts).
4. Confirm HTTPS access and [service health](operations.md#health-and-logs).
   Establish [backup and recovery](operations.md#backup-and-restore) before
   relying on the installation. Then [bring a department online](administrator-guide.md#bring-a-department-online).

## Standard installation and updates

Establish working, securely configured administrative access before installing
FireDash. SSH configuration and activation are operator-managed. The installer
checks the on-disk OpenSSH key exchange policy during installations, upgrades,
and same-release convergence. Legal preview and safety acknowledgment
preparation exit before this check. SSH warnings are advisory and remain visible
with `--quiet`. See the [SSH hardening procedure](security.md#administrative-ssh-and-hybrid-post-quantum-key-exchange).

**Before upgrading**, verify a recoverable backup, review [rollback limits](#installation-and-rollback)
and check [schema and tablet compatibility](#publication-policy-and-document-schema-upgrades).
An upgrade can migrate stored data. Use `sudo firedash update` for routine upgrades. Fresh installations, upgrades
and same-SHA convergence install the standalone administration command at
`/usr/local/sbin/firedash` (root:root, 0755). The installer checks the destination
before deployment and atomically publishes the command after verification.
Resolve any conflict with a locally managed command or unsafe link before retrying.

On hosts without the CLI, run `sudo bash /srv/firedash/current/deploy/install.sh`
once to upgrade to a supporting release. Keep using that bootstrap for
installer-specific options such as legal preparation and TLS changes.
The CLI delegates to the active release, so older releases can only provide
the tools they ship. See the [administration CLI](operations.md#administration-cli).

No `--ref` resolves the latest `main` to an exact SHA. Pin an approved commit with
`sudo firedash update --ref <40-character-SHA>`.
The installer also accepts supported branch and tag names with `--ref`.
Use `--verbose` for additional sanitized diagnostics or `--quiet` for required
prompts, warnings, errors and concise completion; these flags are mutually
exclusive and apply to both stages and their child phases. Setup URLs retain their
secure terminal-only display. Verbose mode never enables shell tracing or dumps
raw child output/configuration. Completion reports the resolved and successfully
deployed SHA. Failure retains the previous successful SHA and recovery guidance.
When no newer release is available, the installer says so and still converges
configuration and verifies deployment. Routine updates need no manual Git lookup,
bootstrap download or remote-code pipe.

Stage zero checks curl, Git, Python 3 and ca-certificates before fetching
any release, including for legal preview. With all four present, ordinary
updates proceed unchanged. For missing prerequisites, the installer takes the
installer lock just for provisioning. It stops before apt on contention
or if it finds FireDash configuration, storage, release directories,
tmpfiles policy or a recovery hold, including partial installations and
pre-created storage. Only an unmarked host gets automatic provisioning.
The fetched installer acquires its own lock before legal preflight.

An older installed bootstrap can still run apt before transferring control,
even with a corrected target SHA. Before using it verify all four prerequisites
are present. If any are missing, use maintenance to verify the intended mounts,
ownership, legacy tmpfiles policy and recovery state first. Package hooks may
apply old rules. Resolve unsafe layouts before an administrator restores
the listed Debian prerequisites. Then retry with the reviewed SHA. Where
the installed bootstrap is suspect, use a separately verified copy of the
corrected standalone script from the approved release. Do not edit the
immutable release or remove state markers to force provisioning.

**First installation only.** This command executes the remote `main` bootstrap
as root. Use it only when you trust that source. For a reviewed release, run
a verified local bootstrap with `--ref` set to the approved full SHA.

```bash
curl -fsSL https://raw.githubusercontent.com/dermetti/FireDash-Server/main/deploy/install.sh | sudo bash
```

A fresh installation requires explicit factual acknowledgment of the complete
local operational safety notice in either license mode. German is authoritative
and English is available. The installer provides the complete AGPLv3 and both
versions of the Section 7 terms. FireDash is always licensed under AGPLv3 with
the applicable Section 7 additional terms. Choose to review and deliberately
accept the voluntary supplementary EULA (recommended), or continue under the
same license and terms without it. Both choices provide identical functionality.
The installer records factual safety and licensing acknowledgments separately
from the chosen legal mode and any contractual evidence. Type `BESTÄTIGEN` in
German or `ACKNOWLEDGE` in English for factual acknowledgment. The installer
saves explicit licensing acknowledgment immediately in protected local state,
including when a later installation step fails. Interactive updates
request only missing or changed information and decisions. Updates with
unchanged inputs and current records proceed without any legal prompts.
See [installer legal modes](../deploy/EULA-acceptance.md).

Use one of the following legal-mode options. These examples assume the installed
bootstrap script is available.

```bash
sudo bash /srv/firedash/current/deploy/install.sh --eula-preview /root/firedash-eula-preview
sudo bash /srv/firedash/current/deploy/install.sh --eula-interactive
sudo bash /srv/firedash/current/deploy/install.sh --eula-agpl-only
```

Preview verifies the provider documents, exports `EULA.de.md`, `EULA.en.md`
and `EULA-digests.json` to a new absolute directory, and exits before
installation. Verified drafts and future-effective agreements can be previewed.
Acceptance requires an approved, effective agreement. Preview and supplementary
verification obtain Debian-packaged Minisign if required. The installer checks
that the checkout and legal inputs match the Git commit resolved by the
bootstrap. Fetching uses the existing Git-over-HTTPS trust model. A commit
SHA identifies content and does not independently establish publisher identity.

For a fresh unattended installation or an incomplete bootstrap without a
controlling terminal, first run the bootstrap on the target host from an
interactive terminal with `--prepare-safety-acknowledgment` and explicitly
acknowledge the notice. This only records the current notice identity under
protected local installer state. Use the same release for preparation and
installation (pin both with `--ref` if needed). Then choose the path without
the supplementary EULA explicitly. For example, with an existing manual TLS
certificate and key:

```bash
curl -fsSL https://raw.githubusercontent.com/dermetti/FireDash-Server/main/deploy/install.sh |
  sudo bash -s -- --eula-agpl-only --base-url https://firedash.example.org \
    --tls-mode manual --tls-cert /etc/local/fullchain.pem --tls-key /etc/local/privkey.pem \
    --admin-email admin@example.org --admin-name "Initial administrator"
```

Complete administrator setup using the root-only setup URL file reported by the
installer.

### Provider availability and recovery

If preview or fresh acceptance fails, check DNS, direct HTTPS reachability,
the system clock and the CA trust store on the installer host. Verification
requires curl 8.4 or later and Debian-packaged Minisign. For a missing file,
redirect, signature rejection or hash mismatch, record the sanitized error and
release SHA and ask the maintainer to check publication against the release
manifest. Keep certificate, signature and hash checks enabled.

While the provider is unavailable, the operator can cancel or choose the
path under AGPLv3 with applicable Section 7 additional terms without the supplementary EULA. On an established host, use:

```bash
sudo bash /srv/firedash/current/deploy/install.sh --eula-agpl-only
```

On a fresh host use the preparation and bootstrap procedure above. Safety
preflight uses release-local notices and protected local evidence. It requires
neither provider retrieval nor Minisign. Established hosts can update and
recover without safety evidence, a controlling terminal or a mode selection.
Protected status reflects what was actually recorded. A fresh unattended run
records the explicit path without the EULA and uses the prepared safety
evidence. The operator can acknowledge licensing information on a later
interactive run. An explicit supplementary failure, decline or cancellation
stops that run.

The accepted infrastructure agreement page uses a verified local copy of the
retained German and English documents. The scope confirmation workflow for
system administrators reads a separate local projection of the organization
and representative declared at acceptance. Ordinary maintenance can backfill
or repair these files without provider access or a new acceptance. The web
service has read access to the projections. See
[infrastructure evidence](../deploy/EULA-evidence.md#application-readable-infrastructure-status)
for publication and recovery details.

Applicable existing acceptance can be validated offline for the exact operating
organization and unchanged legal inputs. A changed revision or incompatible
trust context requires fresh manual acceptance for that release. If persistence
was interrupted, keep the reported UUID and reconcile it before attempting
another acceptance. See
[local evidence and UUID recovery](../deploy/EULA-evidence.md#historical-validation-applicability-and-repair).

Configuration validation and read-only credential checks run before maintenance.
See [configuration.md](configuration.md) for the three-file model and permitted
overrides. Correct named settings and rerun on validation failure; never delete
credentials, change selectors, move ciphertext or relax database privileges to
bypass a failure. If maintenance has begun, follow the visible recovery guidance
and rerun to converge rather than manually starting an old release after migrations.

## PostgreSQL and PostGIS

Provision PostGIS before migrations. Use separate roles:

- **database owner** applies migrations and owns schema changes;
- **application runtime** has only the application data permissions it needs;
- **backup role** can make verified backups but cannot modify audit records.

Use local HBA rules and protected credential files appropriate to those roles.
Do not give Gunicorn ownership credentials, disable triggers, or broaden HBA
authentication to troubleshoot an application issue. Database constraints and
audit immutability are deployment requirements, not optional application
features.

## Web and filesystem layout

Nginx terminates TLS and proxies Gunicorn over its local Unix socket. Install
the intended certificate and validate Nginx before reloading it. Nginx serves
protected publication artifacts through an internal alias rooted at
`/var/lib/fire-backend/publications/`; Django authorises access and uses
`X-Accel-Redirect`, rather than streaming artifact bytes.

Keep ownership and writable paths narrow. Publication artifacts, accepted
fire plans, quarantine, sanitizer output, static assets, and backups each
have separate controlled locations. Do not make broad paths writable or use
ad-hoc `chmod`/`chown` changes as a deployment shortcut.

## Services and credentials

`fire_backend` runs Gunicorn. It has no publication KEK or Ed25519 private
signing key. `fire_publication` owns the hardened publication workers:

- `fire-publication-delivery.service` is persistent and runs
  `process_publication_jobs --delivery --forever --poll-seconds 2` for grants
  and signed manifests.
- `fire-publication-build.service` runs build-only work. Its timer runs daily
  at 00:05; `fire-publication-build.socket` accepts an advisory local wake
  from the web process for eligible manual work.
- `fire-publication-maintenance.service` and timer perform retention and
  cleanup without the KEK or private signing key. Maintenance protects the
  current publication and live lifecycle operations. By default it protects two
  READY-metadata superseded predecessors, which need not be restorable; strict
  selection requires `PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=True`. It
  obsoletes older successful versions and purges only aged source snapshots
  from failed/cancelled attempts. See the owner-controlled
  [policy audit and activation gate](operations.md#publication-retention-policy-and-audit).
- `fire-import-staging-maintenance.service` runs as `fire_backend` daily to
  expire private import staging and reconcile aged File Library storage. Its
  writable exceptions are `/var/lib/fire-backend/import-staging` and the narrow
  accepted-source root `/var/lib/fire-backend/fire-plans`; publication workers
  retain read-only accepted-source access.

The build socket is `/run/fire-backend/publication-build.sock`, group-owned
for the web service with mode `0660`. Connecting carries no job data and gives
the web process no systemd, sudo, D-Bus, or arbitrary service-start privilege.
The database remains the queue. Credential files for KEK/signing material are
loaded only into the delivery/build services with `LoadCredential`. The
root-owned `publication-signing-public-key-ring.json` is separately delivered
read-only to web and publication services; it retains historical public
Ed25519 keys by version. Use the root-only
`/srv/firedash/current/deploy/rotate-publication-signing-key prepare --version N` followed by its
verification and `activate --version N` workflow rather than editing active
credentials by hand. The helper preserves the old public entry, validates the
staged private/public pair against the ring, and updates only the active worker
credentials and `PUBLICATION_SIGNING_KEY_VERSION`. A normal exact-SHA installer
rerun validates and preserves the resulting ring. See the full runbook in
[operations.md](operations.md#publication-signing-key-rotation). Never remove
an old public version while retained manifests or artifacts may refer to it.

The installer retires the obsolete generic publication-worker timer, starts
the persistent delivery service, and enables the build socket, nightly build
timer, and maintenance timer. It also installs the PDF sanitizer broker and
per-job sandbox units. Preserve the unit hardening directives rather than
copying commands into a less restricted service.

Report Transfer accepts encrypted JSON/JPEG packages for temporary HTML viewing
and individual JPEG downloads. The separate reference-data PDF sanitizer remains
qpdf-based. See [Report Transfer](report-transfer.md).

## Optional outbound-mail HTTPS egress proxy

Report Transfer infrastructure is mandatory and automatically provisioned; it
does not depend on choosing an outbound proxy. See the operational details below.

Direct HTTPS egress is the default. Installations that require a fixed or
NAT-controlled egress path may configure an HTTP(S) proxy with the persistent
deployment option:

```sh
sudo bash /srv/firedash/current/deploy/install.sh --outbound-mail-https-proxy=http://proxy.example.org:3128
```

The installer stores this deployment-owned value in
`/etc/fire-backend/install.conf` and renders it into
`/etc/fire-backend/fire-backend.env`, which is loaded by `fire-backend.service`.
It is retained on exact-SHA upgrades. Pass an empty value to clear it. The
value must be an `http://` or `https://` URL with a hostname; invalid values
fail before activation. This is not an administrator or database setting.

## Reference-data sandbox

The root-owned PDF sanitizer broker remains outside the web process. Its Unix
socket is accessible to the web service only, accepts a canonical job UUID,
and launches a per-job `fire_pdf_sanitizer` sandbox with private networking,
a read-only quarantined input, and only the designated output path writable.
If required sandbox properties are unavailable on the host, PDF uploads must
fail rather than falling back to a direct converter invocation.

Install compatible GEOS/GDAL libraries for GeoDjango/PostGIS and configure
`GDAL_LIBRARY_PATH` where normal discovery cannot find GDAL. Keep accepted
PDFs under the private accepted root. See [Configuration](configuration.md#reference-data-and-pdf-sanitisation)
for paths and upload bounds.

Quarantine, sanitizer output and accepted storage must share a filesystem
with hard-link support for exclusive promotion. Install the root-owned
helpers, broker, service and application together. The sandbox uses
Debian's native PDF packages independently of the application venv. Missing
or incompatible worker results fail closed. Strict syntax validation supports
Debian's legacy pikepdf API when the modern API is absent. A failing modern
checker is an infrastructure error and cannot trigger legacy fallback.

Bootstrap refreshes the broker and both standalone Python helpers on every
installation, including same-SHA convergence. The bounded result line accepts
legacy success metadata or an optional trailing `cleaned` marker. Only fixed
categories may follow `prohibited_pdf_content`. Version mismatches can temporarily
interrupt processing. Check component versions and retry after convergence.
The deployment smoke check verifies cleanup of a synthetic contact link and
absence of the marker on an ordinary upload in both modes.

## Installation and rollback

Use the repository deployment entrypoint and its documented required secrets;
do not run migrations as the runtime application user. Before declaring an
upgrade complete, run `nginx -t`, the deployment verifier, and the appropriate
[acceptance checklist](acceptance.md). Production-like acceptance is always
against one committed, pushed exact SHA: do not substitute an uncommitted tree
or a mutable release directory for that gate.

Switching `/srv/firedash/current` can roll back application code, but it does
not reverse database migrations or publication data. Plan and test database
rollback separately. Backups and restore drills are operational requirements.

### Static asset activation

Use the normal installer for fresh installations, upgrades and retries.
On an established installation pin the reviewed target with
`sudo firedash update --ref <40-character-SHA>`.
A complete immutable release can be reused. Its activation checks still run.
Never invoke the switch helper separately.

After activation and successful verification the installer atomically publishes
`FIREDASH_LAST_SUCCESSFUL_SHA` and `FIREDASH_SUCCESS_HISTORY` together in
root-controlled `/etc/fire-backend/install.conf`. History holds up to three
distinct resolved SHAs, newest first. Redeployment moves a SHA to the front.
Upgrades seed it only from the previous successful SHA. Build markers, dates
and ref names do not establish deployment success. An interrupted finalization
can leave the previous pair intact. Rerun the installer to converge. Resolve
corrupt history from trusted configuration before retrying.

After verified deployment, history publication and initial administrator setup,
the installer runs [optional release cleanup](operations.md#automatic-release-cleanup)
once, including on successful same-SHA convergence. It retains the active release
and two distinct successful predecessors, plus recovery, legal and live references.
Incomplete history prevents automatic removal. Configured application backups
also require explicit `BACKUP_EXCLUSIVE_WRITER=true` in the protected
`/etc/fire-backend/backup.env` for automatic removal. Reserve enough space to finish
the build first. A maintenance warning leaves deployment success intact.
Use [reviewed manual cleanup](operations.md#manual-release-cleanup) for exceptions.

New builds write a root-owned `.firedash-release-layout.json` in staging.
Version 1 records the resolved SHA and top-level source names and types plus
the final `venv` directory. The installer checks the layout before marking
the release complete. A generated `__pycache__` directory is optional.
Reserve these generated names and the build markers for the installer.
Source names at this level use ASCII letters, digits, dots, underscores and
hyphens (128 characters each, 256 entries and 32 KiB of metadata at most).
Completed releases are reused without adding or rewriting metadata.

The installer checks filesystems before permission changes. Under the
installer lock, an existing FireDash tmpfiles definition triggers a read-only
check before TLS prerequisite or bootstrap package installation. Both calls
to `create-service-users.sh` independently check Linux mountinfo, trusted
ancestry, both managed directories and the static tree with isolated system
Python. A dedicated `/var` or trusted durable storage parent at
`/var/lib/fire-backend` remains supported. The installer assumes that parent
is dedicated to FireDash. Never substitute other storage or change mounts
during installation. Mounts at or below `static`, including same-device
binds, and missing or malformed mount evidence stop convergence.

The installer checks the decoded Linux mount attachment point (field five).
A filesystem-specific internal root such as an nsfs namespace identifier
is valid. Its attachment remains subject to the same static and pending
recovery boundaries. On mount evidence errors verify that the installer
can read complete kernel mountinfo in its own namespace before retrying.

Missing directories start private. After validation, the installer pins
directories without following links and sets the static root to 0755 and
its parent to 0711. Only the installer sets these modes. Bootstrap replaces
the previous tmpfiles definition before explicit creation. Child and runtime
rules remain active. Old rules can still run at boot before this upgrade,
and local overrides and OS activity outside the installer remain independent.
On failure preserve the layout, check mount sources, ownership, permissions
and links against the intended storage configuration, correct the cause
under maintenance and retry the same installer. Do not normalize an unknown
tree. An interrupted creation can safely resume from trusted private directories.

Under the installer lock after quiesce, preflight checks the release, sidecar
absence, production settings and the enabled Nginx site. Django's effective
`STATIC_ROOT` must exactly equal `/var/lib/fire-backend/static`, matching
the managed `/static/` alias. Keep the parent and root owned by root:root
with modes 0711 and 0755. Use ordinary root-owned files and directories,
no group/world writes, links, special files, separate static mount or nested
mounts. Resolve any drift under maintenance. Do not relax validation.

Production finders skip only the top-level `rest_framework` and
`drf_spectacular_sidecar` namespaces. Incremental collection and Django
checks run before moving either directory. Activation then renames existing
trees, including obsolete files, into the private 0700 sibling
`/var/lib/fire-backend/.static-activation-<target-SHA>`. It checks absence,
atomically switches the application link, verifies the link and static root,
then discards the retired trees. The application switch and static changes
are separate operations. Nginx can serve static files during maintenance.
Previously cached responses can persist through the one-hour expiry.

- Before reconciliation, a collection or check failure leaves the targeted
  trees in place on an ordinary upgrade. Other static bytes may have changed.
- A caught move or switch failure before changing releases restores validated
  trees when safe. After the switch, cleanup or verification failure stops
  the installer without switching back. Keep services quiesced. Inspect
  `readlink /srv/firedash/current`, the static root and its private sibling.
  A terminated process can leave one or both trees staged. Retry the **same
  target SHA** to resume moves or cleanup, including after a partial cleanup.
  A different pending SHA, duplicate source and staged namespace, untrusted
  owner or unsafe layout blocks activation. Preserve the material and investigate
  against trusted release and backup evidence before retrying. Never merge
  conflicting trees, clear the shared directory or restart old workers blindly.
- For a controlled return, resolve any pending activation first. Verify
  migration, data, configuration and service compatibility as described below.
  Use the approved earlier SHA with its own installer activation and intact
  locked venv to regenerate required browser assets through its production
  collection before restarting. Verify these files against that release.
  Changing the application link alone cannot recover shared static content.
  No automatic database downgrade or full deployment rollback is provided.

For acceptance inspect the active SHA, run
`/srv/firedash/current/venv/bin/python -m pip check` and compare installed
packages with that release's lock. Confirm sidecar is absent. Check the
effective Nginx alias and filesystem, including dangling links. Verify uncached
origin 404s for previous Swagger bundle and DRF Bootstrap paths, and check
the supported vendor, application, admin and GIS files against a clean
collection. Confirm portal rendering, deployment verification and service
health before signing off.

### Activation and rollback prerequisites

The installer builds at the final SHA path and writes the completion marker only
after dependency, import, permission, and venv checks. Bootstrap installs the
units and reloads systemd without restarting running application services. Before
migration, quiescing stops timers and activation sockets, then database workers
and Gunicorn. A failed stop blocks migration. This includes the build wake socket
and backup jobs, even if a running backup timer is not enabled at boot.
Quiesce before secret initialization and migrations so the missing Report
Transfer keyring check cannot race report acceptance. A failed
credential check leaves maintenance in effect; restore the credential and rerun
the same installer, rather than manually restarting an old release.

Activation requires a completed release and a valid final-path Gunicorn
interpreter. It then runs owner-role migrations, reapplies runtime/backup grants,
collects static files, and runs `check --deploy` and `migrate --check` before
atomically replacing `current`. Failure before the switch preserves that link;
it can still leave a changed database, static files, configuration, and stopped
services. After the switch, health, timers, administrator initialization, and the
full deployment verifier must succeed before the last-successful SHA is recorded.
Neither a completion marker nor a switched link alone means deployment succeeded.
The verifier includes Django-check failures in its final exit status.

For the intended HTTP/HTTPS listeners, the installer may retire the unchanged
Debian-packaged Nginx default-site link after verifying its target and package
conffile identity. Customized or conflicting defaults require operator review.
Preserve unrelated sites and use `nginx -t` on the effective configuration.
Site activation failure restores the previous site/link state and attempts a
reload of the restored configuration when applicable.

Before migrating an established installation, record and verify:

- The active SHA, its completed immutable release and working venv, and the
  proposed exact SHA. Retain the old release and its compatible systemd/config
  requirements; those files are host configuration, not switched by `current`.
- The migration plan (`showmigrations --plan` using the proposed release and
  owner-role environment), including data migrations and compatibility with the
  old application's queries and writes. `migrate --check` proves no pending
  migrations for that code; it does **not** prove backward compatibility.
- A successful pre-upgrade database backup and retained snapshots of accepted
  sources, publications, configuration and credentials, with snapshot identifiers,
  decryption material and a tested restore procedure. Merely having a backup
  timer configured, or passing the verifier's throwaway `pg_dump`, is insufficient.
- Whether rollback will use compatible code against the migrated schema, tested
  reverse migrations, or a coordinated database/files/credentials restore. Review
  writes made since the backup and retain historical publication signing keys.

If compatibility or restore prerequisites cannot be established, do not switch
back to old code or describe rollback as automatic/safe. Keep maintenance in
place and converge forward or execute the reviewed restore plan. The installer
does not reverse migrations or automatically restart old code on failure.
See [backup and restore](operations.md#backup-and-restore).

### Established database compatibility

The permanent baseline uses 16 ordinary application migrations with immutable
accepted filenames and source operations. A fresh database runs those migrations
and normal forward extensions. The supported historical-to-permanent transition
requires the complete accepted consolidated recorder state, including all 16
names and the completed hydrant preview cleanup. Keep original recorder rows.
Reconcile an incomplete or pre-consolidation database privately before upgrade.
Do not use fake migrations, pruning, recorder edits or manual schema changes.
The original permanent-baseline switch was a no-op on the accepted consolidated
database; current releases can require normal forward migrations. See the
[development verification requirements](development.md#ci-release-gates-and-isolation).

For upgrades from the old PDF-processing stack, schedule maintenance with no
administrative PDF uploads. Bootstrap can replace internal helpers before the
old application is quiesced. An obsolete PDF sandbox path may be
absent when the effective sandbox allows that optional mount. Require the
[installed-host acceptance checks](acceptance.md#native-deployment-security)
before reopening service.

### Combined Dangerous Goods deployment

For a legacy database with this ownership migration pending, stop publication,
manifest, and ingestion workers and prevent writes during the migration. Before
running `ingestion.0005_system_dangerous_goods`, capture the legacy paths from
`publications_datasetpublication.artifact_path` for `scope_type = 'DEPARTMENT'`
and `dataset_type_code = 'dangerous_goods'`, and the `staging_key` values from
`ingestion_importbatch` for `domain = 'dangerous_goods'`. Keep the inventory in
a protected deployment location outside the repository. The paths are relative
to `PUBLICATION_ARTIFACT_ROOT` and `INGESTION_STAGING_ROOT`, respectively.
After the combined deployment has completed and the inventory has been checked
against those roots, remove the listed legacy files using the deployment's
normal artifact-cleanup process. The migration does not delete files.

The migration removes legacy department Dangerous Goods database records and
specifically attributable audit events. It temporarily suspends the audit and
publication-activation immutability triggers only while holding their table
locks in the migration transaction; the migration role must own those tables.
The triggers are restored before commit. Do not grant the runtime role extra
permissions. A verified backup and the captured inventory are needed before
migration because the legacy data is not copied to SYSTEM.

## Report Transfer provisioning

The standard installer provisions and verifies the required Report Transfer
infrastructure. Preserve existing key versions and spool state on upgrade.

- `/etc/fire-backend/credentials/report-transfer-keyring.json` is a durable,
  root-owned `0600` JSON credential. Its `keys` map contains immutable version
  identifiers and PEM RSA private keys. Initial keys are RSA-3072, unencrypted
  PKCS#8 inside the protected credential; generation uses the release's installed
  `cryptography`. Validation uses the application's actual parser and derives the
  active public key without printing it.
- `REPORT_TRANSFER_ACTIVE_KEY` defaults to `1` and is preserved through environment
  rendering. All existing key versions and valid file bytes are preserved. The
  installer never rotates keys. Keep historical private versions until retained
  ciphertext no longer needs them. No private RSA material belongs in the env file.
- Gunicorn receives the keyring only through systemd `LoadCredential` and
  `CREDENTIALS_DIRECTORY`. It retains `/var/lib/fire-backend` write access and adds
  `/var/spool/firedash-reports`; publication private keys remain excluded.
- The installer atomically derives the root-owned `0600`
  `/etc/fire-backend/credentials/report-transfer-public-key.json` from the validated
  active key, including on an ordinary update of an existing installation. Web
  and publication services that sign manifests receive this public credential
  through systemd. The private keyring and spool stay inaccessible to publication
  workers. Existing public credentials must match the configured private key and
  version before activation.
- `/var/spool/firedash-reports` is `fire_backend:fire_backend 0700`. Bootstrap
  validates an existing directory before tmpfiles can converge it. Symlinks,
  unexpected types, noncanonical parent paths, wrong ownership or permissions
  stop installation. Existing ciphertext and download receipts are never removed,
  moved or recursively chmodded by deployment.
- `fire-report-expiry.timer` starts approximately five minutes after boot and five
  minutes after its service last activated. The oneshot runs
  `/srv/firedash/current/venv/bin/python manage.py expire_report_submissions` as
  `fire_backend`, with production settings and the runtime database environment.
  It has no RSA credential and its only writable exception under `ProtectSystem=strict`
  is the report spool. It participates in quiesce, reruns and timer activation.

Before secrets and migrations, the installer stops all database writers, including
the expiry timer/service and web activation socket. If the keyring is absent,
generation requires proof that the spool is empty, the feature-initialized marker
is absent, and the database either does not exist, has no report records, or has
no Report Transfer table/migration history yet. Catalog/connection errors and
missing previously migrated tables fail closed. Any report row, including an
expired historical row, requires restoring the original missing keyring. The
root-only `/etc/fire-backend/report-transfer-initialized` marker also prevents
silent regeneration after a later credential loss. An interrupted generation can
be safely rerun; an installed valid keyring is always reused.

The exact old documented web drop-in is removed when installing canonical units.
Mixed/conflicting report overrides are preserved and stop the installer with the
filename for review; unrelated administrator overrides are retained. Custom
`REPORT_TRANSFER_ROOT` or direct Report Transfer credential path overrides
require review before installing the canonical configuration.

The verifier checks effective systemd properties, private storage/access, timer
installation/enablement/schedule, credential separation, HTTPS origin and Nginx
bearer-route logging suppression. It enters the running Gunicorn and publication
delivery mount namespaces under their respective service identities. It checks
that both advertise the same version-1 RSA-OAEP-256/A256GCM configuration, that
the public key matches the active private key, that JPEG is available to web,
and that delivery has no access to the private keyring or spool.
It does not use a tablet token, create a report or send mail. Failure to inspect
the namespace (including missing Linux capabilities) is a verification failure,
not permission to fall back to an insecure credential path.

Review the [Report Transfer backup and recovery boundary](operations.md#report-transfer-expiry-and-recovery)
before upgrading. Use the same approved SHA for a failed-install retry after
repairing credentials or local configuration. Complete the separate
[Report Transfer acceptance](acceptance.md#report-transfer-acceptance).

### Report Transfer retention upgrade

Quiesce web workers and the expiry service/timer using the standard upgrade
procedure. Apply migration `report_transfer.0004_report_deletion_lifecycle`
with the existing database owner migration path. It clamps deadlines, preserves
earlier persisted deadlines and detaches memberships of previously expired rows.
Valid legacy receipt times are at or after acceptance, so applying 48 hours to
such a receipt cannot produce a deadline earlier than the new acceptance-based
ceiling. The migration itself does not access the spool or alter historical audit
events. Existing credentials and key versions needed for live reports are preserved.

Verify that the new release's expiry service runs promptly at cutover and
completes successfully against the canonical spool. It purges overdue content,
recovers old receipts, minimizes already expired submissions, and removes
terminal records past their technical window. Investigate failures through the
canonical service and [operations runbook](operations.md#report-transfer-expiry-and-recovery).
Runtime expiry requires the existing report-table DML and audit SELECT/INSERT
privileges. Keep the existing audit mutation protection and role separation.

The migration is forward-only. A switch back to pre-migration application code
is incompatible with the new schema. Use a reviewed forward repair if rollout
fails after migration. Do not restore deleted report content or spool files to
roll back a release. Continue excluding the report spool, receipts and temporary
files from application backups and infrastructure snapshots. Check the Swift
client's acceptance of the changed [configuration object](tablet-api.md#configuration-and-signing-keys)
before coordinated rollout.

### Privacy Management offboarding upgrade

Use the standard quiesced upgrade and database-owner migration procedure for
`privacy.0011_closure_and_evidence`, `privacy.0012_operational_cleanup` and
`personnel.0006_remove_legacy_retention`. The latter removes legacy departed
and previously anonymized personnel and clears their assignment and
reconciliation data. Existing report submissions and transfers keep required
foreign keys through reduced inactive personnel rows. Active personnel and the
existing privacy subjects remain intact. Historical publication artifacts and
report deadlines remain intact. The operational personnel retention policy
table is removed. No evidence retention period is derived from it.

The declaration format migration requires an empty pre-upgrade declaration
table. An unexpected V1 declaration stops the transaction before any change to
its evidence. Preserve it and obtain a reviewed migration decision before
continuing. The migrations are forward-only. The [forward catalog contract](migrations/privacy-offboarding-forward-contract.json) and
disposable upgrade tests cover the supported empty-evidence upgrade and
protected personnel references. Apply the existing database privilege
verification to the supplementary read/append table and closed-family
reduction function.

The installed privacy delivery timer also performs refusal cleanup. Confirm it
is enabled and check pending cleanup through Department settings. Migration
`privacy.0015_portal_activation` only removes the disabled check. Deployments
and restarts preserve the stored state. Never enable a Department as an install
step. Reinstating the old constraint would fail with enabled rows. Follow the
[recovery procedure](operations.md#backup-and-restore) for disaster takeover.

### Debian systemd property rendering

Report Transfer verification does not require printable complex `systemctl show`
properties. Debian may display `LoadCredential=[unprintable]`. The installer
privately checks the effective unit fragment and drop-ins, requires
`NeedDaemonReload=no`, and retains the running web-process credential probe.
Missing/conflicting declarations, unknown configuration or a failed probe still
stop verification. Do not dump credential contents when troubleshooting.
The effective-unit parser must honor ordered drop-ins, list resets,
continuation lines, quoted arguments and final scalar overrides. Unsupported
escaping/specifiers fail closed. Require the canonical credential mapping;
reject missing, duplicate, conflicting or inappropriately imported report
credentials, including worker leakage. Verify spool write paths, exact expiry
command/environment and five-minute timer configuration. Scalar runtime
properties must be readable (plain or `Property=value`); missing/opaque values
fail verification. Never print unit contents or credential values.

The [native acceptance gate](acceptance.md#report-transfer-acceptance)
requires the running mount-namespace probe and actual root/service-identity
ownership and access checks.

## Publication policy and document-schema upgrades

Verify the target's recorded migration state before upgrade. These constraints
apply when crossing the corresponding legacy transitions.

### Personnel schema 2 tablet rollout

Verify and install a compatible client on affected tablets before deploying
the corresponding server release. Check
both personnel schemas in the transition, removal of legacy commander email
data, UUID-based report recipient selection, and full replacement or removal of
personnel and phonebook contents as defined in the
[tablet contract](tablet-api.md#station_personnel-artifact_format-json).
Rollout order is an operator requirement. There is no new minimum app version
or forced update.

Use the existing rebuild workflow to reconcile active personnel publications
with digital recipient eligibility as part of the coordinated rollout. Current
Known-Good generations remain available until their successors activate.
Unfinished schema 1 work must be re-staged on the new server. Historical
generations are never reactivated.

### Existing publication and document transitions

`0029_publicationjob_allow_clean_rebuild` persists clean-rebuild intent.
`0030_correct_legacy_bulk_rebuild_intent` corrects 0029's legacy bulk-job
classification, including running jobs, without changing worker state, snapshot
or version. It records `publication.legacy_bulk_intent_corrected` events and
preserves evidenced explicit rebuilds. Legacy direct internal force requests
without a matching rebuild audit event cannot be perfectly reconstructed;
review corrections and conservatively protected ambiguous jobs. New job flags
remain authoritative. Neither migration approves historical capacity reviews.
Running work finishes or recovers normally before clean-source reconciliation;
[the reconciliation command](operations.md#file-publication-logical-revert-reconciliation)
requires a reviewed dry run and separate authorization for `--apply`.

Before an owner-controlled document-v2 upgrade, back up the database and private
artifact storage. Before schema removal, privately inventory obsolete Fire Plan
publications, publication artifact paths, old per-document artifact IDs/paths,
signed generations and current scope pointers. Decide which disposable data
requires controlled disposition or fresh builds; older snapshots with ZIP `path`
metadata are not accepted by current adapters. Never convert or rewrite a signed
generation in place. Preserve existing ACTIVE Fake iPad/tablet installations,
assignments, P-256 keys, credentials, state roots and verification history.

Coordinate server/client versions, worker/activation-source shutdown, code,
normal forward migration chain and worker restart in a separately authorized
maintenance window. `0032_remove_legacy_fire_plan_delivery` drops five legacy
model tables and their exclusive guards using restrictive table drops, renames
the durable cleanup queue in place, and removes the old scope delivery selector.
Unexpected dependencies fail closed. `0033_strict_document_generation_metadata`
strengthens typed metadata/canonical-snapshot readiness checks; generic guards
remain mandatory. Neither migration deletes physical ciphertext or changes tablet
identity/keys. Their data/schema operations are not an automatic reversible
rollback path: an old-release symlink switch cannot reconstruct dropped tables
or discarded metadata. Review database/storage backup restoration and migration
compatibility before rollback; never downgrade migrations experimentally.

After a controlled upgrade, confirm generic tables/guards and build fresh complete
schema-2 generations through normal workers. Confirm all four document datasets
advertise `document-manifest-v2`, generic URLs and READY installation-bound
grants. Perform [human and Fake iPad acceptance](acceptance.md#document-generation-v2-acceptance)
without resetting existing identities. Repository tests or verifier text do not
prove live migration, Swift or deployment success.

`PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED` defaults to false and is not
activated by these migrations. Enabling strict selection separately requires
owner approval after the read-only policy audit and review of candidates,
references and backups. Next scheduled maintenance can retire previously
protected invalid generations; disabling afterward cannot recover deleted
ciphertext or references. See [Operations](operations.md#publication-retention-policy-and-audit).

## Legacy file-library quotas

If the target migration plan includes file-library 0008, quiesce old application
processes before removing the legacy per-library quota column. Resolve any
over-quota usage before reversing the applicable quota constraint. Code that
expects the removed column requires a compatible restored schema.

### Decimal default transition (migration 0009)

Migration 0009 establishes separate callable
field defaults and evaluates each existing policy field independently. Only a
1,073,741,824-byte field with no explicit quota-change evidence is converted.
Recorded append-only audit installation must predate the initial file-library
migration, and migration 0008 must be recorded. Missing or inconsistent history,
unknown/unscoped quota audit records, explicit changes (including changing back
to 1 GiB), or custom default configuration preserve the affected values. Legacy
per-library audit targets protect the corresponding department or shared station
policy, including station limits reconciled by 0008. A malformed event scoped to
a department protects both fields; an unscoped event protects all policies.

This inference relies on the supported audited configuration paths. Direct SQL
writes are not identifiable from the available provenance. The migration locks
existing policy rows before reading audit evidence, so in-flight supported quota
changes commit before they are evaluated. It prints
updated and preserved counts for each field, never changes source usage/revisions,
publication jobs or audit rows, and does not backfill customized values. Its data
conversion is not reversed automatically: doing so could undo later administrator
intent. Schema rollback restores the old callable defaults only.

## Recovery release checks

The [Recovery Assistant](operations.md#guided-application-recovery) requires
a prepared target with the matching release, origin and PostgreSQL major,
public TLS configuration and independent access to the application backup
repository. Recovery uses the target's normal backend systemd unit and
runtime database role to verify the application through its private socket
before the operator approves public release. Keep recovery maintenance
overrides in place if checks fail. The installer will not advance an
installation held for unresolved recovery. Actual service startup, failure,
reboot, rollback and release remain part of
[recovery exercises](acceptance.md#recovery-exercises).

## Privacy retention upgrade

The forward migration `privacy.0013_closed_evidence_retention` assigns the
three-year default to existing Department privacy policies and installs the
narrow retention functions. The migration leaves closed families and audit
rows in place. The existing worker applies the configured policy when
maintenance next runs, including to evidence whose existing closure timestamp
already makes it eligible. Review any Department-specific requirement before
resuming maintenance. Follow the established owner-run schema migration
and role verification steps. The runtime can invoke the fixed-purpose
functions and retains its existing append-only evidence and audit privileges.

## Application backup readiness

For a first local repository after successful installation, run
`sudo firedash backup setup` from a terminal and follow the
[backup onboarding procedure](operations.md#first-local-application-backup).
Older releases without the dispatcher action or active setup module cannot
run this workflow. Installation and updates do not initialize repositories.
The installer can enable existing backup timers when both credentials and
`backup.env` are present. Guided setup publishes that file only after initial
backup verification.

The installer schedules application backups hourly at minute 15 UTC and repository
pruning at 04:45 UTC when operators provision the application backup
configuration and credentials. The independent TLS and EULA recovery paths
remain separate. Prepare and validate the repository before relying on the
backup timer. A replacement host requires the exact release and PostgreSQL
major of the selected snapshot, its own database role credentials, matching
public origin and functioning local deployment configuration. Mount custom storage at the parent of the configured durable
roots so the assistant can replace those directories while services are
quiesced. Use the [guided recovery procedure](operations.md#guided-application-recovery).

## Feedback deployment

The installer provisions separate feedback transport credentials under
`/etc/fire-backend/credentials`. Only the web service receives the private
ring. Manifest workers receive the public credential. Check the 12 MiB
Nginx submission limit and the five-minute `fire-feedback.timer` after
upgrade. Include that timer in quiescing and controlled activation.
Restore matching release, database and credential inventory on rollback.
See [feedback operations](operations.md#feedback-operations).

## Hostname transition

Install the release and schema migration before starting the
[controlled domain change](tls-management.md#migrate-a-managed-http-01-hostname).
On Debian 13 with managed HTTP-01, migration includes
[local preparation](tls-management.md#local-tls-preparation). Convergence
reports local receipts without enabling a TLS backup timer, approving packages
or preparing a repository. Scheduled HTTPS REST coverage retains its own checks.
Normal convergence leaves the hostname unchanged. Verify the installed helper
and privacy worker unit. Updates remain blocked during active transitions
and interrupted recovery. Finalize explicitly before the next release.

The `deployment-security` job runs a dedicated Linux root test with synthetic
HTTP-01 material in a disposable private directory. It initializes a separate
encrypted local Restic repository, restores and verifies the selected snapshot
in isolation with OpenSSL, and checks rejection of a mismatched recovery proof.
It neither issues certificates through ACME nor activates services.
