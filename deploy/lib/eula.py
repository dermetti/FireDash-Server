# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Release-pinned EULA provider verification; no installer or Django side effects.

Installer calls use the main thread; request_context=True leaves process signal
handlers untouched for application workers. Use the trusted release's legal
directory. Only a complete, immutable in-memory result escapes the private scratch
directory. Transport injection is for controlled tests, not operator configuration.
Requires Debian-packaged curl >= 8.4 and minisign; never discovers signing keys.
assemble_agreement_set() consumes that result without any I/O or normalization.
"""

import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import signal
import stat

# Fixed executables and argument lists; no shell or ambient command configuration.
import subprocess  # nosec B404
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

ORIGIN = "https://firedash-web.mjblab.de"
VERSION = r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,2}(?:-(?:alpha|beta|rc)(?:\.[0-9]{1,6})?)?"
LANGUAGES = ("de", "en")
DOCUMENT_LIMIT = 64 * 1024
SIGNATURE_LIMIT = 8 * 1024
MANIFEST_LIMIT = 16 * 1024
PUBLIC_KEY_LIMIT = 1024
TEMPLATE_LIMIT = 256 * 1024
MINISIGN = Path("/usr/bin/minisign")
CONNECT_TIMEOUT = 10
REQUEST_TIMEOUT = 30
ATTEMPTS = 2


class EULAError(ValueError):
    """Safe, actionable diagnostic; never includes remote content or raw stderr."""


class InvalidSignatureError(EULAError):
    """Minisign ran but rejected a detached signature."""


def require(condition, message):
    if not condition:
        raise EULAError(message)


@dataclass(frozen=True)
class LanguageRecord:
    language: str
    template: str
    template_sha256: str
    provider_url: str
    provider_sha256: str
    signature_url: str


@dataclass(frozen=True)
class Manifest:
    schema_version: int
    agreement_version: str
    agreement_revision: int
    provider_revision: int
    effective_date: str
    status: str
    authoritative_language: str
    key_id: str
    languages: tuple[LanguageRecord, ...]


@dataclass(frozen=True)
class VerifiedDocument:
    language: str
    template: bytes = field(repr=False)
    provider: bytes = field(repr=False)
    signature: bytes = field(repr=False)


@dataclass(frozen=True)
class VerifiedDocumentSet:
    manifest: Manifest
    manifest_sha256: str
    public_key_sha256: str
    documents: tuple[VerifiedDocument, ...] = field(repr=False)
    manifest_bytes: bytes = field(default=b"", repr=False)
    public_key_bytes: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class AssembledAgreement:
    language: str
    content: bytes = field(repr=False)
    sha256: str


@dataclass(frozen=True)
class AssembledAgreementSet:
    german: AssembledAgreement
    english: AssembledAgreement
    agreement_set_sha256: str
    canonical_bytes: bytes
    agreement_version: str
    agreement_revision: int
    provider_revision: int
    effective_date: str
    authoritative_language: str
    provenance: VerifiedDocumentSet = field(repr=False)


# Exact UTF-8 release markers. These are syntax, not replacement legal wording.
_NOTICES = {
    "de": (
        "> Öffentliche Vorlage ohne Anbieteridentifikation — nicht zur Annahme bestimmt. "
        "Anlage B ist vor Annahme vollständig einzufügen.\n\n"
    ).encode(),
    "en": (
        "> Public template without Provider identification — not intended for acceptance. "
        "Annex B must be inserted in full before acceptance.\n\n"
    ).encode(),
}
_HEADINGS = {
    "de": "## Anlage B — Anbieteridentifikation".encode(),
    "en": "## Annex B — Provider identification".encode(),
}
_PLACEHOLDERS = {
    "de": "[Extern bereitzustellen; vor Zustimmung vollständig einzufügen.]\n".encode(),
    "en": b"[To be supplied externally; insert in full before acceptance.]\n",
}
_ANNEX_B = re.compile(rb"(?m)^ {0,3}#{1,6}[ \t]+(?:Anlage|Annex)[ \t]+B\b[^\n]*", re.IGNORECASE)


def _no_assembly_markers(content: bytes, label: str) -> None:
    # Catch duplicate, cross-language and altered residual reserved markers while
    # leaving Annex A's intentional [einzutragen]/[to be entered] fields alone.
    text = content.decode("utf-8").casefold()
    require(
        not any(
            marker in text
            for marker in (
                "öffentliche vorlage",
                "public template",
                "ohne anbieteridentifikation",
                "without provider identification",
                "extern bereitzustellen",
                "to be supplied externally",
            )
        ),
        f"{label}: unexpected or remaining assembly marker",
    )


def _one_annex_b(content: bytes, heading: bytes, label: str) -> None:
    require(
        all(content.count(marker) == int(marker == heading) for marker in _HEADINGS.values())
        and _ANNEX_B.findall(content) == [heading],
        f"{label}: incorrect or duplicated Annex B heading",
    )


def _assemble_language(document: VerifiedDocument) -> AssembledAgreement:
    language = document.language  # Already restricted to de/en by the caller.
    label = f"Agreement assembly ({language})"
    template, provider = document.template, document.provider
    _text(template, label)
    _text(provider, label)
    notice, heading = _NOTICES[language], _HEADINGS[language]
    block = heading + b"\n\n" + _PLACEHOLDERS[language]
    require(
        template.count(notice) == 1 and (b"\n" + template).count(b"\n" + notice) == 1,
        f"{label}: expected exactly one complete public-template notice",
    )
    require(
        template.count(block) == 1 and template.endswith(block),
        f"{label}: expected exactly one terminal Annex B placeholder block",
    )
    _one_annex_b(template, heading, label)
    require(provider.startswith(heading + b"\n"), f"{label}: incorrect provider language heading")
    _one_annex_b(provider, heading, label)
    _no_assembly_markers(provider, label)
    prefix = template[: -len(block)].replace(notice, b"", 1)
    _no_assembly_markers(prefix, label)
    assembled = prefix + provider
    _text(assembled, label)
    _one_annex_b(assembled, heading, label)
    _no_assembly_markers(assembled, label)
    return AssembledAgreement(language, assembled, sha256(assembled))


def assemble_agreement_set(verified_document_set: VerifiedDocumentSet) -> AssembledAgreementSet:
    """Pure byte assembly of the complete, trusted Stage E.2 result only.

    No file, network, subprocess, rendering or acceptance operations occur here.
    The caller must pass verify_document_set()'s result; Python objects are an
    internal trust boundary, not a substitute for cryptographic verification.
    Hash consistency checks defend against accidental input mix-ups, but do not
    authenticate caller-constructed objects. No alternative raw-document API is
    provided. Provider signatures authenticate providers, not assembled contracts
    or an accepting representative. Failures never return a partial set.
    """
    require(type(verified_document_set) is VerifiedDocumentSet, "Expected a verified document set")
    manifest = verified_document_set.manifest
    require(type(manifest) is Manifest, "Invalid verified manifest")
    _positive_revision(manifest.agreement_revision)
    _positive_revision(manifest.provider_revision)
    documents = verified_document_set.documents
    require(
        type(documents) is tuple
        and len(documents) == 2
        and all(type(doc) is VerifiedDocument and doc.language in LANGUAGES for doc in documents)
        and {doc.language for doc in documents} == set(LANGUAGES),
        "Verified document set must contain exactly German and English",
    )
    require(
        type(manifest.languages) is tuple
        and len(manifest.languages) == 2
        and all(type(record) is LanguageRecord for record in manifest.languages)
        and {record.language for record in manifest.languages} == set(LANGUAGES),
        "Verified manifest must contain exactly German and English",
    )
    records = {record.language: record for record in manifest.languages}
    by_language = {doc.language: doc for doc in documents}
    agreements = []
    for language in LANGUAGES:
        doc, record = by_language[language], records[language]
        require(
            type(doc.template) is bytes
            and type(doc.provider) is bytes
            and sha256(doc.template) == record.template_sha256
            and sha256(doc.provider) == record.provider_sha256,
            f"Agreement assembly ({language}): verified input hash mismatch",
        )
        agreements.append(_assemble_language(doc))
    german, english = agreements
    canonical_bytes = agreement_identity_bytes(
        manifest.agreement_version,
        manifest.agreement_revision,
        manifest.provider_revision,
        german.sha256,
        english.sha256,
    )
    return AssembledAgreementSet(
        german=german,
        english=english,
        agreement_set_sha256=sha256(canonical_bytes),
        canonical_bytes=canonical_bytes,
        agreement_version=manifest.agreement_version,
        agreement_revision=manifest.agreement_revision,
        provider_revision=manifest.provider_revision,
        effective_date=manifest.effective_date,
        authoritative_language=manifest.authoritative_language,
        provenance=verified_document_set,
    )


def agreement_identity_bytes(
    agreement_version: str,
    agreement_revision: int,
    provider_revision: int,
    german_sha256: str,
    english_sha256: str,
) -> bytes:
    """One canonical identity serialization for validated assembled hashes/metadata."""
    identity = {
        "schema_version": 1,
        "agreement_version": agreement_version,
        "agreement_revision": agreement_revision,
        "provider_revision": provider_revision,
        "assembled_sha256": {"de": german_sha256, "en": english_sha256},
    }
    return json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


class Transport(Protocol):
    def fetch(self, url: str, limit: int) -> bytes: ...


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Invalid manifest: duplicate JSON key")
        result[key] = value
    return result


def _constant(_value):
    raise EULAError("Invalid manifest: nonstandard JSON number")


def _keys(value, expected):
    require(
        type(value) is dict and set(value) == set(expected),
        "Invalid manifest: missing, unknown or malformed fields",
    )


def _positive_revision(value):
    require(
        type(value) is int and 1 <= value <= 2**31 - 1,
        "Invalid manifest: revision must be a positive integer",
    )


def _download_url(url):
    require(
        type(url) is str
        and re.fullmatch(
            re.escape(ORIGIN) + r"/legal/" + VERSION + r"/PROVIDER\.(?:de|en)\.md(?:\.minisig)?",
            url,
        ),
        "Invalid manifest: HTTPS provider origin or document path is not permitted",
    )


def parse_manifest(content: bytes) -> Manifest:
    """Strict schema 1, with future revisions selected by the trusted release.

    This validates syntax and supported status, not contractual eligibility or
    whether the effective date has arrived. No remote manifest is ever consulted.
    """
    require(len(content) <= MANIFEST_LIMIT, "Invalid manifest: exceeds size limit")
    try:
        data = json.loads(
            content.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, EULAError):
            raise
        raise EULAError("Invalid manifest: malformed UTF-8 JSON") from None
    _keys(
        data,
        (
            "schema_version",
            "agreement_version",
            "agreement_revision",
            "provider_revision",
            "effective_date",
            "status",
            "authoritative_language",
            "key_id",
            "languages",
        ),
    )
    require(
        type(data["schema_version"]) is int and data["schema_version"] == 1,
        "Invalid manifest: unsupported schema version",
    )
    version = data["agreement_version"]
    require(
        type(version) is str and re.fullmatch(VERSION, version),
        "Invalid manifest: unsupported agreement version format",
    )
    _positive_revision(data["agreement_revision"])
    _positive_revision(data["provider_revision"])
    effective = data["effective_date"]
    require(
        type(effective) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", effective),
        "Invalid manifest: effective date must be YYYY-MM-DD",
    )
    try:
        date.fromisoformat(effective)
    except ValueError:
        raise EULAError("Invalid manifest: effective date is not a calendar date") from None
    require(
        data["status"] in ("approved", "draft"), "Invalid manifest: unsupported document status"
    )
    require(
        data["authoritative_language"] == "de",
        "Invalid manifest: authoritative language must be German",
    )
    require(
        type(data["key_id"]) is str and re.fullmatch(r"[0-9A-F]{16}", data["key_id"]),
        "Invalid manifest: invalid Minisign key ID",
    )
    _keys(data["languages"], LANGUAGES)
    records = []
    for language in LANGUAGES:
        item = data["languages"][language]
        _keys(
            item,
            ("template", "template_sha256", "provider_url", "provider_sha256", "signature_url"),
        )
        require(
            item["template"] == f"EULA.public.{language}.md",
            "Invalid manifest: unsafe or incorrect template filename",
        )
        for name in ("template_sha256", "provider_sha256"):
            require(
                type(item[name]) is str and re.fullmatch(r"[0-9a-f]{64}", item[name]),
                "Invalid manifest: SHA-256 must be 64 lowercase hexadecimal characters",
            )
        for name, suffix in (("provider_url", ""), ("signature_url", ".minisig")):
            _download_url(item[name])
            require(
                item[name] == f"{ORIGIN}/legal/{version}/PROVIDER.{language}.md{suffix}",
                "Invalid manifest: incorrect language, version or signature URL",
            )
        records.append(LanguageRecord(language=language, **item))
    return Manifest(**{**data, "languages": tuple(records)})


def read_release_file(path: Path, limit: int) -> bytes:
    """Read a bounded regular file from a trusted release without following its final symlink."""
    try:
        require(not path.is_symlink(), "Trusted release inputs must not be symlinks")
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(fd, "rb") as stream:
            require(
                stat.S_ISREG(os.fstat(stream.fileno()).st_mode),
                "Trusted release input is not a regular file",
            )
            content = stream.read(limit + 1)
        require(len(content) <= limit, "Trusted release input exceeds size limit")
        return content
    except OSError:
        raise EULAError(
            "Trusted release input missing or unreadable; restore the trusted release"
        ) from None


def validate_public_key(content: bytes, key_id: str) -> None:
    try:
        lines = content.decode("ascii").splitlines()
        require(
            len(lines) == 2 and lines[0].startswith("untrusted comment: "),
            "Incorrect public key: invalid release-local Minisign key format",
        )
        raw = base64.b64decode(lines[1], validate=True)
        require(
            len(raw) == 42 and raw[:2] == b"Ed",
            "Incorrect public key: invalid release-local Minisign key format",
        )
        # Format consistency only. This is never a substitute for Minisign -V.
        require(
            raw[2:10][::-1].hex().upper() == key_id,
            "Incorrect public key: key ID differs from the release manifest",
        )
    except (UnicodeError, binascii.Error):
        raise EULAError("Incorrect public key: invalid release-local Minisign key format") from None


def _text(content, label):
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        raise EULAError(f"{label}: invalid UTF-8") from None
    require(bool(text.strip()), f"{label}: document is empty")
    require(
        not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c not in "\n\r\t" for c in text),
        f"{label}: unsafe control characters",
    )


def _environment():
    # No ambient proxies, CA overrides, loader hooks, credentials or curl settings.
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    if os.name == "nt":
        env.update(
            {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        )
    return env


def _run(args, *, timeout, stdout=subprocess.PIPE):
    try:
        # Trusted executable and validated literal arguments, never shell input.
        return subprocess.run(  # nosec B603
            args,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            env=_environment(),
            timeout=timeout,
            check=False,
            shell=False,
        )
    except FileNotFoundError:
        raise EULAError(
            "Missing verification dependency; install Debian packages curl and minisign"
        ) from None
    except subprocess.TimeoutExpired:
        raise EULAError(
            "Verification command timed out; check network or dependency health"
        ) from None
    except OSError:
        raise EULAError(
            "Cannot execute verification dependency; check package installation"
        ) from None


class CurlTransport:
    """At most two independent 30-second requests; no curl-internal retries.

    curl >= 8.4 bounds unknown-length transfers during download as well as known
    Content-Length bodies. Each attempt writes only to an anonymous private file.
    """

    def __init__(self, executable=Path("/usr/bin/curl"), *, request_context: bool = False):
        self.executable = str(executable)
        # Keep a complete web verification below the existing 90-second worker budget.
        # Installer defaults and bounded retries remain unchanged.
        self.request_timeout = 5 if request_context else REQUEST_TIMEOUT
        self.connect_timeout = 3 if request_context else CONNECT_TIMEOUT
        self.attempts = 1 if request_context else ATTEMPTS
        result = _run([self.executable, "-q", "--version"], timeout=5)
        version = re.match(rb"curl (\d+)\.(\d+)\.(\d+)", result.stdout)
        if result.returncode != 0 or version is None:
            raise EULAError("Cannot identify curl; install Debian-packaged curl >= 8.4")
        require(
            tuple(map(int, version.groups())) >= (8, 4, 0),
            "curl >= 8.4 is required for streaming download size limits",
        )

    def fetch(self, url: str, limit: int) -> bytes:
        _download_url(url)
        require(type(limit) is int and 0 < limit <= DOCUMENT_LIMIT, "Invalid download size limit")
        for attempt in range(self.attempts):
            with (
                tempfile.TemporaryDirectory(prefix="firedash-eula-download-") as directory,
                tempfile.TemporaryFile(mode="w+b", dir=directory) as output,
            ):
                # -q must be first. No redirects, netrc, ambient proxy or TLS bypass.
                result = _run(
                    [
                        self.executable,
                        "-q",
                        "--silent",
                        "--globoff",
                        "--no-netrc",
                        "--proto",
                        "=https",
                        "--proto-redir",
                        "=https",
                        "--no-location",
                        "--max-redirs",
                        "0",
                        "--no-insecure",
                        "--proxy",
                        "",
                        "--connect-timeout",
                        str(self.connect_timeout),
                        "--max-time",
                        str(self.request_timeout),
                        "--retry",
                        "0",
                        "--max-filesize",
                        str(limit),
                        "--fail",
                        "--output",
                        "-",
                        "--write-out",
                        "%{stderr}%{http_code}",
                        "--url",
                        url,
                    ],
                    timeout=self.request_timeout + 5,
                    stdout=output,
                )
                status = result.stderr
                if status and re.fullmatch(rb"[0-9]{3}", status) and status != b"000":
                    code = int(status)
                    require(
                        not 300 <= code < 400,
                        "Provider retrieval rejected redirect; direct HTTPS 200 required",
                    )
                    if code in (404, 410):
                        raise EULAError(
                            "Provider document or detached signature missing (HTTP 404/410)"
                        )
                    require(
                        code == 200,
                        f"Provider retrieval HTTP {code}; "
                        "check provider availability or WAF rejection",
                    )
                if result.returncode in {5, 6, 7, 28, 52, 55, 56} and attempt + 1 < self.attempts:
                    continue
                if result.returncode in {35, 51, 58, 60, 77, 80, 82, 83, 90, 91}:
                    raise EULAError(
                        "Provider TLS certificate validation failed; "
                        "check certificate and system trust store"
                    )
                if result.returncode == 28:
                    raise EULAError("Provider network timeout; check connectivity and retry")
                if result.returncode == 63:
                    raise EULAError("Provider download exceeds size limit")
                if result.returncode in {18, 52, 56}:
                    raise EULAError(
                        "Provider download incomplete or truncated; retry with a complete response"
                    )
                require(
                    result.returncode == 0,
                    "Provider network retrieval failed; check HTTPS connectivity",
                )
                require(status == b"200", "Provider retrieval did not confirm HTTP 200")
                output.seek(0)
                content = output.read(limit + 1)
                require(len(content) <= limit, "Provider download exceeds size limit")
                require(bool(content), "Provider document or detached signature missing or empty")
                return content
        raise EULAError("Provider retrieval attempts exhausted")  # pragma: no cover


@contextlib.contextmanager
def _termination_cleanup():
    require(
        threading.current_thread() is threading.main_thread(),
        "EULA verification must run on the main thread for termination-safe cleanup",
    )
    previous = {}

    def interrupted(_signum, _frame):
        raise EULAError("EULA verification interrupted; temporary documents discarded")

    try:
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signum = getattr(signal, name)
                previous[signum] = signal.signal(signum, interrupted)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _scratch_file(directory, content):
    fd, filename = tempfile.mkstemp(dir=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    return Path(filename)


def read_release_inputs(legal_dir: Path) -> tuple[Manifest, bytes, bytes, dict[str, bytes]]:
    """Load local inputs from a caller-authenticated release, without network access."""
    legal_dir = Path(legal_dir)
    require(not legal_dir.is_symlink(), "Trusted legal directory must not be a symlink")
    raw_manifest = read_release_file(legal_dir / "provider-manifest.json", MANIFEST_LIMIT)
    manifest = parse_manifest(raw_manifest)
    key = read_release_file(legal_dir / "provider-signing.pub", PUBLIC_KEY_LIMIT)
    validate_public_key(key, manifest.key_id)
    templates = {}
    for record in manifest.languages:
        template = read_release_file(legal_dir / record.template, TEMPLATE_LIMIT)
        require(
            sha256(template) == record.template_sha256,
            f"Public template integrity failure ({record.language}); restore the trusted release",
        )
        _text(template, f"Public template ({record.language})")
        templates[record.language] = template
    return manifest, raw_manifest, key, templates


@contextlib.contextmanager
def _signature_verifier(
    key: bytes, minisign: str | Path, *, request_context: bool = False
) -> Iterator[Callable[[VerifiedDocument], None]]:
    cleanup = contextlib.nullcontext() if request_context else _termination_cleanup()
    with cleanup, tempfile.TemporaryDirectory(prefix="firedash-eula-") as directory:
        if os.name == "posix":
            os.chmod(directory, 0o700)
        public_key = _scratch_file(directory, key)
        dependency = _run([str(minisign), "-v"], timeout=5)
        require(
            dependency.returncode == 0,
            "Cannot identify Minisign; install the Debian minisign package",
        )

        def verify(document: VerifiedDocument) -> None:
            document_path = _scratch_file(directory, document.provider)
            signature_path = _scratch_file(directory, document.signature)
            result = _run(
                [
                    str(minisign),
                    "-V",
                    "-q",
                    "-p",
                    str(public_key),
                    "-m",
                    str(document_path),
                    "-x",
                    str(signature_path),
                ],
                timeout=15,
            )
            if result.returncode != 0:
                raise InvalidSignatureError(
                    f"Invalid signature ({document.language}); "
                    "check detached signature, language and release public key"
                )

        yield verify


def verify_retained_signatures(
    source: VerifiedDocumentSet, trusted_key: bytes, *, request_context: bool = False
) -> None:
    """Verify both bounded retained signatures using the caller's trusted key."""
    validate_public_key(trusted_key, source.manifest.key_id)
    require(
        tuple(item.language for item in source.documents) == LANGUAGES
        and all(
            type(item.provider) is bytes
            and 0 < len(item.provider) <= DOCUMENT_LIMIT
            and type(item.signature) is bytes
            and 0 < len(item.signature) <= SIGNATURE_LIMIT
            for item in source.documents
        ),
        "Incomplete or oversized EULA signature inputs",
    )
    with _signature_verifier(trusted_key, MINISIGN, request_context=request_context) as verify:
        for document in source.documents:
            verify(document)


def verify_document_set(
    legal_dir: Path,
    *,
    transport: Transport | None = None,
    minisign: str | Path = MINISIGN,
    request_context: bool = False,
) -> VerifiedDocumentSet:
    """Return both verified languages or raise EULAError, never a partial result.

    legal_dir is part of the caller's trusted software release, not a downloaded
    bundle or user-selected manifest. Returned bytes are original and immutable.
    SIGTERM/SIGHUP handlers are restored on exit; SIGINT also unwinds cleanup.
    No service, database, persistent cache or installation state is touched.
    """
    manifest, raw_manifest, key, templates = read_release_inputs(legal_dir)
    documents = []
    with _signature_verifier(key, minisign, request_context=request_context) as verify:
        client = (
            transport if transport is not None else CurlTransport(request_context=request_context)
        )
        for record in manifest.languages:
            provider = client.fetch(record.provider_url, DOCUMENT_LIMIT)
            signature = client.fetch(record.signature_url, SIGNATURE_LIMIT)
            require(
                type(provider) is bytes and 0 < len(provider) <= DOCUMENT_LIMIT,
                f"Provider document ({record.language}) missing or oversized",
            )
            require(
                type(signature) is bytes and 0 < len(signature) <= SIGNATURE_LIMIT,
                f"Detached signature ({record.language}) missing or oversized",
            )
            document = VerifiedDocument(
                record.language, templates[record.language], provider, signature
            )
            verify(document)
            require(
                sha256(provider) == record.provider_sha256,
                f"Provider SHA-256 mismatch ({record.language}); "
                "incorrect, modified or swapped language document",
            )
            _text(provider, f"Provider document ({record.language})")
            documents.append(document)
    return VerifiedDocumentSet(
        manifest, sha256(raw_manifest), sha256(key), tuple(documents), raw_manifest, key
    )
