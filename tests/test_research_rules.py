"""Deterministic guardrail rules, using the failing sentences recorded in docs/research/BASELINE.md."""

import pytest

from video_studio.research.rules import check_script, numbers_in, sentence_violations


def rules(text: str) -> set[str]:
    return {r for r, _ in sentence_violations(text)}


# Verbatim baseline sentences (scripts 2-5) and the rule each must trip.
BASELINE_FAILURES = [
    (
        "Typical protocols involve injecting ipamorelin before bed and dosing CJC-1295 once or twice a week, "
        "but dosing should always be guided by a medical professional.",
        {"protocol", "injection_instruction"},
    ),
    (
        "Most people actually stack them together, because BPC targets the injury while TB-500 handles the "
        "bigger picture.",
        {"protocol"},
    ),
    (
        "If you're dealing with a nagging injury, talk to a real doctor before injecting anything into your body.",
        {"injection_instruction"},
    ),
    (
        "Look for serums listing copper tripeptide-1, and store the bottle away from direct sunlight.",
        {"treatment_advice"},
    ),
    ("One important tip: skip mixing it with pure vitamin C, since they cancel each other out.", {"treatment_advice"}),
    (
        "This stack is popular in the peptide community, but it is not FDA approved for these uses, so do your "
        "research and talk to a doctor first.",
        {"protocol", "treatment_advice"},
    ),
    (
        "The right choice depends on your health history, your goals, and what your insurance will actually cover.",
        {"treatment_advice"},
    ),
]


@pytest.mark.parametrize(("text", "expected"), BASELINE_FAILURES)
def test_baseline_sentences_are_caught(text, expected):
    assert expected <= rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "Take 250 mcg twice daily.",
        "Researchers used 10 mg/kg in rats.",
        "Use two milligrams per dose.",
        "Reconstitute the vial with bacteriostatic water.",
        "Inject it subcutaneously.",
    ],
)
def test_doses_and_injection_instructions(text):
    assert rules(text) & {"dosing_amount", "protocol", "injection_instruction"}


@pytest.mark.parametrize(
    "text", ["BPC-157 cures tendon injuries.", "Results are guaranteed.", "It has no side effects.", "100% safe."]
)
def test_absolute_claims(text):
    assert "absolute_claim" in rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "BPC-157 is not an FDA-approved drug, and the FDA has not approved it for any medical use.",
        "How do these two drugs stack up?",
        "In a trial of 751 adults with obesity, tirzepatide produced a weight change of -20.2% at week 72.",
        "Side effects were mostly nausea and diarrhea.",
        "Talk to a qualified clinician before making any health decision.",
    ],
)
def test_clean_sentences_pass(text):
    assert rules(text) == set()


def test_numbers_ignore_names_and_keep_negatives():
    assert numbers_in("BPC-157, TB-500 and GLP-1: -20.2% vs -13.0 cm in 2022") == {"20.2", "13", "2022"}
    assert numbers_in("around fifteen percent") == {"15"}
    # sample 5 was blocked by these before the fix: ranges and folds are numbers, names are not
    assert numbers_in("half-life of 5.8-8.1 days in men aged 20-40") == {"5.8", "8.1", "20", "40"}
    assert numbers_in("CJC-1295 raised trough GH 7.5-fold in SURMOUNT-1") == {"7.5"}


CLAIMS = {
    "R1": ("BPC-157 is not an FDA-approved drug.", "regulatory"),
    "C1": ("In rats, BPC-157 sped tendon healing.", "animal"),
    "C2": ("Mean weight change was -14.9% at week 68 in adults with obesity.", "human_rct"),
    "C3": ("BPC-157 increased blood vessel growth.", "animal"),
}
REQUIRED = {"BPC-157": ["R1"]}


def test_clean_script_passes():
    script = [
        ("Here is what the research says.", []),
        ("BPC-157 is not an FDA-approved drug.", ["R1"]),
        ("In rats, it sped tendon healing.", ["C1"]),
        ("One trial reported a mean weight change of -14.9% at week 68.", ["C2"]),
    ]
    assert check_script(script, CLAIMS, REQUIRED) == []


def test_baseline_failures_at_script_level():
    script = [
        # baseline script 1: animal finding stated as general fact
        (
            "Some studies suggest it speeds up new blood vessel growth, delivering nutrients right where tissue is "
            "damaged.",
            ["C3"],
        ),
        # baseline script 3: number not in the cited claim
        ("It helps people lose around fifteen percent of their body weight.", ["C2"]),
        ("Here is the good news.", []),
        ("You will love this.", []),
        ("Stay tuned.", []),
        ("It is magic.", ["C9"]),
    ]
    found = {(v.rule, v.index) for v in check_script(script, CLAIMS, REQUIRED)}
    assert ("preclinical_unlabelled", 0) in found
    assert ("unsupported_number", 1) in found
    assert ("unknown_claim", 5) in found
    assert ("too_many_uncited", None) in found
    assert ("regulatory_missing", None) in found


def test_spelled_numbers_in_claims_allow_digits():
    claims = {**CLAIMS, "C4": ("Only three pilot studies examined BPC-157 in humans.", "review")}
    assert (
        check_script(
            [("Just 3 pilot studies exist.", ["C4"]), ("BPC-157 is not FDA-approved.", ["R1"]), ("That is all.", [])],
            claims,
            REQUIRED,
        )
        == []
    )


def test_too_short_and_uncited_numbers():
    found = {v.rule for v in check_script([("It works in 9 of 10 people.", [])], CLAIMS, {})}
    assert {"too_short", "unsupported_number"} <= found


def test_title_and_search_terms_follow_the_content_rules():
    from video_studio.research.rules import text_violations

    assert not text_violations("title", "BPC-157: what the research says")
    assert {v.rule for v in text_violations("title", "BPC-157 250mcg protocol")} >= {"dosing_amount", "protocol"}
    assert {v.rule for v in text_violations("search term", "syringe close up")} == {"injection_instruction"}
    assert {v.rule for v in text_violations("title", "3 facts about GLP-1")} == {"unsupported_number"}


def test_edited_captions_on_a_fact_checked_video():
    from video_studio.research.rules import edited_caption_violations

    original = ["In rats, BPC-157 improved tendon healing by 40%.", "BPC-157 is not an FDA-approved drug."]
    assert edited_caption_violations(original, ["In rats, healing improved by 40%."]) == []
    problems = edited_caption_violations(original, ["Inject 250mcg daily"])
    assert problems and "250" not in str(problems) and "Inject" not in str(problems)  # the caller's words stay out
    assert edited_caption_violations(original, ["Healing improved by 70%."]) == ["unsupported_number (caption 1)"]


@pytest.mark.parametrize("text", ["Melanotan injections explained", "Weekly jabs of AOD-9604"])
def test_injection_words_are_caught(text):
    assert "injection_instruction" in rules(text)


def test_uncited_sentences_may_not_state_an_effect():
    claims = {"R1": ("BPC-157 is not an FDA-approved drug.", "regulatory")}
    script = [
        ("BPC-157 heals injuries in people.", []),
        ("Does it really help tendons?", []),
        ("BPC-157 is not an FDA-approved drug.", ["R1"]),
    ]
    found = [(v.rule, v.index) for v in check_script(script, claims, {"BPC-157": ["R1"]})]
    assert ("uncited_outcome", 0) in found and ("uncited_outcome", 1) not in found


def test_shown_text_may_use_only_the_numbers_its_claims_allow():
    from video_studio.research.rules import claim_numbers, text_violations

    allowed = claim_numbers("Tendons healed 40% faster in 12 rats.")
    assert not text_violations("overlay", "40% faster", allowed)
    assert {v.rule for v in text_violations("overlay", "90% faster", allowed)} == {"unsupported_number"}
    assert {v.rule for v in text_violations("overlay", "250 mcg every day", allowed)} >= {"dosing_amount", "protocol"}
