# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Write only aggregate results from a completed CI shard's pytest output."""

import os
import re
from pathlib import Path

COLLECTION = re.compile(
    r"collected ([0-9]{1,9}) items? / ([0-9]{1,9}) deselected / ([0-9]{1,9}) selected"
)
TOTALS = re.compile(
    r"=+ ([0-9]{1,9} [a-z]+(?:, [0-9]{1,9} [a-z]+)*) in ([0-9]{1,5})\.([0-9]{2})s"
    r"(?: \(([0-9]{1,2}:[0-9]{2}:[0-9]{2})\))? =+"
)
LABELS = {"passed", "failed", "error", "skipped", "xfailed", "xpassed", "deselected", "warning"}
INCOMPLETE = "- Status: Incomplete"


def summary(log: Path, exit_code: str, outcome: str) -> str:
    status = {("0", "success"): "Passed", ("1", "failure"): "Failed"}.get((exit_code, outcome))
    if status is None:
        return INCOMPLETE

    collection = None
    totals = None
    try:
        with log.open(encoding="utf-8", errors="replace") as output:
            for line in output:
                line = line.strip()
                if not line:
                    continue
                if totals is not None:
                    return INCOMPLETE
                if match := COLLECTION.fullmatch(line):
                    if collection is not None:
                        return INCOMPLETE
                    collection = match
                elif line.startswith("="):
                    totals = TOTALS.fullmatch(line)
    except OSError:
        return INCOMPLETE

    if collection is None or totals is None:
        return INCOMPLETE

    collected, deselected, selected = map(int, collection.groups())
    counts: dict[str, int] = {}
    for part in totals[1].split(", "):
        count, label = part.split()
        label = {"errors": "error", "warnings": "warning"}.get(label, label)
        if label not in LABELS or label in counts or not int(count):
            return INCOMPLETE
        counts[label] = int(count)
    passed, failed, errored, skipped = (
        counts.get(key, 0) for key in ("passed", "failed", "error", "skipped")
    )
    # A setup error can replace a result. Each test can also have one teardown error.
    results = passed + failed + skipped + counts.get("xfailed", 0) + counts.get("xpassed", 0)
    if (
        not selected
        or collected != selected + deselected
        or counts.get("deselected", 0) != deselected
        or results > selected
        or not selected <= results + errored <= 2 * selected
        or (failed + errored == 0) != (status == "Passed")
    ):
        return INCOMPLETE

    seconds, fraction, clock = int(totals[2]), totals[3], totals[4]
    minutes, remainder = divmod(seconds, 60)
    if clock:
        # pytest truncates its clock but rounds decimal seconds to hundredths.
        hours, mins, secs = map(int, clock.split(":"))
        elapsed = hours * 3600 + mins * 60 + secs
        if (
            mins >= 60
            or secs >= 60
            or elapsed < 60
            or not (elapsed == seconds or (fraction == "00" and elapsed == seconds - 1))
        ):
            return INCOMPLETE

    return (
        f"- Status: {status}\n"
        f"- Passed: {passed} · Failed: {failed} · Errored: {errored} · Skipped: {skipped}\n"
        f"- Collected: {collected} · Selected: {selected} · Deselected: {deselected}\n"
        f"- Pytest duration: {seconds}.{fraction}s ({minutes}m {remainder:02}.{fraction}s)"
    )


def report(log: Path, exit_code: str, outcome: str, shard: str) -> str:
    # Dependency installation may have failed before pytest could start.
    if not exit_code:
        return INCOMPLETE
    from tools.ci_shard import SHARD_COUNT

    if shard not in map(str, range(SHARD_COUNT)):
        return INCOMPLETE
    return f"### Server test shard ID {shard} ({SHARD_COUNT} shards)\n\n" + summary(
        log, exit_code, outcome
    )


if __name__ == "__main__":
    print(
        report(
            Path(os.environ["RUNNER_TEMP"]) / "pytest-shard.log",
            os.environ.get("PYTEST_EXIT_CODE", ""),
            os.environ.get("PYTEST_OUTCOME", ""),
            os.environ.get("SHARD", ""),
        )
    )
