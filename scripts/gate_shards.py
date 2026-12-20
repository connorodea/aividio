"""Pure helpers for scripts/modal_gate.py: split test files into shards and read pytest's JUnit XML.

Kept free of the modal import so tests/test_modal_gate.py can load it without the Modal client installed.
"""

import xml.etree.ElementTree as ET  # noqa: S405 - parses XML pytest wrote in our own container
from dataclasses import dataclass, field

# A skip with this reason means the shard's Postgres was not reachable, so its database tests never ran.
DB_SKIP_REASON = "PostgreSQL not reachable"


def split_shards(files: dict[str, int], shards: int) -> list[list[str]]:
    """Spread test files over `shards` groups so the groups weigh about the same.

    `files` maps a path to its weight (the file size is a fair proxy for its run time). Heaviest first, each
    file goes to the lightest group so far; ties go to the lowest index, so the split is deterministic.
    Empty groups are dropped, and each group is sorted so a shard's output reads in file order.
    """
    if shards < 1:
        raise ValueError("shards must be at least 1")
    groups: list[list[str]] = [[] for _ in range(shards)]
    load = [0] * shards
    for path, weight in sorted(files.items(), key=lambda kv: (-kv[1], kv[0])):
        i = min(range(shards), key=lambda k: (load[k], k))
        groups[i].append(path)
        load[i] += max(weight, 1)
    return [sorted(g) for g in groups if g]


@dataclass
class ShardResult:
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failures: list[str] = field(default_factory=list)
    db_skips: int = 0

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.errors == 0 and self.db_skips == 0


def read_junit(xml_text: str) -> ShardResult:
    """Count outcomes in a pytest JUnit report and name each failed or errored test as `file::Class::test`."""
    res = ShardResult()
    root = ET.fromstring(xml_text)  # noqa: S314 - see the import note
    for case in root.iter("testcase"):
        cls = case.get("classname", "")
        name = f"{cls.replace('.', '/')}.py::{case.get('name', '')}" if cls else case.get("name", "")
        # classname is "tests.test_x" or "tests.test_x.TestY"; point at the file and keep the class.
        parts = cls.split(".")
        if len(parts) > 2 and parts[-1][:1].isupper():
            name = f"{'/'.join(parts[:-1])}.py::{parts[-1]}::{case.get('name', '')}"
        if case.find("failure") is not None:
            res.failed += 1
            res.failures.append(name)
        elif case.find("error") is not None:
            res.errors += 1
            res.failures.append(f"{name} (error)")
        elif (skip := case.find("skipped")) is not None:
            res.skipped += 1
            if DB_SKIP_REASON in (skip.get("message") or ""):
                res.db_skips += 1
        else:
            res.passed += 1
    return res
