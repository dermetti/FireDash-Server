<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Configuration reference

Production uses three files; systemd loads only the generated runtime file:

| File | Owner / mode | Purpose |
| --- | --- | --- |
| `/etc/fire-backend/install.conf` | `root:root 0640` | Installer URL, TLS mode/paths and lifecycle settings, mail proxy, requested release and successful SHA |
| `/etc/fire-backend/overrides.env` | `root:root 0640` | Optional operator tuning; empty commented file on fresh installs |
| `/etc/fire-backend/fire-backend.env` | `root:fire_backend 0640` | Installer-generated runtime configuration, including managed database/Django secrets |

Edit `overrides.env`, then rerun `sudo firedash update`
to validate and apply it. Values are literal `KEY=VALUE` data: no quotes, shell
expansion, inline comments, duplicates, or unknown settings. Diagnostics identify
setting names without their values. An absent override uses the application default.
The installer preserves protected credential files in their existing directory.
Do not edit the generated runtime file.

`FIREDASH_PUBLIC_ORIGIN` supplies the Monitoring API URL shown in System
Settings. The credential itself is installation-local state in
`/var/lib/fire-backend/monitoring`, managed through System Settings.
Production uses this fixed location. See [monitoring operations](operations.md#application-health-api).

| Approved override | Default | Accepted range |
| --- | --- | --- |
| `MAX_INGEST_UPLOAD_BYTES` | 268435456 | Integer 1 to 536870912 (aggregate upload ceiling) |
| `MAX_PDF_PACKAGE_DOCUMENTS` | 250 | Integer 1 to 1000 |
| `FILE_LIBRARY_MAX_FILE_BYTES` | 26214400 | Integer 1 to 104857600 (PDF input ceiling); at most upload ceiling |
| `REPORT_TRANSFER_MAX_REPORTS` | 20 | Integer 1 to 100 |
| `REPORT_TRANSFER_SPOOL_MAX_BYTES` | 5368709120 (5 GiB) | Integer 1 to 1125899906842624 |
| `REPORT_TRANSFER_MIN_FREE_BYTES` | 2147483648 (2 GiB) | Integer 0 to 1125899906842624. Zero disables the reserve check |
| `OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS` | 5 | Decimal 0.1 to 120; at most read timeout |
| `OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS` | 15 | Decimal 0.1 to 300 |
| `OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS` | 15 | Decimal 0.1 to 300 |

Credentials, key selectors/paths, public origin and trust, TLS, other storage and publication
ceilings, encryption, retention and deletion policy are excluded. In particular,
`PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=True` still requires the separately
approved read-only audit, backup review and activation safeguards documented in
[operations.md](operations.md). The ordinary override mechanism cannot enable it.
File-library quota defaults do not modify existing persisted department policies.
Other settings below describe application defaults and internal configuration;
the table does not expand the production override allowlist.

Supplementary EULA acceptance is a manual installer action. The installer
keeps resulting evidence under `/etc/fire-backend/eula/`; neither
`install.conf` nor the runtime environment carries consent. See
[local evidence](../deploy/EULA-evidence.md).

Schema-1 migration compares the complete frozen installer baseline before
maintenance. Managed secrets and the four original key selectors are preserved exactly.
An absent Feedback selector defaults to `feedback-1`.
A changed allowlisted limit needs an explicitly matching operator override;
unclassified settings or altered fixed values stop deployment for review.
No values are printed. An unchanged verified schema-1 server receives empty
overrides. A protected `install.conf.pending` journal permits recovery across
interrupted atomic runtime/install-file promotion; rerun the installer to converge.

## Django and web

| Setting | Default / requirement | Notes |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | required in production | Secret. |
| `DJANGO_ALLOWED_HOSTS` | required in production | Comma-separated hosts. |
| `FIREDASH_PUBLIC_ORIGIN` | required in production | Non-secret HTTPS origin encoded in tablet provisioning QR payloads; no path or query. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated origins. |
| `DJANGO_STATIC_ROOT` | `/var/lib/fire-backend/static` | Static collection destination. |
| `ADMIN_SESSION_MAX_AGE_SECONDS` | `28800` | Browser-session lifetime. |
| `PRE_MFA_SESSION_MAX_AGE_SECONDS` | `600` | Pre-TOTP lifetime. |
| `AUTH_THROTTLE_MAX_FAILURES` | `5` | Login/TOTP throttle threshold. |
| `AUTH_THROTTLE_WINDOW_SECONDS` | `900` | Throttle window. |
| `AUTH_THROTTLE_LOCKOUT_SECONDS` | `900` | Throttle lockout. |
| `RECENT_REAUTH_MAX_AGE_SECONDS` | `900` | Fresh step-up-auth window. |
| `TRUSTED_PROXY_IPS` | `127.0.0.1,::1` | Addresses trusted to supply proxy metadata. |
| `TRUSTED_PROXY_UNIX_SOCKET` | Empty in base settings, `/run/fire-backend/gunicorn.sock` in production | Fixed setting for [trusted ingress](security.md#ingress-setup-credentials-and-mfa). |

## PostgreSQL

`POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_HOST` are
required in production. `POSTGRES_PORT` defaults to `5432`. The runtime role
is intentionally different from the database-owner and backup roles described
in [deployment.md](deployment.md); their passwords are credentials, not
application environment settings.

## Reference data and PDF sanitisation

| Setting | Default |
| --- | --- |
| `REFERENCE_DATA_QUARANTINE_ROOT` | `/var/lib/fire-backend/quarantine` |
| `REFERENCE_DATA_SANITIZER_OUTPUT_ROOT` | `/var/lib/fire-backend/sanitizer-output` |
| `REFERENCE_DATA_ACCEPTED_ROOT` | `/var/lib/fire-backend/fire-plans` |
| `MAX_PDF_INPUT_BYTES` | 100 MiB |
| `MAX_PDF_OUTPUT_BYTES` | 150 MiB |
| `MAX_PDF_PAGES` | 500 |
| `PDF_SANITIZER_TIMEOUT_SECONDS` | 60 |
| `PDF_SANITIZER_MEMORY_MAX_BYTES` | 512 MiB |
| `PDF_SANITIZER_BROKER_SOCKET` | `/run/fire-pdf-sanitizer-broker/broker.sock` |

Canonical ingestion stages source uploads privately before administrator
confirmation. The staging root must not be Nginx-served and must be writable
only by the application identity; it contains no publication credentials.

| Setting | Default |
| --- | --- |
| `INGESTION_STAGING_ROOT` | `/var/lib/fire-backend/import-staging` |
| `MAX_STRUCTURED_IMPORT_BYTES` | 20 MiB |
| `MAX_STRUCTURED_IMPORT_ROWS` | 20,000 |
| `MAX_HYDRANT_GEOJSON_FEATURES` | 50,000 |
| `MAX_IMPORT_VALIDATION_ERRORS` | 200 |
| `MAX_INGEST_UPLOAD_BYTES` | 256 MiB |
| `MAX_PDF_PACKAGE_EXPANDED_BYTES` | 512 MiB |
| `MAX_PDF_PACKAGE_DOCUMENTS` | 250 |
| `IMPORT_PREVIEW_RETENTION_DAYS` | `7` |
| `IMPORT_APPLIED_SOURCE_RETENTION_DAYS` | `30` |

The broker socket is private to the application path.

Nginx limits ordinary form bodies to 3 MiB and the Tablet API to 64 KiB,
with exceptions of 96 MiB for report submissions and 12 MiB for Feedback
submissions. HTTPS `/privacy/` allows 16 KiB and `/health/application`
allows 1 KiB. See [ingress throttling](security.md#ingress-setup-credentials-and-mfa).
The single-plan PDF routes
allow 101 MiB for a 100 MiB PDF plus framing. Bulk and library upload routes
allow 300 MiB by default and scale for a larger configured ingestion ceiling,
up to 600 MiB. Application limits apply independently. Nginx buffers large
requests, so size temporary storage and worker capacity for concurrent uploads.

## Publications

| Setting | Default |
| --- | --- |
| `PUBLICATION_WORKER_BATCH_SIZE` | `10` |
| `PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS` | `300` |
| `PUBLICATION_JOB_MAX_ATTEMPTS` | `3` |
| `PUBLICATION_BUILD_WAKE_SOCKET_PATH` | `/run/fire-backend/publication-build.sock` |
| `PUBLICATION_BUILD_WAKE_TIMEOUT_SECONDS` | `1.0` |
| `PUBLICATION_BUILD_SUMMARY_MAX_ITEMS` | `50000` |
| `SIGNED_MANIFEST_RETENTION_DAYS` | `30` |
| `PUBLICATION_ARTIFACT_ROOT` | `/var/lib/fire-backend/publications` |
| `PUBLICATION_ARTIFACT_TEMP_ROOT` | `/var/lib/fire-backend/publications/.tmp` |
| `PUBLICATION_ARTIFACT_MAX_BYTES` | 600 MiB (per encrypted artifact; document datasets encrypt individual PDFs) |
| `PUBLICATION_ARTIFACT_STALE_SECONDS` | `3600` |
| `PUBLICATION_RETAINED_ROLLBACK_PREDECESSORS` | `2` |
| `PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED` | `False` |
| `PUBLICATION_TERMINAL_SNAPSHOT_RETENTION_DAYS` | `30` |
| `PUBLICATION_RETENTION_BATCH_SIZE` | `100` |
| `PUBLICATION_KEK_VERSION` | `1` |
| `PUBLICATION_SIGNING_KEY_VERSION` | `1` |

The artifact temporary root must be a strict descendant of the artifact root
so final promotion is an atomic same-filesystem rename. Normal source edits
coalesce for the nightly build rather than a sliding debounce.

Retention protects the current publication and serializes with live lifecycle
operations. `PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=False` is the application
default: protect the newest `PUBLICATION_RETAINED_ROLLBACK_PREDECESSORS`
(default two) superseded rows with READY artifact metadata (`artifact_status=READY`
and `artifact_ready=True`). These rows need not be strictly restorable.
With the flag `True`, protect up to that many newest genuinely restorable
superseded publications using the same strict metadata validator as rollback;
invalid generations consume no protected slot, so zero or one may be protected.
This is not a physical ciphertext integrity/availability audit or fresh signature
verification; selection reads no artifact files and unwraps no private keys.

Older successful superseded publications become `OBSOLETE`; aged `FAILED` and
`CANCELLED` attempts retain their status while their source snapshots are purged.
Retirement preserves historical database identities, versions, timestamps and
signed metadata while releasing operational references/payloads after commit.
Do not lower the predecessor limit without separate lifecycle-policy approval.

For `station_personnel`, `department_phonebook` and `station_phonebook`,
Fail Forward overrides predecessor protection and the terminal snapshot age.
Regular maintenance removes their superseded artifacts and terminal source
snapshots. The batch-size setting still bounds a maintenance pass.

The independent `audit_publication_retention` command compares both policies
read-only. Enabling restore-aware selection requires separate owner approval,
review of affected candidates, shared references and backups. The next scheduled
maintenance run can retire previously protected invalid generations. Disabling
the flag later changes future selection only; it cannot recover deleted
ciphertext, snapshots or released references. See the
[retention runbook](operations.md#publication-retention-policy-and-audit).
Repository defaults do not establish the value in any deployed environment.

Publication credentials are normally resolved from systemd's per-service
`CREDENTIALS_DIRECTORY`; do not configure a unit-name-specific credential path.
The explicit `PUBLICATION_KEK_CREDENTIAL_PATH`,
`PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH`, and
`PUBLICATION_SIGNING_PUBLIC_KEY_RING_CREDENTIAL_PATH` overrides exist only for
development and focused tests. Production loads a root-managed JSON public-key
ring credential with exact version-to-standard-Base64 raw-Ed25519-key entries.
The web service receives only this public ring; it never receives a private
signing key or the KEK.

The installer maintains `/etc/fire-backend/credentials/publication-signing-public-key-ring.json`
as root:root mode `0600`. Its deliberately small format is:

```json
{"keys":{"1":"<standard-Base64 raw 32-byte Ed25519 public key>","2":"<...>"}}
```

Every key version matches `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. The active
`PUBLICATION_SIGNING_KEY_VERSION` must exist in the ring and match the public
key derived from the worker-only active private seed. Installer reruns retain
unrelated historical entries; they never prune the ring.

Rotate the active signing pair only with the root-only two-phase
`/srv/firedash/current/deploy/rotate-publication-signing-key` helper. It preserves this public ring,
keeps active private credentials root-only, and changes only
`PUBLICATION_SIGNING_KEY_VERSION` in `fire-backend.env`; see the operational
[rotation runbook](operations.md#publication-signing-key-rotation). The KEK is
not a signing-key rotation input.

## Application-secret encryption

Stored outbound mail credentials and encrypted Feedback fields share an
AES-256-GCM key ring, independent of publication encryption and signing.
The web, privacy delivery and Feedback services receive it through systemd
as `application-secret-kek-ring`.
For non-systemd use, set the explicit `APPLICATION_SECRET_KEK_CREDENTIAL_PATH`
to an equivalently protected file. Do not put key material in the environment
file in production.

| Setting | Default |
| --- | --- |
| `APPLICATION_SECRET_KEK_VERSION` | `1` |
| `APPLICATION_SECRET_KEK_CREDENTIAL_PATH` | `$CREDENTIALS_DIRECTORY/application-secret-kek-ring` (explicit development/test override only) |

The credential is root-managed mode `0600` JSON. Its version-to-key format
allows a new active key to be introduced while older encrypted database values
remain decryptable until they are re-encrypted:

```json
{"keys":{"1":"<standard-Base64 raw 32-byte AES key>","2":"<...>"}}
```

Fresh installs and upgrades from releases predating outbound mail provision an
absent initial credential automatically. A valid existing credential is reused
byte-for-byte; a malformed existing credential is never replaced automatically,
because doing so could make stored credentials undecryptable. Restore or repair
that root-managed file from the corresponding key backup before redeploying.

`APPLICATION_SECRET_KEK_VERSION` selects a listed version for new writes. Keep
previous entries until all values using them have been re-encrypted. The
application fails closed if the credential is absent, malformed, the selected
version is unavailable, or authentication fails.

### Application-secret KEK rotation and recovery

Generate each new key as 32 cryptographically random bytes and store its
standard-Base64 value only in the root-managed key-ring credential. Back up that
credential separately from PostgreSQL, with access controls equivalent to other
production key material. A PostgreSQL backup alone cannot restore encrypted mail
credentials or tickets. Recovery requires every corresponding application-secret key
version.

For a planned rotation, add the new version while retaining all old versions.
The installer preserves the key selector. It is not an `overrides.env`
setting. Use the authorized credential maintenance process for your installation.
Coordinate `APPLICATION_SECRET_KEK_VERSION` and credential delivery across
all three services. Restart consumers with the updated ring and active version.
The rotation command includes Feedback. Use the [authorized application
environment](operations.md#administration-cli) with that same configuration.
Run `python manage.py rotate_outbound_mail_secrets --status`, then
`python manage.py rotate_outbound_mail_secrets --rotate`; rerunning the rotate
command is safe after an interruption because already-current envelopes are
skipped. Finally run `python manage.py rotate_outbound_mail_secrets
--check-retirement OLD_VERSION`. Remove an old live key only after that check
succeeds.

Keep prior key versions for as long as any retained database backup might need
them. Even after all live rows have been re-encrypted, historical backups can
contain ciphertext under retired versions. If rotation fails, restore the
previous active-version deployment setting while retaining the complete key
ring, remediate the sanitized command reference, and rerun; never remove a key
needed by a still-live row or retained backup.

## Outbound-mail egress

API mail providers use direct HTTPS egress by default. Set
`OUTBOUND_MAIL_HTTPS_PROXY` only when the deployment requires a dedicated HTTPS
egress proxy; it accepts an `http://` or `https://` proxy URL. When configured,
outbound-mail requests use that proxy exclusively and do not retry directly.
This environment value supplies the deployment default. System administrators
can save an application override in **System Settings → Outbound Email**.
Saving an empty override selects direct HTTPS egress.

| Setting | Default |
| --- | --- |
| `OUTBOUND_MAIL_HTTPS_PROXY` | unset (direct egress) |
| `OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS` | `5` |
| `OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS` | `15` |
| `OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS` | `15` |
| `OUTBOUND_MAIL_SMTP_ALLOWED_HOSTS` | unset |
| `OUTBOUND_MAIL_SMTP_ALLOWED_NETWORKS` | unset |

SMTP destinations must be DNS hostnames that resolve only to globally routable
addresses. IP literals and private, loopback, link-local, reserved, multicast,
or documentation addresses are rejected for both delivery and verification.
For a self-hosted relay, deployment operators may set a comma-separated exact
hostname in `OUTBOUND_MAIL_SMTP_ALLOWED_HOSTS` or a narrowly scoped CIDR in
`OUTBOUND_MAIL_SMTP_ALLOWED_NETWORKS`. These exceptions are deployment-only;
they are not Department or System Admin settings. SMTP connects are pinned to
the checked DNS answers to prevent a later resolver result from changing the
destination.

## Application compatibility and time display

System administrators manage FireDash app minimum versions and system date and
time display in **System Settings**. Minimum versions are stored independently
per server-supported API generation. The shared system locale and timezone policy
defaults to `de-DE` and `Europe/Berlin` when no row has been saved. Departments
and their stations use their own department policy. Both use the same supported
locale and timezone choices for HTML presentation. Stored, API, canonical,
legal-evidence, and security timestamps retain their existing representations.

## Tablets, backups, and restore

Department administrators set the maximum offline tablet lease in their
department's **System Settings → Tablet authorization**. The default is seven
days, with an allowed range of 3–365 days. Automatic check-in
renewal occurs only with 48 hours or less remaining; authenticated tablet
refresh explicitly tops up an eligible active installation.

Prefer [guided setup](operations.md#first-local-application-backup) with
`sudo firedash backup setup` for a new local encrypted application repository.
It persists the validated hostname as the installation ID, derives the managed
database endpoint, and uses the existing protected backup role credential.
It creates root-owned 0600 configuration and credential files and a private
0700 repository. The exclusive-writer declaration defaults to false. Keep
the repository password separately. Setup leaves existing identities,
legacy settings, credentials and repositories unchanged.

For manual setup, including advanced and external repositories, configure
the application backup in root-owned `/etc/fire-backend/backup.env`
with mode `0640` or stricter and literal `KEY=VALUE` entries. Set
`BACKUP_PG_HOST`, `BACKUP_PG_DATABASE`, `BACKUP_PG_USER` and optionally
`BACKUP_PG_PORT` for the established read-only backup role. Set
`RESTIC_REPOSITORY` or a protected `RESTIC_REPOSITORY_FILE`. Keep the Restic
password and PostgreSQL passfile in the independently provisioned
`credentials/restic-password` and `credentials/backup-pgpass` files.
For a Restic REST backend, `RESTIC_REST_USERNAME` and a protected
`RESTIC_REST_PASSWORD_FILE` may supply backend authentication. Preserve
repository recovery credentials separately from the backed-up host.

Safe default for automatic release cleanup in the protected `backup.env`:

```dotenv
# Enable only after verifying exclusive, coordinated repository writes.
BACKUP_EXCLUSIVE_WRITER=false
```

Omission also disables automatic removal with configured application backups.
Only literal `true` enables the [full assessment](operations.md#automatic-release-cleanup).
This setting does not affect TLS backups.

Use a unique, stable `BACKUP_INSTALLATION_ID` in a shared application
repository. It defaults to the current hostname. Preserve this identity when
moving an installation to a replacement host so logical retention continues
for the existing snapshots. Set `BACKUP_LEGACY_HOST` only when the known legacy
hostname differs. The application and TLS backup
repositories are independent. Obsolete `RESTIC_KEEP_DAILY`,
`RESTIC_KEEP_WEEKLY` and `RESTIC_KEEP_MONTHLY` settings have no effect.
See the [operations procedures](operations.md#backup-and-restore).

## Report Transfer

These application defaults come from `config/settings/base.py`; integer limits
are checked in `apps/report_transfer/apps.py` and `security.py`. MiB means
1,048,576 bytes. The canonical [feature guide](report-transfer.md) describes the
format/lifecycle; these settings do not enable direct PDF-mail.

| Setting | Application default | Allowed bound / handling |
| --- | --- | --- |
| `REPORT_TRANSFER_KEYRING_PATH` | `$CREDENTIALS_DIRECTORY/report-transfer-keyring` when credentials are available | Explicit development/test override; outside systemd resolves to `/run/credentials/report-transfer-keyring`, with no embedded key fallback |
| `REPORT_TRANSFER_PUBLIC_KEY_PATH` | `$CREDENTIALS_DIRECTORY/report-transfer-public-key` when credentials are available | Explicit development/test override; outside systemd resolves to `/run/credentials/report-transfer-public-key`, with no fallback to the private keyring |
| `REPORT_TRANSFER_ACTIVE_KEY` | `1` | Must exist in dedicated keyring; identifier matches `[A-Za-z0-9._-]{1,64}` |
| `REPORT_TRANSFER_ROOT` | `/var/spool/firedash-reports` | Private spool; cannot overlap publication, media, import staging or accepted-source storage |
| `REPORT_TRANSFER_MAX_REQUEST_BYTES` | 96 MiB (100663296) | Integer 1 to 128 MiB; whole encoded request plus separate canonical envelope check |
| `REPORT_TRANSFER_MAX_JSON_BYTES` | 1 MiB (1048576) | Integer 1 to 1 MiB decoded report; canonical document independently capped at 1 MiB |
| `REPORT_TRANSFER_MAX_JPEG_BYTES` | 4 MiB (4194304) | Integer 1 to 8 MiB per decoded JPEG |
| `REPORT_TRANSFER_MAX_ATTACHMENTS` | 12 | Integer 0 to 32 |
| `REPORT_TRANSFER_MAX_IMAGE_PIXELS` | 16000000 | Integer 1 to 32000000 per JPEG |
| `REPORT_TRANSFER_MAILS_PER_MINUTE` | 3 | Integer 1 to 10 per installation/recipient, rolling minute |
| `REPORT_TRANSFER_MAILS_PER_HOUR` | 10 | Integer 1 to 60 per installation, rolling hour |
| `REPORT_TRANSFER_MAX_REPORTS` | 20 | Runtime clamps effective selection limit to 1 to 100; no silent truncation |

The installer explicitly persists `REPORT_TRANSFER_ACTIVE_KEY` and canonical
`REPORT_TRANSFER_ROOT` in the runtime environment. It preserves the active
version and every existing valid key; it does not persist each size/rate
default as a separate installer choice. Those values come from application
defaults unless explicitly configured. Content retention is fixed at 48 hours
from server acceptance and has no department or environment setting. Remove
obsolete `REPORT_TRANSFER_RETENTION_HOURS` entries during upgrade. Persisted
earlier deadlines are preserved. Minimal terminal records expire after 96 hours
from acceptance once physical deletion is complete. Standard convergence rejects custom spool
paths and direct credential path overrides until reconciled. See
[deployment](deployment.md#report-transfer-provisioning).

The durable root-owned `0600` credential is
`/etc/fire-backend/credentials/report-transfer-keyring.json`, delivered to web as
`report-transfer-keyring` with systemd `LoadCredential`. Its format is
`{"keys":{"VERSION":"PKCS8_PRIVATE_PEM_STRING"}}`; keys must be RSA, at least
3072 bits, with no duplicate JSON members. No private material belongs in env
files, logs or source. This keyring is separate from publication HPKE/KEK/signing
and application-secret encryption. Add new immutable versions for rotation;
retain historical private keys while any live report requires decryption. Exact
validated replay needs the stored digest, but exports need the private key.

The installer derives `report-transfer-public-key.json` in the same protected
credential directory. It contains `kid` and `public_key_pem` for the active RSA
key. Web and manifest workers use the public credential to advertise the same
configuration. A missing, malformed or wrong-version public credential advertises
only `{"version":1,"enabled":false}`. Server-side decryption requires the public
key to match the active private key, and the deployment verifier checks the pair
and compares the configuration from both running services.
`FIREDASH_PUBLIC_ORIGIN` must be a valid HTTPS origin for link issuance; mail
provider/domain verification remains required. Portal sessions require database
Django sessions; link validity (60 minutes), inactivity (30 minutes), download
interval (48 hours) and transfer-request parser limit (4096 bytes) are fixed
behavior, not additional `REPORT_TRANSFER_*` environment settings. Request
limits still require upstream timeout/concurrency and spool-capacity planning.

## TLS settings

These literal root-only `install.conf` settings are installer configuration,
never application overrides or runtime credentials. Missing mode on an established
installation means `manual`. See [TLS workflows](tls-management.md) for commands,
CGNAT adoption, prerequisites and recovery.

| Setting | Meaning / default |
| --- | --- |
| `FIREDASH_TLS_MODE` | `manual`, `letsencrypt-http01`, `letsencrypt-dns01` |
| `FIREDASH_TLS_CERT_PATH`, `FIREDASH_TLS_KEY_PATH` | Manual/adopted existing paths, or managed verified-copy paths |
| `FIREDASH_ACME_EMAIL` | Contact email for fresh issuance |
| `FIREDASH_ACME_AGREE_TOS` | Explicit `yes` for fresh issuance; `no` otherwise |
| `FIREDASH_TLS_WARNING_DAYS` | Expiry warning threshold, default 30, accepted 1..60 |
| `FIREDASH_TLS_CERTBOT_PATH` | Absolute Certbot executable; HTTP default `/usr/bin/certbot`, DNS default `/usr/local/bin/certbot` |
| `FIREDASH_TLS_LINEAGE` | Fresh default `firedash`; exact selected host lineage for adoption |
| `FIREDASH_TLS_ADOPT_DNS01` | `yes` for explicitly adopted host DNS lineage; default `no` |
| `FIREDASH_TLS_DNS_CREDENTIALS` | Fresh DNS credential file path only; adoption can read the path from the existing renewal INI |

CLI names are `--tls-mode`, `--tls-cert`, `--tls-key`, `--acme-email`,
`--acme-agree-tos`, `--tls-warning-days`, `--tls-certbot`, `--tls-lineage`,
`--tls-adopt-dns01`, and `--tls-dns-credentials` (legacy alias `--dns-netcup-credentials`). Existing manual-to-DNS
adoption requires the explicit CLI adoption flag and passes full lineage checks;
other mode changes stop for review. Neither DNS API values nor private key bytes
belong in these files, command arguments, environment dumps or application settings.

### DNS adapter settings

The root-only `install.conf` also supports
`FIREDASH_TLS_DNS_BACKEND` (`certbot-multi` for new issuance, `certbot-existing`
for explicit adoption), `FIREDASH_TLS_DNS_PROVIDER` (reviewed dns-multi provider),
`FIREDASH_TLS_DNS_AUTHENTICATOR` (exact saved plugin for adoption),
`FIREDASH_TLS_DNS_PLUGIN_APPROVED=yes` (privileged dependency/provenance approval),
and `FIREDASH_TLS_DNS_PROPAGATION_SECONDS` (30..1800; new issuance default 900).
The shared credential **path** remains `FIREDASH_TLS_DNS_CREDENTIALS`. These
settings are not Django/Gunicorn settings; never add secret contents to them.
CLI equivalents are `--tls-dns-backend`, `--tls-dns-provider`,
`--tls-dns-authenticator`, `--tls-dns-plugin-approved`,
`--tls-dns-propagation-seconds`, `--tls-dns-credentials`.

Existing managed DNS configurations without backend keys retain their Netcup renewal binding. Existing backend/authenticator
changes are refused for separate transition review. See the [three workflows,
versioned dependency process and credential rules](tls-management.md).

For [local TLS preparation](tls-management.md#local-tls-preparation), the domain
helper creates root-only `domain-tls-backup.conf`, a private `tls-backup/`
directory and an independent `repository-password`. Keep this configuration
separate from application backup and scheduled TLS repositories.

Scheduled HTTPS REST backups use root-only `tls-backup.conf`. No repository,
repository password or backup provenance file is required for normal adoption or
managed issuance. The installer enables the TLS renewal timer for managed modes
regardless of backup configuration. It attempts to enable the backup timer only
when its configuration exists. Deployment backup checks warn rather than fail;
standalone backup monitoring retains strict failure reporting. See
[optional TLS backups and recovery](tls-management.md#backup-ownership-and-repository).

## Feedback

| Internal setting | Default |
| --- | --- |
| `FEEDBACK_ACTIVE_KEY` | `feedback-1` |
| `FEEDBACK_KEYRING_PATH` | systemd credential `feedback-keyring` |
| `FEEDBACK_PUBLIC_KEY_PATH` | systemd credential `feedback-public-key` |

See [advertised limits](feedback.md#configuration-and-upload) and
[key continuity](operations.md#feedback-operations). Keep these credentials
separate from Report Transfer.

## Privacy mail limits

| Internal setting | Default |
| --- | ---: |
| `PRIVACY_MAGIC_EMAIL_MINUTE` | 1 |
| `PRIVACY_MAGIC_EMAIL_HOUR` | 5 |
| `PRIVACY_MAGIC_IP_MINUTE` | 20 |
| `PRIVACY_MAGIC_DEPARTMENT_HOUR` | 1000 |
| `PRIVACY_INVITATION_DEPARTMENT_HOUR` | 2000 |

See [admission and revocation](privacy-consent-domain.md#invitations-authentication-and-transactional-revocation)
for scope and enforcement.

## Closed privacy evidence retention

Department Administrators set **Aufbewahrungsfrist in Jahren** in
**Datenschutzeinstellungen**. The default is three calendar years and the
minimum is one year. The setting is stored in the Department privacy policy.
It applies from the recorded offboarding time to all retained closed
identities in that Department, including ones closed before a policy change
or upgrade. Active identities and refusals stay under the ongoing enforcement
rules. Changes require recent reauthentication. A shorter period also
requires explicit confirmation. See the [retention matrix](privacy-consent-domain.md#retention-and-permanent-deletion).

## Managed origin transition

Use the [domain commands](tls-management.md#migrate-a-managed-http-01-hostname)
for an established HTTP-01 installation. The helper manages both allowed hosts,
CSRF origins and the canonical public origin together. Historical mail origins
never extend these lists. Local migration recovery uses root-only
`domain-tls-backup.conf` separately from application backup settings.
Do not configure it alongside `tls-backup.conf`.
