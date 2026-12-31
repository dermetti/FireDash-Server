<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# TLS management

Use [Deployment](deployment.md#standard-installation-and-updates) for the installer entrypoint,
[Configuration](configuration.md#tls-settings) for settings, and
[Acceptance](acceptance.md#certificate-lifecycle) for release evidence.

The installer examples below change the host. Run them from a verified
release checkout as an authorized operator. Set `APPROVED_SHA` to its full
40-character commit ID. Complete the [installation prerequisites and legal
steps](deployment.md#standard-installation-and-updates) and use `--acme-agree-tos`
only after reviewing and accepting the subscriber agreement.

## Modes and ownership

| Mode | Issuance and renewal | Existing paths |
| --- | --- | --- |
| `manual` | External owner; installer validates only | Preserved; `--tls-cert` and `--tls-key` remain supported |
| `letsencrypt-http01` | Default on a fresh public VPS; Certbot webroot | FireDash verified copies under `/etc/fire-backend/tls/current/` |
| `letsencrypt-dns01` | Reviewed Certbot DNS adapter; no inbound ACME access required | Fresh issuance uses verified copies; explicit adoption keeps existing Certbot paths |

An installation without a persisted mode remains `manual`. No DNS-01 lineage is
converted to HTTP-01. The supported mode transition is explicit adoption from
manual to DNS-01 with `--tls-adopt-dns01`; other transitions fail for operator
review. Do not edit the mode to bypass validation. Renewals never run Django,
Gunicorn, migrations or database commands.

## Manual certificates

Supply the existing full chain and matching private key with `--tls-mode manual`,
`--tls-cert` and `--tls-key`. Use the unattended example in
[Deployment](deployment.md#standard-installation-and-updates) when appropriate.
Keep the configured paths and protect private-key ownership and permissions.
The certificate owner handles renewal and activation outside FireDash. Run the
deployment verifier after replacement to confirm the served hostname, key and
validity. An expired manual certificate must be renewed before the installer
can converge.

## Fresh public Debian 13 amd64 VPS

Point every published A and AAAA record at a public interface on this server.
Remove stale AAAA records or configure IPv6 routing and firewall rules correctly.
The preflight requires directly assigned public addresses; reverse proxies,
shared hosting and public-to-private NAT need a separately reviewed network plan
or DNS-01. Allow public inbound TCP 80 and 443 through the VPS and provider
firewalls. Outbound HTTPS and working DNS resolution are also required.

Run the normal exact-SHA installer entrypoint. A fresh installation defaults to
HTTP-01 and prompts for the origin, ACME contact email and explicit acceptance
of the applicable [Let's Encrypt subscriber agreement](https://letsencrypt.org/repository/).
To supply the TLS settings explicitly during installation, run

```sh
sudo bash deploy/install.sh --ref "${APPROVED_SHA:?}" \
  --base-url https://firedash.example.org --tls-mode letsencrypt-http01 \
  --acme-email operator@example.org --acme-agree-tos
```

Missing inputs still use the protected terminal prompt. Unattended installation
also requires advance safety acknowledgment, legal mode and initial admin options. The installer
installs Debian Certbot/Nginx prerequisites when absent. It validates hostname
and all locally resolved A/AAAA addresses, installs only the FireDash HTTP
bootstrap site, and probes a random challenge through each address. These local
probes cannot prove Internet reachability; the ACME validation is authoritative.
Ordinary bootstrap requests receive 503. Certbot uses HTTP-01 webroot, without a
Nginx installer plugin. Only after certificate/key/hostname/date validation does
the installer activate its final HTTPS site and proceed to application setup.

The challenge location remains reachable over HTTP, without redirection, during
renewal. The ordinary redirect is inside `location /`, since a server-level
`return` would run before challenge location selection. Protected publication
locations, bearer-log suppression and unrelated sites are preserved.

## DNS backends and privileged dependencies

Certificate mode and DNS backend are separate. `certbot-multi` is the supported
fresh DNS backend. `certbot-existing` adopts a named existing Certbot lineage
without changing its authenticator. There is no new native-plugin issuance
backend; compatible native plugins can be adopted. Both reuse the same timer,
shared installer lock, scoped renewal, validation, deployment and rollback.

The repository ACME lock pins **Certbot/acme 5.7.0 + certbot-dns-multi 5.6.0**.
The plugin bundles lego v5.6.0. Review the
[hash-pinned ACME lock](../deploy/acme/requirements.lock) and
[installed dependency requirements](production-dependencies.md#installed-host-acceptance).
Provider availability is checked against that pinned bridge and a bounded
FireDash registry: `cloudflare`, `netcup`, `hetzner`, `ovh`, `digitalocean`,
`desec`, `gandiv5`, `porkbun`. Record staging evidence separately from
registry availability. Other providers fail closed until reviewed and added.

Upstream interfaces and provenance:
[certbot-dns-multi 5.6.0](https://github.com/alexzorin/certbot-dns-multi/tree/5.6.0),
[plugin source](https://github.com/alexzorin/certbot-dns-multi/blob/5.6.0/certbot_dns_multi/_internal/dns_multi.py),
[bridge dependencies](https://github.com/alexzorin/certbot-dns-multi/blob/5.6.0/certbot_dns_multi/_internal/bridge/go.mod),
[lego provider documentation](https://go-acme.github.io/lego/dns/).
The live lego website may describe providers newer than the pinned bridge.

### Explicit dependency provisioning on Debian 13 amd64

Review the plugin, bridge, lock, package provenance and advisories before root
execution. Review **all plugins in the selected Certbot environment**, since
Certbot can discover/import other installed plugins too. Do not install into the
Django virtualenv, use system Python pip, or replace an established Certbot
installation. The installer never automatically installs a DNS plugin.

On a disposable matching Debian 13/Python 3.13 build host, fetch wheels without
executing source builds:

```sh
python3 -m venv /tmp/firedash-acme-download
/tmp/firedash-acme-download/bin/python -m pip download \
  --only-binary=:all: --require-hashes -r deploy/acme/requirements.lock \
  -d /tmp/firedash-acme-wheels
```

After artifact review, transfer the wheelhouse securely to the new host.
Install Debian's `python3-venv`, `ca-certificates` and `util-linux`, then explicitly
run `sudo bash deploy/acme/install-environment.sh /path/to/reviewed-wheelhouse`.
It takes the FireDash lock, installs wheels offline with hash enforcement into
`/opt/fire-backend-acme-5.7.0-multi-5.6.0`, and activates
`/opt/fire-backend-acme` only after `pip check`. Existing environments are refused,
not overwritten. An interrupted install leaves an unactivated protected directory
for operator inspection. This is an explicitly reviewed installation step, not
an implicit root dependency update during application upgrade.

To update: review upstream changes/advisories, resolve a replacement hash lock
on the target platform (the current lock was generated with `uv pip compile
--python-version 3.13 --python-platform x86_64-unknown-linux-gnu --generate-hashes`),
review registry/options, update the version checks and versioned installation
path, and complete disposable native/staging tests. Do not run `pip install -U`
in a production environment or silently change an established authenticator.

## Fresh private/CGNAT installation with dns-multi

Use a domain you control; no public-IP comparison, inbound port or port forwarding
is required for ACME. DNS API, ACME HTTPS and DNS resolution must work outbound.
HTTPS access by users still requires the installation's own network plan.

Create a root:root 0600 **regular file** under protected, root-owned directories,
for example `/etc/private-acme/dns.ini` (parent mode 0700). Use
`dns_multi_provider = cloudflare` and the plugin's documented Cloudflare credential
keys, such as `CLOUDFLARE_DNS_API_TOKEN`, inside that file. For Netcup use
`dns_multi_provider = netcup` and the documented `NETCUP_CUSTOMER_NUMBER`,
`NETCUP_API_KEY`, `NETCUP_API_PASSWORD` keys. Supply actual secret values only
through protected file editing/provisioning, never CLI arguments or application
configuration. Use least-privilege DNS-zone credentials where supported.

```sh
sudo bash deploy/install.sh --ref "${APPROVED_SHA:?}" \
  --base-url https://firedash.example.org --tls-mode letsencrypt-dns01 \
  --tls-dns-backend certbot-multi --tls-dns-provider cloudflare \
  --tls-dns-plugin-approved --tls-certbot /opt/fire-backend-acme/bin/certbot \
  --tls-dns-credentials /etc/private-acme/dns.ini \
  --tls-dns-propagation-seconds 900 \
  --acme-email operator@example.org --acme-agree-tos
```

The approval flag attests that the operator reviewed the selected privileged
plugin environment and provenance. Missing values prompt interactively. New
issuance uses `dns-multi`, `--dns-multi-credentials` and a bounded 30..1800-second
propagation wait (default 900); no raw API values enter process arguments.
Provider selection is read from the protected file and must match configuration.
Privileged lifecycle child commands receive a minimal fixed environment; ambient
DNS credentials, Python/loader overrides and shell startup settings are excluded.
Only literal INI assignments for the selected provider's key prefix are accepted;
external programs, manual/webhook mechanisms, global environment controls and
`_FILE` indirection are excluded. Secret formats and API implementation remain
inside the upstream plugin. FireDash does not implement provider APIs.

## Adopt an existing DNS lineage

First review the existing Certbot executable/environment provenance, installed
plugins, exact lineage name, saved authenticator, approved production ACME server,
credential metadata and scheduler ownership. Inspect these privately as root;
do not paste renewal files, accounts or credential contents into logs/tickets.
Compatible plugins must use a protected `<authenticator_with_underscores>_credentials`
file parameter. Ambient credentials, external commands and auxiliary credential
mechanisms require a separate review and fail closed. A second compatible native
plugin, such as `dns-cloudflare`, uses the same adapter. Adopting `dns-multi`
also requires the provider selector and the pinned Certbot/plugin versions above.

This example adopts an existing Netcup lineage. Use the reviewed host paths
and retain the existing DNS authenticator:

```sh
sudo bash deploy/install.sh --ref "${APPROVED_SHA:?}" \
  --base-url https://firedash.example.org --tls-mode letsencrypt-dns01 \
  --tls-dns-backend certbot-existing --tls-dns-authenticator dns-netcup \
  --tls-dns-plugin-approved --tls-adopt-dns01 \
  --tls-certbot /usr/local/bin/certbot --tls-lineage firedash.example.org \
  --tls-cert /etc/letsencrypt/live/firedash.example.org/fullchain.pem \
  --tls-key /etc/letsencrypt/live/firedash.example.org/privkey.pem
```

Healthy adoption does not issue or renew, edit the INI, regenerate/move keys,
recreate accounts, modify credential contents, replace Nginx configuration during
TLS preparation, or change running application state. Actual later Certbot
renewals retain normal account/archive/renewal bookkeeping. Near-expiry/expired
managed certificates can renew through the existing recovery path before the
final validity gate. No public address or inbound probe occurs for DNS-01.

Adoption is a one-time ownership transition: subsequent exact-SHA installations
reuse the persisted mode, backend, authenticator, executable and lineage without
repeating the adoption flags. Privileged plugin approval and lineage checks
still apply. See [optional backups](#optional-backups-independent-certificate-management).

Existing managed DNS installations without persisted backend keys retain their
Netcup binding and existing private namespace or adopted host lineage. Missing
backend keys authorize **renewal only**, never fresh issuance. Keep established backend, provider,
authenticator, executable, lineage, credential binding and propagation settings
until a transition has been reviewed. Manual-to-DNS adoption
still requires the explicit adoption flag. The old `--dns-netcup-credentials`
argument remains a path-only compatibility alias; use `--tls-dns-credentials`.

No competing scheduler is automatically disabled. For adopted host lineages,
active standard Certbot timers, custom ACME timers/cron or unmanaged hooks fail
closed. Hosts with other certificates need an operator-reviewed scheduler split;
FireDash owns only its named lineage and must not interrupt other renewals.
Root-run ad hoc Certbot commands must use the FireDash lock and respect Certbot's
own namespace locks. Certbot installers, unreviewed hooks, server/authenticator
mismatches and additional credential mechanisms are rejected.

## Renewal, monitoring and recovery

`fire-tls-renew.timer` runs twice daily with up to one hour of random delay and
persistent missed-run recovery. Its root-only oneshot service uses the same
`/run/lock/firedash-install.lock` as the installer; a competing run fails safely
and retries on the next timer event. Certbot also locks its namespace. Fresh
managed certificates use `/etc/fire-backend/acme`, separate work/log directories
and the single `firedash` lineage. Adoption uses only the explicitly selected
host lineage with `renew --cert-name`, preserving the stored DNS authenticator.
There is no unrestricted renewal of all host certificates.

A deploy hook validates the renewed pair, hostname, dates and `nginx -t` before
reloading Nginx. It does not restart Gunicorn. No-op renewals do not reload.
Fresh-mode verified copies use an atomic current pointer and retain previous
generations. Adopted DNS-01 keeps standard Certbot live/archive symlinks; a
root-only recovery journal retains their previous targets across renewal and
restores them if validation fails. Certbot's normal renewal bookkeeping may
update its own INI during an actual renewal; FireDash never patches that INI.
Archive certificate/key files and account state are not deleted.

```sh
systemctl is-enabled fire-tls-renew.timer
systemctl is-active fire-tls-renew.timer
systemctl list-timers fire-tls-renew.timer
journalctl -u fire-tls-renew.service --since '7 days ago'
sudo bash /srv/firedash/current/deploy/verify-deployment.sh
```

**A staging renewal contacts external services.** DNS-01 creates and removes
validation TXT records with the configured DNS account. An authorized operator
can run `sudo python3 /usr/local/lib/fire-backend/tls.py dry-run`. This takes
the shared lock and runs Certbot's `--dry-run` without `--run-deploy-hooks`.
It leaves active certificates, Nginx and the application unchanged. Run automated integration exercises only
with disposable staging accounts/credentials, never the live Netcup file.

The verifier checks hostname, matching key, dates, Nginx paths, tool/plugin,
renewal parameters, installed helper/unit content and timer state. Manual mode
explicitly reports external renewal rather than claiming automation. The
warning window defaults to 30 days; configure `--tls-warning-days 1..60` and
rerun the installer. Warnings go to stderr/journal. Monitor this warning and
failed renewal units with the host's external monitoring system; no new alert
delivery service is supplied.

For a failed managed renewal, inspect the journal and private Certbot logs,
correct DNS API/network/HTTP firewall or Nginx configuration as appropriate,
then `sudo systemctl start fire-tls-renew.service`. Do not force renewal in a
retry loop. Expired managed certificates use the same renewal/recovery path
before the installer's final validity gate. Expired manual certificates must be
renewed by their external owner before rerunning. An ACME failure occurs before
application maintenance; it does not stop a healthy application. Interrupted
first issuance leaves at most the controlled HTTP bootstrap and private ACME
state; rerun with the same configuration. Interrupted upgrades follow the
existing maintenance recovery instructions and must not restart old code after
possible migrations.

## Durable DNS rollback

Before modifying an adopted lineage, the manager exclusively publishes and fsyncs
a root-only version-2 journal with the selected lineage, four original archive
links, certificate identity and `pending` state. An existing journal cannot be
overwritten. Successful renewal removes it only after validating the entire live
generation, certificate/key, hostname, validity and deployment marker.

After interruption or failure, recovery validates **every** old archive target
before touching links. It durably records `rollback`, restores each link atomically
and fsyncs the live directory after each update. It validates the complete restored
pair, tests Nginx, reloads Nginx, writes the marker, then removes/fsyncs the journal.
Recovery always reloads: an interrupted reload may have reached workers before
the previous command returned. It waits for a reload that might join an in-flight
job, then requests a distinct reload of the restored files. A partial pair is
never accepted as recovery.

Missing archives, unsafe journals, invalid pairs, expired rollback certificates or
failed reloads retain the journal and fail closed. No archive, key, account or
renewal INI is deleted or rewritten. An expired original can be snapshotted for a
successful recovery renewal, but cannot be activated as a failed renewal's rollback.

Stop the renewal timer while investigating a persistent error. Preserve the
journal and archives. Correct private filesystem/Nginx problems or restore missing
archives into isolation first. After review, retry:

```sh
sudo /usr/bin/python3 /usr/local/lib/fire-backend/tls.py recover
```

This takes the shared installer lock. Repeated completed recovery is a no-op;
renewal and dry-run resolve an existing journal before proceeding. Never delete a
journal to bypass an error. Older unversioned journals are retained and rejected
for explicit private review, rather than silently converted. If the old certificate
has expired, automatic rollback cannot establish safe service: use a separately
reviewed isolated recovery plan.

## Optional backups, independent certificate management

Managed TLS installation, issuance and existing-lineage adoption do not require
`tls-backup.conf`, a Restic repository, repository passwords, backup provenance
or an initial snapshot. The installer does not run backup preflight, upload
snapshots or wait for remote backup access. Certificate, credential, plugin,
scheduler, ownership, locking and durable rollback checks remain mandatory.

Backups remain an independent operator option. Provision the protected configuration
below to opt in. Only then does installation attempt to enable the backup timer
and the verifier check coverage. Missing optional coverage, failed backup checks
or timer activation produce nonfatal warnings; they do not block deployment or
renewal. Backup service failures remain visible in systemd/journald. The backup
helper's standalone `verify` still exits nonzero for invalid coverage, for use in
independent monitoring. Review that monitoring separately from deployment health.
The installer does not create repository secrets or initialize a repository.

Standalone backup and restore commands take the exclusive installer lock.
Scheduled backups capture deployment metadata on their next successful run.

Non-secret root:root installer metadata retains its existing 0640 permission
contract (0600 also accepted). Private keys, account secrets, DNS credentials,
repository secrets and recovery journals retain strict 0600 checks.

## Backup ownership and repository

`fire-tls-backup.service` runs as root:root with 0077 umask, a strict filesystem
sandbox, read-only home access and the shared nonblocking installer/renewal lock.
Only its root-only state directory and lock directory are writable. Read-only home
access supports existing protected DNS credentials under `/root`.
`fire-tls-backup.timer` runs daily at 03:15 plus up to 45 minutes random delay,
with persistent catch-up. Successful or failed scheduled renewal also triggers
this service, including retained recovery journals when present. Backup
failure never invalidates an already validated certificate.

The application backup, database role, repository, snapshot history and retention
remain unchanged. TLS uses a **separate encrypted Restic repository and restricted
identity** so the application's existing pruning domain cannot delete TLS history.
The helper rejects equal repository settings; operators must also ensure different
URLs are not aliases for the same underlying repository.
Scheduled backups use HTTPS REST. The migration command also supports a dedicated local repository. No SSH/shell transport, password commands,
ambient cloud credentials or arbitrary Restic environment options are accepted.
The REST password enters only the root Restic child's private environment; no raw
secret enters command arguments or diagnostic output. Restrict that identity
server-side to the TLS repository, using append-only backup access where supported.

Install Restic from reviewed Debian 13 distribution packages. An authorized
operator initializes the new repository separately. The scheduled backup service never initializes,
forgets, deletes or prunes it. Keep encryption and repository access secrets in an independent protected operator
store: they are excluded from their own encrypted snapshot.

Create `/etc/fire-backend/tls-backup` as root:root 0700. Provision root:root 0600
`/etc/fire-backend/tls-backup.conf` with literal values, without shell quoting:

```ini
RESTIC_REPOSITORY=rest:https://backup.example.invalid/firedash-tls
RESTIC_PASSWORD_FILE=/etc/fire-backend/tls-backup/repository-password
RESTIC_REST_USERNAME=firedash-tls
RESTIC_REST_PASSWORD_FILE=/etc/fire-backend/tls-backup/rest-password
```

Supply both root:root 0600 secret files from the approved secret store. Create
root:root 0600 `tls-backup/plugin-provenance.json` with these fields:

- `packages`: reviewed package-name/version mapping, including `certbot`, `acme`
  and the selected DNS plugin; retain the other restoration dependencies too.
- `plugin_package`: the approved distribution name, empty for HTTP-01.
- `source`: reviewed release SHA, artifact origin and approval reference.

For dns-multi the reviewed versions remain Certbot 5.7.0/dns-multi 5.6.0. Copy the
reviewed hash lock to root:root 0600 `tls-backup/dependency-lock.txt`. For an adopted
native plugin retain its reviewed reproducible dependency inventory and artifact
provenance there. Keep an independent copy of these non-secret approval records.
The helper compares installed metadata through the protected Certbot entrypoint's
absolute Python shebang. Nonstandard wrappers require separate review. No restored
program is executed, and established plugins are never automatically installed.

## Protected inventory

One encrypted snapshot includes only:

- `install.conf`, verified TLS generations, deployment markers and recovery
  journals under `/etc/fire-backend/tls`.
- The selected Certbot renewal INI, live directory and archive directory in the
  FireDash namespace or adopted `/etc/letsencrypt` namespace.
- The referenced account ID under the approved ACME server, including registration,
  metadata and private account key.
- The protected credential file referenced by the selected DNS authenticator.
- Plugin provenance, dependency lock and a root-only hash/ownership/mode/link manifest.

It excludes unrelated lineages/accounts, ACME work/log directories, application
storage, database dumps, application keyrings, Report Transfer spools/receipts and
repository access/encryption secrets. Relative symlinks must resolve inside the
selected inventory. No plaintext archive or credential bundle is staged. The
manifest has metadata and hashes, not secret contents, and is encrypted too.

During a hostname transition, this inventory includes the dual-name TLS state
including `domain-transition.json` and `install.conf`. Retain the matching
application backup with `fire-backend.env` and `install.conf` for recovery. See the [domain migration procedure](#migrate-a-managed-http-01-hostname).

For scheduled HTTPS REST backups, after reviewed unit/helper installation and explicit repository provisioning:

```sh
sudo systemctl enable --now fire-tls-backup.timer
sudo systemctl start fire-tls-backup.service
sudo /usr/bin/python3 /usr/local/lib/fire-backend/tls_backup.py verify
sudo journalctl -u fire-tls-backup.service
sudo systemctl list-timers fire-tls-backup.timer
```

Installer convergence enables the timer only when its explicit configuration
exists. When configured, managed deployment verification warns about missing/invalid
coverage, changed state/repository binding, a snapshot older than 48 hours, missing
units or an inactive timer. Standalone backup verification fails for these conditions.
A success receipt requires a confirmed full snapshot ID. It is local coverage
evidence, not proof remote storage remains available: monitor failed units and
perform periodic repository checks and isolated restores. Lock contention fails
visibly; retry after installer/renewal finishes. Failed uploads preserve the old
receipt; changed or stale coverage still fails standalone backup verification.
Capacity and separately authorized TLS retention are operator responsibilities;
no automatic pruning is added.

## Isolated replacement-host restore

1. Keep the Debian 13 replacement isolated. Leave application/renewal timers and
   Nginx inactive. Install a reviewed FireDash release, Restic and the approved
   pinned Certbot environment. Prepare root-only `install.conf` for the same
   hostname, TLS mode, paths and selectors. The TLS helper needs no database or
   application keys. Review provenance/lock against independent deployment records
   and place those records in the root-only backup state directory. Supply repository
   secrets from their independent recovery store.
2. Create `/var/lib/fire-backend-tls-restore` and a named empty child such as
   `exercise-2026`, both root:root 0700. Select an explicit full 64-character snapshot
   ID from the protected repository's snapshot listing, never implicit `latest`.
3. Run the following as one command, substituting the reviewed ID:

   ```sh
   sudo /usr/bin/python3 /usr/local/lib/fire-backend/tls_backup.py restore FULL_SNAPSHOT_ID /var/lib/fire-backend-tls-restore/exercise-2026
   ```

   Only an exact TLS-tagged snapshot is accepted. Restic verifies restored content.
   Live paths and nonempty destinations are refused. Failure leaves isolated files
   for private inspection, never partial activation.
4. Validation checks inventoried hashes, root ownership, modes, relative links,
   account JSON, saved authenticator/server/hooks, protected DNS credentials,
   certificate/key, hostname, validity and approved installed package versions.
   Retry with `tls_backup.py restore-check DESTINATION` after correcting isolated
   problems. Missing credentials, wrong permissions and inconsistent pairs fail.
   A retained journal still requires recovery review: do not promote unresolved
   state merely because decryption worked. Review the old archive generation and
   repair/validate isolated live links under an explicit plan before promotion.
5. Successful validation activates nothing. It does not prove provider API access,
   ACME authorization, Nginx readiness or unattended renewal. On the disposable host,
   review promotion of **only inventoried paths** to their original absolute paths,
   retaining links and root modes. Never copy the isolation root wholesale or
   overwrite unrelated certificates. Resolve journals before enabling schedulers.
6. Validate Nginx and HTTPS. Demonstrate systemd staging renewal, failure/retry,
   shared locking and encrypted backup/restore with disposable credentials. Confirm
   unchanged application data and cryptographic selectors. Production activation
   needs separate authorization and explicit old/new scheduler ownership. HTTP-01
   requires updated A/AAAA/firewall rules; DNS-01 needs outbound API/ACME access only.

Record separate [optional backup acceptance](acceptance.md#optional-tls-backup)
after the actual Debian 13/systemd restore drill.

## Local TLS preparation

On an established Debian 13 server with FireDash-managed HTTP-01, system
Certbot, Restic and application backup already configured, migration and
finalization prepare TLS recovery automatically. For a separate maintenance
run, use `sudo firedash domain backup`. Review the hostname, certificate expiry,
release SHA, Debian packages and Python versions. Confirm with `yes` only
after review. First approval also authorizes local setup, backup and isolated
restore. Cancellation before approval writes no setup files.

FireDash generates a separate password once from 32 random bytes and stores
it in `/etc/fire-backend/tls-backup/repository-password` (root:root 0600).
Preserve this file securely off-host. It is excluded from the TLS snapshot.
Existing passwords remain unchanged.

The local repository is `/var/backups/firedash-domain-tls` (root:root 0700).
It has no timer or automatic pruning. Preserve independent off-host copies.
Local encryption cannot protect against total VPS or disk loss. Run the same
command again for another verified snapshot. It reuses the repository and
password. After package changes, review the old and new versions before
approving. Declining preserves the old approval. Unexpected changes require
a separate investigation. Existing manual approvals and scheduled HTTPS REST
settings stay under operator control.

### What the offline check establishes

FireDash checks the installed package state, file owners, Python interpreter,
distribution metadata and local dpkg integrity. It uses Debian's `sqv` and
archive keyring to verify cached Debian 13 InRelease signatures, checks the
uncompressed main Packages indexes by SHA-256, then records exact version,
architecture and archive SHA-256 for the selected recovery packages.
Package revisions can differ from Python versions. These checks rely on a
trusted local system. They do not authenticate the installed bytes against a
downloaded archive, establish repository freshness or guarantee future
availability. No package is downloaded or installed. An existing installation can use the
same guided setup without preparing files if its exact installed revisions
are still covered. An unchanged, approved repeat checks installed packages
without rescanning archive indexes.

- FireDash checks direct Python dependencies against installed packages,
  including alternatives and virtual capabilities declared by `Provides`.
  It uses Debian version comparisons and records the concrete packages that
  satisfy each relationship. Missing or insufficient providers block approval.
- Without complete authenticated coverage, check the clock and review Debian
  package maintenance separately. Missing signatures, corrupt indexes or
  expired metadata can leave exact installed revisions unverifiable.
  Check the Debian archive keyring and `sqv` if authentication fails.
  FireDash checks the signed Date and any published Valid-Until. Debian
  stable may omit an expiry. FireDash never refreshes lists itself.
- The check considers local trixie or stable main, updates and security
  indexes for the installed architecture. Valid indexes can complement one
  another. FireDash warns about unusable additional sources and discards all
  their evidence. Unsafe paths, trust failures and conflicting authenticated
  hashes still block approval. Verified identical mirrors share one scan. A newer
  candidate is harmless if the installed revision still appears. If it has
  disappeared, refreshing alone may be insufficient. Review package upgrades
  or pre-provision both [independently reviewed files](#backup-ownership-and-repository)
  before local setup.
- Missing dependency records, unsupported alternatives or multiple Python
  distributions need operator review. Unexpected file owners, conflicting
  hashes or changed installed files require investigation before proceeding.
  Custom environments and DNS plugins require manual review.

### Independent records and interruptions

Keep protected, independent copies of `plugin-provenance.json` and
`dependency-lock.txt` from `/etc/fire-backend/tls-backup` with the full
snapshot ID, installation settings and repository access details. The
`firedash-debian-13-v1` lock is canonical JSON with a selected Debian
inventory, distinct from a pip hash lock or a complete system image.
Before replacing an approval, FireDash preserves both JSON objects in
`approval-<previous-lock-SHA256>.json` in the same private directory.
Copy the archive off-host too. For a historical restore use the matching
independent pair on the [isolated replacement](#isolated-replacement-host-restore).
If extracting from the archive, serialize each named object separately as
sorted compact JSON without a trailing newline (root:root 0600). Recreate
the reviewed package versions, paths and files there. Keep current approvals
on the live server intact. Never authorize a restore using only evidence
inside the snapshot.

After interruption, preserve credentials, approvals and repository together.
If configuration and approvals are complete, retry `sudo firedash domain backup`.
For a partial setup, mixed approval pair or unknown directory, stop and
privately reconcile the repository identity, password and matching independent
records before retrying. Never reinitialize over existing data. Only proceed
after a successful isolated restore and fresh domain assessment.

## Migrate a managed HTTP-01 hostname

Use the same server and database with the FireDash-managed Let's Encrypt
HTTP-01 `firedash` lineage. Manual TLS, DNS-01 and reverse proxies are outside
this workflow. The legacy `firedash-migrate-domain` executable runs the same
checks. Plan a short application restart at activation and finalization.

Wait for tablet acknowledgements before finalizing. The older `begin`
command and `--base-url` option remain supported.

1. **Check without changing the domain.** Update and verify the release first.
   Run `sudo firedash backup setup` only for a new application repository.
   Keep the installation ID stable. Run
   `sudo firedash domain check --to https://new.example.org`.
   The read-only check exits nonzero for
   pending preparation as well as blockers. Resolve blockers first. When
   only preparation is pending, continue with `migrate`. No backup, package
   approval, certificate request or domain change occurs during `check`.

   Migration and finalization reuse verified backups. They refresh a missing
   or stale application backup or one with an older release or configuration
   (including changes to `overrides.env`). Maximum age is two hours.
   TLS coverage requires a matching encrypted snapshot and isolated restore
   within 48 hours. Changed TLS files require fresh coverage. Follow
   [local TLS preparation](#local-tls-preparation) for first approval or
   package changes. A dedicated HTTPS REST configuration remains supported.
   Resolve conflicting configurations or inconsistent proofs privately.
   Optional manual preparation uses `sudo firedash backup run` and
   `sudo firedash domain backup`. Check retention warnings separately.

   Read-only assessment can run before DNS exists. PASS identifies verified
   prerequisites, WARNING requires review, BLOCKED prevents activation and
   NOT YET VERIFIABLE covers actual HTTP-01 and future certificate issuance.
   Review the counts for eligible mail recipients, outstanding mail, links,
   sessions, tablets and authored URLs. The assessment checks mail against
   the proposed hostname, including older templates pinned by pending or
   sending invitations and confirmations. A longer URL can exceed the subject
   or body limit. Template findings are advisory. Review outstanding attempts
   before switching and correct active templates and legal texts through
   ordinary publication. A new publication cannot edit a pinned template.
2. Keep the old DNS and HTTPS origin in service. Create the new public A and,
   if applicable, AAAA records pointing directly to this server. Remove stale
   IPv6 records. Allow public inbound TCP 80 for HTTP-01 and TCP 443 for HTTPS
   on all advertised addresses. Wait for DNS propagation and check that CAA
   permits Let's Encrypt. The CLI probes each address from the server. ACME
   issuance also validates public reachability.
3. **Change the domain.** Repeat the check. Type the normalized target origin
   to confirm migration after backup verification. Cancelling leaves approved
   backups in place. Bind noninteractive confirmation with
   `--confirm-origin https://new.example.org`.

   ```bash
   sudo firedash domain migrate --to https://new.example.org
   sudo firedash domain status
   ```

   FireDash checks local HTTP-01 challenges before contacting the ACME
   service. After activation and during recovery it checks HTTPS health.
   Each phase starts immediately and allows up to five seconds across all
   its targets for Nginx workers or the backend to become ready. Only pending
   probes retry. Certificate verification remains mandatory. A local
   challenge error means issuance has not started. An ACME error identifies
   the separate issuance step. If readiness fails, FireDash stops and
   attempts rollback before publication or preserves both origins after
   durable publication. Incomplete recovery retains the journal.

   The new origin becomes canonical for new QR codes and absolute links. The
   previous origin continues to serve requests directly. Both origins use the
   same managed certificate and existing installation credentials.
4. Roll out a compatible FireDash App release. Each relevant active
   installation must commit the new trusted origin and explicitly acknowledge
   the migration there. Preserve the old domain until all intended tablets
   have migrated. The announcement expires after ten minutes and successful
   tablet requests can get a fresh announcement. Dual-domain service continues
   until an administrator finalizes. Finalization checks installations whose
   persisted status is ACTIVE. Before finalizing, bring any operationally
   required STALE tablets online so they can recover through check-in and
   acknowledge on the new origin. Use existing tablet lifecycle controls for
   installations that are no longer operationally required.
5. **Finalize explicitly.** Review
   `sudo firedash domain status` and the final preflight. Allow old links and
   host-bound sessions to expire normally. Potential counts cover both hosts.
   When all active tablets have acknowledged and scheduling is sealed, run
   `sudo firedash domain finalize` and type `finalize` when prompted.
   For an explicitly confirmed noninteractive invocation, use
   `sudo firedash domain finalize --confirm`. Verify with `status`.
   Repeat both backups and verify application health after finalization. Retain control of the
   previous domain for as long as any installation might still trust it.
   Existing report portal links issued at the old origin may need regeneration.

The installer and ordinary updates reject active or interrupted transitions.
Finish the transition before updating. Managed renewal continues with both
names during a healthy transition and with the new name after finalization.

A failed begin before publication restores the old configuration and
certificate. A failed finalization restores both origins and the dual-name
lineage. If interrupted or if recovery reports a failure, retain both DNS
records and the private journal under `/etc/fire-backend/tls/`. Run
`sudo firedash domain recover` under the same installer lock, then
check `status`. Once publication is committed, recovery keeps the dual-domain
configuration because tablets may already have switched. If publication fails
because `/etc/fire-backend` still has the old `root:root` ownership,
restore `root:fire_backend` ownership and mode `0750` on that directory only.
Retry the command, or run `recover` if a journal remains. If recovery still
fails, inspect protected service and ACME logs. Leave automatic renewal
suspended by the journal until recovery succeeds.

If automatic recovery verifies the committed transition and completes mail
scheduling, `begin` reports success with both origins active. Check
`sudo firedash domain status` before proceeding. A rollback still reports
failure. A committed transition with incomplete mail scheduling retains its journal.
Run `sudo firedash domain recover` to reconcile HTTPS and finish the same
migration ID. Do not start a second migration. Delivery problems do not block
finalization. The privacy worker waits for the journal to clear.
For isolated recovery, match the dual-name TLS snapshot (including
`domain-transition.json` and `install.conf`) to the application backup
containing `fire-backend.env` and `install.conf`. Reconcile both hosts,
canonical origin, TLS lineage and migration ID on the target before takeover.
Do not activate restored programs or substitute a new migration ID.

The migration trusts HTTPS authentication of the previously trusted origin.
An attacker who controls that origin and can serve valid HTTPS can issue
fraudulent instructions. Clients must enforce [origin trust](tablet-api.md#client-origin-trust-requirements). A client that accepts unrestricted server URL changes lacks this trust
boundary. Verify the supported app release before rollout.
