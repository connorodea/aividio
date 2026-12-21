"""scripts/effects_pack.py: library curation, stable ids, dedupe, normalisation and the provenance manifest."""

import json
from pathlib import Path

import pytest

from tests.effects_fixtures import load_pack_module

pk = load_pack_module()
COMMITTED = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "assets" / "effects-manifest.json"


def test_slugify_and_ids():
    assert pk.slugify("PGS _ Cinematic Tones 01") == "pgs-cinematic-tones-01"
    assert pk.base_id("lut", "a/PGS _ Cinematic Tones 01.cube") == "lut-pgs-cinematic-tones-01"
    assert pk.base_id("font", "f/RalewayBlack-8VzB.ttf") == "font-ralewayblack"
    assert pk.base_id("font", "f/RalewayLight.ttf") == "font-ralewaylight"
    assert pk.base_id("transition", "t/FG_Transition_04_M.mp4") == "transition-fg-transition-04-m"


def test_assign_ids_is_stable_and_resolves_clashes():
    a = pk.Source("FONTS/Tibet-RzLE.ttf", "font", "a" * 64)
    b = pk.Source("FONTS/Tibet-rRl9.ttf", "font", "b" * 64)
    c = pk.Source("FONTS/Gila-qZBPV.ttf", "font", "c" * 64)
    ids = pk.assign_ids([a, b, c])
    assert ids == pk.assign_ids([c, b, a])
    assert ids["c" * 64] == "font-gila"
    assert {ids["a" * 64], ids["b" * 64]} == {"font-tibet-aaaaaa", "font-tibet-bbbbbb"}


@pytest.mark.parametrize(
    "rel,kind",
    [
        ("FILM_FUSION/TRANSITIONS/FG_Transition_05_S.mp4", "transition"),
        ("VIDMATION/overlays/Transitions/GE_Transition_01_S-Top.mp4", "transition"),
        ("FILM_FUSION/OVERLAYS/Film Burn Transition 2.mp4", "transition"),
        ("FILM_FUSION/OVERLAYS/16mm FILM GRAIN.mp4", "overlay"),
        ("FILM_FUSION/OVERLAYS/8MM FRAME.png", "overlay"),
        ("VIDEO_AUTOMATION/grain:scratch_overlay/Dirt vintage film.mp4", "overlay"),
        ("FILM_FUSION/SFX/light-switch-tap-2585.wav", "sfx"),
        ("FILM_FUSION/BG_MUSIC/dark_meditations.mp3", "music"),
        ("FILM_FUSION/MOTION TEMPLATES/LUTS/Vintage LUT/Vintage LUTs/Vintage LUT 01.cube", "lut"),
        ("FILM_FUSION/FONTS/_fonts (.ttf)/Jumbo-yYwV.ttf", "font"),
        ("FILM_FUSION/MOTION TEMPLATES/TITLES/x/title.mov", None),
        ("FILM_FUSION/STOCK_FOOTAGE/clip.mp4", None),
        ("FILM_FUSION/_OUTPUT/render.mp4", None),
        ("FILM_FUSION/OVERLAYS/.DS_Store", None),
        ("FILM_FUSION/OVERLAYS/notes.txt", None),
        ("FILM_FUSION/SFX/clip.mp4", None),
        ("VIDMATION/images/1.jpeg", None),
    ],
)
def test_classify(rel, kind):
    assert pk.classify(rel) == kind


@pytest.mark.parametrize(
    "luma,alpha,blend",
    [
        (16, False, "screen"),
        (69, False, "screen"),
        (128, False, "overlay"),
        (200, False, "multiply"),
        (128, True, "alpha"),
    ],
)
def test_blend_from_brightness(luma, alpha, blend):
    assert pk.blend_for("overlay", luma, alpha) == blend


def test_fit_rotates_landscape_film_but_keeps_scanlines_and_text_upright():
    assert pk.fit_for("x/FG_Transition_04_M.mp4", 3840, 2160) == "rotate"
    assert pk.fit_for("x/GE_Transition_01_S-Top.mp4", 3840, 2160) == "cover"
    assert pk.fit_for("x/Nostalgic VHS Still Frame Noise.mp4", 1920, 1080) == "cover"
    assert pk.fit_for("x/portrait.mp4", 1080, 1920) == "cover"
    assert "transpose=1" in pk.video_filter("rotate") and "transpose" not in pk.video_filter("cover")


def test_validate_cube(tmp_path):
    good = tmp_path / "good.cube"
    good.write_text("# c\nTITLE x\nLUT_3D_SIZE 2\n" + "0 0 0\n" * 8)
    assert pk.validate_cube(good) == 2
    short = tmp_path / "short.cube"
    short.write_text("LUT_3D_SIZE 2\n0 0 0\n")
    with pytest.raises(ValueError, match="rows"):
        pk.validate_cube(short)
    missing = tmp_path / "none.cube"
    missing.write_text("0 0 0\n")
    with pytest.raises(ValueError, match="LUT_3D_SIZE"):
        pk.validate_cube(missing)


def test_build_manifest_is_sorted_counted_and_rejects_duplicates():
    entries = [
        {"id": "sfx-b", "kind": "sfx", "size_bytes": 2},
        {"id": "font-a", "kind": "font", "size_bytes": 1},
    ]
    m = pk.build_manifest(entries, [{"source": "z", "reason": "r"}])
    assert [e["id"] for e in m["assets"]] == ["font-a", "sfx-b"]
    assert m["counts"] == {"font": 1, "sfx": 1} and m["total_bytes"] == 3
    assert m["license"] == "attested-by-owner-2026-10-24"
    with pytest.raises(ValueError, match="duplicate"):
        pk.build_manifest(entries + [{"id": "font-a", "kind": "font", "size_bytes": 1}], [])


def test_discover_dedupes_by_sha_and_skips_reencodes(tmp_path, monkeypatch):
    (tmp_path / "FILM_FUSION" / "OVERLAYS").mkdir(parents=True)
    (tmp_path / "VIDMATION" / "overlays" / "Film Matte").mkdir(parents=True)
    (tmp_path / "FILM_FUSION" / "OVERLAYS" / "Dirt.mp4").write_bytes(b"same")
    (tmp_path / "VIDMATION" / "overlays" / "Film Matte" / "Dirt.mp4").write_bytes(b"same")
    (tmp_path / "FILM_FUSION" / "OVERLAYS" / "Dirt_encoded.mp4").write_bytes(b"other")
    monkeypatch.setitem(pk.REENCODES, "FILM_FUSION/OVERLAYS/Dirt_encoded.mp4", "re-encode of Dirt.mp4")
    sources, skipped = pk.discover(tmp_path)
    assert [s.rel for s in sources] == ["FILM_FUSION/OVERLAYS/Dirt.mp4"]
    assert sources[0].also_at == ["VIDMATION/overlays/Film Matte/Dirt.mp4"]
    assert skipped == [{"source": "FILM_FUSION/OVERLAYS/Dirt_encoded.mp4", "reason": "re-encode of Dirt.mp4"}]


@pytest.mark.render
def test_built_pack_is_normalised(effects_pack):
    from video_studio.render import probe

    out, manifest = effects_pack
    by_id = {a["id"]: a for a in manifest["assets"]}
    assert manifest["counts"] == {"font": 1, "lut": 1, "music": 1, "overlay": 3, "sfx": 2, "transition": 2}
    assert by_id["transition-fg-flash-s"]["blend"] == "screen"
    assert by_id["transition-fg-gate-m"]["blend"] == "multiply"
    assert by_id["transition-fg-flash-s"]["sfx"] == "sfx-fg-flash-s"
    assert by_id["overlay-16mm-grain"]["blend"] == "overlay"
    assert by_id["overlay-dirt-film"]["blend"] == "screen"
    assert by_id["overlay-dirt-film"]["also_at"] == ["VIDEO_AUTOMATION/grain:scratch_overlay/Dirt film.mp4"]
    assert by_id["overlay-frame"]["still"] and by_id["overlay-frame"]["blend"] == "alpha"
    assert by_id["font-dejavubold"]["family"] == "DejaVu Sans"
    assert any(s["source"].endswith("Broken.cube") and "unusable" in s["reason"] for s in manifest["skipped"])
    assert not any("STOCK_FOOTAGE" in a["source"] for a in manifest["assets"])
    for a in manifest["assets"]:
        assert a["license"] == "attested-by-owner-2026-10-24"
        assert (out / a["path"]).stat().st_size == a["size_bytes"]
        assert pk.sha256_file(out / a["path"]) == a["sha256"]
        if a["kind"] in ("transition", "overlay"):
            assert (a["width"], a["height"]) == (1080, 1920)
    for aid in ("transition-fg-flash-s", "overlay-dirt-film"):
        v = next(s for s in probe(out / by_id[aid]["path"])["streams"] if s["codec_type"] == "video")
        assert (v["width"], v["height"], v["pix_fmt"], v["avg_frame_rate"]) == (1080, 1920, "yuv420p", "30/1")
    for aid in ("sfx-click", "sfx-fg-flash-s", "music-bed"):
        a = next(s for s in probe(out / by_id[aid]["path"])["streams"] if s["codec_type"] == "audio")
        assert int(a["sample_rate"]) == 48000
    assert json.loads((out / "effects-manifest.json").read_text()) == manifest


@pytest.mark.render
def test_rebuild_uses_cache_and_prunes_stale_files(effects_pack, tmp_path):
    out, manifest = effects_pack
    lib = out.parent / "library"
    stale = out / "fonts" / "font-renamed.ttf"
    stale.write_bytes(b"x")
    before = {a["id"]: (out / a["path"]).stat().st_mtime_ns for a in manifest["assets"]}
    again = pk.build_pack(lib, out, log=lambda m: pytest.fail(f"re-encoded: {m}"))
    assert again == manifest
    assert {a["id"]: (out / a["path"]).stat().st_mtime_ns for a in again["assets"]} == before
    assert not stale.exists()


def test_main_refuses_output_inside_library(tmp_path, capsys):
    (tmp_path / "lib").mkdir()
    assert pk.main(["--source", str(tmp_path / "lib"), "--out", str(tmp_path / "lib" / "pack")]) == 2
    assert pk.main(["--source", str(tmp_path / "nope"), "--out", str(tmp_path / "pack")]) == 2
    assert "library not found" in capsys.readouterr().err


def test_committed_manifest_has_provenance_for_every_asset():
    m = json.loads(COMMITTED.read_text())
    ids = [a["id"] for a in m["assets"]]
    assert len(ids) == len(set(ids)) and m["counts"]["transition"] >= 10 and m["counts"]["lut"] >= 30
    for a in m["assets"]:
        assert a["license"] == "attested-by-owner-2026-10-24"
        assert len(a["sha256"]) == len(a["source_sha256"]) == 64
        assert a["size_bytes"] > 0 and a["source"] and not a["source"].startswith("/")
        assert a["path"].startswith(f"{a['kind'] if a['kind'] in ('sfx', 'music') else a['kind'] + 's'}/")
    assert len({a["source_sha256"] for a in m["assets"] if a["kind"] != "sfx"}) == sum(
        1 for a in m["assets"] if a["kind"] != "sfx"
    )
