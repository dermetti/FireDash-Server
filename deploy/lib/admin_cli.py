#!/usr/bin/python3 -ISB
# FireDash managed administration CLI
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Administer the active FireDash installation."""

import argparse
import os
import re
import resource
import stat
import subprocess  # nosec B404
import sys
from pathlib import Path

ROOT = Path("/srv/firedash")
ETC = Path("/etc/fire-backend")
OWNER = (0, 0)
SHA = re.compile("[0-9a-f]{40}")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}
SOCKET = "fire-backend.socket"
BACKEND = "fire-backend.service"
NGINX = "nginx.service"
JOBS = ("fire-backup", "fire-backup-prune")


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)


def reference(value):
    # Intersection of Git branch/tag syntax and literal install.conf values.
    if (
        not value
        or value.startswith("-")
        or value.endswith(".")
        or value == "@"
        or ".." in value
        or any(
            not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/")
        )
        or any(not ("!" <= c <= "~") or c in """~^:?*[\\'"`$;|&<>#(){}""" for c in value)
    ):
        raise argparse.ArgumentTypeError("expected a safe branch, tag or full SHA")
    return value


def parse(argv):
    top = Parser(
        prog="firedash",
        description=__doc__,
        epilog="Examples: firedash status, firedash backup status, firedash release cleanup",
    )
    commands = top.add_subparsers(dest="command")
    for name, description in (
        ("help", "Show this help"),
        ("version", "Identify the active release"),
        ("status", "Inspect local release and systemd state"),
    ):
        commands.add_parser(name, help=description, description=description)
    update = commands.add_parser(
        "update",
        help="Run the installer",
        description="Update or converge using the active installer.",
    )
    update.add_argument(
        "--ref", type=reference, help="Full SHA, branch or tag (default chosen by installer)"
    )
    mode = update.add_mutually_exclusive_group()
    for flag in ("verbose", "quiet"):
        mode.add_argument("--" + flag, action="store_true")
    domain = commands.add_parser("domain", help="Assess or migrate managed HTTP-01 origins")
    operations = domain.add_subparsers(dest="action", required=True)
    for name, description in (
        ("status", "Show the current domain and tablet confirmations"),
        ("check", "Check the planned change without making changes"),
        ("migrate", "Make the new domain primary and keep the old domain available"),
        ("begin", "Start the same change as migrate"),
        ("finalize", "Remove the old domain and end parallel operation"),
        ("recover", "Recover an interrupted migration"),
        ("backup", "Create a TLS backup and verify isolated restoration"),
    ):
        action = operations.add_parser(name, help=description, description=description)
        if name in ("begin", "migrate", "check"):
            action.add_argument(
                "--to", "--base-url", action="append", required=True, metavar="HTTPS_ORIGIN"
            )
        if name in ("begin", "migrate"):
            action.add_argument("--confirm-origin")
        if name == "finalize":
            action.add_argument("--confirm", action="store_true")
    backup = commands.add_parser("backup", help="Manage application backups")
    actions = backup.add_subparsers(dest="action")
    for name, description in (
        ("setup", "Set up a new local encrypted repository interactively (root)"),
        ("run", "Create an application backup"),
        ("status", "Check freshness and retention"),
        ("prune", "Reconcile retention and prune"),
        ("restore", "Start guided recovery"),
    ):
        actions.add_parser(name, help=description, description=description)
    release = commands.add_parser("release", help="Manage releases")
    cleanup = release.add_subparsers(dest="action").add_parser(
        "cleanup",
        help="Preview release cleanup",
        description="Preview by default. Apply only the reviewed plan with the same pins.",
    )
    cleanup.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="SHA",
        help="Protect a predecessor (repeatable)",
    )
    cleanup.add_argument("--apply", action="store_true")
    cleanup.add_argument("--review", metavar="DIGEST", help="Digest from the reviewed preview")
    # argparse normally repeats unknown arguments in diagnostics.
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:2] == ["backup", "setup"] and argv[2:] not in ([], ["-h"], ["--help"]):
        backup.error("setup accepts no arguments. Enter the password only at the terminal prompt.")
    args = top.parse_args(argv)
    if hasattr(args, "to") and (len(args.to) != 1 or not args.to[0]):
        domain.error("specify one HTTPS origin")
    if args.command in (None, "help"):
        top.print_help()
    elif args.command in ("backup", "release") and not args.action:
        (backup if args.command == "backup" else release).print_help()
    else:
        if args.command == "release":
            if args.apply != (args.review is not None) or (
                args.apply and not re.fullmatch("[0-9a-f]{64}", args.review)
            ):
                cleanup.error("--apply requires --review with the preview digest and vice versa")
            if not all(SHA.fullmatch(pin) for pin in args.keep):
                cleanup.error("--keep requires a full SHA")
        return args
    return None


def trusted(path, kind=stat.S_ISREG):
    info = path.lstat()
    if not kind(info.st_mode) or (info.st_uid, info.st_gid) != OWNER or info.st_mode & 0o022:
        raise ValueError
    return info


def active():
    current = ROOT / "current"
    releases = ROOT / "releases"
    trusted(ROOT, stat.S_ISDIR)
    trusted(releases, stat.S_ISDIR)
    target = Path(current.readlink())
    if (
        target.parent != releases
        or not SHA.fullmatch(target.name)
        or current.resolve(strict=True) != target
    ):
        raise ValueError
    trusted(target, stat.S_ISDIR)
    if trusted(target / ".firedash-release-complete").st_size:
        raise ValueError
    try:
        (target / ".firedash-release-building").lstat()
    except FileNotFoundError:
        return target
    raise ValueError


def version():
    try:
        sha = active().name
    except (OSError, ValueError, RuntimeError):
        sha = None
    print("Active release:", sha or "unknown (missing, unsafe or inaccessible current release)")
    last = None
    try:
        config = ETC / "install.conf"
        trusted(config)
        with config.open() as stream:
            records = [
                line.rstrip("\n").partition("=")[2]
                for line in stream
                if line.startswith("FIREDASH_LAST_SUCCESSFUL_SHA=")
            ]
        if records and (len(records) != 1 or not SHA.fullmatch(records[0])):
            raise ValueError
        last = records[0] if records else None
        print("Last successful release:", last or "not recorded")
    except (OSError, ValueError):
        print("Last successful release: unknown (missing, invalid or inaccessible install.conf)")
        sha = None
    print(
        "Release agreement:",
        "unknown" if not sha or not last else "yes" if sha == last else "mismatch",
    )
    return bool(sha and (not last or last == sha))


def units():
    names = [
        SOCKET,
        BACKEND,
        NGINX,
        *(job + suffix for job in JOBS for suffix in (".timer", ".service")),
    ]
    try:
        result = subprocess.run(  # nosec B603
            [
                "/usr/bin/systemctl",
                "show",
                "--no-pager",
                "--all",
                "--property=Id,LoadState,ActiveState,SubState,UnitFileState,Result,ExecMainExitTimestampMonotonic",
                *names,
            ],
            env=ENV,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}
    states = {}
    for block in result.stdout.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in fields:
            states[fields["Id"]] = fields
    return states


def health(name, fields):
    state = fields.get("ActiveState")
    if state == "failed":
        return "failed"
    if fields.get("LoadState") == "masked":
        return "disabled"
    if fields.get("LoadState") != "loaded":
        return "unknown"
    if name == BACKEND and state == "inactive":
        return "inactive (socket activated)"
    if state == "inactive":
        return "failed (inactive)"
    if state != "active":
        return "unknown"
    if name == SOCKET:
        if fields.get("SubState") not in ("listening", "running"):
            return "unknown"
        return "healthy (" + fields["SubState"] + ")"
    return "healthy"


def status():
    ok = version()
    states = units()
    for name in (SOCKET, BACKEND, NGINX):
        label = health(name, states.get(name, {}))
        print(name, label)
        ok &= label.startswith("healthy") or label == "inactive (socket activated)"
    try:
        directory = ETC.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != OWNER[0]
            or directory.st_mode & 0o022
        ):
            raise ValueError
        info = trusted(ETC / "backup.env")
        if info.st_nlink != 1 or stat.S_IMODE(info.st_mode) not in (0o400, 0o440, 0o600, 0o640):
            raise ValueError
        configured = "present"
    except FileNotFoundError:
        configured = "not configured"
    except (OSError, ValueError):
        configured = "unknown (unsafe or inaccessible)"
        ok = False
    print("Application backup configuration:", configured)
    for job in JOBS:
        timer = job + ".timer"
        fields = states.get(timer, {})
        enabled = fields.get("UnitFileState", "unknown")
        runtime = fields.get("ActiveState", "unknown")
        expected = ("enabled", "active") if configured == "present" else ("disabled", "inactive")
        consistent = fields.get("LoadState") == "loaded" and (enabled, runtime) == expected
        print(timer, enabled, runtime, "" if consistent else "(inconsistent or unavailable)")
        ok &= consistent
        service = states.get(job + ".service", {})
        result = service.get("Result")
        exited = service.get("ExecMainExitTimestampMonotonic", "")
        if service.get("ActiveState") == "failed" or (result and result != "success"):
            outcome = "failed"
            ok = False
        elif (
            service.get("LoadState") != "loaded"
            or not result
            or service.get("ActiveState") not in ("active", "inactive", "activating")
            or not re.fullmatch("[0-9]+", exited)
        ):
            outcome = "unknown (service unavailable)"
            ok = False
        elif result == "success" and re.fullmatch("[1-9][0-9]*", exited):
            outcome = "success"
        else:
            outcome = "unknown (no recorded result available)"
        print(job + ".service last result:", outcome)
    print("Check freshness and retention with firedash backup status.")
    return ok


def delegate(args):
    if os.geteuid():
        raise PermissionError
    release = active()
    deploy = ROOT / "current/deploy"
    trusted(release / "deploy", stat.S_ISDIR)
    if args.command == "domain":
        helper = Path("/usr/local/bin/firedash-migrate-domain")
        trusted(helper)
        trusted(Path("/usr/local/lib/fire-backend/domain_migration.py"))
        command = [str(helper), args.action]
        if args.action in ("begin", "migrate", "check"):
            command.extend(["--base-url", args.to[0]])
        if getattr(args, "confirm_origin", None):
            command.extend(["--confirm-origin", args.confirm_origin])
        if getattr(args, "confirm", False):
            command.append("--confirm")
        os.chdir("/")
        os.closerange(3, resource.getrlimit(resource.RLIMIT_NOFILE)[1])
        os.execve(command[0], command, ENV.copy())  # nosec B606
    setup = args.command == "backup" and args.action == "setup"
    if setup:
        trusted(release / "deploy/lib", stat.S_ISDIR)
        script = deploy / "lib/backup_setup.py"
        command = ["/usr/bin/python3", "-ESB", "-m", "deploy.lib.backup_setup"]
    elif args.command == "update":
        script = deploy / "install.sh"
        command = ["/bin/bash", str(script)]
        if args.ref:
            command.extend(["--ref", args.ref])
        if args.verbose or args.quiet:
            command.append("--verbose" if args.verbose else "--quiet")
    else:
        trusted(release / "deploy/scripts", stat.S_ISDIR)
        scripts = deploy / "scripts"
        if args.command == "release":
            script = scripts / "fire-release-cleanup"
            command = [str(script)]
            for pin in args.keep:
                command.extend(["--keep", pin])
            if args.apply:
                command.extend(["--apply", "--review", args.review])
        elif args.action == "restore":
            script = scripts / "fire-restore"
            command = [str(script)]
        else:
            script = scripts / "fire-backup"
            command = [str(script), "backup" if args.action == "run" else args.action]
    trusted(release / script.relative_to(ROOT / "current"))
    env = ENV.copy()
    for key in (
        "TERM",
        "LANG",
        "LC_ALL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
        "PGPASSFILE",
        "RESTIC_PASSWORD_FILE",
        "FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    # Do not pin a release via cwd or inherited descriptors during maintenance.
    if setup:
        os.chdir(release)
        env = ENV.copy()
    else:
        os.chdir("/")
    os.closerange(3, resource.getrlimit(resource.RLIMIT_NOFILE)[1])
    # Fixed interpreter or trusted script, with separately parsed arguments.
    os.execve(command[0], command, env)  # nosec B606


def main(argv=None):
    args = parse(argv)
    if args is None:
        return 0
    if args.command in ("version", "status"):
        check = version if args.command == "version" else status
        if check():
            return 0
        print("firedash: check failed, inconsistent or unavailable state above", file=sys.stderr)
        return 1
    try:
        delegate(args)
    except PermissionError:
        print(
            "firedash: root privileges and access to the active installation required",
            file=sys.stderr,
        )
    except (OSError, ValueError, RuntimeError):
        print(
            "firedash: invalid or unavailable active release or operational script", file=sys.stderr
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
