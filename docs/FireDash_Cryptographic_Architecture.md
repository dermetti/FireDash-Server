<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Cryptographic architecture

The server is a trusted processor. It can read canonical data, validate
submissions and render content for authorized recipients. Host compromise
can expose plaintext and keys. Encrypted transport or successful decryption
alone establishes neither authorization nor freshness. Enforce department,
station, recipient, installation and lifecycle checks independently.

The linked wire contracts govern algorithms, signing inputs, encodings,
failure semantics and compatibility. No candidate successor or post-quantum
application profile is approved by this reference. Changes require explicit
architecture approval and separate release review.

## Active mechanisms

| Boundary | Mechanism and authority |
| --- | --- |
| Adoption and key grants | RFC 9180 base HPKE with P-256 DHKEM, HKDF-SHA256 and AES-128-GCM. Keep the installation private key on the tablet. Use the exact [adoption context and proof](formats/adoption-hpke-v1.md) and separate [grant context](tablet-api.md#datasetkeygrant-hpke-unwrap). |
| Publication storage | Random 256-bit content keys, AES-256-GCM and AES-KW with a publication key-encryption key (KEK). Document Generation v2 uses a generation key to wrap document keys for delivery. See [delivery](tablet-api.md#artifact-download-verification-and-decryption). |
| Publication authenticity | Ed25519 for signed artifacts and manifests. Verify the prescribed bytes with the exact signing-key version. Preserve signed timestamps, immutable identifiers and SHA-256 content identity. The HTTP ETag does not replace signature verification. |
| [Report Transfer](report-transfer.md#jwe-and-content-integrity) and [feedback](feedback.md#configuration-and-upload) | Flattened JWE, RSA-OAEP-256 with RSA keys of at least 3072 bits and A256GCM. Preserve the encoded protected header as authenticated data. Use separate purpose headers, key pairs, scope and replay checks. |
| [Application secrets](configuration.md#application-secret-encryption) | A versioned AES-256-GCM ring protects stored mail secrets and feedback content. Associated data binds the value to its context. Accepted feedback is independent of the upload key. |
| [Privacy evidence](privacy-consent-domain.md#canonical-portal-declaration-and-request-digests) | Separate SHA-256 digests over canonical representations. Database constraints and restricted mutation paths protect the stored evidence. A digest alone cannot identify the declarant. |
| Authentication | Django password hashing and persisted TOTP devices for administrators. Installation credentials and short-lived link tokens use purpose-specific verification. Protect opaque bearer values and [browser confirmation state](security.md#ingress-setup-credentials-and-mfa). |
| HTTPS | The Nginx configuration permits TLS 1.2 and 1.3. Negotiation depends on the deployed stack and client. Hybrid exchange is not required by that setting. [SSH policy](security.md#administrative-ssh-and-hybrid-post-quantum-key-exchange) belongs to the operator. |

## Verification and context

- Select the exact profile and key version specified by the contract.
  Use maintained library implementations. Reject unsupported algorithms,
  contexts and encodings. Never try another key, purpose or profile after a
  failed check. Bind validated metadata to the authorized object and scope.
- For newly encrypted publication artifacts generate an independent 32-byte
  content key and a fresh 12-byte nonce. Never reuse a GCM nonce with a key.
  Publication artifact encryption in `apps/publications/artifacts.py` uses
  no additional authenticated data. Preserve the separate signature inputs.
  The protected JWE header and application-secret contexts have their own
  authenticated byte contracts. Leave HPKE nonce handling to its implementation.
- Use AES-KW for fixed-length keys. Verify the applicable signature, tag,
  expected size, digest and schema before activating data. Preserve exact
  historical signing inputs, ciphertext and evidence. Changing authenticated
  data or the signed representation requires a compatible version boundary.

## Key ownership and trust

- The build and delivery services receive publication key material via
  systemd credentials. Gunicorn receives the signing public ring, never the
  publication KEK or private signing key. Authenticate the initial key lookup
  over HTTPS. There is no independent signing root or pin. A managed origin
  transition also relies on control of the previous trusted origin.
- The backend receives report and feedback private key rings for
  validation and authorized processing. Publication delivery receives their
  public material for configuration. See [service credentials](deployment.md#services-and-credentials).
- The web, privacy delivery and feedback services receive the application
  secret ring. Protect root-managed sources and restrict service access.
  Keep keys separate by purpose and environment. Use secure library
  randomness. Never use fixture keys in production.
- Protect Django secret continuity. Installation credential digests, address
  fingerprints and Feedback replay lookup depend on it. Treat compromise as an [incident](security.md#suspected-credential-compromise).
  Check stored bindings and recovery implications before replacing credentials.
- Nginx and authorized [certificate management](tls-management.md) handle
  the HTTPS key. External issuers, mail delivery, legal document signing
  and backup storage have separate trust boundaries. Host access, disk
  protection and independent recovery credentials remain operator duties.
  Preserve original [provider signatures and legal evidence](../deploy/EULA-evidence.md).
  Application encryption does not cover every canonical database field,
  accepted source PDF, staging file or external copy.

## Rotation and recovery

1. Inventory purposes, key versions, owners and dependencies without recording
   secret values. Verify matching public material and access permissions.
   Follow [publication signing rotation](operations.md#publication-signing-key-rotation),
   [application KEK rotation](configuration.md#application-secret-kek-rotation-and-recovery)
   or [feedback operations](operations.md#feedback-operations) for the affected class.
2. Coordinate activation with consumers and in-flight work. Retain historical
   public verification keys and decryption keys needed for outstanding data
   and restorable backups. Never re-sign immutable history in place or
   substitute a different key after validation fails.
3. Validate [encrypted recovery](operations.md#guided-application-recovery)
   in isolation, including the original keys, evidence and authorization state.
   Account for changes lost since backup. Check [TLS backup](tls-management.md#backup-ownership-and-repository)
   separately. Stop before release on unresolved key or permission failures.
   Logical expiry cannot guarantee physical erasure from external snapshots.

## Interoperability and approval

Use the [frozen vectors](tablet-api.md#frozen-vectors-and-contract-sources)
and [acceptance checks](acceptance.md#cryptographic-interoperability-and-transport).
Verify bytes and negative cases for malformed encoding, altered context,
wrong purpose, key or recipient, missing signatures and unsupported versions.
Keep client cache and lease rules intact. Record native device results
separately from simulated integrations. No certification follows from using
a standardized primitive.

Before considering a successor, document the threat, precise versioned
profile, provider and device constraints, key lifecycle, authenticated trust
transition, compatibility, downgrade prevention, rollback and recovery.
Require reproducible bidirectional device/server evidence, resource limits
and independent review. An experimental design cannot change the active
contract or authorize fallback after verification fails.
