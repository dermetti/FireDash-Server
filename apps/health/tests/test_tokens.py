# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import hashlib
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from apps.health import tokens


@pytest.fixture
def state_dir(tmp_path, settings):
    directory = tmp_path / "monitoring"
    directory.mkdir(mode=0o700)
    settings.MONITORING_STATE_DIR = directory
    return directory


def _replace(*, revoke=False):
    with tokens.management_lock() as (directory, _):
        return tokens.replace_token(directory, revoke=revoke)


def test_digest_only_state_and_tombstone(state_dir):
    assert tokens.read_state() == tokens.TokenState("initial", None)
    with patch.object(
        tokens.secrets, "token_urlsafe", wraps=tokens.secrets.token_urlsafe
    ) as random:
        token, synced = _replace()
    random.assert_called_once_with(32)
    assert synced and len(token) == 47 and tokens.TOKEN_FORMAT.fullmatch(token)
    path = state_dir / "token.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert (path.stat().st_uid, path.stat().st_gid) == (os.geteuid(), os.getegid())
    data = json.loads(path.read_text())
    assert set(data) == {"schema_version", "token_digest", "created_at", "generation"}
    assert data["token_digest"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in path.read_text()
    with patch.object(
        tokens.secrets, "compare_digest", wraps=tokens.secrets.compare_digest
    ) as compare:
        assert tokens.authorized(tokens.read_state(), f"Bearer {token}")
    compare.assert_called_once_with(data["token_digest"], data["token_digest"])
    assert _replace(revoke=True) == (None, True)
    assert tokens.read_state().digest is None
    assert tokens.read_state().generation not in ("initial", data["generation"])


@pytest.mark.parametrize(
    "unsafe",
    [
        "symlink",
        "directory",
        "fifo",
        "hardlink",
        "permissions",
        "oversize",
        "duplicate",
        "schema",
        "timestamp",
        "digest",
        "bool_version",
        "generation",
    ],
)
def test_unsafe_state_fails_closed(state_dir, unsafe):
    _replace()
    path = state_dir / "token.json"
    original = path.read_text()
    if unsafe in ("symlink", "directory", "fifo"):
        path.unlink()
        if unsafe == "symlink":
            path.symlink_to(state_dir / "absent")
        elif unsafe == "directory":
            path.mkdir()
        else:
            os.mkfifo(path, 0o600)
    elif unsafe == "hardlink":
        os.link(path, state_dir / "other")
    elif unsafe == "permissions":
        path.chmod(0o644)
    else:
        changes: dict[str, dict[str, object]] = {
            "schema": {"extra": True},
            "timestamp": {"created_at": "2026-02-31T12:00:00Z"},
            "digest": {"token_digest": "0" * 63},
            "bool_version": {"schema_version": True},
            "generation": {"generation": "initial"},
        }
        if unsafe == "oversize":
            payload = original + " " * 512
        elif unsafe == "duplicate":
            payload = '{"schema_version":1,' + original[1:]
        else:
            payload = json.dumps({**json.loads(original), **changes[unsafe]})
        path.write_text(payload)
    with pytest.raises((tokens.StateUnavailable, OSError)):
        tokens.read_state()


def test_directory_permissions_and_ancestor_symlink(state_dir, settings):
    state_dir.chmod(0o755)
    with pytest.raises(tokens.StateUnavailable):
        tokens.read_state()
    state_dir.chmod(0o700)
    alternate = state_dir.parent / "alternate"
    alternate.symlink_to(state_dir.parent, target_is_directory=True)
    settings.MONITORING_STATE_DIR = alternate / state_dir.name
    with pytest.raises(OSError):
        tokens.read_state()


def test_atomic_replace_failure_preserves_state_and_removes_temporary_file(state_dir):
    old, _ = _replace()
    original = (state_dir / "token.json").read_bytes()
    with patch.object(tokens.os, "replace", side_effect=OSError("synthetic filesystem error")):
        with pytest.raises(OSError):
            _replace()
    assert (state_dir / "token.json").read_bytes() == original
    assert not (state_dir / ".token.tmp").exists()
    assert tokens.authorized(tokens.read_state(), f"Bearer {old}")


def test_directory_sync_failure_leaves_replacement_active(state_dir):
    old, _ = _replace()
    with patch.object(tokens.os, "fsync", side_effect=[None, OSError("synthetic sync failure")]):
        new, synced = _replace()
    assert not synced
    assert tokens.authorized(tokens.read_state(), f"Bearer {new}")
    assert not tokens.authorized(tokens.read_state(), f"Bearer {old}")


_PROCESS = """
import sys
from django.conf import settings
from apps.health import tokens
settings.configure(MONITORING_STATE_DIR=sys.argv[1])
if sys.argv[2] == 'read':
    print('yes' if tokens.authorized(tokens.read_state(), input()) else 'no')
else:
    locker = tokens.management_lock if sys.argv[2] == 'manage' else tokens.evaluation_guard
    try:
        with locker():
            print('locked')
    except tokens.LockBusy:
        print('busy')
"""


def _process(state_dir, operation, *, input_text=""):
    return subprocess.run(
        [sys.executable, "-c", _PROCESS, str(state_dir), operation],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout.strip()


def test_processes_see_renewal_revocation_and_share_nonblocking_locks(state_dir):
    old, _ = _replace()
    assert _process(state_dir, "read", input_text=f"Bearer {old}") == "yes"
    with tokens.management_lock():
        assert _process(state_dir, "manage") == "busy"
    with tokens.evaluation_guard():
        assert _process(state_dir, "evaluate") == "busy"
        assert _process(state_dir, "manage") == "locked"
    new, _ = _replace()
    assert _process(state_dir, "read", input_text=f"Bearer {old}") == "no"
    assert _process(state_dir, "read", input_text=f"Bearer {new}") == "yes"
    _replace(revoke=True)
    assert _process(state_dir, "read", input_text=f"Bearer {new}") == "no"
