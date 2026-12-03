"""Tests for the upload idempotency ledger (loaded by path, no heavy deps)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_DEDUPE_PATH = (
    Path(__file__).resolve().parents[2]
    / "src" / "vidmation" / "services" / "youtube" / "dedupe.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("_yt_dedupe", _DEDUPE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_yt_dedupe"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_unknown_key_not_uploaded(tmp_path):
    mod = _load()
    ledger = mod.UploadLedger(tmp_path / "published.json")
    assert ledger.already_uploaded("vid1") is False
    assert ledger.youtube_id_for("vid1") is None


def test_mark_then_detected_and_persisted(tmp_path):
    mod = _load()
    path = tmp_path / "sub" / "published.json"
    ledger = mod.UploadLedger(path)
    ledger.mark_uploaded("vid1", "YT_ABC")

    assert ledger.already_uploaded("vid1") is True
    assert ledger.youtube_id_for("vid1") == "YT_ABC"
    # a fresh instance reads the same file back
    assert mod.UploadLedger(path).already_uploaded("vid1") is True


def test_corrupt_file_is_tolerated(tmp_path):
    mod = _load()
    path = tmp_path / "published.json"
    path.write_text("{not json", encoding="utf-8")
    ledger = mod.UploadLedger(path)
    assert ledger.already_uploaded("x") is False  # no crash
    ledger.mark_uploaded("x", "YT1")              # overwrites cleanly
    assert ledger.youtube_id_for("x") == "YT1"
