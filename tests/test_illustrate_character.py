"""The doodle character sheet and lock checker run entirely offline."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.illustrate.character import (
    CharacterSheet,
    OfflineSameCharacterScorer,
    SameCharacterScorer,
    check_fragment,
    default_sheet,
    lock_episode,
)
from video_studio.illustrate.sanitize import UnsafeSvgError

FIXTURES = Path(__file__).parent / "fixtures" / "illustrate"
PROTOTYPE_SCENES = Path("/Users/connorodea/faceless-factory/projects/animals-mirror-test/scenes")
BUST = (
    '<g transform="translate(960 440) scale(2.6)">'
    '<path d="M-125 270 Q-120 75 0 55 Q120 75 125 270 Z" fill="#e0857a" stroke="#1d1d1d" stroke-width="3"/>'
    '<use href="#head-curious"/></g>'
)


def sheet_with(**changes) -> CharacterSheet:
    return CharacterSheet.model_validate(default_sheet().model_dump() | changes)


@pytest.mark.parametrize("filename", ["s004.svgfrag", "s008.svgfrag", "s011.svgfrag"])
def test_committed_scene_passes_default_sheet(filename):
    report = check_fragment((FIXTURES / filename).read_text(encoding="utf-8"), default_sheet())
    assert report.passed, report.violations


@pytest.mark.skipif(not PROTOTYPE_SCENES.is_dir(), reason="local prototype scenes are unavailable")
def test_all_local_prototype_scenes_against_default_sheet():
    fragments = {path.name: path.read_text(encoding="utf-8") for path in sorted(PROTOTYPE_SCENES.glob("*.svgfrag"))}
    assert fragments
    report = lock_episode(fragments, default_sheet())
    # Close-ups vary shirt colour within the palette (as the reference format does), so every scene passes.
    findings = {name: scene.violations for name, scene in report.scenes.items() if not scene.passed}
    assert findings == {}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"heads": ("head-missing",)}, "unknown doodle kit ID 'head-missing'"),
        ({"heads": ()}, "at least 1 item"),
        ({"bodies": ("head-happy",)}, "unknown doodle kit ID 'head-happy'"),
        ({"props": ("prop-missing",)}, "unknown doodle kit ID 'prop-missing'"),
        ({"shirt_fills": ("#abcdef",)}, "shirt_fills"),
        ({"shirt_fills": ()}, "at least 1 item"),
        ({"shirt_fills": ("#e0857a", "#e0857a")}, "must not repeat"),
        ({"stroke_width": {"min": 9, "max": 6}}, "min must be at most max"),
        ({"glasses": "yes"}, "glasses"),
    ],
)
def test_sheet_refuses_invalid_values(changes, message):
    with pytest.raises(ValidationError, match=message):
        sheet_with(**changes)


def test_sheet_is_frozen_and_copies_input_arrays():
    heads = ["head-curious"]
    sheet = sheet_with(heads=heads)
    heads.append("head-happy")
    assert sheet.heads == ("head-curious",)
    with pytest.raises(ValidationError, match="frozen"):
        sheet.shirt_fills = ("#9fbf9a",)
    with pytest.raises(ValidationError, match="frozen"):
        sheet.stroke_width.min = 4


def test_restricted_sheet_refuses_a_disallowed_head():
    sheet = sheet_with(heads=["head-happy"])
    report = check_fragment('<use href="#head-neutral"/>', sheet)
    assert report.violations == ("head-neutral is not allowed by the sheet",)


def test_brief_close_up_checks_fill_and_scaled_stroke():
    sheet = sheet_with(shirt_fills=("#e0857a",))
    assert check_fragment(BUST, sheet).passed
    report = check_fragment(BUST.replace("#e0857a", "#9fbf9a"), sheet)
    assert report.violations == ("close-up shirt fill #9fbf9a is not an allowed shirt colour",)
    assert check_fragment(BUST.replace("#e0857a", "#123456"), default_sheet()).violations == (
        "close-up shirt fill #123456 is not an allowed shirt colour",
    )
    report = check_fragment(BUST.replace('stroke-width="3"', 'stroke-width="2"'), sheet)
    assert report.violations == ("close-up shirt stroke-width 2 (scaled to 5.2) must be 6–8",)


def test_close_up_can_use_a_local_head_alias_and_an_open_trim_path():
    fragment = BUST.replace(
        '<use href="#head-curious"/>', '<path d="M-115 200 Q0 265 115 200" fill="none"/><use href="#face"/>'
    )
    fragment += '<use id="face" href="#head-curious"/>'
    report = check_fragment(fragment.replace("#e0857a", "#9fbf9a"), sheet_with(shirt_fills=("#e0857a",)))
    assert report.violations == ("close-up shirt fill #9fbf9a is not an allowed shirt colour",)


def test_body_stroke_uses_inline_style_over_presentation_attribute():
    fragment = '<g stroke="#9fbf9a"><use href="#body-stand" stroke-width="7" style="stroke-width: 9px"/></g>'
    report = check_fragment(fragment, default_sheet())
    assert report.violations == (
        "body-stand stroke #9fbf9a must be #1d1d1d",
        "body-stand stroke-width 9px must be 6–8",
    )


@pytest.mark.parametrize("white", ["#fff", "#FFFFFF", "white", "rgb(255 255 255)"])
def test_rejects_a_hand_drawn_head_imitation(white):
    report = check_fragment(f'<g style="fill: {white}"><circle r="70"/></g>', default_sheet())
    assert report.violations == ("hand-drawn head imitation: white circle with radius 60–80",)


def test_disallowed_body_is_found_in_each_expanded_local_reference():
    fragment = '<use href="#pose"/><use id="pose" href="#actor"/><g id="actor"><use href="#body-shrug"/></g>'
    report = check_fragment(fragment, sheet_with(bodies=["body-stand"]))
    assert report.violations == ("body-shrug is not allowed by the sheet",) * 3


def test_non_character_art_and_optional_props():
    fragment = (
        '<path d="M0 880 H1920 V1080 H0 Z" fill="#a3a3a3" stroke-width="10"/>'
        '<circle r="70" fill="#f4c19c"/><circle r="20" fill="white"/><use href="#prop-clock"/>'
        '<use href="#head-happy"/>'
    )
    assert check_fragment(fragment, default_sheet()).passed
    assert check_fragment(fragment, sheet_with(props=["prop-clock"])).passed
    assert check_fragment(fragment, sheet_with(props=[])).violations == ("prop-clock is not allowed by the sheet",)


def test_episode_report_keeps_every_scene_and_unsafe_fragments_fail():
    sheet = sheet_with(heads=["head-happy"])
    fragments = {"ok": '<use href="#head-happy"/>', "mismatch": '<use href="#head-sad"/>', "unsafe": "<script/>"}
    with pytest.raises(UnsafeSvgError):
        check_fragment(fragments["unsafe"], sheet)
    result = lock_episode(fragments, sheet)
    assert not result.passed
    assert {name: r.passed for name, r in result.scenes.items()} == {"ok": True, "mismatch": False, "unsafe": False}
    assert result.scenes["unsafe"].violations == ("unsafe SVG: element is not allowed",)
    assert lock_episode({"ok": fragments["ok"]}, sheet).passed


def test_offline_scorer_represents_unscored_frames():
    scorer: SameCharacterScorer = OfflineSameCharacterScorer()
    assert scorer.score(Path("sheet.png"), {"beat1": Path("beat1.png")}) is None
