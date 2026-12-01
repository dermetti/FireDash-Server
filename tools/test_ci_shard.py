# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from tools.ci_shard import shard_for


def test_shards_are_disjoint_exhaustive_deterministic_and_balanced():
    nodes = [f"apps/example/test_sample.py::test_case[{i}]" for i in range(2400)]
    partitions = [{n for n in nodes if shard_for(n) == i} for i in (0, 1)]
    assert not partitions[0] & partitions[1]
    assert partitions[0] | partitions[1] == set(nodes)
    assert all(1000 < len(partition) < 1400 for partition in partitions)
    assert all(shard_for(n) == shard_for(n) for n in nodes)
