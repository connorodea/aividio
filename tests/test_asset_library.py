import json
import uuid

import pytest

from video_studio import asset_library as al
from video_studio.providers.base import MediaResult
from video_studio.timeline import Provenance


def _clip(path):
    path.write_bytes(b"x")
    return path


def test_library_dir_is_per_tenant(tmp_path):
    a, b = uuid.uuid4(), uuid.uuid4()
    assert al.library_dir(tmp_path, a) != al.library_dir(tmp_path, b)
    assert str(a) in str(al.library_dir(tmp_path, a))


def test_missing_or_empty_library_gives_no_fetch(tmp_path):
    assert al.library_fetch(tmp_path / "nope") is None
    (tmp_path / "empty").mkdir()
    assert al.library_fetch(tmp_path / "empty") is None


def test_filename_words_are_tags_and_best_match_wins(tmp_path):
    _clip(tmp_path / "ocean-waves-sunset.mp4")
    _clip(tmp_path / "coffee_beans.mov")
    fetch = al.library_fetch(tmp_path)
    got = fetch("ocean", 0, tmp_path / "out")
    assert got.path == tmp_path / "ocean-waves-sunset.mp4"
    assert got.kind == "video"
    assert got.provenance.source == "tenant-library"
    assert fetch("coffee beans", 1, tmp_path / "out").path == tmp_path / "coffee_beans.mov"


def test_sidecar_tags_license_and_author(tmp_path):
    _clip(tmp_path / "clip001.mp4")
    (tmp_path / "clip001.json").write_text(
        json.dumps({"tags": ["Mountain", "snow"], "license": "CC0", "author": "Ana"})
    )
    got = al.library_fetch(tmp_path)("mountains", 0, tmp_path / "out")
    assert got.path.name == "clip001.mp4"
    assert (got.provenance.license, got.provenance.author) == ("CC0", "Ana")


def test_no_match_raises_so_the_chain_can_fall_through(tmp_path):
    _clip(tmp_path / "ocean.mp4")
    with pytest.raises(LookupError):
        al.library_fetch(tmp_path)("volcano", 0, tmp_path / "out")


def test_non_video_files_and_bad_sidecars_are_ignored(tmp_path):
    _clip(tmp_path / "ocean.txt")
    _clip(tmp_path / "forest.mp4")
    (tmp_path / "forest.json").write_text("{not json")
    fetch = al.library_fetch(tmp_path)
    assert fetch("forest", 0, tmp_path / "out").path.name == "forest.mp4"
    with pytest.raises(LookupError):
        fetch("ocean", 0, tmp_path / "out")


def test_chain_prefers_library_then_falls_back(tmp_path):
    calls = []
    stock_result = MediaResult(tmp_path / "s.mp4", "video", Provenance(source="pexels", license="Pexels License"))

    def stock(query, index, out_dir):
        calls.append(query)
        return stock_result

    _clip(tmp_path / "ocean.mp4")
    chained = al.chain_fetch(al.library_fetch(tmp_path), None, stock)
    assert chained("ocean", 0, tmp_path).provenance.source == "tenant-library"
    assert calls == []
    assert chained("volcano", 1, tmp_path) is stock_result
    assert calls == ["volcano"]


def test_chain_of_nothing_is_none_and_all_failing_raises(tmp_path):
    assert al.chain_fetch(None, None) is None

    def boom(query, index, out_dir):
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        al.chain_fetch(boom)("x", 0, tmp_path)


def test_clip_container_refusal_does_not_echo_the_filename(tmp_path):
    clip = tmp_path / "SEC9-MARKER-do-not-echo-7f3a.mp4"
    clip.write_bytes(b"this is not a video")
    with pytest.raises(al.AssetRejected) as exc:
        al.clip_container(clip)
    assert "SEC9-MARKER" not in str(exc.value)
