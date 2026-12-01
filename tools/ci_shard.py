# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Two independent CI workers; no concurrent pytest processes in one workspace."""

import hashlib

import pytest


def shard_for(nodeid: str) -> int:
    return hashlib.sha256(nodeid.encode("utf-8")).digest()[0] % 2


def pytest_addoption(parser):
    parser.addoption("--ci-shard", type=int, choices=(0, 1), default=None)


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
    return None if shard is None else f"Independent CI shard {shard + 1}/2"
