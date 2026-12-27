# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Protected evidence with synthetic manual dialogue and offline provider fixtures."""

import base64
import json
import multiprocessing
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deploy.lib import eula, eula_evidence_fs
from deploy.lib import eula_evidence as evidence
from deploy.lib import eula_modes as modes
from deploy.tests import test_eula
from deploy.tests.test_eula_acceptance import affirmative, dialogue
from deploy.tests.test_eula_assembly import BLOCKS, PROVIDERS, TEMPLATES

offline_release = test_eula.release
COMMIT = evidence.SoftwareRelease("1" * 40, "release/synthetic")
ORGANIZATION = "Synthetic Operating Organization"


def _configure_release(case):
    case.manifest["effective_date"] = "2025-01-01"
    for lang, record in case.manifest["languages"].items():
        placeholder = "[einzutragen]" if lang == "de" else "[to be entered]"
        numbered = [f"{index}. Synthetic acknowledgment (§ 16a)" for index in range(1, 11)]
        fields = [f"- Synthetic field {index}: {placeholder}" for index in range(1, 6)]
        template = (
            TEMPLATES[lang].decode().split("\n\n## ", 1)[0]
            + (
                "\n\n## Anlage A — Ausdrückliche Zustimmung"
                if lang == "de"
                else "\n\n## Annex A — Explicit acceptance"
            )
            + "\n\n"
            + "\n".join(numbered + fields + ["**Synthetic acceptance statement**"])
            + "\n\n---\n\n"
            + BLOCKS[lang]
        ).encode()
        (case.legal / record["template"]).write_bytes(template)
        record["template_sha256"] = eula.sha256(template)
        provider = PROVIDERS[lang]
        record["provider_sha256"] = eula.sha256(provider)
        case.transport.payloads[record["provider_url"]] = provider
        case.authentic.add((provider, case.transport.payloads[record["signature_url"]], case.key))
    case.save()


@pytest.fixture
def release_case(offline_release, monkeypatch):
    _configure_release(offline_release)
    monkeypatch.setattr(
        eula, "CurlTransport", lambda *, request_context=False: offline_release.transport
    )
    return offline_release


def _manual(case, *, organization=ORGANIZATION, language="de"):
    agreements = eula.assemble_agreement_set(
        eula.verify_document_set(case.legal, transport=case.transport)
    )
    answers = affirmative(language)
    answers[2] = organization
    outcome, _ = dialogue(agreements, answers)
    assert outcome.status == "accepted" and outcome.acceptance is not None
    return outcome


@pytest.fixture
def etc_base():
    # Evidence must stay outside the checkout even though pytest's scratch is inside it.
    with tempfile.TemporaryDirectory(prefix="firedash-test-evidence-", dir="/tmp") as parent:
        path = Path(parent) / "fire-backend"
        path.mkdir(mode=0o750)
        yield path


@pytest.fixture
def store(etc_base, monkeypatch):
    owner = eula_evidence_fs._Owner(
        os.geteuid(), os.getegid(), frozenset({os.geteuid(), os.stat("/").st_uid})
    )
    monkeypatch.setattr(eula_evidence_fs, "_store_owner", lambda: owner)
    return evidence.EvidenceStore(etc_base)


def _record_path(etc_base, acceptance_id):
    return etc_base / "eula" / "acceptances" / acceptance_id


def _audit(etc_base):
    return [
        json.loads(line) for line in (etc_base / "eula" / "audit.log").read_bytes().splitlines()
    ]


def _update_json(path, transform):
    data = json.loads(path.read_bytes())
    transform(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_exact_manual_evidence_and_offline_validation(store, release_case, etc_base, monkeypatch):
    outcome = _manual(release_case, language="en")
    record = outcome.acceptance
    source = record.agreements.provenance
    expected = {
        "manifest.json": (release_case.legal / "provider-manifest.json").read_bytes(),
        "provider-signing.pub": release_case.key,
        "EULA.de.md": record.agreements.german.content,
        "EULA.en.md": record.agreements.english.content,
    }
    for doc in source.documents:
        expected[f"EULA.public.{doc.language}.md"] = doc.template
        expected[f"PROVIDER.{doc.language}.md"] = doc.provider
        expected[f"PROVIDER.{doc.language}.md.minisig"] = doc.signature
    # Persist from the original verified bytes even if the source files have changed.
    manifest_path = release_case.legal / "provider-manifest.json"
    manifest_path.write_bytes(b"changed after verification")
    result = store.persist(outcome, COMMIT)
    assert result == evidence.PersistenceResult(record.acceptance_id, True, True, True)
    assert store.read_historical(result.acceptance_id).acceptance == record
    manifest_path.write_bytes(expected["manifest.json"])
    case_path = _record_path(etc_base, result.acceptance_id)
    assert set(path.name for path in case_path.iterdir()) == {"acceptance.json", *expected}
    assert all((case_path / name).read_bytes() == value for name, value in expected.items())
    payload = json.loads((case_path / "acceptance.json").read_bytes())
    assert payload["schema_version"] == 1
    assert payload["accepted_at"] == "2026-11-25T12:34:56.000000Z"
    assert payload["acceptance_method"] == "interactive"
    assert payload["authority_confirmed"] is payload["annex_a_confirmed"] is True
    assert payload["presentation_language"] == "en" and payload["authoritative_language"] == "de"
    assert (
        payload["requested_ref"] == "release/synthetic"
        and payload["resolved_commit_sha"] == "1" * 40
    )
    assert payload["manifest_sha256"] == eula.sha256(expected["manifest.json"])
    assert payload["public_key_sha256"] == eula.sha256(expected["provider-signing.pub"])
    assert payload["minisign_key_id"] == release_case.manifest["key_id"]
    assert payload["status"] == "approved"
    for label, name in {
        "assembled_sha256": "EULA.{}.md",
        "template_sha256": "EULA.public.{}.md",
        "provider_sha256": "PROVIDER.{}.md",
        "signature_sha256": "PROVIDER.{}.md.minisig",
    }.items():
        assert payload[label] == {
            lang: eula.sha256(expected[name.format(lang)]) for lang in ("de", "en")
        }
    for path in [etc_base / "eula", *(etc_base / "eula").rglob("*")]:
        info = path.stat()
        assert stat.S_IMODE(info.st_mode) == (0o700 if path.is_dir() else 0o600)
        assert (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())

    def network_forbidden(*args, **kwargs):
        pytest.fail("Offline reuse attempted network access")

    monkeypatch.setattr(eula, "CurlTransport", network_forbidden)
    other_commit_legal = release_case.legal.parent / ("2" * 40) / "legal"
    shutil.copytree(release_case.legal, other_commit_legal)
    assert len(release_case.verified) == 4  # initial verification + pre-persistence check
    assert store.verify_historical(result.acceptance_id, release_case.legal).acceptance == record
    assert store.find_applicable(other_commit_legal, ORGANIZATION).acceptance == record
    assert len(release_case.verified) == 8
    assert len(release_case.transport.calls) == 4
    recorded = _audit(etc_base)
    assert [entry["event"] for entry in recorded] == [
        "acceptance_persisted",
        "current_reference_updated",
        "acceptance_validated",
        "acceptance_validated",
    ]
    assert all(entry["timestamp"].endswith("Z") for entry in recorded)
    representations = repr(
        (outcome, record, source, result, store.read_historical(result.acceptance_id))
    )
    audit = json.dumps(recorded)
    reference = (etc_base / "eula" / "current-acceptance.json").read_text()
    for private in (
        ORGANIZATION,
        "Alex Example",
        "Duty Chief",
        "Synthetic provider",
        "detached signature",
    ):
        assert private not in representations + audit + reference


def test_history_preserves_repeated_acceptances_organizations_and_revisions(
    store, release_case, etc_base
):
    first_outcome = _manual(release_case)
    first = store.persist(first_outcome, COMMIT)
    original = (_record_path(etc_base, first.acceptance_id) / "acceptance.json").read_bytes()
    with pytest.raises(eula.EULAError, match="already exists"):
        store.persist(first_outcome, evidence.SoftwareRelease("2" * 40))
    no_explicit_ref = evidence.SoftwareRelease("2" * 40)
    second = store.persist(_manual(release_case), no_explicit_ref)
    assert store.read_historical(second.acceptance_id).software == no_explicit_ref
    assert store.historical_releases() == {COMMIT.resolved_commit_sha, "2" * 40}
    assert second.acceptance_id != first.acceptance_id
    assert (
        _record_path(etc_base, first.acceptance_id) / "acceptance.json"
    ).read_bytes() == original
    historical_legal = release_case.legal.parent / "historical"
    shutil.copytree(release_case.legal, historical_legal)
    release_case.manifest["agreement_revision"] += 1
    release_case.save()
    third = store.persist(
        _manual(release_case, organization="Synthetic Second Organization"), COMMIT
    )
    assert len({first.acceptance_id, second.acceptance_id, third.acceptance_id}) == 3
    assert store.find_applicable(release_case.legal, ORGANIZATION) is None
    assert store.find_applicable(historical_legal, ORGANIZATION) is None  # no scanning
    assert (
        store.find_applicable(release_case.legal, ORGANIZATION, acceptance_id=first.acceptance_id)
        is None
    )
    assert (
        store.verify_historical(first.acceptance_id, historical_legal).acceptance_id
        == first.acceptance_id
    )


@pytest.mark.parametrize(
    "change",
    [
        "manifest",
        "key",
        "template",
        "revision",
        "provider_revision",
        "date",
        "draft",
        "provider_identity",
    ],
)
def test_changed_trust_cannot_be_reused(store, release_case, change):
    result = store.persist(_manual(release_case), COMMIT)
    legal = release_case.legal
    manifest = release_case.manifest
    if change == "manifest":
        path = legal / "provider-manifest.json"
        path.write_bytes(path.read_bytes() + b"\n")
    elif change == "key":
        path = legal / "provider-signing.pub"
        path.write_bytes(path.read_bytes().replace(b"synthetic test key", b"changed key comment"))
    elif change == "template":
        record = manifest["languages"]["en"]
        path = legal / record["template"]
        path.write_bytes(
            path.read_bytes().replace(b"# Synthetic agreement", b"# Changed agreement")
        )
        record["template_sha256"] = eula.sha256(path.read_bytes())
    elif change == "revision":
        manifest["agreement_revision"] += 1
    elif change == "provider_revision":
        manifest["provider_revision"] += 1
    elif change == "date":
        manifest["effective_date"] = "2099-01-01"
    elif change == "draft":
        manifest["status"] = "draft"
    else:
        manifest["languages"]["de"]["provider_sha256"] = "f" * 64
    if change not in {"manifest", "key"}:
        release_case.save()
    assert store.read_historical(result.acceptance_id).acceptance_id == result.acceptance_id
    assert store.find_applicable(legal, ORGANIZATION) is None
    with pytest.raises(eula.EULAError, match="trust context"):
        store.verify_historical(result.acceptance_id, legal)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "bad_json",
        "duplicate",
        "missing_field",
        "unknown",
        "boolean_revision",
        "schema",
        "hash",
        "invalid_identity",
        "timestamp",
        "method",
        "authority",
        "annex",
        "manifest",
        "assembled",
        "provider",
        "signature",
        "fifo",
        "symlink",
        "hardlink",
        "mode",
        "extra",
        "oversized",
    ],
)
def test_historical_validation_fails_closed(store, release_case, etc_base, change, capsys, caplog):
    result = store.persist(_manual(release_case), COMMIT)
    folder = _record_path(etc_base, result.acceptance_id)
    record = folder / "acceptance.json"
    artifact = folder / "EULA.de.md"
    fields = {
        "unknown": ("unknown", "arbitrary"),
        "boolean_revision": ("agreement_revision", True),
        "schema": ("schema_version", 2),
        "hash": ("agreement_set_sha256", "not-a-hash"),
        "invalid_identity": ("representative_full_name", "Alex\u202eExample"),
        "timestamp": ("accepted_at", "2026-11-25T12:34:56.000000+00:00"),
        "method": ("acceptance_method", "unattended"),
        "authority": ("authority_confirmed", 1),
        "annex": ("annex_a_confirmed", False),
    }
    if change in fields:
        key, value = fields[change]
        _update_json(record, lambda data: data.update({key: value}))
    elif change == "missing":
        artifact.unlink()
    elif change == "bad_json":
        record.write_text('{"private": Alex Example', encoding="utf-8")
    elif change == "duplicate":
        record.write_text(record.read_text().replace("{", '{"schema_version":1, ', 1))
    elif change == "missing_field":
        _update_json(record, lambda data: data.pop("requested_ref"))
    elif change in {"manifest", "assembled", "provider", "signature"}:
        name = {
            "manifest": "manifest.json",
            "assembled": "EULA.de.md",
            "provider": "PROVIDER.en.md",
            "signature": "PROVIDER.en.md.minisig",
        }[change]
        with (folder / name).open("ab") as stream:
            stream.write(b"changed")
    elif change == "fifo":
        artifact.unlink()
        os.mkfifo(artifact, mode=0o600)
    elif change == "symlink":
        artifact.unlink()
        artifact.symlink_to(folder / "EULA.en.md")
    elif change == "hardlink":
        artifact.unlink()
        os.link(folder / "EULA.en.md", artifact)
    elif change == "mode":
        artifact.chmod(0o644)
    elif change == "extra":
        (folder / "extra").mkdir()
    else:
        record.write_bytes(b"x" * (evidence.RECORD_LIMIT + 1))
    with pytest.raises(eula.EULAError, match="Invalid, incomplete") as error:
        store.read_historical(result.acceptance_id)
    assert _audit(etc_base)[-1]["event"] == "invalid_evidence"
    assert "Alex Example" not in str(error.value) + capsys.readouterr().err + caplog.text


@pytest.mark.parametrize(
    "change",
    [
        "mode",
        "ancestor_mode",
        "immediate_sticky",
        "ancestor_link",
        "root_link",
        "records_link",
        "lock_link",
        "lock_mode",
        "lock_fifo",
    ],
)
def test_unsafe_storage_never_publishes(store, release_case, etc_base, change):
    root = etc_base / "eula"
    target = etc_base.parent / "target"
    target.mkdir(mode=0o700)
    if change == "mode":
        root.mkdir(mode=0o755)
    elif change == "ancestor_mode":
        etc_base.parent.chmod(0o777)
    elif change == "immediate_sticky":
        etc_base.chmod(0o1777)
    elif change == "ancestor_link":
        alias = etc_base.parent / "alias"
        alias.symlink_to(etc_base.parent, target_is_directory=True)
        store = evidence.EvidenceStore(alias / etc_base.name)
    elif change == "root_link":
        root.symlink_to(target, target_is_directory=True)
    else:
        root.mkdir(mode=0o700)
        if change == "records_link":
            (root / "acceptances").symlink_to(target, target_is_directory=True)
        elif change == "lock_link":
            (root / ".lock").symlink_to(target)
        elif change == "lock_fifo":
            os.mkfifo(root / ".lock", mode=0o600)
        else:
            (root / ".lock").touch(mode=0o640)
    try:
        with pytest.raises(eula.EULAError):
            store.persist(_manual(release_case), COMMIT)
        assert not list(target.iterdir())
        assert not (root / "current-acceptance.json").exists()
    finally:
        etc_base.parent.chmod(0o700)
        etc_base.chmod(0o750)


@pytest.mark.parametrize("value", ["../escape", ".", "/", "a" * 500, str(uuid.UUID(int=0))])
def test_unsafe_ids_fail_before_access(store, release_case, etc_base, value):
    with pytest.raises(eula.EULAError, match="Invalid acceptance UUID"):
        store.read_historical(value)
    with pytest.raises(eula.EULAError, match="Invalid acceptance UUID"):
        store.find_applicable(release_case.legal, ORGANIZATION, acceptance_id=value)
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize(
    "change",
    [
        "draft",
        "future_effective",
        "authority",
        "annex",
        "identity",
        "digest",
        "future_time",
        "naive_time",
        "manifest_bytes",
        "key_bytes",
        "signature",
        "method",
    ],
)
def test_invalid_manual_result_never_creates_store(store, release_case, etc_base, change):
    outcome = _manual(release_case)
    record = outcome.acceptance
    if change in {"draft", "future_effective"}:
        release_case.manifest.update(
            {"status": "draft"} if change == "draft" else {"effective_date": "2099-01-01"}
        )
        release_case.save()
        agreement = eula.assemble_agreement_set(test_eula.verify(release_case))
        record = replace(record, agreements=agreement)
    elif change == "method":
        object.__setattr__(record, "acceptance_method", "unattended")
    elif change in {"manifest_bytes", "key_bytes", "signature"}:
        source = record.agreements.provenance
        if change == "signature":
            source = replace(
                source,
                documents=(replace(source.documents[0], signature=b"fake"), source.documents[1]),
            )
        else:
            field = "manifest_bytes" if change == "manifest_bytes" else "public_key_bytes"
            source = replace(source, **{field: getattr(source, field) + b"\n"})
        record = replace(record, agreements=replace(record.agreements, provenance=source))
    else:
        field, value = {
            "authority": ("authority_confirmed", False),
            "annex": ("annex_a_confirmed", False),
            "identity": ("representative_full_name", " Alex Example "),
            "digest": ("agreement_set_sha256", "c" * 64),
            "future_time": ("accepted_at", datetime.now(UTC) + timedelta(days=1)),
            "naive_time": ("accepted_at", datetime.now()),
        }[change]
        record = replace(record, **{field: value})
    with pytest.raises(eula.EULAError):
        store.persist(replace(outcome, acceptance=record), COMMIT)
    assert not (etc_base / "eula").exists()


def test_nonacceptance_outcomes_never_create_state(store, release_case, etc_base):
    accepted = _manual(release_case)
    agreements = accepted.acceptance.agreements
    declined, _ = dialogue(agreements, ["de", "4"])
    cancelled, _ = dialogue(agreements, [])
    assert {declined.status, cancelled.status} == {"declined", "cancelled"}
    for lang in ("de", "en"):
        (release_case.legal / f"SAFETY-NOTICE.{lang}.md").write_bytes(b"Synthetic safety")
    agpl = modes.run_legal_mode(modes.parse_legal_mode(["--eula-agpl-only"]), release_case.legal)
    destination = etc_base.parent / "preview"
    preview = modes.run_legal_mode(
        modes.parse_legal_mode(["--eula-preview", str(destination)]), release_case.legal
    )
    assert destination.is_dir()
    with pytest.raises(eula.EULAError):
        modes.parse_legal_mode(["--eula-accept-sha256", "a" * 64])
    for outcome in (declined, cancelled, agpl, preview, {"status": "accepted"}):
        with pytest.raises(eula.EULAError, match="successful manual"):
            store.persist(outcome, COMMIT)
    assert store.find_applicable(release_case.legal, ORGANIZATION) is None
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize("failure", ["partial_write", "file_fsync", "signal"])
def test_staging_failures_publish_nothing(store, release_case, etc_base, monkeypatch, failure):
    outcome = _manual(release_case)
    if failure == "partial_write":
        original_write = os.write

        def write(fd, content):
            original_write(fd, content[:5])
            raise OSError("synthetic failure")

        monkeypatch.setattr(os, "write", write)
    elif failure == "file_fsync":
        original_fsync = os.fsync

        def fsync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                raise OSError("synthetic fsync failure")
            return original_fsync(fd)

        monkeypatch.setattr(os, "fsync", fsync)
    else:
        monkeypatch.setattr(
            eula_evidence_fs, "_write_all", lambda fd, content: os.kill(os.getpid(), signal.SIGTERM)
        )
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(eula.EULAError, match="before commit"):
        store.persist(outcome, COMMIT)
    assert signal.getsignal(signal.SIGTERM) == before
    root = etc_base / "eula"
    assert not list((root / "acceptances").iterdir())
    assert not (root / "current-acceptance.json").exists()
    assert not (root / "audit.log").exists()


def test_publication_is_atomic_and_sync_failure_is_postcommit(
    store, release_case, etc_base, monkeypatch
):
    outcome = _manual(release_case)
    acceptance_id = outcome.acceptance.acceptance_id
    original_rename = os.rename
    original_fsync = os.fsync
    root = etc_base / "eula"
    published_folder = _record_path(etc_base, acceptance_id)

    def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        assert src.startswith(".staging-") and dst == acceptance_id
        assert src_dir_fd == dst_dir_fd
        assert not published_folder.exists()
        assert not (root / "current-acceptance.json").exists()
        stage = root / "acceptances" / src
        assert set(path.name for path in stage.iterdir()) == {
            "acceptance.json",
            *evidence.ARTIFACT_LIMITS,
        }
        original_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        assert published_folder.is_dir() and not stage.exists()

    def fsync(fd):
        info = os.fstat(fd)
        if published_folder.exists() and info.st_ino == (root / "acceptances").stat().st_ino:
            raise OSError("synthetic parent sync failure")
        return original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        patch.setattr(os, "fsync", fsync)
        assert store.persist(outcome, COMMIT) == evidence.PersistenceResult(
            acceptance_id, False, False, False
        )
    assert store.read_historical(acceptance_id).acceptance == outcome.acceptance
    assert not (root / "current-acceptance.json").exists()
    store.repair_current(release_case.legal, ORGANIZATION, acceptance_id)
    assert store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id == acceptance_id
    assert [path.name for path in (root / "acceptances").iterdir()] == [acceptance_id]


def test_abandoned_staging_directory_never_counts_as_acceptance(store, release_case, etc_base):
    result = store.persist(_manual(release_case), COMMIT)
    bundle = _record_path(etc_base, result.acceptance_id)
    stage = bundle.with_name(f".staging-{uuid.uuid4()}")
    bundle.rename(stage)
    with pytest.raises(eula.EULAError):
        store.find_applicable(release_case.legal, ORGANIZATION)
    with pytest.raises(eula.EULAError, match="Invalid acceptance UUID"):
        store.read_historical(stage.name)
    assert stage.is_dir()


@pytest.mark.parametrize("failure", ["replace", "symlink"])
def test_failed_reference_is_explicit_and_repair_does_not_reaccept(
    store, release_case, etc_base, monkeypatch, failure
):
    first = store.persist(_manual(release_case), COMMIT)
    root = etc_base / "eula"
    reference = root / "current-acceptance.json"
    prior = reference.read_bytes()
    if failure == "symlink":
        reference.unlink()
        reference.symlink_to(_record_path(etc_base, first.acceptance_id) / "acceptance.json")

    def fail(*args, **kwargs):
        raise OSError("synthetic replacement failure")

    monkeypatch.setenv("FIREDASH_ETC", "/some/untrusted/override")
    with monkeypatch.context() as patch:
        if failure == "replace":
            patch.setattr(os, "replace", fail)
        second = store.persist(_manual(release_case), COMMIT)
    assert second.bundle_synced and not second.reference_updated and second.audit_written
    assert store.read_historical(second.acceptance_id).acceptance_id == second.acceptance_id
    assert not list(root.glob(".reference-*"))
    if failure == "replace":
        assert reference.read_bytes() == prior
    else:
        assert reference.is_symlink()
        reference.unlink()
    with pytest.raises(eula.EULAError, match="not applicable"):
        store.repair_current(release_case.legal, "Synthetic Other Org", second.acceptance_id)
    store.repair_current(release_case.legal, ORGANIZATION, second.acceptance_id)
    assert (
        store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id
        == second.acceptance_id
    )
    assert len(list((root / "acceptances").iterdir())) == 2
    entries = _audit(etc_base)
    assert [
        entry["event"] for entry in entries if entry["acceptance_id"] == second.acceptance_id
    ] == [
        "acceptance_persisted",
        "evidence_repaired",
        "acceptance_validated",
    ]


@pytest.mark.parametrize("change", ["missing", "stale", "manipulated", "duplicate"])
def test_reference_has_no_independent_authority(store, release_case, etc_base, change):
    result = store.persist(_manual(release_case), COMMIT)
    path = etc_base / "eula" / "current-acceptance.json"
    if change == "missing":
        path.unlink()
        assert store.find_applicable(release_case.legal, ORGANIZATION) is None
    else:
        if change == "stale":
            _update_json(path, lambda data: data.update(acceptance_id=str(uuid.uuid4())))
        elif change == "manipulated":
            _update_json(path, lambda data: data.update(agreement_set_sha256="0" * 64))
        else:
            path.write_bytes(path.read_bytes().replace(b"{", b'{"schema_version":1,', 1))
        with pytest.raises(eula.EULAError):
            store.find_applicable(release_case.legal, ORGANIZATION)
    store.repair_current(release_case.legal, ORGANIZATION, result.acceptance_id)
    assert (
        store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id
        == result.acceptance_id
    )


@pytest.mark.parametrize("failure", ["short_write", "fsync", "crash_tail"])
def test_failed_audit_and_repair_keep_authoritative_history(
    store, release_case, etc_base, monkeypatch, failure
):
    first = store.persist(_manual(release_case), COMMIT)
    path = etc_base / "eula" / "audit.log"
    before = path.read_bytes()
    audit_inode = path.stat().st_ino
    if failure == "crash_tail":
        path.write_bytes(before + b'{"event":"interrupted')
    original_write = os.write
    original_fsync = os.fsync
    failed = False

    def short_write(fd, content):
        if os.fstat(fd).st_ino == audit_inode:
            return original_write(fd, content[:5])
        return original_write(fd, content)

    def fsync(fd):
        nonlocal failed
        if os.fstat(fd).st_ino == audit_inode and not failed:
            failed = True
            raise OSError("synthetic audit fsync failure")
        return original_fsync(fd)

    with monkeypatch.context() as patch:
        if failure == "short_write":
            patch.setattr(os, "write", short_write)
        elif failure == "fsync":
            patch.setattr(os, "fsync", fsync)
        second = store.persist(_manual(release_case), COMMIT)
    assert second.bundle_synced and second.reference_updated and not second.audit_written
    assert store.read_historical(first.acceptance_id).acceptance_id == first.acceptance_id
    assert store.read_historical(second.acceptance_id).acceptance_id == second.acceptance_id
    if failure == "crash_tail":
        with pytest.raises(eula.EULAError, match="incomplete tail"):
            store.find_applicable(release_case.legal, ORGANIZATION)
    else:
        assert path.read_bytes() == before
    store.repair_current(release_case.legal, ORGANIZATION, second.acceptance_id)
    assert path.read_bytes().startswith(before)
    assert (
        store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id
        == second.acceptance_id
    )
    assert len(list((etc_base / "eula" / "acceptances").iterdir())) == 2


def test_concurrent_writers_publish_complete_unique_records(store, release_case, etc_base):
    first = _manual(release_case)
    second = _manual(release_case)
    context = multiprocessing.get_context("fork")
    start = context.Event()
    queue = context.Queue()

    def worker(outcome):
        assert start.wait(10)
        try:
            result = store.persist(outcome, COMMIT)
        except eula.EULAError as exc:
            queue.put(str(exc))
        else:
            queue.put(result)

    children = [
        context.Process(target=worker, args=(outcome,)) for outcome in (first, second, first)
    ]
    try:
        for child in children:
            child.start()
        start.set()
        results = [queue.get(timeout=20) for _ in children]
        for child in children:
            child.join(10)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.pid is not None and child.is_alive():
                child.kill()
                child.join()
        queue.close()
        queue.join_thread()
    assert results.count("Acceptance UUID already exists") == 1
    successful = [result for result in results if isinstance(result, evidence.PersistenceResult)]
    assert len(successful) == 2
    assert all(
        result.bundle_synced and result.reference_updated and result.audit_written
        for result in successful
    )
    assert set(path.name for path in (etc_base / "eula" / "acceptances").iterdir()) == {
        first.acceptance.acceptance_id,
        second.acceptance.acceptance_id,
    }
    assert [entry["event"] for entry in _audit(etc_base)] == [
        "acceptance_persisted",
        "current_reference_updated",
        "acceptance_persisted",
        "current_reference_updated",
    ]
    assert store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id in {
        item.acceptance_id for item in successful
    }


@pytest.mark.skipif(os.geteuid() != 0, reason="production root-owner enforcement requires root")
def test_native_production_root_ownership(etc_base, release_case):
    store = evidence.EvidenceStore(etc_base)
    result = store.persist(_manual(release_case), COMMIT)
    assert result == evidence.PersistenceResult(result.acceptance_id, True, True, True)
    for path in [etc_base / "eula", *(etc_base / "eula").rglob("*")]:
        assert (path.stat().st_uid, path.stat().st_gid) == (0, 0)
    path = _record_path(etc_base, result.acceptance_id) / "EULA.de.md"
    os.chown(path, 65534, 65534)
    with pytest.raises(eula.EULAError):
        store.read_historical(result.acceptance_id)


def test_production_store_rejects_nonroot(etc_base, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(eula.EULAError, match="requires root"):
        evidence.EvidenceStore(etc_base).read_historical(str(uuid.uuid4()))
    assert not (etc_base / "eula").exists()


_RUN_MINISIGN = eula._run


@pytest.mark.skipif(not eula.MINISIGN.is_file(), reason="native Minisign unavailable")
def test_native_retained_signatures_need_independently_trusted_key(
    store, release_case, etc_base, monkeypatch
):
    monkeypatch.setattr(eula, "_run", _RUN_MINISIGN)
    key_path = release_case.legal / "provider-signing.pub"
    key_path.unlink()
    secret = etc_base.parent / "disposable-synthetic-only.key"

    def setup(*args):
        command = subprocess.run(  # nosec B603
            [str(eula.MINISIGN), *map(str, args)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        assert command.returncode == 0, "Disposable Minisign fixture setup failed"

    setup("-G", "-W", "-p", key_path, "-s", secret)
    raw_key = base64.b64decode(key_path.read_bytes().splitlines()[1])
    release_case.manifest["key_id"] = raw_key[2:10][::-1].hex().upper()
    for lang, meta in release_case.manifest["languages"].items():
        document = etc_base.parent / f"synthetic-{lang}.md"
        signature = document.with_suffix(".minisig")
        document.write_bytes(PROVIDERS[lang])
        setup("-S", "-s", secret, "-m", document, "-x", signature)
        release_case.transport.payloads[meta["signature_url"]] = signature.read_bytes()
    secret.unlink()
    release_case.save()
    result = store.persist(_manual(release_case), COMMIT)
    assert (
        store.find_applicable(release_case.legal, ORGANIZATION).acceptance_id
        == result.acceptance_id
    )

    other_release = release_case.legal.parent / "different-signing-context"
    shutil.copytree(release_case.legal, other_release)
    new_key = other_release / key_path.name
    new_key.unlink()
    setup("-G", "-W", "-p", new_key, "-s", secret)
    secret.unlink()
    other_key_id = base64.b64decode(new_key.read_bytes().splitlines()[1])[2:10][::-1].hex().upper()
    _update_json(
        other_release / "provider-manifest.json", lambda data: data.update(key_id=other_key_id)
    )
    assert store.find_applicable(other_release, ORGANIZATION) is None
    with pytest.raises(eula.EULAError, match="trust context"):
        store.verify_historical(result.acceptance_id, other_release)

    # A coherent local digest rewrite cannot turn a modified signature into a
    # verified signature. The structure and its submitted-record digest still agree.
    folder = _record_path(etc_base, result.acceptance_id)
    other_signature = (folder / "PROVIDER.de.md.minisig").read_bytes()
    (folder / "PROVIDER.en.md.minisig").write_bytes(other_signature)
    _update_json(
        folder / "acceptance.json",
        lambda data: data["signature_sha256"].update(en=eula.sha256(other_signature)),
    )
    assert store.read_historical(result.acceptance_id).acceptance_id == result.acceptance_id
    with pytest.raises(eula.EULAError, match="Invalid signature"):
        store.find_applicable(release_case.legal, ORGANIZATION)
    assert _audit(etc_base)[-1]["event"] == "invalid_evidence"
    assert len(release_case.transport.calls) == 4


def test_unavailable_minisign_does_not_mark_the_acceptance_invalid(
    store, release_case, etc_base, monkeypatch
):
    result = store.persist(_manual(release_case), COMMIT)
    events = _audit(etc_base)

    def missing_dependency(*args, **kwargs):
        raise eula.EULAError("Missing verification dependency")

    monkeypatch.setattr(eula, "_run", missing_dependency)
    with pytest.raises(eula.EULAError, match="Missing verification dependency"):
        store.find_applicable(release_case.legal, ORGANIZATION)
    assert store.read_historical(result.acceptance_id).acceptance_id == result.acceptance_id
    assert _audit(etc_base) == events
