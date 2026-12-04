"""Tests for the upload idempotency ledger (loaded by path, no heavy deps)."""

from __future__ import annotations

import importlib.util
import json
import multiprocessing
import sys
from pathlib import Path

import pytest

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


def _claim_in_process(path, key, ready, start, outcomes):
    mod = _load()
    ledger = mod.UploadLedger(path)
    ready.put(key)
    if not start.wait(timeout=15):
        return
    try:
        outcomes.put((key, ledger.claim(key)))
    except mod.UploadLedgerError as exc:
        outcomes.put((key, str(exc)))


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


def test_claim_persists_until_completed(tmp_path):
    mod = _load()
    path = tmp_path / "published.json"
    assert mod.UploadLedger(path).claim("vid1") is None

    reopened = mod.UploadLedger(path)
    assert reopened.already_uploaded("vid1") is False
    assert reopened.youtube_id_for("vid1") is None
    with pytest.raises(mod.UploadLedgerError, match="already in flight"):
        reopened.claim("vid1")

    reopened.mark_uploaded("vid1", "YT1")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["vid1"]) == {"youtube_id", "uploaded_at"}
    assert mod.UploadLedger(path).claim("vid1") == "YT1"


def test_claim_reads_legacy_completed_entry(tmp_path):
    mod = _load()
    path = tmp_path / "published.json"
    legacy_data = '{"vid1": {"youtube_id": "YT1", "uploaded_at": "2026-10-01T14:01:00+00:00"}}'
    path.write_text(legacy_data, encoding="utf-8")

    ledger = mod.UploadLedger(path)
    assert ledger.claim("vid1") == "YT1"
    assert path.read_text(encoding="utf-8") == legacy_data


@pytest.mark.parametrize("keys", [("vid1", "vid1"), ("vid1", "vid2")])
def test_processes_claim_without_losing_reservations(tmp_path, keys):
    mod = _load()
    path = tmp_path / "published.json"
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    start = context.Event()
    outcomes = context.Queue()
    workers = [context.Process(target=_claim_in_process, args=(path, key, ready, start, outcomes)) for key in keys]
    try:
        for worker in workers:
            worker.start()
        assert sorted(ready.get(timeout=15) for _ in workers) == sorted(keys)
        start.set()
        results = [outcomes.get(timeout=15) for _ in workers]
        for worker in workers:
            worker.join(timeout=15)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        ready.close()
        outcomes.close()

    if keys[0] == keys[1]:
        assert results.count((keys[0], None)) == 1
        error = next(result for _, result in results if result is not None)
        assert "already in flight" in error
    else:
        assert set(results) == {(key, None) for key in keys}

    for key in set(keys):
        with pytest.raises(mod.UploadLedgerError, match="already in flight"):
            mod.UploadLedger(path).claim(key)


@pytest.mark.parametrize("invalid_data", [b"{not json", b"\xff", b"[]", b'{"vid1": null}', b'{"vid1": {}}'])
def test_corrupt_file_is_preserved(tmp_path, invalid_data):
    mod = _load()
    path = tmp_path / "published.json"
    path.write_bytes(invalid_data)
    ledger = mod.UploadLedger(path)
    assert ledger.already_uploaded("x") is False
    assert ledger.youtube_id_for("x") is None
    with pytest.raises(mod.UploadLedgerError, match="Malformed upload ledger"):
        ledger.claim("x")
    with pytest.raises(mod.UploadLedgerError, match="Malformed upload ledger"):
        ledger.mark_uploaded("x", "YT1")
    assert path.read_bytes() == invalid_data


def test_failed_write_preserves_ledger_and_cleans_temporary_file(tmp_path, monkeypatch):
    mod = _load()
    path = tmp_path / "published.json"
    ledger = mod.UploadLedger(path)
    ledger.mark_uploaded("vid1", "YT1")
    original = path.read_bytes()
    original_files = set(tmp_path.iterdir())

    def fail_replace(*_args):
        raise OSError("replace failed")

    monkeypatch.setattr(mod.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        ledger.claim("vid2")
    assert path.read_bytes() == original
    assert set(tmp_path.iterdir()) == original_files
