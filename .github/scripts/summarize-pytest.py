# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Write only aggregate results from a completed CI shard's pytest output."""

import os
import re
from pathlib import Path

COLLECTION = re.compile(r"collected ([0-9]+) items? / ([0-9]+) deselected / ([0-9]+) selected")
TOTALS = re.compile(
    r"=+ ([0-9]+ [a-z]+(?:, [0-9]+ [a-z]+)*) in ([0-9]+\.[0-9]+s)"
    r"(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))? =+"
)


def summary(log: Path, exit_code: str, outcome: str) -> str:
    incomplete = "- Status: Incomplete"
    status = {("0", "success"): "Passed", ("1", "failure"): "Failed"}.get((exit_code, outcome))
    if status is None:
        return incomplete

    collection = None
    last_line = ""
    try:
        with log.open(encoding="utf-8", errors="replace") as output:
            for line in output:
                if line.strip():
                    last_line = line.strip()
                    if collection is None:
                        collection = COLLECTION.fullmatch(last_line)
    except OSError:
        return incomplete

    totals = TOTALS.fullmatch(last_line)
    if collection is None or totals is None:
        return incomplete

    collected, deselected, selected = map(int, collection.groups())
    counts = {label: int(count) for count, label in re.findall(r"([0-9]+) ([a-z]+)", totals[1])}
    passed, failed, errored, skipped = (
        counts.get(key, 0) for key in ("passed", "failed", "error", "skipped")
    )
    errored += counts.get("errors", 0)
    # A teardown error can accompany another outcome for the same selected test.
    reported = (
        passed + failed + errored + skipped + counts.get("xfailed", 0) + counts.get("xpassed", 0)
    )
    if (
        collected != selected + deselected
        or counts.get("deselected", 0) != deselected
        or reported < selected
        or (reported > selected and not errored)
    ):
        return incomplete
    if (failed + errored == 0) != (status == "Passed"):
        return incomplete

    return (
        f"- Status: {status}\n"
        f"- Passed: {passed} · Failed: {failed} · Errored: {errored} · Skipped: {skipped}\n"
        f"- Selected: {selected} · Deselected: {deselected}\n"
        f"- Duration: {totals[2]}"
    )


if __name__ == "__main__":
    print(f"### Server test shard {os.environ['SHARD']}\n")
    print(
        summary(
            Path(os.environ["RUNNER_TEMP"]) / "pytest-shard.log",
            os.environ["PYTEST_EXIT_CODE"],
            os.environ["PYTEST_OUTCOME"],
        )
    )
