# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.lib import admin_cli as cli

SHA = "a" * 40
OTHER = "b" * 40
DIGEST = "d" * 64


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "installation with spaces"
    release = root / "releases" / SHA
    (release / "deploy/scripts").mkdir(parents=True)
    (release / ".firedash-release-complete").touch()
    (root / "current").symlink_to(release)
    monkeypatch.setattr(cli, "OWNER", (os.getuid(), os.getgid()))
    monkeypatch.setattr(cli, "ROOT", root)
    monkeypatch.setattr(cli, "ETC", tmp_path)
    (tmp_path / "install.conf").write_text(f"FIREDASH_LAST_SUCCESSFUL_SHA={SHA}\n")
    return release


@pytest.mark.parametrize(
    "command",
    [
        "",
        "help",
        "backup",
        "release",
        *[
            s + " --help"
            for s in (
                "",
                "help",
                "version",
                "status",
                "update",
                "release",
                "release cleanup",
                "backup",
                "backup run",
                "backup restore",
                "backup prune",
                "backup status",
            )
        ],
    ],
)
def test_help(command, monkeypatch, capsys):
    monkeypatch.setattr(cli, "delegate", pytest.fail)
    monkeypatch.setattr(cli, "active", pytest.fail)
    try:
        assert cli.main(command.split()) == 0
    except SystemExit as exc:
        assert exc.code == 0
    assert "usage: firedash" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        "-up",
        "up",
        "backup setup",
        "backup restore --files-only",
        "backup run --yes",
        "release list",
        "release cleanup --apply",
        "release cleanup --review " + DIGEST,
        "release cleanup --keep xyz",
        "release cleanup --apply --review bad",
        "release cleanup --force",
        "update --ref",
        "update --ref=",
        "update --ref=-q",
        "update --ref=bad;id",
        "update --ref=a..b",
        "update --verb",
        "update --quiet --verbose",
    ],
)
def test_invalid(command, monkeypatch):
    monkeypatch.setattr(cli, "delegate", pytest.fail)
    with pytest.raises(SystemExit) as exc:
        cli.main(command.split())
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("command", "tool", "arguments"),
    [
        ("update", "install.sh", []),
        ("update --quiet", "install.sh", ["--quiet"]),
        ("update --verbose --ref " + SHA, "install.sh", ["--ref", SHA, "--verbose"]),
        ("update --ref topic/test", "install.sh", ["--ref", "topic/test"]),
        ("update --ref v1.2", "install.sh", ["--ref", "v1.2"]),
        ("backup run", "scripts/fire-backup", ["backup"]),
        ("backup prune", "scripts/fire-backup", ["prune"]),
        ("backup status", "scripts/fire-backup", ["status"]),
        ("backup restore", "scripts/fire-restore", []),
        ("release cleanup", "scripts/fire-release-cleanup", []),
        ("release cleanup --keep " + SHA, "scripts/fire-release-cleanup", ["--keep", SHA]),
        (
            f"release cleanup --keep {SHA} --keep {OTHER} --apply --review {DIGEST}",
            "scripts/fire-release-cleanup",
            ["--keep", SHA, "--keep", OTHER, "--apply", "--review", DIGEST],
        ),
    ],
)
def test_exec(installation, command, tool, arguments):
    script = installation / "deploy" / tool
    script.write_text("""#!/bin/sh
printf '%s\\n' "$$" "$PWD" "$0" "$@"
test ! -e "/proc/$$/fd/77" || exit 4
test -z "$FIREDASH_CURRENT_LINK$PYTHONPATH$BASH_ENV" || exit 3
exit 43
""")
    if tool == "install.sh":
        # Stage zero must be Bash argv[1] for release maintenance.
        script.write_text(
            script.read_text().replace(
                "#!/bin/sh",
                """#!/bin/sh
[[ -n $BASH_VERSION && /proc/$$/fd/255 -ef $0 ]] || exit 5
mapfile -d '' -t args < /proc/$$/cmdline
[[ ${args[0]} == /bin/bash && ${args[1]} == "$0" ]] || exit 6""",
            )
        )
    script.chmod(0o755)
    child = """
import os,sys,runpy
from pathlib import Path
main = runpy.run_path(sys.argv[1])["main"]
main.__globals__.update(ROOT=Path(sys.argv[2]), OWNER=(os.getuid(),os.getgid()))
os.geteuid = lambda: 0
os.dup2(os.open(".",os.O_RDONLY),77)
sys.exit(main(sys.argv[3:]))
"""
    with subprocess.Popen(
        [sys.executable, "-ISB", "-c", child, cli.__file__, str(cli.ROOT), *command.split()],
        cwd=installation,
        env={"FIREDASH_CURRENT_LINK": "bad", "PYTHONPATH": "bad", "BASH_ENV": "bad"},
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        stdout, _ = process.communicate(timeout=10)
        assert process.returncode == 43
        assert stdout.splitlines() == [
            str(process.pid),
            "/",
            str(cli.ROOT / "current/deploy" / tool),
            *arguments,
        ]


@pytest.mark.parametrize("bad", ["missing", "link", "marker", "building", "unsafe"])
def test_bad_active(installation, bad, monkeypatch, capsys):
    current = cli.ROOT / "current"
    if bad in ("missing", "link"):
        current.unlink()
        if bad == "link":
            current.symlink_to(cli.ETC)
    elif bad == "building":
        (installation / ".firedash-release-building").touch()
    elif bad == "unsafe":
        installation.chmod(0o777)
    else:
        (installation / ".firedash-release-complete").unlink()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert cli.main(["version"]) == 1
    assert cli.main(["update"]) == 1
    assert "unknown" in capsys.readouterr().out


def test_history(installation, capsys):
    assert cli.main(["version"]) == 0
    assert SHA in capsys.readouterr().out
    config = cli.ETC / "install.conf"
    config.write_text(f"FIREDASH_LAST_SUCCESSFUL_SHA={OTHER}\n")
    assert cli.main(["version"]) == 1
    assert "mismatch" in capsys.readouterr().out
    config.write_text("FIREDASH_BASE_URL=https://example.test\n")
    assert cli.main(["version"]) == 0
    assert "not recorded" in capsys.readouterr().out
    config.write_text("FIREDASH_LAST_SUCCESSFUL_SHA=private\n")
    assert cli.main(["version"]) == 1
    assert "private" not in capsys.readouterr().out
    config.unlink()
    assert cli.main(["version"]) == 1


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("optional", 0),
        ("healthy", 0),
        ("never", 0),
        ("partial", 1),
        ("disabled", 1),
        ("unavailable", 1),
        (cli.BACKEND, 1),
        (cli.NGINX, 1),
        (cli.SOCKET, 1),
        ("fire-backup.service", 1),
        ("fire-backup-prune.service", 1),
    ],
)
def test_overview(installation, problem, expected, monkeypatch, capsys):
    if problem != "optional":
        (cli.ETC / "backup.env").touch()

    def query(argv, **kwargs):
        assert argv[:2] == ["/usr/bin/systemctl", "show"]
        assert kwargs["timeout"] == 5
        if problem == "unavailable":
            raise subprocess.TimeoutExpired(argv, 5)
        blocks = []
        for unit in argv[4:]:
            if problem == "partial" and unit == "fire-backup.service":
                continue
            state = "inactive" if unit == cli.BACKEND else "active"
            enabled = "disabled" if problem in ("optional", "disabled") else "enabled"
            if unit == problem:
                state = "failed"
            blocks.append(
                f"Id={unit}\nLoadState=loaded\nActiveState={state}\n"
                f"SubState=listening\nUnitFileState={enabled}\nResult=success\n"
                f"ExecMainExitTimestampMonotonic={0 if problem == 'never' else 10}"
            )
        return subprocess.CompletedProcess(argv, 0, "\n\n".join(blocks))

    run = Mock(side_effect=query)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Path, "rglob", pytest.fail)
    monkeypatch.setattr(socket, "socket", pytest.fail)
    monkeypatch.setattr(subprocess, "Popen", pytest.fail)
    monkeypatch.setattr(os, "walk", pytest.fail)
    monkeypatch.setattr(os, "scandir", pytest.fail)
    assert cli.main(["status"]) == expected
    run.assert_called_once()
    output = capsys.readouterr().out
    assert "firedash backup status" in output
    if problem == "optional":
        assert "not configured" in output and "socket activated" in output
    elif problem == "never":
        assert "no recorded result" in output and "last result: success" not in output
    elif expected:
        assert (
            "unknown"
            if problem in ("unavailable", "partial")
            else "disabled"
            if problem == "disabled"
            else "failed"
        ) in output


def test_privileged_operations_require_root(monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "active", pytest.fail)
    for command in ("update", "backup status", "backup restore", "release cleanup"):
        assert cli.main(command.split()) == 1
        assert "root" in capsys.readouterr().err


def test_script_symlink_rejected(installation, monkeypatch):
    (installation / "deploy/install.sh").symlink_to(cli.ETC / "install.conf")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "execve", pytest.fail)
    assert cli.main(["update"]) == 1
