<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Security design and incident response

## Trust boundaries

FireDash separates web, publication, database, and PDF-processing duties.
`fire_backend`/Gunicorn authorises requests but does not receive the
publication KEK or Ed25519 private signing key. Hardened
`fire_publication` delivery and build services receive only the credentials
they genuinely need through systemd `LoadCredential`. Maintenance is
credential-free. The web account can connect to the single publication-build
wake socket but has no sudo, systemd-manager, D-Bus, or arbitrary service-start
privilege.

Nginx is the TLS edge and serves authorised publication artifacts only through
an internal protected location after Django issues `X-Accel-Redirect`.
PostgreSQL roles separate schema ownership, runtime access, and backup work.
Audit events are append-only and database protections must remain enabled.

## Administrative SSH and hybrid post-quantum key exchange

Host SSH security is the operator's responsibility. Establish working, securely
configured administrative access before installing FireDash. For SSH, use
public-key authentication with a protected private key. FireDash recommends
hybrid post-quantum key exchange for SSH, SCP, and SFTP. This protects session
key establishment. Host authentication, user authentication, and their
signatures have separate algorithm requirements. The recommendation applies
to the SSH transport.

The operator validated the [reference configuration](../deploy/examples/ssh/01-post-quantum.conf)
on the Debian 13 FireDash Beta VPS on 10 December 2026. Its intended destination
is `/etc/ssh/sshd_config.d/01-post-quantum.conf` when the host includes that
directory. It permits three recognized hybrid algorithms and disables GSSAPI
key exchange. An existing policy allowing a nonempty subset of those algorithms
with GSSAPI key exchange disabled also meets the recommendation.

1. Keep your current administrative SSH session open and verify independent
   console access before making changes. Save a copy of the active configuration
   files you intend to change and record how to restore them.
2. Run `ssh -Q kex` on each administrative or automation client. Each client,
   including those used for SCP and SFTP, must support and offer at least one
   hybrid algorithm permitted by the server. Check jump hosts and older clients
   before removing classical fallback. [Debian OpenSSH client configuration](https://manpages.debian.org/trixie/openssh-client/ssh_config.5.en.html)
3. Review the existing administrator policy and service startup options. For
   these directives OpenSSH uses the first value it obtains. An `Include` is
   processed at its position in `sshd_config` and matching files are read in
   lexical order. A value set earlier can take precedence over the reference
   drop-in. Reconcile existing policy before deciding where to apply the two
   directives. Check systemd drop-ins and `SSHD_OPTS` in `/etc/default/ssh` for an
   alternate configuration file or command-line options. [Debian OpenSSH server configuration](https://manpages.debian.org/trixie/openssh-server/sshd_config.5.en.html)
4. Apply the policy manually and run `sudo sshd -t`, then
   `sudo sshd -T | grep -E '^(kexalgorithms|gssapikeyexchange) '`. Confirm the
   effective list contains only the intended hybrid algorithms and the output
   includes `gssapikeyexchange no`. For a custom service invocation, validate
   with its applicable configuration path and options. [Debian sshd manual](https://manpages.debian.org/trixie/openssh-server/sshd.8.en.html)
5. On the standard Debian service, activate the validated change with
   `sudo systemctl reload ssh`. From a separate client terminal, run the tests
   below against the actual administrative endpoint. Substitute the host and
   account, use the appropriate port, and choose a hybrid algorithm common to
   client and server. `-S none` forces a fresh connection instead of reusing an
   existing multiplexed connection.

   ```bash
   ssh -v -S none -o KexAlgorithms=mlkem768x25519-sha256 admin@host
   ssh -v -S none -o BatchMode=yes -o KexAlgorithms=curve25519-sha256 admin@host
   ```

   The first command should report the chosen hybrid algorithm and complete a
   login. The second should fail during key exchange with `no matching key
   exchange method found`. On clients with configurable GSSAPI key exchange,
   set `-o GSSAPIKeyExchange=no` for these probes to isolate the specified
   algorithms. Test the clients used by file transfers and automation before
   closing the original session.
6. To roll back, use the retained session or console to restore the previous
   files and remove any newly added drop-in. Validate the restored configuration
   with `sudo sshd -t`, reload it with `sudo systemctl reload ssh`, and confirm
   a new administrative login succeeds.

The installer issues a read-only advisory for the available OpenSSH server.
It uses the configuration-only dump mode to avoid loading host keys. The dump
describes the on-disk policy. The fresh connections above verify what the
running endpoint actually negotiates. A service override, socket activation,
an unsupported dump format, or unavailable network isolation can leave the
policy unverified. In that case, inspect and validate the service and
configuration in use directly.

## Publication and tablet cryptography

Publication artifacts use a random AES-256-GCM CEK. The CEK is protected with
the publication KEK and is distributed only as a per-installation HPKE grant.
Artifacts and manifests are authenticated with Ed25519. Artifact signatures
bind the immutable scope-local publication attempt version; do not reuse or
rewrite a version, ciphertext, wrapped CEK, or signature after creation.

The supported HPKE suite is RFC 9180 DHKEM(P-256, HKDF-SHA256), HKDF-SHA256,
and AES-128-GCM. Public keys are uncompressed 65-byte SEC1 points. Canonical
HPKE context information binds the adoption, grant, and manifest operations;
do not substitute an unreviewed HPKE implementation or suite. Python tests
cover the server-side contract. Swift/Python interoperability remains an
external acceptance requirement and is not evidence of a security
certification.

## PDF sanitisation

Uploaded fire-plan PDFs are quarantined, validated, and sanitised through the
local broker and sandbox service boundary before becoming accepted reference
data. Keep the broker socket, resource limits, private directories, and
systemd hardening intact. Do not allow uploads to bypass quarantine or write
directly to accepted storage.

## Secret handling and logging

Never store secrets in source control, environment examples, fixtures, audit
metadata, browser output, or operational tickets. This includes Django secret
keys, database passwords, adoption credentials, bearer credentials, CEKs,
KEKs, HPKE private material, and Ed25519 private keys. Use protected
credential files and least-privilege ownership. Logs may contain safe IDs,
counts, timestamps, and error summaries, never the secret/payload material.

## Suspected credential compromise

1. Contain access: revoke or replace the affected credential and restrict
   access to its credential file before changing source.
2. Preserve evidence: record a restricted incident entry with affected scope,
   time, and containment action; do not paste the secret itself into it.
3. Rotate the appropriate credential and update systemd credential delivery.
   For publication signing keys, use the root-only two-phase
   `rotate-publication-signing-key` runbook: retain historical public entries,
   prepare and verify the replacement public key first, then deliver the
   replacement private key only to publication workers. The web service
   receives the public ring only. Do not rotate the unrelated publication KEK
   as part of this procedure. Validate old and new artifacts/manifests before
   normal operation resumes.
4. Review audit and service logs for affected installations, administrative
   actions, and publication work. Revoke/re-adopt installations where the
   installation credential or HPKE key may be compromised.
5. Run the deployment verifier and required acceptance tests after recovery.

Do not treat a repository history rewrite as containment, and do not claim a
formal certification based on these controls.

## Historical unresolved dependency findings (2026-11-02)

The local installed-environment `pip-audit --local` observation recorded 22
advisory entries across five packages (105 packages scanned, no skips). These
findings describe that previously installed local development environment;
unknown severity must not be treated as harmless. The observations do not
establish the current deployed dependency state or provide release approval.

| Observed package | Observed version | Historical advisory identifiers |
| --- | --- | --- |
| certifi | 2026.7.22 | PYSEC-2026-4320 |
| filelock | 3.32.2 | GHSA-v4x8-3wr5-3wq8, GHSA-9vhv-jxww-xfm5, GHSA-567q-5qvw-pf92, GHSA-m462-7rxw-wvpg, GHSA-j8f7-rjxc-mr56, GHSA-8mx5-7m5m-r77g, GHSA-69hj-f68j-2879, GHSA-9c4x-gm8v-wgc4, GHSA-rfpc-qcw5-3pc4, GHSA-cwqr-hh33-gh44, GHSA-fq56-3cx3-fjxp, GHSA-6627-m3xw-93mp |
| msgpack | 1.2.1 | GHSA-j586-36cw-2gc2 |
| sqlparse | 0.5.5 | PYSEC-2026-3698, PYSEC-2026-3697, PYSEC-2026-3699, PYSEC-2026-3696, PYSEC-2026-3923 |
| urllib3 | 2.7.0 | PYSEC-2026-4177, PYSEC-2026-4176, PYSEC-2026-4175 |

The resolved base/dev scans in that historical run timed out and were
**INCOMPLETE**; direct-pin scans did not cover transitives. Neither result
clears the installed-environment findings. Use the existing
[`dependency-audit` CI job](../.github/workflows/ci.yml) and its
`dependency-advisories` artifacts and summary as ongoing evidence. Review the
actual scan status and candidate environment; mandatory CI job success alone does
not establish dependency security. See the
[release advisory review policy](deployment.md#dependency-advisory-review-and-release-approval).

### Resolved requirement-set reconciliation (2026-11-25, FD-SEC-004)

The actual [CI run 45628537680](https://github.com/dermetti/FireDash-Server/actions/runs/45628537680)
[artifact 15029872195](https://github.com/dermetti/FireDash-Server/actions/runs/45628537680/artifacts/15029872195)
was downloaded and inspected. Its `pip-audit -r requirements/base.txt` and
`pip-audit -r requirements/dev.txt` JSON reports completed with dependency
resolution, no skipped dependencies, and zero advisory entries: respectively
34 and 73 resolved packages. This supersedes the historical unresolved status
**for those resolved application requirement sets**, not installed environments.

| Package | Historical installed version | Resolved development version | Resolved production set |
| --- | --- | --- | --- |
| certifi | 2026.7.22 | 2026.11.20 | 2026.11.20 |
| filelock | 3.32.2 | 4.3.1 | absent |
| msgpack | 1.2.1 | 1.2.4 | absent |
| sqlparse | 0.5.5 | 0.6.1 | 0.6.1 |
| urllib3 | 2.7.0 | 2.8.0 | 2.8.0 |

All five reported zero advisory entries in that resolved development scan.
The historical identifiers above are retained for traceability; this is not an
independent verification of each advisory's patched-version range. Neither
that artifact nor a zero count demonstrates complete dependency security.

The previous local installed environment has not been re-audited here. The
existing development VM has not been inspected or modified. The isolated ACME
lock is a separate dependency set and is now reported separately; this report
does not clear its findings or upgrade an installed ACME environment. An adopted
operator-managed Certbot/DNS plugin environment requires its own inventory and
advisory review. No future beta deployment has been installed or audited.

Phase H adds a production binary-wheel lock and local Swagger assets after
this artifact; their complete advisory results require the new CI run. See the
[Phase H report](security-phase-h-remediation.md) and
[frontend inventory](frontend-dependencies.md), including outstanding bundled
JavaScript advisory review. Installed environments remain separate evidence.

## Report Transfer trust boundary

[Report Transfer](report-transfer.md) is separate from publication/reference-data
ingestion. The authenticated installation uploads flattened JWE using dedicated
RSA-OAEP-256/A256GCM keys. Scope, hashes, ReportDocument structure and actual JPEG
content are validated before ciphertext persistence. The web process decrypts in
memory for validation/rendering; this is not encryption that hides reports from
the authorized server. Report keys never substitute for publication or application
keys, and publication workers receive no report RSA credential. The encrypted
private spool and database metadata remain separate; PDFs/previews are generated
in memory. Claimed author/finalization/signature metadata does not authenticate
a person; the app is responsible for its operator login.

Recipient authority comes from current persisted same-department active personnel,
incident-commander eligibility, a valid personnel email address and exact approved-domain
policy when enabled. Requests cannot supply a mailbox or arbitrary report list.
A mailbox HMAC binds each immutable grant snapshot; mailbox/policy changes deny
access. Transfer/request/submission identities are scoped to their installation.
New generations revoke the previous installation/recipient grant and its sessions.
Issued portal grants survive ordinary lease expiry/reassignment, but explicit
installation/tablet/department revocation and recipient-policy failures still deny.

Magic Links contain 256 random bits, store only token hashes, expire after 60
minutes and allow one CSRF-protected login. GET is scanner-safe confirmation.
Session and CSRF identities rotate; database sessions have 30-minute inactivity
limits and grant-bound session hashes, with no administrative authority. Used
tokens can revoke only their own generation through explicit two-step POST
within their original lifetime. Each page/preview/download checks current grant,
session, recipient, historical encrypted scope, membership and expiry. UUID
knowledge grants no access. Streams recheck authorization before each chunk;
revocation cannot recall bytes already handed to the transport.

Portal responses are private/no-store with `Referrer-Policy: strict-origin`, a
local-only CSP, frame denial, nosniff and noindex. Secure/SameSite=Lax cookies
and HttpOnly session cookies also apply locally; preserve HTTPS/CSRF/Origin checks.
Templates escape client text. Original JPEG downloads retain original bytes and
may retain metadata; preview thumbnails strip EXIF. Token-path redaction and
proxy logging suppression must extend to ingress/WAF/APM/tracing and mail systems;
never log URLs, bodies, mail contents, token/session hashes or decrypted locals.
Audit metadata contains only necessary safe IDs, times, file types and fixed
outcomes, not personal mailbox/content data. Unknown-token login audit is bounded
globally per minute; known-generation failures are recorded at most once.

Content lives at most seven days from server acceptance, shortened to at most
48 hours after the earliest complete explicit PDF/JPEG server handoff. Previews
and interrupted streams do not count. Receipts preserve observed completions for
retry; no browser-save guarantee is claimed. Scheduled cleanup removes ciphertext
and orphans while retaining idempotency metadata. Keep spool/receipts out of
backups and snapshots, preserve protected key backups and old versions needed by
live reports, and review process dumps/swap/telemetry. Metadata deletion horizons
remain an explicit privacy decision. See the [operational recovery boundaries](operations.md#report-transfer-expiry-and-recovery).
