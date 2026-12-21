from pathlib import Path

import pytest

from video_studio.anim.timing import _whisper_available


@pytest.mark.parametrize("missing", [None, "model.bin", "config.json", "tokenizer.json", "empty-model"])
def test_whisper_readiness_uses_offline_resolved_snapshot(monkeypatch, tmp_path: Path, missing):
    import faster_whisper.utils

    snapshot = tmp_path / "selected-hf-cache" / "snapshot"
    snapshot.mkdir(parents=True)
    for name in ("model.bin", "config.json", "tokenizer.json"):
        if name != missing:
            (snapshot / name).write_text("" if missing == "empty-model" and name == "model.bin" else "fixture")
    calls = []

    def resolve(model, **kwargs):
        calls.append((model, kwargs))
        return str(snapshot)

    monkeypatch.setattr(faster_whisper.utils, "download_model", resolve)
    assert _whisper_available("tiny.en") is (missing is None)
    assert calls == [("tiny.en", {"local_files_only": True})]


def test_whisper_readiness_rejects_missing_snapshot_without_download(monkeypatch):
    import faster_whisper.utils

    def missing(model, *, local_files_only):
        assert local_files_only is True
        raise FileNotFoundError(model)

    monkeypatch.setattr(faster_whisper.utils, "download_model", missing)
    assert _whisper_available("tiny.en") is False
