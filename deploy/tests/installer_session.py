# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Own the detached process group used by installer terminal tests."""

import os
import signal
import subprocess
import time
from contextlib import ExitStack


class _Cancelled(BaseException):
    """Interrupt communicate without its KeyboardInterrupt wait reaping the leader."""


def _stop_session(process):
    if process.returncode is not None:
        return
    # Keep the leader unreaped until escalation so its group ID cannot be reused.
    # A signal may have interrupted waitpid after the kernel already reaped it.
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return
    os.killpg(process.pid, signal.SIGTERM)
    time.sleep(0.1)
    os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=0.5)


def run_installer(args, *, input=None, timeout=None, **options):
    """Capture a terminal-isolated installer, including on wrapper cancellation."""
    cancelled = waiting = False

    def interrupt(signum, frame):
        nonlocal cancelled
        if cancelled:
            return
        cancelled = True
        if waiting:
            raise _Cancelled

    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.signal(sig, interrupt)
            stack.callback(signal.signal, sig, previous)

        # Defer interruption until Popen has handed us ownership of the session.
        process = subprocess.Popen(
            args,
            start_new_session=True,
            stdin=subprocess.PIPE if input is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **options,
        )
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stack.callback(stream.close)
        stack.callback(_stop_session, process)
        try:
            waiting = True
            if not cancelled:
                stdout, stderr = process.communicate(input, timeout=timeout)
        except _Cancelled:
            raise KeyboardInterrupt from None
        finally:
            waiting = False

    if cancelled:
        raise KeyboardInterrupt
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
