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
report = cast(Callable[[Path, str, str, str], str], run_path(str(SCRIPT))["report"])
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
    human = "1m 04.23s" if duration.startswith("64") else "0m 02.45s"
    assert summary(log, exit_code, outcome) == (
        f"- Status: {expected_status}\n"
        f"- Passed: {passed} · Failed: {failed} · Errored: {errored} · Skipped: {skipped}\n"
        "- Collected: 5 · Selected: 3 · Deselected: 2\n"
        f"- Pytest duration: {duration.split()[0]} ({human})"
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


@pytest.mark.parametrize("shard", range(4))
def test_report_shard(tmp_path, shard):
    log = tmp_path / "log"
    log.write_text(f"{COLLECTION}\n=== 3 passed, 2 deselected in 2.45s ===\n")
    assert report(log, "0", "success", str(shard)) == (
        f"### Server test shard ID {shard} (4 shards)\n\n" + summary(log, "0", "success")
    )


@pytest.mark.parametrize("shard", ["4", "-1", "", "1\nsynthetic-private-marker"])
def test_invalid_shard(tmp_path, shard):
    assert report(tmp_path / "log", "0", "success", shard) == INCOMPLETE


@pytest.mark.parametrize(
    ("duration", "human"),
    [
        ("59.99s", "0m 59.99s"),
        ("60.00s (0:01:00)", "1m 00.00s"),
        ("120.00s (0:01:59)", "2m 00.00s"),
        ("123.45s (0:02:03)", "2m 03.45s"),
    ],
)
def test_duration_and_expected_outcomes(tmp_path, duration, human):
    log = tmp_path / "log"
    log.write_text(
        f"{COLLECTION}\n"
        f"= 1 passed, 2 deselected, 1 xfailed, 1 xpassed, 2 warnings in {duration} =\n"
    )
    assert summary(log, "0", "success").endswith(
        f"Pytest duration: {duration.split()[0]} ({human})"
    )


@pytest.mark.parametrize(
    "totals",
    [
        "3 passed, 2 deselected",
        "3 passed, 2 deselected in 1.",
        "3 passed, 2 deselected in -1.00s",
        "3 passed, 2 deselected in 61.00s (0:02:01)",
        "3 passed, 2 deselected in 60.00s (0:00:60)",
        "1 passed, 3 passed, 2 deselected in 1.00s",
        "3 passed, 1 private, 2 deselected in 1.00s",
        "3 passed, 0 failed, 2 deselected in 1.00s",
        "4 passed, 1 error, 2 deselected in 1.00s",
        "3 passed, 4 errors, 2 deselected in 1.00s",
        "3 passed, 1 error, 2 errors, 2 deselected in 1.00s",
    ],
)
def test_invalid_totals(tmp_path, totals):
    log = tmp_path / "log"
    log.write_text(f"{COLLECTION}\n=== {totals} ===\n")
    status = ("1", "failure") if "error" in totals else ("0", "success")
    assert summary(log, *status) == INCOMPLETE


def test_conflicting_collection(tmp_path):
    log = tmp_path / "log"
    log.write_text(
        f"{COLLECTION}\ncollected 6 items / 2 deselected / 4 selected\n"
        "=== 3 passed, 2 deselected in 1.00s ===\n"
    )
    assert summary(log, "0", "success") == INCOMPLETE


def test_conflicting_totals(tmp_path):
    log = tmp_path / "log"
    log.write_text(
        f"{COLLECTION}\n=== 3 failed, 2 deselected in 1.00s ===\n"
        "=== 3 passed, 2 deselected in 1.00s ===\n"
    )
    assert summary(log, "0", "success") == INCOMPLETE
