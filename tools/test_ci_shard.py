# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import argparse
import hashlib
from collections import Counter
from itertools import chain, combinations
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools import ci_shard


def config_for(shard):
    return SimpleNamespace(getoption=Mock(return_value=shard), hook=Mock())


def test_shards_are_disjoint_exhaustive_deterministic_and_balanced():
    nodes = [f"apps/example/test_sample.py::test_case[{i}]" for i in range(2400)]
    nodes += [
        f"apps/a/b/test_ü.py::TestCases::test_case[{param}]" for param in ("a/b!", "Δ", "x:y")
    ]
    expected = {n: hashlib.sha256(n.encode("utf-8")).digest()[0] % 4 for n in nodes}
    assert ci_shard.SHARD_COUNT == 4
    partitions = []
    for shard in range(4):
        config = config_for(shard)
        items = [SimpleNamespace(nodeid=n) for n in nodes]
        excluded = [item for item in items if expected[item.nodeid] != shard]
        ci_shard.pytest_collection_modifyitems(config, items)
        config.hook.pytest_deselected.assert_called_once_with(items=excluded)
        selected = [item.nodeid for item in items]
        assert selected == [n for n in nodes if expected[n] == shard]
        assert 480 < len(selected) < 720
        partitions.append(selected)
    assert all(set(a).isdisjoint(b) for a, b in combinations(partitions, 2))
    assert Counter(chain.from_iterable(partitions)) == Counter(nodes)
    assert {n: ci_shard.shard_for(n) for n in reversed(nodes)} == expected


def test_unsharded():
    config = config_for(None)
    items = [SimpleNamespace(nodeid=n) for n in ("a", "b")]
    original = items.copy()
    ci_shard.pytest_collection_modifyitems(config, items)
    assert items == original
    config.hook.pytest_deselected.assert_not_called()
    assert ci_shard.pytest_report_header(config) is None


def test_empty_selection():
    with pytest.raises(pytest.UsageError, match="CI shard is empty"):
        ci_shard.pytest_collection_modifyitems(
            config_for((ci_shard.shard_for("a") + 1) % 4), [SimpleNamespace(nodeid="a")]
        )


@pytest.mark.parametrize("value", ["-1", "4", "invalid"])
def test_invalid_shard(value):
    parser = argparse.ArgumentParser(exit_on_error=False)
    ci_shard.pytest_addoption(SimpleNamespace(addoption=parser.add_argument))
    with pytest.raises(argparse.ArgumentError):
        parser.parse_args(["--ci-shard", value])


@pytest.mark.parametrize("shard", range(4))
def test_header(shard):
    assert ci_shard.pytest_report_header(config_for(shard)) == (
        f"Independent CI shard ID {shard} (4 shards)"
    )


def test_workflow_matrix():
    ci_shard.pytest_configure(config_for(0))


@pytest.mark.parametrize("ids", [[0, 1, 2], [0, 1, 2, 2, 3], [0, 1, 2, 4], [False, 1, 2, 3]])
def test_matrix_drift(ids):
    with pytest.raises(pytest.UsageError, match="CI matrix"):
        ci_shard.validate_matrix({"shard": ids})
