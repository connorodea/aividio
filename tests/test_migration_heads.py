"""Verify Alembic migrations form a single linear chain with no colliding heads or duplicate IDs."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent
VERSIONS_DIR = ROOT / "migrations" / "versions"


def _migration_revision_ids(versions_dir: Path) -> list[tuple[str, str]]:
    """Extract (filename, revision) pairs directly from migration modules without DB access."""
    found: list[tuple[str, str]] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        revision: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "revision":
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            revision = node.value.value
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "revision":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        revision = node.value.value
        assert revision is not None, f"migration {path.name} is missing a string `revision` declaration"
        found.append((path.name, revision))
    return found


def _assert_single_head(script_location: Path) -> list[str]:
    cfg = Config()
    cfg.set_main_option("script_location", str(script_location))
    script = ScriptDirectory.from_config(cfg)
    heads = list(script.get_heads())
    if len(heads) != 1:
        raise AssertionError(f"Expected exactly 1 Alembic head, found {len(heads)}: {heads}")
    return heads


def test_alembic_has_single_head() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = list(script.get_heads())
    assert len(heads) == 1, f"Multiple or zero Alembic heads detected: {heads}"


def test_alembic_no_duplicate_revision_ids() -> None:
    entries = _migration_revision_ids(VERSIONS_DIR)
    assert entries, "expected at least one migration file"
    counts = Counter(rev for _, rev in entries)
    dupes = {rev: count for rev, count in counts.items() if count > 1}
    assert not dupes, f"Duplicate Alembic revision IDs found: {dupes}"


def test_single_head_guard_rejects_forked_heads(tmp_path: Path) -> None:
    mig_dir = tmp_path / "migrations"
    versions = mig_dir / "versions"
    versions.mkdir(parents=True)
    (mig_dir / "script.py.mako").write_text("", encoding="utf-8")
    (versions / "0001_base.py").write_text(
        'revision = "base_01"\ndown_revision = None\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    (versions / "0002_a.py").write_text(
        'revision = "branch_a_01"\ndown_revision = "base_01"\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    (versions / "0003_b.py").write_text(
        'revision = "branch_b_01"\ndown_revision = "base_01"\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="Expected exactly 1 Alembic head"):
        _assert_single_head(mig_dir)
