"""Actual generation-pipeline regressions for immutable output directories.

Tests are offline. No OpenAI, Anthropic or Replicate requests are made.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from PIL import Image

from faceless import generate
from faceless.config import Config
from faceless.quotes import Quote


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        frozen = datetime(2026, 11, 18, 13, 25, 0, tzinfo=timezone.utc)
        return frozen if tz is not None else frozen.replace(tzinfo=None)


@pytest.fixture
def output_root(tmp_path, monkeypatch):
    monkeypatch.setattr(generate, "datetime", FrozenClock)
    monkeypatch.setattr(
        generate.Config,
        "load",
        classmethod(lambda cls: Config(None, None, tmp_path / "out")),
    )
    # Only output claims and file-writing are under test here. A separate
    # offline real-CLI smoke exercises full Pillow composition.
    monkeypatch.setattr(
        generate,
        "_dry_run_background",
        lambda style_name, aspect, seed: Image.new("RGB", (64, 64), (seed % 251, 40, 80)),
    )
    monkeypatch.setattr(
        generate.compose,
        "render",
        lambda compose_input: compose_input.background,
    )
    return tmp_path / "out"


def run_quote(headline, *, dry_run=True):
    return generate.run(
        style_name="nature",
        template_name="editorial",
        quotes=[Quote(headline, None)],
        niche="stoicism",
        seed=42,
        dry_run=dry_run,
    )


def artifacts(result):
    return {
        name: (result.run_dir / name).read_bytes() for name in ("post_001.png", "manifest.json")
    }


def test_same_second_runs_do_not_overwrite_previous_images_or_manifest(output_root):
    first = run_quote("First original quote")
    before = artifacts(first)
    second = run_quote("Second original quote")
    assert first.run_id != second.run_id
    assert first.run_dir != second.run_dir
    assert first.run_dir.parent == second.run_dir.parent == output_root
    assert artifacts(first) == before
    assert (
        json.loads((first.run_dir / "manifest.json").read_text())["items"][0]["headline"]
        == "First original quote"
    )
    assert (
        json.loads((second.run_dir / "manifest.json").read_text())["items"][0]["headline"]
        == "Second original quote"
    )


def test_parallel_same_second_runs_have_distinct_complete_artifacts(output_root):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run_quote, [f"Original {i}" for i in range(8)]))
    assert len({r.run_dir for r in results}) == 8
    for i, result in enumerate(results):
        assert result.run_dir.parent == output_root
        assert (result.run_dir / "post_001.png").read_bytes().startswith(b"\x89PNG")
        assert (
            json.loads((result.run_dir / "manifest.json").read_text())["items"][0]["headline"]
            == f"Original {i}"
        )


def test_random_suffix_collision_retries_and_preserves_previous_run(output_root, monkeypatch):
    suffixes = iter(["a" * 12, "a" * 12, "b" * 12])
    monkeypatch.setattr(generate.secrets, "token_hex", lambda n: next(suffixes))
    first = run_quote("Older")
    before = artifacts(first)
    second = run_quote("Newer")
    assert first.run_dir.name.endswith("a" * 12)
    assert second.run_dir.name.endswith("b" * 12)
    assert artifacts(first) == before


def test_exhausted_suffix_collisions_do_not_modify_existing_run(output_root, monkeypatch):
    monkeypatch.setattr(generate.secrets, "token_hex", lambda n: "c" * 12)
    first = run_quote("Original")
    before = artifacts(first)
    with pytest.raises(FileExistsError, match="unused output directory"):
        run_quote("Different")
    assert artifacts(first) == before
    assert len(list(output_root.iterdir())) == 1


def test_manifest_can_never_replace_an_existing_file(output_root):
    first = run_quote("Protected")
    before = artifacts(first)
    with pytest.raises(FileExistsError):
        generate._write_manifest(
            first,
            style_name="nature",
            template_name="editorial",
            aspect="4:5",
            niche="stoicism",
            variations=1,
            dry_run=True,
            scene_override=None,
            quality="medium",
        )
    assert artifacts(first) == before


def test_manifest_seed_has_explicit_nonprovider_scope(output_root):
    result = run_quote("Dry run")
    manifest = json.loads((result.run_dir / "manifest.json").read_text())
    assert manifest["items"][0]["seed_scope"] == "dry_run_background_only"
    assert manifest["reproducibility"]["provider_image_replayable_by_seed"] is False
    assert manifest["reproducibility"]["seed_applies_to"] == "dry_run_backgrounds"


def test_provider_mode_does_not_claim_replayability(output_root, monkeypatch):
    monkeypatch.setattr(
        generate.Config,
        "load",
        classmethod(lambda cls: Config("synthetic-test-only", None, output_root)),
    )

    class NoNetworkOpenAI:
        def __init__(self, *, api_key):
            assert api_key == "synthetic-test-only"

    monkeypatch.setattr(generate, "OpenAI", NoNetworkOpenAI)
    monkeypatch.setattr(
        generate,
        "_generate_background",
        lambda **kwargs: Image.new("RGB", (64, 64), (33, 44, 55)),
    )
    result = run_quote("Synthetic provider", dry_run=False)
    manifest = json.loads((result.run_dir / "manifest.json").read_text())
    assert manifest["items"][0]["seed_scope"] == "not_applied_to_provider"
    assert manifest["reproducibility"]["seed_applies_to"] == "none"
    assert manifest["reproducibility"]["provider_image_replayable_by_seed"] is False
