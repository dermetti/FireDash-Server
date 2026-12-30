# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Four independent CI workers; no concurrent pytest processes in one workspace."""

import hashlib
from pathlib import Path

import pytest
import yaml

SHARD_COUNT = 4


def shard_for(nodeid: str) -> int:
    return hashlib.sha256(nodeid.encode("utf-8")).digest()[0] % SHARD_COUNT


def pytest_addoption(parser):
    parser.addoption("--ci-shard", type=int, choices=range(SHARD_COUNT), default=None)


def pytest_configure(config):
    # Check before selection so even a missing partition cannot hide the guard.
    if config.getoption("ci_shard") is None:
        return
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    validate_matrix(jobs["server-test-shards"]["strategy"]["matrix"])


def validate_matrix(matrix: dict[str, object]) -> None:
    ids = matrix.get("shard")
    if (
        matrix.keys() != {"shard"}
        or not isinstance(ids, list)
        or any(type(value) is not int for value in ids)
        or sorted(ids) != list(range(SHARD_COUNT))
    ):
        raise pytest.UsageError("CI matrix must include each shard ID exactly once")


def pytest_collection_modifyitems(config, items):
    shard = config.getoption("ci_shard")
    if shard is None:
        return
    selected: list[pytest.Item] = []
    excluded: list[pytest.Item] = []
    for item in items:
        (selected if shard_for(item.nodeid) == shard else excluded).append(item)
    if not selected:
        raise pytest.UsageError("CI shard is empty; check collection")
    config.hook.pytest_deselected(items=excluded)
    items[:] = selected


def pytest_report_header(config):
    shard = config.getoption("ci_shard")
    return None if shard is None else f"Independent CI shard ID {shard} ({SHARD_COUNT} shards)"
