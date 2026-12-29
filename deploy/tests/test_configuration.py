# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Focused Installer A tests; no deployment, credentials or production DB access."""

import importlib.util
import os
import runpy
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "installer_configuration", ROOT / "deploy/lib/configuration.py"
)
if spec is None or spec.loader is None:
    raise RuntimeError("Cannot load installer configuration module")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
bash_path = shutil.which("bash") if os.name != "nt" else "C:/Program Files/Git/bin/bash.exe"
if bash_path is None or not Path(bash_path).is_file():
    raise RuntimeError("Installer configuration tests require Bash")
BASH: str = bash_path


@pytest.fixture
def install():
    return {
        "FIREDASH_INSTALL_SCHEMA_VERSION": "1",
        "FIREDASH_BASE_URL": "https://firedash.test",
        "FIREDASH_TLS_CERT_PATH": "/protected/cert.pem",
        "FIREDASH_TLS_KEY_PATH": "/protected/key.pem",
        "FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY": "http://proxy.test:3128",
        "FIREDASH_REQUESTED_REF": "main",
        "FIREDASH_LAST_SUCCESSFUL_SHA": "a" * 40,
    }


@pytest.fixture
def legacy(install):
    replacements = {
        "$runtime_password": "a" * 64,
        "$secret_key": "test-django-secret",
        "$host": "firedash.test",
        "https://$host": "https://firedash.test",
        "$outbound_mail_https_proxy": install["FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY"],
        "$ingest_upload_bytes": "268435456",
        "$pdf_package_documents": "250",
        "$signing_key_version": "signing-previous",
        "$application_secret_kek_version": "app-2",
        "$report_key_version": "report-2",
    }
    return {k: replacements.get(v, v) for k, v in c.BASELINE.items()}


def write(path, values):
    path.write_text(
        "".join(f"{k}={v}\n" for k, v in values.items()), encoding="ascii", newline="\n"
    )


def test_fresh_is_minimal_and_matches_previous_effective_defaults(monkeypatch):
    for key in c.BASELINE:
        monkeypatch.delenv(key, raising=False)
    runtime = c.prepare({}, {}, {}, host="firedash.test", password="fixture", secret="fixture")
    assert set(runtime) == c.MANAGED
    configured = runpy.run_path(str(ROOT / "config/settings/base.py"))
    for key, value in c.BASELINE.items():
        if key in c.MANAGED or key == "MAX_HYDRANT_IMPORT_FEATURES":
            continue
        if value.startswith("$"):
            value = str(c.OVERRIDES[key][2])
        aliases = {
            "DJANGO_STATIC_ROOT": "STATIC_ROOT",
            "ADMIN_SESSION_MAX_AGE_SECONDS": "SESSION_COOKIE_AGE",
        }
        actual = configured[aliases.get(key, key)]
        assert (actual.as_posix() if isinstance(actual, Path) else str(actual)) == value
    assert configured["MAX_HYDRANT_GEOJSON_FEATURES"] == 50000
    assert configured["PUBLICATION_ARTIFACT_MAX_BYTES"] == 629145600
    assert configured["PUBLICATION_BUILD_SUMMARY_MAX_ITEMS"] == 50000
    assert not configured["PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED"]


def test_schema1_preserves_secrets_and_every_selector_idempotently(legacy, install):
    legacy["PUBLICATION_KEK_VERSION"] = "kek-previous"
    runtime = c.prepare(legacy, install, {})
    assert runtime["FEEDBACK_ACTIVE_KEY"] == "feedback-1"
    for key in (c.SELECTORS - {"FEEDBACK_ACTIVE_KEY"}) | {
        "POSTGRES_PASSWORD",
        "DJANGO_SECRET_KEY",
        "OUTBOUND_MAIL_HTTPS_PROXY",
    }:
        assert runtime[key] == legacy[key]
    assert set(runtime) == c.MANAGED
    assert c.prepare(runtime, install, {}) == runtime
    assert install["FIREDASH_LAST_SUCCESSFUL_SHA"] == "a" * 40


@pytest.mark.parametrize(
    "key",
    list(c.BASELINE)
    + ["UNKNOWN_LEGACY_SETTING", "MAX_PDF_PACKAGE_BYTES", "MAX_PDF_PACKAGE_MEMBERS"],
)
def test_unclassified_changes_fail_closed_without_values(legacy, install, key):
    if key in c.SELECTORS | {"POSTGRES_PASSWORD", "DJANGO_SECRET_KEY"}:
        return  # Protected dynamic values are deliberately preserved, not baseline-compared.
    legacy[key] = "undisclosed-value"
    with pytest.raises(c.ConfigurationError) as error:
        c.prepare(legacy, install, {})
    assert key in str(error.value)
    assert "undisclosed-value" not in str(error.value)


@pytest.mark.parametrize(
    "text,key",
    [
        (
            "REPORT_TRANSFER_MAX_REPORTS=1\nREPORT_TRANSFER_MAX_REPORTS=2",
            "REPORT_TRANSFER_MAX_REPORTS",
        ),
        ("DJANGO_SECRET_KEY=undisclosed", "DJANGO_SECRET_KEY"),
        (
            "PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=True",
            "PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED",
        ),
        ("MAX_PDF_PACKAGE_DOCUMENTS=$(touch secret)", "MAX_PDF_PACKAGE_DOCUMENTS"),
        ("MAX_PDF_PACKAGE_DOCUMENTS=`whoami`", "MAX_PDF_PACKAGE_DOCUMENTS"),
        ("MAX_PDF_PACKAGE_DOCUMENTS=2;id", "MAX_PDF_PACKAGE_DOCUMENTS"),
        ("MAX_PDF_PACKAGE_DOCUMENTS='2'", "MAX_PDF_PACKAGE_DOCUMENTS"),
        ("export MAX_PDF_PACKAGE_DOCUMENTS=2", "line 1"),
        ("MAX_PDF_PACKAGE_DOCUMENTS", "line 1"),
        ("REPORT_TRANSFER_MAX_REPORTS=101", "REPORT_TRANSFER_MAX_REPORTS"),
        ("REPORT_TRANSFER_MAX_REPORTS=0", "REPORT_TRANSFER_MAX_REPORTS"),
        ("REPORT_TRANSFER_MAX_REPORTS=2.5", "REPORT_TRANSFER_MAX_REPORTS"),
        ("REPORT_TRANSFER_SPOOL_MAX_BYTES=0", "REPORT_TRANSFER_SPOOL_MAX_BYTES"),
        ("REPORT_TRANSFER_SPOOL_MAX_BYTES=5GiB", "REPORT_TRANSFER_SPOOL_MAX_BYTES"),
        ("REPORT_TRANSFER_SPOOL_MAX_BYTES=1.5", "REPORT_TRANSFER_SPOOL_MAX_BYTES"),
        ("REPORT_TRANSFER_MIN_FREE_BYTES=-1", "REPORT_TRANSFER_MIN_FREE_BYTES"),
        ("REPORT_TRANSFER_MIN_FREE_BYTES=NaN", "REPORT_TRANSFER_MIN_FREE_BYTES"),
        ("OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS=NaN", "OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS"),
        ("OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS=0", "OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS"),
        ("MAX_INGEST_UPLOAD_BYTES=1", "FILE_LIBRARY_MAX_FILE_BYTES"),
        ("FILE_LIBRARY_MAX_FILE_BYTES=104857601", "FILE_LIBRARY_MAX_FILE_BYTES"),
        (
            "OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS=16",
            "OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS",
        ),
    ],
)
def test_bad_overrides_are_sanitized(text, key):
    with pytest.raises(c.ConfigurationError) as error:
        c.validate_overrides(c.parse(text))
    assert key in str(error.value)
    assert "undisclosed" not in str(error.value)


def test_approved_customization_and_override_removal(legacy, install):
    legacy["MAX_PDF_PACKAGE_DOCUMENTS"] = "200"
    with pytest.raises(c.ConfigurationError, match="MAX_PDF_PACKAGE_DOCUMENTS"):
        c.prepare(legacy, install, {})
    runtime = c.prepare(legacy, install, {"MAX_PDF_PACKAGE_DOCUMENTS": "200"})
    assert runtime["MAX_PDF_PACKAGE_DOCUMENTS"] == "200"
    assert "MAX_PDF_PACKAGE_DOCUMENTS" not in c.prepare(runtime, install, {})
    c.validate_overrides(
        {"REPORT_TRANSFER_MAX_REPORTS": "100", "OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS": "0.5"}
    )


def test_spool_capacity_overrides_converge_and_can_be_removed(legacy, install):
    overrides = {
        "REPORT_TRANSFER_SPOOL_MAX_BYTES": "1073741824",
        "REPORT_TRANSFER_MIN_FREE_BYTES": "0",
    }
    runtime = c.prepare(legacy, install, overrides)
    assert all(runtime[key] == value for key, value in overrides.items())
    assert c.prepare(runtime, install, overrides) == runtime
    removed = c.prepare(runtime, install, {})
    assert not overrides.keys() & removed.keys()


def test_interrupted_configuration_promotion_recovers(tmp_path, legacy, install):
    write(tmp_path / "install.conf", install)
    updated = dict(
        install, FIREDASH_INSTALL_SCHEMA_VERSION="2", FIREDASH_BASE_URL="https://new.test"
    )
    write(tmp_path / "install.conf.pending", updated)
    assert c.choose_install(tmp_path, legacy, {})[0].name == "install.conf"
    runtime = c.prepare(legacy, install, {}, host="new.test")
    selected, recovered = c.choose_install(tmp_path, runtime, {})
    assert selected.name == "install.conf.pending"
    assert recovered["FIREDASH_LAST_SUCCESSFUL_SHA"] == install["FIREDASH_LAST_SUCCESSFUL_SHA"]
    assert c.prepare(runtime, recovered, {}) == runtime


def test_installer_refuses_an_established_hostname_change(tmp_path, legacy, install, monkeypatch):
    write(tmp_path / "install.conf", install)
    write(tmp_path / "fire-backend.env", legacy)
    monkeypatch.setattr(c, "validate_files", lambda directory: None)
    monkeypatch.setattr(sys, "argv", ["configuration.py", "prepare"])
    monkeypatch.setenv("FIREDASH_ETC", tmp_path.as_posix())
    monkeypatch.setenv("FIREDASH_BASE_URL", "https://new.test")
    with pytest.raises(c.ConfigurationError, match="require firedash-migrate-domain"):
        c.main()
    assert c.read(tmp_path / "install.conf") == install


@pytest.mark.parametrize(
    "mode,uid,gid,kind",
    [
        (0o644, 0, 0, stat.S_IFREG),
        (0o640, 1, 0, stat.S_IFREG),
        (0o640, 0, 1, stat.S_IFREG),
        (0o640, 0, 0, stat.S_IFLNK),
        (0o640, 0, 0, stat.S_IFDIR),
    ],
)
def test_invalid_file_metadata_fails_before_read(monkeypatch, mode, uid, gid, kind):
    monkeypatch.setitem(
        sys.modules, "grp", SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=2))
    )

    class ProtectedPath:
        name = "install.conf"

        def __truediv__(self, name):
            return self

        def is_symlink(self):
            return False

        def exists(self):
            return True

        def stat(self):
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0)

        def lstat(self):
            return SimpleNamespace(st_mode=kind | mode, st_uid=uid, st_gid=gid)

    with pytest.raises(c.ConfigurationError, match="install.conf"):
        c.validate_files(ProtectedPath())


@pytest.fixture
def credential_tree(monkeypatch):
    """Metadata-only filesystem model: no credential contents or host ownership."""
    monkeypatch.setitem(sys.modules, "grp", SimpleNamespace())
    metadata = {
        "": (stat.S_IFDIR | 0o750, 0, 0),
        "credentials": (stat.S_IFDIR | 0o700, 0, 0),
        "credentials/publication-signing-key": (stat.S_IFREG | 0o600, 0, 0),
    }

    class MetadataPath:
        def __init__(self, path=""):
            self.path = path
            self.name = path.rsplit("/", 1)[-1]

        def __truediv__(self, name):
            return MetadataPath(f"{self.path}/{name}".lstrip("/"))

        def exists(self):
            return self.path in metadata

        def is_symlink(self):
            return self.exists() and stat.S_ISLNK(self.lstat().st_mode)

        def lstat(self):
            mode, uid, gid = metadata[self.path]
            return SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid)

        stat = lstat

        def iterdir(self):
            prefix = self.path + "/"
            return (
                MetadataPath(path)
                for path in metadata
                if path.startswith(prefix) and "/" not in path[len(prefix) :]
            )

    return MetadataPath(), metadata


STAGING = "credentials/publication-signing-key-staging"


def add_staged_version(metadata, version="2"):
    metadata[STAGING] = (stat.S_IFDIR | 0o700, 0, 0)
    metadata[f"{STAGING}/{version}"] = (stat.S_IFDIR | 0o700, 0, 0)
    for name in ("private", "public"):
        metadata[f"{STAGING}/{version}/{name}"] = (stat.S_IFREG | 0o600, 0, 0)


def test_existing_credential_files_and_empty_staging_pass(credential_tree):
    directory, metadata = credential_tree
    for name in c.CREDENTIAL_FILES:
        metadata[f"credentials/{name}"] = (stat.S_IFREG | 0o600, 0, 0)
    c.validate_files(directory)
    metadata[STAGING] = (stat.S_IFDIR | 0o700, 0, 0)
    c.validate_files(directory)


@pytest.mark.parametrize("versions", [[], ["2"], ["2", "9" * 64]])
def test_retained_staging_preflight_and_schema1_migration(
    credential_tree, legacy, install, versions
):
    directory, metadata = credential_tree
    for version in versions:
        add_staged_version(metadata, version)
    c.validate_files(directory)
    legacy["PUBLICATION_SIGNING_KEY_VERSION"] = "2"
    runtime = c.prepare(legacy, install, {})
    assert runtime["PUBLICATION_SIGNING_KEY_VERSION"] == "2"
    assert c.prepare(runtime, install, {}) == runtime


@pytest.mark.parametrize(
    "version", ["0", "01", "-1", "1.0", "signing-2", "9" * 65, ".prepare.abcdef"]
)
def test_unrecognized_staging_versions_fail(credential_tree, version):
    directory, metadata = credential_tree
    add_staged_version(metadata, version)
    with pytest.raises(c.ConfigurationError, match="credentials") as error:
        c.validate_files(directory)
    assert version not in str(error.value)


@pytest.mark.parametrize(
    "path,kind,mode",
    [
        ("credentials/unexpected", stat.S_IFDIR, 0o700),
        ("credentials/unexpected-file", stat.S_IFREG, 0o600),
        (f"{STAGING}/unexpected-file", stat.S_IFREG, 0o600),
        (f"{STAGING}/2/unexpected", stat.S_IFREG, 0o600),
        (f"{STAGING}/2/nested", stat.S_IFDIR, 0o700),
    ],
)
def test_unrecognized_credential_structures_fail(credential_tree, path, kind, mode):
    directory, metadata = credential_tree
    add_staged_version(metadata)
    metadata[path] = (kind | mode, 0, 0)
    with pytest.raises(c.ConfigurationError, match="credentials"):
        c.validate_files(directory)


@pytest.mark.parametrize("name", ["private", "public"])
def test_incomplete_staging_fails(credential_tree, name):
    directory, metadata = credential_tree
    add_staged_version(metadata)
    del metadata[f"{STAGING}/2/{name}"]
    with pytest.raises(c.ConfigurationError, match="credentials"):
        c.validate_files(directory)


@pytest.mark.parametrize(
    "path",
    [
        "credentials",
        "credentials/publication-signing-key",
        STAGING,
        f"{STAGING}/2",
        f"{STAGING}/2/private",
        f"{STAGING}/2/public",
    ],
)
@pytest.mark.parametrize(
    "defect", ["symlink", "type", "owner", "group", "permissions", "special-bits"]
)
def test_credential_metadata_rejected_before_configuration_read(
    credential_tree, monkeypatch, path, defect
):
    directory, metadata = credential_tree
    add_staged_version(metadata)
    mode, uid, gid = metadata[path]
    if defect == "symlink":
        mode = stat.S_IFLNK | stat.S_IMODE(mode)
    elif defect == "type":
        mode = (stat.S_IFREG if stat.S_ISDIR(mode) else stat.S_IFDIR) | stat.S_IMODE(mode)
    elif defect == "owner":
        uid = 1
    elif defect == "group":
        gid = 1
    elif defect == "permissions":
        mode |= 0o040
    else:
        mode |= stat.S_ISUID
    metadata[path] = (mode, uid, gid)
    monkeypatch.setattr(c, "Path", lambda _: directory)
    monkeypatch.setattr(
        c, "read", lambda _: pytest.fail("configuration read before metadata validation")
    )
    with pytest.raises(c.ConfigurationError, match="credentials"):
        c.main()


def bash(script, *args):
    return subprocess.run([BASH, script, *args], cwd=ROOT, capture_output=True, text=True)


@pytest.mark.parametrize("stage", ["deploy/install.sh", "deploy/install-local.sh"])
def test_output_flags_conflict_before_deployment(stage):
    result = bash(stage, "--verbose", "--quiet")
    # stage 1 needs root only after option parsing; both reject before host mutation.
    assert result.returncode != 0
    assert "mutually exclusive" in result.stderr


@pytest.mark.parametrize(
    "mode,progress,diagnostic",
    [("default", True, False), ("verbose", True, True), ("quiet", False, False)],
)
def test_output_modes_sanitize_children(mode, progress, diagnostic):
    script = f"""source deploy/lib/common.sh
export FIREDASH_OUTPUT_MODE={mode}
log progress
log_verbose diagnostic
log_warn warning
FIREDASH_PHASE=activate
run_step bash -c '
id=12345678-1234-1234-1234-123456789abc
echo "RuntimeError: Review administrator $id: conflicting current authorities"
echo "RuntimeError: Review administrator $id: conflicting current authorities undisclosed-secret"
echo "RuntimeError: Review administrator $id: undisclosed-secret"
echo "RuntimeError: $id: active revoked-only account"
echo undisclosed-secret
echo undisclosed-secret >&2
echo "firedash error: safe-failure" >&2
exit 7'
rc=$?
log_complete "completed"
exit "$rc"
"""
    result = subprocess.run([BASH, "-c", script], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 7
    assert ("progress" in result.stdout) == progress
    assert ("diagnostic" in result.stdout) == diagnostic
    assert "warning" in result.stderr and "safe-failure" in result.stderr
    assert "undisclosed-secret" not in result.stdout + result.stderr
    assert (
        result.stderr.count("12345678-1234-1234-1234-123456789abc: conflicting current authorities")
        == 1
    )
    assert "12345678-1234-1234-1234-123456789abc: active revoked-only account" in result.stderr
    assert "RuntimeError" not in result.stderr
    assert "completed" in result.stdout


@pytest.fixture
def installer_harness(tmp_path, legacy, install):
    """Run the real orchestrator with host/service boundaries replaced in a private tree."""
    checkout = tmp_path / "checkout"
    deploy = checkout / "deploy"
    lib = deploy / "lib"
    lib.mkdir(parents=True)
    etc = tmp_path / "etc"
    etc.mkdir()
    write(etc / "install.conf", install)
    write(etc / "fire-backend.env", legacy)
    (tmp_path / "cert").touch()
    (tmp_path / "key").touch()
    install = dict(
        install,
        FIREDASH_TLS_CERT_PATH=(tmp_path / "cert").as_posix(),
        FIREDASH_TLS_KEY_PATH=(tmp_path / "key").as_posix(),
    )
    write(etc / "install.conf", install)
    orchestrator = (ROOT / "deploy/install-local.sh").read_text()
    orchestrator = orchestrator.replace("/usr/bin/python3 -I ", "python3 -I ")
    orchestrator = orchestrator.replace(
        "/run/lock/firedash-install.lock", (tmp_path / "lock").as_posix()
    )
    orchestrator = orchestrator.replace(
        "install -d -m 0750 -o root -g fire_backend /etc/fire-backend", ":"
    )
    helper_target = tmp_path / "installed-helpers"
    helper_target.mkdir()
    orchestrator = orchestrator.replace(
        "install -d -m 0755 -o root -g root /usr/local/lib/fire-backend",
        ":",
    ).replace("/usr/local/lib/fire-backend/", helper_target.as_posix() + "/")
    orchestrator = orchestrator.replace(
        "/usr/local/bin/firedash-migrate-domain", str(helper_target / "firedash-migrate-domain")
    )
    owner = f"{os.getuid()}:{os.getgid()}"
    orchestrator = (
        orchestrator.replace("/usr/local/sbin/firedash", str(helper_target / "firedash"))
        .replace("in /usr/local /usr/local/sbin;", f'in "{helper_target}";')
        .replace("^0:0:7", f"^{owner}:7")
        .replace("== 0:0:755:1", f"== {owner}:755:1")
    )
    shutil.copyfile(ROOT / "deploy/lib/admin_cli.py", lib / "admin_cli.py")
    sshd = etc / "sshd"
    sshd.write_text("#!/bin/sh\nexit 1\n", newline="\n")
    sshd.chmod(0o755)
    ssh_check = "check_ssh_security /etc/default/ssh /usr/sbin/sshd"
    assert ssh_check in orchestrator
    orchestrator = orchestrator.replace(
        ssh_check,
        'check_ssh_security "$FIREDASH_ETC/ssh-defaults" "$FIREDASH_ETC/sshd"',
    )
    for filename in (
        "tls.py",
        "dns_auth.py",
        "tls_debian.py",
        "tls_backup.py",
        "domain_migration.py",
        "configuration.py",
        "legacy-schema-1.json",
        "ssh-security.sh",
    ):
        shutil.copyfile(ROOT / "deploy/lib" / filename, lib / filename)
    shutil.copyfile(ROOT / "deploy/firedash-migrate-domain", deploy / "firedash-migrate-domain")
    (deploy / "install-local.sh").write_text(orchestrator, newline="\n")
    (lib / "release_maintenance.py").write_text("""
from pathlib import Path
def after_success(sha, stage, mode):
    base = Path(__file__).parents[3]
    assert "FIREDASH_LAST_SUCCESSFUL_SHA=" + sha in (base / "etc/install.conf").read_text()
    with (base / "maintenance").open("a") as log:
        print(sha, mode, file=log)
    if (base / "fail-maintenance").exists():
        raise RuntimeError("private diagnostic")
""")
    legal = checkout / "legal"
    legal.mkdir()
    committed = tmp_path / "committed"
    (committed / "legal").mkdir(parents=True)
    for path in (
        "LICENSE",
        "legal/AGPL-ADDITIONAL-TERMS.de.md",
        "legal/AGPL-ADDITIONAL-TERMS.en.md",
        "legal/SAFETY-NOTICE.de.md",
        "legal/SAFETY-NOTICE.en.md",
    ):
        content = subprocess.check_output(
            ["git", "-c", f"safe.directory={ROOT.as_posix()}", "cat-file", "blob", f"HEAD:{path}"],
            cwd=ROOT,
        )
        (checkout / path).write_bytes(content)
        (committed / path).write_bytes(content)
    for filename in (
        "provider-manifest.json",
        "provider-signing.pub",
        "EULA.public.de.md",
        "EULA.public.en.md",
    ):
        (legal / filename).write_text(f"Synthetic {filename}\n")
    common = (
        (ROOT / "deploy/lib/common.sh").read_text()
        + """
require_root() { :; }
is_debian_13() { :; }; is_amd64() { :; }; is_systemd() { :; }
chown() { [[ $1 == root:root ]]; }
flock() { :; }
systemctl() { printf '%s\n' "$*" >> "$FIREDASH_ETC/systemctl-calls"; }
timeout() {
    if [[ $* == *'systemctl --system show --all ssh.service '* ]]; then
        printf '%s\n' 'FragmentPath=/fixture/custom-ssh.service'
    else
        command timeout "$@"
    fi
}
curl() {
    case "${@: -1}" in
        */health/live|*/health/ready) printf '%s\n' '{"status": "ok"}' ;;
    esac
}
git() {
    [[ $1 == -C && $2 == "$FIREDASH_REPO_ROOT" ]] || return 1
    shift 2
    case "$1 $2" in
        'rev-parse --verify') printf '%s\\n' "${TEST_ACTUAL_SHA:-$FIREDASH_RESOLVED_SHA}" ;;
        'rev-parse --show-toplevel') printf '%s\\n' "$FIREDASH_REPO_ROOT" ;;
        'diff --quiet'|'ls-files --others') return 0 ;;
        'cat-file blob')
            local path=${3#HEAD:}
            if [[ -f $TEST_COMMITTED/$path ]]; then
                cat -- "$TEST_COMMITTED/$path"
            else
                printf 'Synthetic %s\\n' "${path#legal/}"
            fi ;;
        *) return 1 ;;
    esac
}
python3() { python "$TEST_CONFIG_DRIVER" "$@"; }
export -f python3
"""
    )
    (lib / "common.sh").write_text(common, newline="\n")
    (lib / "state.sh").write_text("classify_state() { echo ESTABLISHED; }\n")
    stubs = {
        "nginx": "install_nginx() { :; }; validate_tls() { :; }",
        "postgresql": "postgres_bootstrap() { :; }",
        "systemd": (
            (ROOT / "deploy/lib/systemd.sh").read_text()
            + 'quiesce() { :; }; activate_socket() { touch "$FIREDASH_ETC/socket-started"; }; '
            "activate_timers() { :; }"
        ),
        "admin": "display_admin_setup_url() { :; }",
        "secrets": """validate_outbound_mail_https_proxy() { :; }
validate_premaintenance_secrets() { :; }
effective_outbound_mail_https_proxy() { printf '%s' "${FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY:-}"; }""",
    }
    for name, body in stubs.items():
        (lib / f"{name}.sh").write_text(body + "\n", newline="\n")
    for name in ("bootstrap-lxc", "deploy-release", "verify-deployment"):
        child = deploy / f"{name}.sh"
        child.write_text("#!/usr/bin/env bash\nexit 0\n", newline="\n")
        child.chmod(0o755)
    (deploy / "deploy-release.sh").write_text(
        "#!/usr/bin/env bash\n"
        'if [[ $1 == activate ]]; then touch "$FIREDASH_ETC/release-activated"; fi\n',
        newline="\n",
    )
    child = deploy / "initialize-firedash.sh"
    child.write_text(
        """#!/usr/bin/env bash
if [[ $1 == secrets ]]; then
    python3 ignored render > "$FIREDASH_ETC/candidate"
    rc=$?
    (( rc == 0 )) || exit "$rc"
    mv "$FIREDASH_ETC/candidate" "$FIREDASH_ETC/fire-backend.env"
fi
""",
        newline="\n",
    )
    child.chmod(0o755)
    driver = tmp_path / "driver.py"
    driver.write_text("""import importlib.util
import os
import sys
from pathlib import Path
if sys.argv[1] == "-I":
    assert sys.argv[1:5] == ["-I", "-B", "-S", "-c"]
    root, *args = sys.argv[6:]
    sys.path.insert(0, os.environ["TEST_SOURCE_ROOT"])
    from deploy.lib import eula_installer as installer
    installer.__file__ = str(Path(root) / "deploy/lib/eula_installer.py")
    installer._ensure_minisign = lambda: None
    from deploy.lib import eula_evidence_fs
    eula_evidence_fs._store_owner = lambda: eula_evidence_fs._Owner(
        os.geteuid(), os.getegid(), frozenset({0, os.geteuid()})
    )
    if args[0] == "prepare-safety":
        from contextlib import nullcontext
        class AcknowledgingTerminal:
            def show(self, text):
                print(text)
            def show_document(self, content):
                self.show(content.decode("utf-8"))
            def ask(self, prompt):
                if "ACKNOWLEDGE" in prompt:
                    return "ACKNOWLEDGE"
                return "en"
        def unexpected(*args):
            raise RuntimeError("Safety preparation unexpectedly requested provider verification")
        installer.production_terminal = lambda: nullcontext(AcknowledgingTerminal())
        installer._ensure_minisign = unexpected
    if os.environ.get("TEST_STATUS_PUBLICATION_FAILURE") == "1":
        from deploy.lib.eula_status import InfrastructureProjection, OperatingModel
        def preflight(*_args, prepare_safety=False):
            return InfrastructureProjection(OperatingModel.SELF_HOSTED)
        def publish(_projection):
            etc = Path(os.environ["FIREDASH_ETC"])
            assert (etc / "release-activated").is_file()
            assert not (etc / "socket-started").exists()
            (etc / "status-publication-attempted").touch()
            raise OSError("synthetic projection publication failure")
        installer.preflight = preflight
        installer.publish_projection = publish
    if args[0] == "preview":
        def preview(request, legal_dir):
            Path(request.preview_directory).mkdir()
        installer.run_legal_mode = preview
    sys.exit(installer.main(args))
spec = importlib.util.spec_from_file_location(
    "configuration", os.environ["TEST_CONFIGURATION_MODULE"]
)
if spec is None or spec.loader is None:
    raise RuntimeError("Cannot load installer configuration module")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
c.validate_files = lambda directory: None  # OS metadata separately tested.
if sys.argv[1].endswith("tls.py"):
    if sys.argv[-1] == "prepare" and os.environ.get("FIREDASH_TLS_MODE") != "manual":
        from pathlib import Path
        (Path(os.environ["FIREDASH_ETC"]) / "tls-prepared").touch()
    sys.exit(0)  # TLS lifecycle exercised separately with real synthetic certificates.
if sys.argv[1].endswith("tls_backup.py"):
    from pathlib import Path
    command = sys.argv[-1]
    with (Path(os.environ["FIREDASH_ETC"]) / "backup-calls").open("a") as log:
        log.write(command + "\\n")
    calls = (Path(os.environ["FIREDASH_ETC"]) / "backup-calls").read_text().splitlines()
    count = calls.count(command)
    fail = os.environ.get("TEST_BACKUP_FAILURE")
    sys.exit(8 if fail in {command, command + ":" + str(count)} else 0)
sys.argv = sys.argv[1:]
if sys.argv[-1] == "render":
    os.environ.setdefault("FIREDASH_RUNTIME_PASSWORD", "synthetic-fixture-password")
    os.environ.setdefault("FIREDASH_DJANGO_SECRET", "synthetic-fixture-secret")
c.main()
""")
    env = dict(
        os.environ,
        FIREDASH_ETC=etc.as_posix(),
        TEST_COMMITTED=committed.as_posix(),
        TEST_CONFIG_DRIVER=driver.as_posix(),
        TEST_CONFIGURATION_MODULE=(ROOT / "deploy/lib/configuration.py").as_posix(),
        TEST_SOURCE_ROOT=ROOT.as_posix(),
        FIREDASH_REPO_ROOT=checkout.as_posix(),
        FIREDASH_RESOLVED_SHA="b" * 40,
        FIREDASH_REQUESTED_REF="main",
        MSYS2_ENV_CONV_EXCL=(
            "FIREDASH_TLS_CERTBOT_PATH;FIREDASH_TLS_CERT_PATH;"
            "FIREDASH_TLS_KEY_PATH;FIREDASH_TLS_DNS_CREDENTIALS"
        ),
    )

    def run(mode="default", sha="b" * 40, extra_args=(), backup_failure="", actual_sha=""):
        env["FIREDASH_RESOLVED_SHA"] = sha
        env["TEST_ACTUAL_SHA"] = actual_sha
        env["TEST_BACKUP_FAILURE"] = backup_failure
        env["TEST_STATUS_PUBLICATION_FAILURE"] = os.environ.get(
            "TEST_STATUS_PUBLICATION_FAILURE", ""
        )
        args = [] if mode == "default" else [f"--{mode}"]
        return subprocess.run(
            [BASH, (deploy / "install-local.sh").as_posix(), *args, *extra_args],
            env=env,
            capture_output=True,
            text=True,
            start_new_session=True,
        )

    return run, etc, deploy


def test_orchestrator_completion_same_sha_convergence_and_failed_history(installer_harness):
    run, etc, deploy = installer_harness
    result = run("quiet")
    assert result.returncode == 0, result.stderr
    assert "Resolved SHA: " + "b" * 40 in result.stdout
    assert "successfully deployed SHA: " + "b" * 40 in result.stdout
    assert "Unable to verify post-quantum SSH key exchange enforcement" in result.stderr
    assert "phase:" not in result.stdout
    assert (etc.parent / "maintenance").read_text().splitlines() == ["b" * 40 + " quiet"]
    assert c.read(etc / "install.conf")["FIREDASH_LAST_SUCCESSFUL_SHA"] == "b" * 40
    assert c.read(etc / "overrides.env") == {}
    cli = etc.parent / "installed-helpers/firedash"
    assert cli.stat().st_mode & 0o7777 == 0o755
    assert cli.read_bytes() == (deploy / "lib/admin_cli.py").read_bytes()
    cli.write_text(cli.read_text() + "# old version\n")
    previous = cli.stat()
    runtime = (etc / "fire-backend.env").read_bytes()
    (etc / "overrides.env").write_text("REPORT_TRANSFER_MAX_REPORTS=100\n")
    result = run("quiet")
    assert result.returncode == 0, result.stderr
    assert not os.path.samestat(previous, cli.stat())
    assert cli.read_bytes() == (deploy / "lib/admin_cli.py").read_bytes()
    assert "No newer release available" in result.stdout
    assert c.read(etc / "fire-backend.env")["REPORT_TRANSFER_MAX_REPORTS"] == "100"
    (etc / "overrides.env").write_text("")
    result = run("verbose")
    assert result.returncode == 0, result.stderr
    assert (etc / "fire-backend.env").read_bytes() == runtime
    assert "configuration validated" in result.stdout
    trace = etc.parent / "maintenance"
    assert trace.read_text().splitlines() == [
        "b" * 40 + " " + mode for mode in ("quiet", "quiet", "verbose")
    ]
    (deploy / "verify-deployment.sh").write_text("#!/usr/bin/env bash\nexit 9\n", newline="\n")
    before_failure = cli.stat()
    result = run("quiet", sha="c" * 40)
    assert os.path.samestat(before_failure, cli.stat())
    assert result.returncode != 0
    assert "maintenance/quiesce had begun" in result.stderr
    assert "Rerun this installer to converge" in result.stderr
    assert len(trace.read_text().splitlines()) == 3
    assert c.read(etc / "install.conf")["FIREDASH_LAST_SUCCESSFUL_SHA"] == "b" * 40
    assert c.successful_releases(c.read(etc / "install.conf")) == ["b" * 40, "a" * 40]
    for secret in ("test-django-secret", "signing-previous", "http://proxy.test:3128"):
        assert secret not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "ref,mode,missing,marker",
    [
        (None, "quiet", "", "/var/lib/fire-backend"),
        ("d" * 40, "verbose", "", "/etc/tmpfiles.d/fire-backend.conf"),
        (None, "default", "", ""),
        ("main", "quiet", "", ""),
        (None, "default", "python3", ""),
        (None, "quiet", "curl", "/run/lock/firedash-install.lock"),
        ("main", "quiet", "curl", ""),
        ("d" * 40, "verbose", "git", "/srv/firedash"),
        (None, "quiet", "curl", "/etc/fire-backend"),
        ("main", "default", "python3", "/var/lib/fire-backend"),
        (None, "default", "ca-certificates", "/etc/tmpfiles.d/fire-backend.conf"),
        (None, "quiet", "git", "/etc/systemd/system/nginx.service.d/90-firedash-recovery.conf"),
    ],
)
def test_bootstrap_resolves_main_or_exact_sha_and_passes_output_mode(
    tmp_path, ref, mode, missing, marker
):
    bootstrap = (ROOT / "deploy/install.sh").read_text()
    start = bootstrap.index("[[ ${EUID:")
    end = bootstrap.index("# Ensure minimal fetch prerequisites", start)
    # OS/root checks are a boundary; actual argument parsing and Git resolution run.
    bootstrap = bootstrap[:start] + bootstrap[end:]
    for prefix in ("/run/lock/", "/etc/", "/srv/", "/var/lib/"):
        bootstrap = bootstrap.replace(prefix, str(tmp_path) + prefix)
    (tmp_path / "run/lock").mkdir(parents=True)
    busy = marker.endswith(".lock")
    if marker:
        state = tmp_path / marker.lstrip("/")
        state.parent.mkdir(parents=True, exist_ok=True)
        if busy:
            import fcntl

            held = state.open("a")
            fcntl.flock(held, fcntl.LOCK_EX)
        elif marker.endswith(".conf"):
            state.touch()
        else:
            state.mkdir()
    script = tmp_path / "install.sh"
    script.write_text(bootstrap, newline="\n")
    trace = tmp_path / "trace"
    runner = r"""
command() {
    if [[ $1 == -v ]]; then [[ $2 != "$MISSING" ]]; return; fi
    builtin command "$@"
}
apt-get() { printf '%s\n' "$*" >> "$APT_TRACE"; }
dpkg-query() { [[ $MISSING != ca-certificates ]] || return 1; echo 'install ok installed'; }
git() {
    printf '%s\n' "$*" >> "$TEST_GIT_TRACE"
    if [[ $* == *rev-parse* ]]; then printf '%s\n' "$TEST_SHA"; return; fi
    if [[ $1 == clone ]]; then checkout=${@: -1};
    elif [[ $1 == init ]]; then checkout=${@: -1};
    else return 0; fi
    mkdir -p "$checkout/deploy"
    cat > "$checkout/deploy/install-local.sh" <<'CHILD'
#!/usr/bin/env bash
printf 'child-mode:%s resolved:%s requested:%s\n' \
    "$FIREDASH_OUTPUT_MODE" "$FIREDASH_RESOLVED_SHA" "$FIREDASH_REQUESTED_REF"
printf 'explicit:%s\n' "$FIREDASH_REF_EXPLICIT"
printf 'arg:<%s>\n' "$@"
CHILD
}
export -f apt-get command dpkg-query git
bash "$TEST_BOOTSTRAP" "$@"
"""
    env = dict(
        os.environ,
        MISSING=missing,
        APT_TRACE=str(tmp_path / "apt"),
        TEST_BOOTSTRAP=script.as_posix(),
        TEST_GIT_TRACE=trace.as_posix(),
        TEST_SHA=ref if ref and len(ref) == 40 else "e" * 40,
        FIREDASH_REF="must-not-change-default-main",
    )
    args = [] if mode == "default" else [f"--{mode}"]
    if ref:
        args += ["--ref", ref]
    preview = str(tmp_path / "bilingual preview")
    args += ["--eula-preview", preview] if ref else ["--eula-agpl-only"]
    result = subprocess.run(
        [BASH, "-c", runner, "test", *args], env=env, capture_output=True, text=True
    )
    apt = tmp_path / "apt"
    if missing and marker:
        assert result.returncode != 0
        if busy:
            held.close()
            assert "installer busy" in result.stderr
        else:
            assert "existing FireDash state" in result.stderr and missing in result.stderr
        assert not apt.exists() and not trace.exists() and "child-mode" not in result.stdout
        return
    if missing:
        assert apt.read_text().splitlines() == [
            "update -qq",
            f"install -qq -y --no-install-recommends {missing}",
        ]
    else:
        assert not apt.exists()
    assert result.returncode == 0, result.stderr
    commands = trace.read_text()
    if ref and len(ref) == 40:
        assert "fetch -q --depth 1 origin " + ref in commands
    else:
        assert "clone -q --depth 1 --branch main" in commands
    assert (
        f"child-mode:{mode} resolved:{env['TEST_SHA']} requested:{ref or 'main'}" in result.stdout
    )
    assert f"explicit:{int(ref is not None)}" in result.stdout
    if ref:
        assert f"arg:<--eula-preview>\narg:<{preview}>" in result.stdout
    else:
        assert "arg:<--eula-agpl-only>" in result.stdout
    if mode == "quiet":
        assert "firedash:" not in result.stdout


@pytest.mark.parametrize(
    "flags",
    [
        ("--eula-preview",),
        ("--eula-agpl-only", "--eula-agpl-only"),
        ("--eula-agpl-only", "--eula-interactive"),
        ("--eula-interactive", "--eula-accept-sha256", "a" * 64),
    ],
)
def test_stage_one_rejects_invalid_legal_flags_before_pending_configuration(
    installer_harness, flags
):
    run, etc, _ = installer_harness
    result = run(extra_args=flags)
    assert result.returncode != 0
    assert "firedash error:" in result.stderr
    assert not (etc / "install.conf.pending").exists()
    assert not (etc / "tls-prepared").exists()


@pytest.mark.parametrize("action", ["preview", "prepare-safety"])
def test_stage_one_legal_command_exits_under_lock_before_configuration(installer_harness, action):
    run, etc, deploy = installer_harness
    common = deploy / "lib/common.sh"
    common.write_text(common.read_text().replace("flock() { :; }", ""), newline="\n")
    driver = etc.parent / "driver.py"
    driver.write_text(
        driver.read_text().replace(
            'if sys.argv[1] == "-I":',
            """if sys.argv[1] != "-I":
    raise RuntimeError("Legal command unexpectedly accessed application configuration")
if sys.argv[1] == "-I":
    import fcntl
    lock = Path(os.environ["FIREDASH_ETC"]).parent / "lock"
    with lock.open() as independent:
        try:
            fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass  # Stage 1 still holds the lock through fd 9.
        else:
            raise RuntimeError("Legal command ran without the installer lock")""",
        ),
        newline="\n",
    )
    destination = etc.parent / "new preview"
    args = (
        ("--eula-preview", str(destination))
        if action == "preview"
        else ("--prepare-safety-acknowledgment",)
    )
    config = (etc / "install.conf").read_bytes()
    runtime = (etc / "fire-backend.env").read_bytes()
    result = run(extra_args=args)
    assert result.returncode == 0, result.stderr
    assert not (etc.parent / "maintenance").exists()
    assert destination.is_dir() == (action == "preview")
    assert (etc / "safety").is_dir() == (action == "prepare-safety")
    assert (etc / "install.conf").read_bytes() == config
    assert (etc / "fire-backend.env").read_bytes() == runtime
    assert not (etc / "install.conf.pending").exists()
    assert not (etc / "eula").exists()
    assert not (etc / "release-activated").exists()
    assert not (etc / "socket-started").exists()
    assert not (etc / "systemctl-calls").exists()


def test_stage_one_binds_release_and_raw_legal_bytes(installer_harness):
    run, etc, deploy = installer_harness
    flags = ("--eula-agpl-only",)
    wrong_head = run(extra_args=flags, actual_sha="0" * 40)
    assert wrong_head.returncode != 0
    assert "does not match the resolved release" in wrong_head.stderr
    for path in (
        "LICENSE",
        "legal/AGPL-ADDITIONAL-TERMS.de.md",
        "legal/AGPL-ADDITIONAL-TERMS.en.md",
        "legal/SAFETY-NOTICE.de.md",
    ):
        document = deploy.parent / path
        committed = document.read_bytes()
        document.write_bytes(committed + b"\r\n")
        wrong_content = run(extra_args=flags)
        assert wrong_content.returncode != 0
        assert "legal inputs do not match" in wrong_content.stderr
        document.write_bytes(committed)
    assert not (etc / "install.conf.pending").exists()


def test_projection_publication_failure_does_not_prevent_socket_start(
    installer_harness, monkeypatch
):
    run, etc, _ = installer_harness
    monkeypatch.setenv("TEST_STATUS_PUBLICATION_FAILURE", "1")
    result = run()
    assert result.returncode == 0, result.stderr
    assert "could not publish infrastructure legal status" in result.stderr
    assert (etc / "status-publication-attempted").is_file()
    assert (etc / "socket-started").is_file()


@pytest.mark.parametrize("failure", ["stage-preparation", "activation"])
def test_stage_one_skips_projection_publication_without_stage_or_activation(
    installer_harness, monkeypatch, failure
):
    run, etc, deploy = installer_harness
    monkeypatch.setenv("TEST_STATUS_PUBLICATION_FAILURE", "1")
    if failure == "stage-preparation":
        with (deploy / "lib/common.sh").open("a") as common:
            common.write('mktemp() { [[ $* == -d ]] && return 1; command mktemp "$@"; }\n')
    else:
        (deploy / "deploy-release.sh").write_text(
            "#!/usr/bin/env bash\n[[ $1 != activate ]]\n", newline="\n"
        )
    result = run()
    if failure == "stage-preparation":
        assert result.returncode == 0, result.stderr
        assert "could not prepare infrastructure legal status staging" in result.stderr
        assert (etc / "socket-started").is_file()
    else:
        assert result.returncode != 0
        assert "failed during phase 'activate'" in result.stderr
        assert not (etc / "socket-started").exists()
    assert not (etc / "status-publication-attempted").exists()


def test_stage_one_fresh_noninteractive_legal_gate_precedes_prompts(installer_harness):
    run, etc, deploy = installer_harness
    (deploy / "lib/state.sh").write_text("classify_state() { echo PRISTINE; }\n")
    result = run("quiet", extra_args=("--acme-agree-tos",))
    assert result.returncode != 0
    assert "--prepare-safety-acknowledgment" in result.stderr
    assert not (etc / "install.conf.pending").exists()
    assert not (etc / "tls-prepared").exists()


@pytest.mark.parametrize(
    "target,entry",
    [
        ("overrides.env", "PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=True\n"),
        ("fire-backend.env", "MANUAL_SECRET=undisclosed\n"),
        ("install.conf", "UNCLASSIFIED_INSTALL_SETTING=undisclosed\n"),
    ],
)
def test_invalid_configuration_stops_before_maintenance_or_replacement(
    installer_harness, target, entry
):
    run, etc, _ = installer_harness
    with (etc / target).open("a", newline="\n") as stream:
        stream.write(entry)
    before = {name: (etc / name).read_bytes() for name in ("install.conf", "fire-backend.env")}
    result = run()
    assert result.returncode != 0
    assert "phase: quiesce" not in result.stdout
    assert "phase: bootstrap" not in result.stdout
    assert not (etc / "install.conf.pending").exists()
    for name, original in before.items():
        assert (etc / name).read_bytes() == original
    assert "undisclosed" not in result.stdout + result.stderr


@pytest.mark.parametrize("unexpected", [False, True])
def test_staging_validation_precedes_installer_maintenance(installer_harness, unexpected):
    run, etc, _ = installer_harness
    staged = etc / STAGING / "2"
    staged.mkdir(parents=True)
    for name in ("private", "public"):
        (staged / name).touch()  # Empty placeholders; validation must not read key bytes.
    if unexpected:
        (staged / "unexpected").touch()
    driver = etc.parent / "driver.py"
    driver.write_text(
        driver.read_text().replace(
            "c.validate_files = lambda directory: None  # OS metadata separately tested.",
            """import stat
from pathlib import Path
from types import SimpleNamespace
# Model Unix ownership/modes only; real validation traverses the disposable tree.
# Unsafe metadata itself is covered by the metadata-only negative tests.
original_stat = Path.stat
def metadata(path, *args, **kwargs):
    info = original_stat(path, follow_symlinks=False)
    mode = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
    group = 0
    if path.name in {"install.conf", "install.conf.pending", "overrides.env", "fire-backend.env"}:
        mode = 0o640
        group = 2 if path.name == "fire-backend.env" else 0
    return SimpleNamespace(st_mode=stat.S_IFMT(info.st_mode) | mode, st_uid=0, st_gid=group)
Path.lstat = metadata
Path.stat = metadata
sys.modules["grp"] = SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=2))
""",
        ),
        newline="\n",
    )
    before = {name: (etc / name).read_bytes() for name in ("install.conf", "fire-backend.env")}
    result = run()
    if unexpected:
        assert result.returncode != 0
        assert "credentials" in result.stderr
        assert "phase: quiesce" not in result.stdout
        assert "phase: bootstrap" not in result.stdout
        assert not (etc / "install.conf.pending").exists()
        for name, original in before.items():
            assert (etc / name).read_bytes() == original
    else:
        assert result.returncode == 0, result.stderr
        assert (
            c.read(etc / "fire-backend.env")["PUBLICATION_SIGNING_KEY_VERSION"]
            == "signing-previous"
        )
    assert (staged / "private").read_bytes() == b""
    assert (staged / "public").read_bytes() == b""


def test_related_overrides_validate_as_a_set_and_can_be_removed(legacy, install):
    overrides = {
        "OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS": "100",
        "OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS": "120",
    }
    runtime = c.prepare(legacy, install, overrides)
    assert c.prepare(runtime, install, overrides) == runtime
    assert "OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS" not in c.prepare(runtime, install, {})


def test_child_function_failure_cannot_be_masked_by_a_later_success():
    result = subprocess.run(
        [
            BASH,
            "-c",
            """source deploy/lib/common.sh
phase() { false; echo should-not-run; }
run_step phase
""",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "should-not-run" not in result.stdout + result.stderr


def test_external_to_managed_mode_change_fails_before_maintenance(installer_harness):
    run, etc, _ = installer_harness
    before = {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}
    result = run(
        extra_args=(
            "--tls-mode",
            "letsencrypt-http01",
            "--acme-email",
            "acme@example.org",
            "--acme-agree-tos",
        )
    )
    assert result.returncode != 0
    assert "separately reviewed transition" in result.stderr
    assert "phase: quiesce" not in result.stdout
    assert before == {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}


def test_tls_failure_precedes_quiesce_and_preserves_history(installer_harness):
    run, etc, _ = installer_harness
    driver = etc.parent / "driver.py"
    driver.write_text(
        driver.read_text().replace("sys.exit(0)  # TLS lifecycle", "sys.exit(6)  # TLS lifecycle")
    )
    before = {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}
    result = run()
    assert result.returncode != 0
    assert "phase: quiesce" not in result.stdout
    assert "maintenance/quiesce had begun" not in result.stderr
    assert before == {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--tls-dns-backend", "certbot-multi"),
        ("--tls-dns-provider", "cloudflare"),
        ("--tls-dns-authenticator", "dns-cloudflare"),
        ("--tls-certbot", "/opt/other/bin/certbot"),
        ("--tls-lineage", "other.example.org"),
        ("--tls-dns-credentials", "/private/changed.ini"),
    ],
)
def test_existing_legacy_dns_binding_changes_fail_before_quiesce(installer_harness, flag, value):
    run, etc, _ = installer_harness
    with (etc / "install.conf").open("a", newline="\n") as stream:
        stream.write("FIREDASH_TLS_MODE=letsencrypt-dns01\nFIREDASH_TLS_ADOPT_DNS01=yes\n")
    before = {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}
    result = run(extra_args=(flag, value))
    assert result.returncode != 0
    assert "separately reviewed transition" in result.stderr
    assert "phase: quiesce" not in result.stdout
    assert before == {p.name: p.read_bytes() for p in etc.iterdir() if p.is_file()}


def test_generic_dns_adoption_cli_persists_only_nonsecret_metadata(installer_harness):
    run, etc, _ = installer_harness
    result = run(
        extra_args=(
            "--tls-mode",
            "letsencrypt-dns01",
            "--tls-adopt-dns01",
            "--tls-dns-backend",
            "certbot-existing",
            "--tls-dns-authenticator",
            "dns-cloudflare",
            "--tls-dns-plugin-approved",
            "--tls-lineage",
            "firedash.test",
        )
    )
    assert result.returncode == 0, result.stderr
    persisted = c.read(etc / "install.conf")
    assert persisted["FIREDASH_TLS_DNS_BACKEND"] == "certbot-existing"
    assert persisted["FIREDASH_TLS_DNS_AUTHENTICATOR"] == "dns-cloudflare"
    assert persisted["FIREDASH_TLS_DNS_PLUGIN_APPROVED"] == "yes"
    assert "FIREDASH_TLS_DNS" not in (etc / "fire-backend.env").read_text()
    before = (etc / "install.conf").read_bytes()
    assert run().returncode == 0
    assert (etc / "install.conf").read_bytes() == before


@pytest.mark.parametrize(
    "changes",
    [
        {"FIREDASH_TLS_DNS_BACKEND": "exec"},
        {"FIREDASH_TLS_DNS_PLUGIN_APPROVED": "no"},
        {"FIREDASH_TLS_DNS_PROVIDER": "cloudflare;exec"},
        {"FIREDASH_TLS_DNS_PROPAGATION_SECONDS": "9999"},
    ],
)
def test_dns_configuration_rejects_invalid_settings(install, changes):
    install.update(
        FIREDASH_TLS_MODE="letsencrypt-dns01",
        FIREDASH_TLS_DNS_BACKEND="certbot-multi",
        FIREDASH_TLS_DNS_PROVIDER="cloudflare",
        FIREDASH_TLS_DNS_PLUGIN_APPROVED="yes",
        FIREDASH_ACME_EMAIL="acme@example.org",
        FIREDASH_ACME_AGREE_TOS="yes",
    )
    install.update(changes)
    with pytest.raises(c.ConfigurationError):
        c.validate_install(install)


ADOPT_NETCUP = (
    "--tls-mode",
    "letsencrypt-dns01",
    "--tls-adopt-dns01",
    "--tls-dns-backend",
    "certbot-existing",
    "--tls-dns-authenticator",
    "dns-netcup",
    "--tls-dns-plugin-approved",
    "--tls-lineage",
    "firedash.test",
)


@pytest.mark.parametrize("failure", ["preflight", "initial", "backup", "backup:2", "verify"])
def test_netcup_adoption_without_backup_gates_converges(installer_harness, failure):
    run, etc, deploy = installer_harness
    with (deploy / "lib/systemd.sh").open("a") as unit_helpers:
        unit_helpers.write(
            'quiesce() { touch "$FIREDASH_ETC/quiesced"; }; '
            "activate_socket() { :; }; activate_timers() { :; }\n"
        )
    result = run(extra_args=ADOPT_NETCUP, backup_failure=failure)
    assert result.returncode == 0, result.stderr
    assert "successfully deployed SHA" in result.stdout
    assert (etc.parent / "maintenance").exists()
    assert (etc.parent / "installed-helpers/firedash").stat().st_mode & 0o7777 == 0o755
    assert not (etc / "backup-calls").exists()
    assert not (etc / "tls-backup.conf").exists()
    assert "enable --now fire-tls-renew.timer" in (etc / "systemctl-calls").read_text()
    persisted = (etc / "install.conf").read_bytes()
    assert run(backup_failure=failure).returncode == 0
    assert (etc / "install.conf").read_bytes() == persisted
    assert c.read(etc / "install.conf")["FIREDASH_TLS_DNS_AUTHENTICATOR"] == "dns-netcup"


def install_lifecycle_verifier(deploy):
    """Use the actual verifier TLS block without unrelated host/database probes."""
    verifier = (ROOT / "deploy/verify-deployment.sh").read_text()
    for helper in ("report-transfer.sh", "verify-report-transfer.sh"):
        shutil.copyfile(ROOT / "deploy/lib" / helper, deploy / "lib" / helper)
    header = verifier.split("# -------- derive context --------")[0]
    lifecycle = verifier.split("# -------- certificate lifecycle")[1].split("# -------- HTTP")[0]
    (deploy / "verify-deployment.sh").write_text(
        header + "\n# certificate lifecycle" + lifecycle + '\nexit "$FAIL"\n', newline="\n"
    )


@pytest.mark.parametrize("configured,failure", [(False, ""), (True, ""), (True, "verify")])
def test_optional_backup_verification_is_advisory(installer_harness, configured, failure):
    run, etc, deploy = installer_harness
    install_lifecycle_verifier(deploy)
    if configured:
        (etc / "tls-backup.conf").touch()
    result = run(extra_args=ADOPT_NETCUP, backup_failure=failure)
    assert result.returncode == 0, result.stderr
    assert "installation complete" in result.stdout
    if configured:
        assert (etc / "backup-calls").read_text().splitlines() == ["verify"]
        if failure:
            assert "optional TLS backup coverage missing" in result.stderr
        else:
            assert "optional TLS backup coverage missing" not in result.stderr
    else:
        assert not (etc / "backup-calls").exists()
        assert "optional encrypted TLS backups are not configured" in result.stderr


def test_certificate_verification_still_fails_with_optional_backup(installer_harness):
    run, etc, deploy = installer_harness
    install_lifecycle_verifier(deploy)
    (etc / "tls-backup.conf").touch()
    driver = etc.parent / "driver.py"
    driver.write_text(
        driver.read_text().replace(
            'if sys.argv[1].endswith("tls.py"):',
            'if sys.argv[1].endswith("tls.py") and sys.argv[-1] == "verify":\n'
            '    sys.exit(6)\nif sys.argv[1].endswith("tls.py"):',
        )
    )
    result = run(extra_args=ADOPT_NETCUP, backup_failure="verify")
    assert result.returncode != 0
    assert "installation complete" not in result.stdout
    assert c.read(etc / "install.conf")["FIREDASH_LAST_SUCCESSFUL_SHA"] == "a" * 40


@pytest.mark.skipif(sys.platform != "linux", reason="native Linux inherited flock descriptors")
def test_native_nested_installer_verifier_lock_flow(installer_harness):
    """Real orchestrator, verifier TLS block and Python CLI; host work is stubbed."""
    run, etc, deploy = installer_harness
    common = deploy / "lib/common.sh"
    common.write_text(common.read_text().replace("flock() { :; }", ""), newline="\n")
    install_lifecycle_verifier(deploy)
    (etc / "tls-backup.conf").touch()
    driver = etc.parent / "driver.py"
    body = driver.read_text()
    start = body.index('if sys.argv[1].endswith("tls_backup.py"):')
    end = body.index("sys.argv = sys.argv[1:]", start)
    replacement = """if sys.argv[1].endswith("tls_backup.py"):
    from pathlib import Path
    sys.path.insert(0, str(Path(sys.argv[1]).parent))
    import tls_backup as b
    import fcntl
    original_fstat = os.fstat
    def root_fstat(fd):
        from types import SimpleNamespace
        actual = original_fstat(fd)
        return SimpleNamespace(st_mode=actual.st_mode, st_uid=0,
                               st_dev=actual.st_dev, st_ino=actual.st_ino)
    b.os.fstat = root_fstat  # CI is unprivileged; inode/descriptor/flock are native.
    b.os.geteuid = lambda: 0
    b.tls.ETC = Path(os.environ["FIREDASH_ETC"])
    b.tls.LOCK = b.tls.ETC.parent / "lock"
    b.installation_file = lambda path: None  # OS metadata has separate native coverage.
    def gate(*args):
        # The actual inherited lock remains held throughout the nested verifier.
        with b.tls.LOCK.open("r") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("concurrent mutation was admitted")
        with (b.tls.ETC / "native-gates").open("a") as log:
            log.write(sys.argv[-1] + "\\n")
    b.preflight = b.backup = b.verify = gate
    sys.argv = sys.argv[1:]
    b.main()
    sys.exit(0)
"""
    driver.write_text(body[:start] + replacement + body[end:])
    result = run(extra_args=ADOPT_NETCUP)
    assert result.returncode == 0, result.stderr
    assert (etc / "native-gates").read_text().splitlines() == ["verify"]
    import fcntl

    with (etc.parent / "lock").open("r") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("tls_mode", ["letsencrypt-http01", "letsencrypt-dns01"])
def test_fresh_managed_tls_without_backup_configuration(installer_harness, tls_mode):
    run, etc, deploy = installer_harness
    (etc / "install.conf").unlink()
    (etc / "fire-backend.env").unlink()
    (deploy / "lib/state.sh").write_text(
        "classify_state() { if [[ -f $INSTALL_CONF ]]; then echo ESTABLISHED; "
        "else echo PRISTINE; fi; }\n"
    )
    with (deploy / "lib/systemd.sh").open("a") as unit_helpers:
        unit_helpers.write(
            'quiesce() { touch "$FIREDASH_ETC/quiesced"; }; '
            "activate_socket() { :; }; activate_timers() { :; }\n"
        )
    # Host package provisioning is outside this isolated orchestrator fixture.
    orchestrator = deploy / "install-local.sh"
    body = orchestrator.read_text()
    start = body.index("    if [[ ! -x /usr/bin/certbot ]]")
    end = body.index("; then", start)
    orchestrator.write_text(body[:start] + "    if false" + body[end:], newline="\n")
    install_lifecycle_verifier(deploy)
    args: tuple[str, ...] = (
        "--eula-agpl-only",
        "--base-url",
        "https://firedash.test",
        "--tls-mode",
        tls_mode,
        "--acme-email",
        "acme@example.org",
        "--acme-agree-tos",
    )
    if tls_mode == "letsencrypt-dns01":
        args += (
            "--tls-dns-backend",
            "certbot-multi",
            "--tls-dns-provider",
            "netcup",
            "--tls-dns-credentials",
            "/etc/private-acme/dns.ini",
            "--tls-dns-plugin-approved",
        )
    result = run(extra_args=args, backup_failure="preflight")
    assert result.returncode != 0
    assert "--prepare-safety-acknowledgment" in result.stderr
    assert not (etc / "quiesced").exists()
    preparation = run(extra_args=("--prepare-safety-acknowledgment",))
    assert preparation.returncode == 0, preparation.stderr
    result = run(extra_args=args, backup_failure="preflight")
    assert result.returncode == 0, result.stderr
    assert (etc.parent / "maintenance").exists()
    assert (etc.parent / "installed-helpers/firedash").stat().st_mode & 0o7777 == 0o755
    assert not (etc / "backup-calls").exists()
    assert not (etc / "tls-backup.conf").exists()
    assert "optional encrypted TLS backups are not configured" in result.stderr
    assert "enable --now fire-tls-renew.timer" in (etc / "systemctl-calls").read_text()
    assert run().returncode == 0


@pytest.mark.parametrize("configured,failed", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("application", ["absent", "interrupted", "verified"])
def test_optional_backup_timer_activation(tmp_path, configured, failed, application):
    shutil.copyfile(ROOT / "deploy/lib/common.sh", tmp_path / "common.sh")
    script = tmp_path / "systemd.sh"
    script.write_text(
        (ROOT / "deploy/lib/systemd.sh")
        .read_text()
        .replace("/etc/fire-backend", tmp_path.as_posix()),
        newline="\n",
    )
    if application != "absent":
        for name in ("restic-password", "backup-pgpass"):
            (tmp_path / name).touch()
    if application == "verified":
        (tmp_path / "backup.env").touch()
    if configured:
        (tmp_path / "tls-backup.conf").touch()
    result = subprocess.run(
        [
            BASH,
            "-c",
            r"""
set -Eeuo pipefail
source "$1"
SECRET_DIR=$2
FAILED=$3
log_warn() { printf '%s\n' "$*" >&2; }
systemctl() {
    printf '%s\n' "$*"
    if [[ ${*: -1} == fire-tls-backup.timer && $FAILED == yes ]]; then return 1; fi
}
activate_timers
""",
            "fixture",
            script.as_posix(),
            tmp_path.as_posix(),
            "yes" if failed else "no",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert ("enable --now fire-backup.timer fire-backup-prune.timer" in result.stdout) == (
        application == "verified"
    )
    assert ("enable --now fire-tls-backup.timer" in result.stdout) == configured
    assert ("optional TLS backup timer could not be enabled" in result.stderr) == failed


def test_feedback_upgrade_and_rotation(install):
    prior = c.prepare({}, install, {}, host="firedash.test", password="fixture", secret="fixture")
    prior.pop("FEEDBACK_ACTIVE_KEY")
    upgraded = c.prepare(prior, install, {})
    assert upgraded["FEEDBACK_ACTIVE_KEY"] == "feedback-1"
    upgraded["FEEDBACK_ACTIVE_KEY"] = "feedback-2"
    assert c.prepare(upgraded, install, {}) == upgraded


@pytest.mark.parametrize("phase", ["build", "activate"])
def test_failed_release_never_updates_history(installer_harness, phase):
    run, etc, deploy = installer_harness
    (deploy / "deploy-release.sh").write_text(
        f"#!/usr/bin/env bash\nif [[ $1 == {phase} ]]; then exit 9; fi\n"
    )
    assert run("quiet").returncode != 0
    assert not (etc.parent / "maintenance").exists()
    assert c.successful_releases(c.read(etc / "install.conf")) == ["a" * 40]


def test_failed_finalization_preserves_complete_previous_history(installer_harness):
    run, etc, deploy = installer_harness
    assert run("quiet").returncode == 0
    script = deploy / "install-local.sh"
    script.write_text(
        script.read_text().replace(
            '    install_file_atomic "$tmp" "$INSTALL_CONF" 0640 root:root',
            "    return 8",
        )
    )
    result = run("quiet", sha="d" * 40)
    assert result.returncode != 0 and "finalize" in result.stderr
    assert len((etc.parent / "maintenance").read_text().splitlines()) == 1
    assert c.successful_releases(c.read(etc / "install.conf")) == ["b" * 40, "a" * 40]


def test_optional_cleanup_failure_and_health_gate(installer_harness):
    run, etc, deploy = installer_harness
    (etc.parent / "fail-maintenance").touch()
    result = run("quiet")
    assert result.returncode == 0 and "release cleanup failed" in result.stderr
    assert "private diagnostic" not in result.stderr
    with (deploy / "lib/systemd.sh").open("a") as helpers:
        helpers.write("health_probe() { return 7; }\n")
    result = run("quiet", sha="d" * 40)
    assert result.returncode != 0 and "health" in result.stderr
    assert len((etc.parent / "maintenance").read_text().splitlines()) == 1


@pytest.mark.parametrize("kind", ["file", "directory", "link", "hardlink"])
def test_admin_cli_conflict(installer_harness, kind):
    run, etc, deploy = installer_harness
    target = etc.parent / "installed-helpers/firedash"
    source = deploy / "lib/admin_cli.py"
    if kind == "file":
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
    elif kind == "directory":
        target.mkdir()
    elif kind == "link":
        target.symlink_to(etc / "missing")
    else:
        source.chmod(0o755)
        target.hardlink_to(source)
    before = target.lstat()
    result = run()
    assert result.returncode != 0
    assert "administration command" in result.stderr or "unmanaged" in result.stderr
    assert os.path.samestat(before, target.lstat())
    assert not (etc / "release-activated").exists()


def test_local_tls_installer_summary_only(installer_harness):
    run, etc, deploy = installer_harness
    install_lifecycle_verifier(deploy)
    (etc / "domain-tls-backup.conf").touch()
    result = run(extra_args=ADOPT_NETCUP)
    assert result.returncode == 0
    assert (etc / "backup-calls").read_text().splitlines() == ["summary"]
    assert "not configured" not in result.stderr
    assert "enable --now fire-tls-backup.timer" not in (etc / "systemctl-calls").read_text()
