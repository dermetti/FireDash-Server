# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from collections.abc import Callable
from pathlib import Path
from runpy import run_path
from typing import cast

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/summarize-pytest.py"
summary = cast(Callable[[Path, str, str], str], run_path(str(SCRIPT))["summary"])
COLLECTION = "collected 5 items / 2 deselected / 3 selected"
INCOMPLETE = "- Status: Incomplete"


@pytest.mark.parametrize(
    ("exit_code", "outcome", "totals", "duration", "expected_status", "expected_counts"),
    [
        ("0", "success", "3 passed", "2.45s", "Passed", (3, 0, 0, 0)),
        ("0", "success", "2 passed, 1 skipped", "64.23s (0:01:04)", "Passed", (2, 0, 0, 1)),
        ("1", "failure", "2 failed, 1 passed", "2.45s", "Failed", (1, 2, 0, 0)),
        ("1", "failure", "1 failed, 1 passed, 1 error", "2.45s", "Failed", (1, 1, 1, 0)),
        ("1", "failure", "3 passed, 2 errors", "2.45s", "Failed", (3, 0, 2, 0)),
    ],
    ids=["success", "skip", "failures", "setup-error", "teardown-errors"],
)
def test_complete_summary_uses_only_aggregate_results(
    tmp_path: Path,
    exit_code: str,
    outcome: str,
    totals: str,
    duration: str,
    expected_status: str,
    expected_counts: tuple[int, int, int, int],
) -> None:
    log = tmp_path / "pytest-shard.log"
    log.write_text(
        f"{COLLECTION}\n"
        "test_synthetic.py ...\n"
        "Traceback: synthetic-private-marker (connection details)\n"
        f"=== {totals}, 2 deselected, 1 warning in {duration} ===\n",
        encoding="utf-8",
    )
    passed, failed, errored, skipped = expected_counts
    assert summary(log, exit_code, outcome) == (
        f"- Status: {expected_status}\n"
        f"- Passed: {passed} · Failed: {failed} · Errored: {errored} · Skipped: {skipped}\n"
        "- Selected: 3 · Deselected: 2\n"
        f"- Duration: {duration.split()[0]}"
    )


@pytest.mark.parametrize(
    ("collection", "last_line", "exit_code", "outcome"),
    [
        (COLLECTION, "", "0", "success"),
        (COLLECTION, "Interrupted: synthetic-private-marker", "2", "failure"),
        (COLLECTION, "=== 3 passed, 2 deselected in 2.45s ===", "", "cancelled"),
        (COLLECTION, "=== 3 passed, 2 deselected in 2.45s ===", "2", "failure"),
        ("", "=== 3 passed, 2 deselected in 2.45s ===", "0", "success"),
        (
            "collected 6 items / 2 deselected / 3 selected",
            "=== 3 passed, 2 deselected in 2.45s ===",
            "0",
            "success",
        ),
        (COLLECTION, "=== 1 failed, 2 deselected in 2.45s ===", "1", "failure"),
        (COLLECTION, "=== 4 passed, 2 deselected in 2.45s ===", "0", "success"),
        (COLLECTION, "=== 3 passed, 1 deselected in 2.45s ===", "0", "success"),
        (COLLECTION, "=== 3 passed, 2 deselected in 2.45s ===", "0", "failure"),
        (COLLECTION, "=== 3 passed, 2 deselected in 2.45s ===", "1", "failure"),
        (COLLECTION, "=== 2 passed, 1 failed, 2 deselected in 2.45s ===", "0", "success"),
    ],
    ids=[
        "missing-totals",
        "interrupted",
        "cancelled",
        "interrupted-with-totals",
        "missing-collection",
        "inconsistent-collection",
        "too-few-results",
        "too-many-results",
        "inconsistent-deselected",
        "inconsistent-outcome",
        "failure-with-passing-totals",
        "success-with-failing-totals",
    ],
)
def test_incomplete_summary_omits_counts(
    tmp_path: Path, collection: str, last_line: str, exit_code: str, outcome: str
) -> None:
    log = tmp_path / "pytest-shard.log"
    log.write_text(f"{collection}\n{last_line}\n", encoding="utf-8")
    assert summary(log, exit_code, outcome) == INCOMPLETE


def test_missing_log_is_incomplete(tmp_path: Path) -> None:
    assert summary(tmp_path / "missing.log", "0", "success") == INCOMPLETE
