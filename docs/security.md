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
they genuinely need through systemd `LoadCredential`. Publication maintenance receives no publication keys. The web account can connect to the single publication-build
wake socket but has no sudo, systemd-manager, D-Bus, or arbitrary service-start
privilege.

Nginx is the TLS edge and serves authorised publication artifacts only through
an internal protected location after Django issues `X-Accel-Redirect`.
PostgreSQL roles separate schema ownership, runtime access, and backup work.
Runtime audit writes are append-only. Preserve database protections and the restricted [retention functions](privacy-consent-domain.md#retention-and-permanent-deletion).
Runtime reads the migration recorder but cannot modify it. Backup can read
required tables and sequences without mutating them. Keep owner-only schema
changes, prohibited service-role memberships and effective role-denial checks.
Honor tenant and station scope and derive authority from persisted roles.
Conflicting active or suspended authority and inconsistent identities fail
closed. Review existing accounts combining system and tenant
authority, department and station roles, or authority across stations or
departments. Resolve identified conflicts through an owner-reviewed process
that preserves audit history and each department's last effective administrator.

### Access and session isolation

System authority alone grants no tenant administration rights. Scope each
request to the effective [department or station assignment](administrator-guide.md#scope-and-roles).
Check MFA and recent reauthentication where required by the action. Never
infer permissions from a selected URL, a hidden button or a session draft.
Keep administrator sessions, [member access](#member-declaration-browser-boundary),
[report access](#report-transfer-trust-boundary) and [tablet credentials](tablet-api.md#credential-lifecycle-and-installation-states)
separate. Recheck access after role changes and deny ambiguous assignments.

## Administrative SSH and hybrid post-quantum key exchange

Host SSH security is the operator's responsibility. Establish working, securely
configured administrative access before installing FireDash. For SSH, use
public-key authentication with a protected private key. FireDash recommends
hybrid post-quantum key exchange for SSH, SCP, and SFTP. This protects session
key establishment. Host authentication, user authentication, and their
signatures have separate algorithm requirements. The recommendation applies
to the SSH transport.

The [reference configuration](../deploy/examples/ssh/01-post-quantum.conf)
is intended for `/etc/ssh/sshd_config.d/01-post-quantum.conf` when the host includes that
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

The [Tablet API](tablet-api.md) and [versioned adoption profile](formats/adoption-hpke-v1.md)
define the active wire requirements. Preserve immutable artifact identity and
historical verification keys. The [cryptographic architecture](FireDash_Cryptographic_Architecture.md)
documents current mechanisms, key ownership and approval boundaries.

## PDF sanitisation

Quarantine Fire Plan, KLGV and File Library PDFs before processing through
the shared broker and isolated worker. The unprivileged worker owns native
PDF parsing. Web and the root broker handle bounded metadata and verify
output without parsing PDFs. Keep the broker socket, resource limits,
private directories and systemd hardening intact. The policy checks typed
PDF names in both keys and values on input and output.

Only ordinary page link annotations with a recognized external URI qualify
for action removal. The worker never resolves or opens targets. It copies the
annotation without its action, retaining its appearance and page content.
For tagged PDFs the worker follows structure children from `/StructTreeRoot`
and redirects a matching `/Link` element's `/OBJR` to that same copy. It
requires an unambiguous indirect annotation identity and consistent page
ownership. It copies changed object references and child arrays, leaving
unexpected references to the originals visible to the full graph check.

Removal accepts literal spaces and German umlauts or ß in HTTP(S) paths
and encoded CRLF pairs in the body field of mailto links. This classification
never rewrites a destination into the output. The original graph is checked
for other prohibited names before rewriting. Remaining URI actions and
unexpected references fail validation. A key named `/URI` can denote a
local font in a page or page-tree resource font map. Only a typed Type1,
TrueType or Type0 font with a named BaseFont qualifies. The font's contents
and any other use of the map are still checked. Name values have no exemption.
Chained actions, scripts, launches, remote navigation, embedded or associated
files, collections, XFA and multimedia remain prohibited. The normalized output
must pass strict validation. Cleanup metadata contains no targets.

File Library requires strict structure. Plan ingestion allows supported
structural recovery. Only a successful worker with an explicit validated
content rejection can skip a package member. Operational errors and missing
or malformed output abort preview. Promote accepted bytes under a fresh
physical identity and preserve existing references on failure or uncertainty.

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

Plan Django secret replacement with recovery and data owners. The secret
also protects tablet credential digests, privacy access data and Feedback
replay fingerprints.
An unrelated replacement can break recognition of earlier submissions.
Check session invalidation, retained replay behavior and outstanding links
before reopening traffic.

## Dependency exposure

Use the [production dependency review](production-dependencies.md#release-advisory-review)
and [frontend inventory](frontend-dependencies.md#advisory-review) for release
decisions. Evaluate the installed environment as well as the repository locks.

## Report Transfer trust boundary

The web process decrypts submissions in memory to validate and render them.
Publication workers have the public advertisement credential only. Keep the
encrypted spool and receipts out of infrastructure backups and snapshots, and
review swap, dumps and external telemetry for exposure to decrypted content.
Claimed report author and signature metadata is supplied by the app. Recipient
authority and access derive from persisted server state as specified in
[Report Transfer](report-transfer.md#recipient-and-portal-access). Each new JPEG request checks current access. An authorized stream
checks the captured deadline before each chunk. It can finish after revocation.
The [deletion cutoff](report-transfer.md#retention-and-cleanup) precedes
retryable spool removal. Terminal records retain bounded technical identity.
See [privacy retention](privacy-consent-domain.md#retention-and-permanent-deletion)
for audit and related records. Review external mail retention separately.

## Ingress, setup credentials and MFA

Nginx owns the designated default HTTP and HTTPS listeners. The protected
Gunicorn Unix socket is the trusted ingress path. Preserve the proxy's
replacement of the connecting-peer address and the application's socket
checks. Gunicorn's server-created socket must be AF_UNIX and match the
configured local path. Missing or malformed proxy provenance does not
establish a trusted client IP. Preserve both per-account and per-address
authentication throttles. Login, setup, adoption and Feedback submission and
status routes share 20 requests/minute per peer with burst 40. The `/privacy/`
namespace has its own 120 requests/minute per peer with burst 60. The proxy
returns HTTP 429 on exhaustion. Application throttles apply independently.
The effective request admission and buffering limits require verification on
the actual Nginx and Gunicorn stack.

Keep setup URLs and Magic Links out of access/error logs and diagnostics,
including early request failures, Referer, query strings, and malformed
paths. Treat other virtual hosts, global loggers, external proxies, APM and
mail infrastructure as operator-controlled boundaries. Preserve sanitized
request IDs and ordinary fixed error diagnostics. Verify the effective host
configuration before public exposure.

For account setup, privacy and report links, a GET matches
the credential and immediately returns a local 303 to a confirmation URL with
a random operation ID. The ID alone grants no access. Each tab needs its
matching signed, host-only Secure, HttpOnly, SameSite=Lax cookie. It binds the
origin, purpose, operation, grant and applicable Department without storing
the bearer or its digest. Each new link keeps up to four contexts per purpose
from the cookies presented by the browser, dropping invalid or soonest-expiring
contexts first. The server enforces the earlier
of ten minutes and the original expiry. Reloads and form corrections do not
extend either deadline. Reopen the original link if confirmation expires.
Only the CSRF-protected POST can consume access. Setup remains valid for 24
hours and both mail links for 60 minutes.

One-time administrator setup links, tablet invitations, monitoring tokens
and MFA enrollment use private no-store responses and disable HTMX history
snapshots locally. Modal dismissal removes the fragment. Page exit clears
one-time content and a restored page navigates to a safe GET without replaying
the POST. Browser lifecycle events are best effort. FireDash cannot erase
previously saved or synchronized history, mail, screenshots or scanner records.
Treat the original link and temporary cookie as credentials.

MFA verification locks the account before the persisted TOTP device and
commits replay and throttle state before login or reauthentication succeeds.
Keep autocommit and the durable verification boundary. An enclosing production
transaction is rejected. Inconsistent confirmed-device state fails closed
and requires operator review.

## Member declaration browser boundary

The public entry, Magic Link, report portal and ordinary member responses
retain the script-free default policy. Only authenticated declaration HTML
(including validation redisplay) adds one SHA-384 script hash to the policy
with default sources denied. The same value is required by script integrity
on the local Alpine CSP build. Keep the two pins synchronized when reviewing
an asset update. No inline script, dynamic evaluation, connections or extra
style sources are authorized. Authored content stays escaped text outside
directives. The browser holds temporary choices in memory. Server checks
remain mandatory even when the asset fails. Member evidence downloads accept
one TXT selector only. Administrative exports keep their own authorization.
