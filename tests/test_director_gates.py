"""Unit tests for the director's deterministic gates and helpers. No network, no rendering."""

import pytest

from tests.director_fixtures import config, deps, settings
from video_studio.align import Word
from video_studio.director import assemble, plan, script, shots, timing
from video_studio.director.context import Ctx, checked, judged
from video_studio.director.llm import CapReached, Director, DirectorConfig, ReplayChat
from video_studio.director.media import _assign, _borrow, _Judged, excluded, mentions
from video_studio.director.models import (
    Angle,
    AngleDecision,
    AnglePlan,
    Brief,
    Candidate,
    DirectorScript,
    Hook,
    HookScore,
    Line,
    Outline,
    Shot,
    ShotChoice,
    ShotList,
    StyleBible,
    Timing,
    Verification,
)
from video_studio.templates import get_template


def ctx(tmp_path, **artifacts) -> Ctx:
    d, _ = deps([])
    c = Ctx(
        topic="octopus brains",
        job_dir=tmp_path,
        settings=settings(tmp_path),
        template=get_template("calm"),
        director=Director(d.chat, config()),
        deps=d,
    )
    c.artifacts.update(artifacts)
    return c


BRIEF = Brief(audience="adults", goal="know", tone="warm", length_s=20, key_message="arms think")
OUTLINE = Outline.model_validate(
    {
        "beats": [
            {"id": "b1", "role": "hook", "purpose": "hook", "start_s": 0, "duration_s": 3},
            {"id": "b2", "role": "point", "purpose": "fact", "start_s": 3, "duration_s": 13},
            {"id": "b3", "role": "close", "purpose": "land", "start_s": 16, "duration_s": 4},
        ]
    }
)


def test_judged_combines_score_and_deterministic_problems():
    assert judged(8.0, 7.0, []).passed
    low = judged(6.0, 7.0, ["weak"], "do better")
    assert not low.passed and "judge score 6.0 is below 7.0" in low.problems and "do better" in low.feedback
    blocked = judged(9.0, 7.0, [], deterministic=["too long"])
    assert not blocked.passed and blocked.problems[0] == "too long"
    skipped = judged(None, 7.0, [])
    assert skipped.passed and skipped.degraded and skipped.score is None
    assert not checked(["x"]).passed and checked([]).passed


def test_brief_length_follows_the_plan_limit(tmp_path):
    c = ctx(tmp_path)
    c.max_duration_ms = 30_000
    lo, hi = plan.length_limits(c)
    assert hi == (30_000 - c.template.tail_ms - plan.SOURCES_RESERVE_MS) // 1000
    assert not plan.gate_brief(c, BRIEF.model_copy(update={"length_s": hi + 5})).passed
    assert plan.gate_brief(c, BRIEF.model_copy(update={"length_s": hi})).passed


def test_extended_brief_needs_template_opt_in_and_explicit_plan(tmp_path):
    c = ctx(tmp_path)
    c.max_duration_ms = 126_000
    assert not plan.gate_brief(c, BRIEF.model_copy(update={"length_s": 120})).passed
    c.template = c.template.model_copy(update={"director_max_narration_s": 180})
    assert plan.gate_brief(c, BRIEF.model_copy(update={"length_s": 120})).passed
    assert not plan.gate_brief(c, BRIEF.model_copy(update={"length_s": 121})).passed
    c.max_duration_ms = None
    assert not plan.gate_brief(c, BRIEF.model_copy(update={"length_s": 120})).passed


def test_impossible_brief_budget_fails_before_provider_call(tmp_path):
    from video_studio.providers.base import ProviderError

    c = ctx(tmp_path)
    c.max_duration_ms = 8000
    assert not plan.gate_brief(c, BRIEF.model_copy(update={"length_s": 10})).passed
    with pytest.raises(ProviderError, match="Plan duration cannot fit") as exc:
        plan.run_brief(c, "")
    assert not exc.value.retryable
    assert c.deps.chat.calls == []


def _plan(texts, chosen=0, on_screen="Arms think"):
    hooks = [Hook(text=t, on_screen=on_screen) for t in texts]
    decision = AngleDecision(hooks=[HookScore(index=i, scores={}, total=8) for i in range(3)], chosen=chosen)
    return AnglePlan(angle=Angle(angle="arms think", hooks=hooks), decision=decision)


def test_hook_gate_rejects_long_duplicate_and_clickbait_hooks(tmp_path):
    c = ctx(tmp_path)
    good = _plan(["Octopus arms think.", "Brains in arms?", "Eight minds."])
    assert plan.gate_angle(c, good).passed
    long = _plan(
        ["one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen", "b x", "c y"]
    )
    assert any("words" in p for p in plan.hook_problems(c, long))
    dup = _plan(["Same hook.", "same hook.", "Other."])
    assert "the three hooks must be different" in plan.hook_problems(c, dup)
    bait = _plan(["You won't believe this octopus.", "b x", "c y"])
    assert any("clickbait" in p for p in plan.hook_problems(c, bait))


def test_outline_gate_checks_structure_and_length(tmp_path):
    c = ctx(tmp_path, brief=BRIEF)
    assert plan.outline_problems(c, OUTLINE) == []
    bad = Outline.model_validate(
        {
            "beats": [
                {"id": "b1", "role": "setup", "purpose": "xxx", "start_s": 0, "duration_s": 6},
                {"id": "b3", "role": "point", "purpose": "yyy", "start_s": 6, "duration_s": 30},
            ]
        }
    )
    problems = " | ".join(plan.outline_problems(c, bad))
    assert "first beat must be the hook" in problems and "last beat must be the close" in problems
    assert "b1..b2" in problems and "target is 20 s" in problems


def _script(*lines):
    return DirectorScript(title="t", lines=[Line(beat=b, text=t, say=s) for b, t, s in lines])


def test_script_gate_catches_unspeakable_text_filler_and_budget(tmp_path):
    c = ctx(tmp_path, outline=OUTLINE)
    words = " ".join(["word"] * 17)
    ok = _script(
        ("b1", "Octopus arms think on their own.", ""),
        ("b2", words, ""),
        ("b2", words + " arms.", ""),
        ("b3", "So each arm is a small mind.", ""),
    )
    assert script.script_problems(c, ok) == []
    bad = _script(("b1", "In this video the XYZ-Pro serum fell.", ""), ("b3", "Bye.", ""), ("b3", "Bye.", ""))
    problems = " | ".join(script.script_problems(c, bad))
    assert "beats without a line: ['b2']" in problems and "filler" in problems
    assert "mispronounced" in problems and "budget is 50" in problems
    fixed = _script(("b1", "GHK-Cu falls.", "G H K copper falls."), ("b2", "a b", ""), ("b3", "c d", ""))
    assert script.spoken_problems(fixed) == []


def test_research_rules_apply_to_script_lines(tmp_path):
    from tests.test_research_guard import sheet as research_sheet

    c = ctx(tmp_path, outline=OUTLINE)
    c.sheet = research_sheet()
    dosing = _script(("b1", "Take 500 mcg every morning.", ""), ("b2", "x " * 40, ""), ("b3", "Bye now.", ""))
    problems = " | ".join(script.script_problems(c, dosing))
    assert "dosing_amount" in problems or "protocol" in problems


def test_shot_gate_limits_shot_length_and_medical_imagery(tmp_path):
    long_line = " ".join(["word"] * 20)
    lines = _script(("b1", long_line, ""), ("b1", "two", ""), ("b1", "three", ""))
    c = ctx(tmp_path, verify=Verification(method="factcheck", script=lines))
    style = StyleBible(look="clean", palette="teal", lighting="soft", lens="35mm")
    one = ShotList(
        style=style,
        shots=[Shot(id="s1", beat="b1", line=0, intent="lab", source="stock_video", query="lab bench", subject="lab")]
        * 3,
    )
    problems = " | ".join(shots.shot_problems(c, one))
    assert "use the same query" in problems
    long = ShotList(
        style=style,
        shots=[
            Shot(id="s1", beat="b1", line=0, intent="lab", source="stock_video", query="lab", weight=9),
            Shot(id="s2", beat="b1", line=0, intent="xxx", source="stock_video", query="desk", weight=0.5),
            Shot(id="s3", beat="b1", line=0, intent="yyy", source="ai_image", query="syringe vial", prompt=""),
        ],
    )
    c.sheet = object()  # any fact sheet marks a health topic
    problems = " | ".join(shots.shot_problems(c, long))
    assert "split line 0" in problems and "merge it" in problems
    assert "AI image without a real prompt" in problems and "needles, injections or pills" in problems


def test_phrase_chunks_never_end_on_a_function_word():
    for text in [
        "BPC-157 is not an FDA-approved drug for any medical use in the United States.",
        "Two thirds of their neurons live in the arms of the animal, not in the head.",
        "You're looking at a mind watching you back.",
    ]:
        chunks = timing.phrase_chunks(text, 4)
        assert " ".join(chunks) == text
        for c in chunks:
            if len(c.split()) > 1:
                assert timing._bare(c.split()[-1]) not in timing.FUNCTION_WORDS, c


def test_line_captions_follow_recognised_words():
    words = [
        Word("Octopus", 0, 400),
        Word("arms", 450, 800),
        Word("can", 850, 1000),
        Word("think,", 1050, 1400),
        Word("really", 1600, 2000),
        Word("think.", 2050, 2400),
    ]
    cues = timing.line_captions("Octopus arms can think, really think.", 0, 2400, words, 3)
    assert [c.text for c in cues] == ["Octopus arms can", "think, really think."]
    assert cues[0].start_ms == 0 and cues[1].start_ms == 1050  # starts on the recognised "think,"
    est = timing.line_captions("Octopus arms can think, really think.", 1000, 3000, [], 3)
    assert est[0].start_ms == 1000 and est[-1].start_ms + est[-1].duration_ms == 3000


def test_timing_gate_finds_gaps_and_long_shots(tmp_path):
    c = ctx(tmp_path)
    t = Timing(
        method="estimate",
        duration_ms=10_000,
        captions=[],
        shots=[
            {"shot": "s1", "start_ms": 0, "duration_ms": 8000},
            {"shot": "s2", "start_ms": 8100, "duration_ms": 1900},
        ],
    )
    problems = " | ".join(timing.timing_problems(c, t))
    assert "lasts 8.0 s" in problems and "gap or overlap" in problems


def test_stock_descriptions_filter_subjects():
    assert mentions("Close-up of an octopus clinging to a rock", "octopus")
    assert mentions("octopuses at the aquarium", "octopus")
    assert not mentions("jellyfish drifting in blue water", "octopus")
    assert excluded("grilled octopus dish with lemon", ["dish", "cooked"])
    assert not excluded("octopus on a reef", ["dish", "cooked"])


def _cand(cid):
    return Candidate(id=cid, source="pexels_photo", kind="image", thumb="t.jpg")


def test_assign_avoids_repeats_and_borrow_fills_an_empty_beat():
    style = StyleBible(look="aaa", palette="bbb", lighting="ccc", lens="ddd")
    s = [Shot(id=f"s{i}", beat=f"b{i}", line=i, intent="xxx", source="stock_photo", query=f"q{i}") for i in (1, 2, 3)]
    j1, j2, j3 = _Judged(s[0]), _Judged(s[1]), _Judged(s[2])
    j1.ranked = [(8.0, _cand("a")), (7.0, _cand("b"))]
    j2.ranked = [(9.0, _cand("a")), (6.5, _cand("c"))]
    j3.ranked = []
    choices = _assign([j1, j2, j3])
    assert [c.candidate.id if c.candidate else None for c in choices] == ["a", "c", None]
    assert choices[2].dropped
    filled = _borrow(ShotList(style=style, shots=s), choices)
    assert filled[2].candidate.id == "c" and filled[2].reason.startswith("borrowed from s2")
    too_many = _borrow(ShotList(style=style, shots=s), [ShotChoice(shot=x.id, attempts=1, candidate=None) for x in s])
    assert all(c.candidate is None for c in too_many)


def test_word_error_rate():
    assert assemble.wer("Octopus arms can think", "octopus arms can think") == 0
    assert assemble.wer("one two three four", "one three four five") == 0.5


def test_cost_cap_degrades_then_stops_before_a_call_that_would_not_fit():
    from video_studio.director.models import Critique

    cfg = DirectorConfig(models={"writer": "w"}, max_usd=0.20, degrade_at=0.5)
    chat = ReplayChat([{"step": "a", "reply": {"total": 1, "scores": {}}}] * 4, cost_per_call=0.06)
    d = Director(chat, cfg)
    assert not d.degraded and d.expected("writer") == 0.05
    d.ask("a", "writer", "s", "u", Critique)
    assert d.expected("writer") == 0.06  # the largest call seen so far
    d.ask("a", "writer", "s", "u", Critique)
    assert d.degraded and d.can_afford("writer")  # 0.12 spent, one more 0.06 call fits
    d.ask("a", "writer", "s", "u", Critique)
    with pytest.raises(CapReached, match=r"cost cap \(\$0.20\)"):
        d.ask("a", "writer", "s", "u", Critique)
    assert d.spent <= cfg.max_usd


def test_pronounce_spells_out_codes_units_and_slashes():
    from video_studio.director.speech import pronounce

    assert pronounce("BPC-157 is not FDA-approved.") == "B P C one fifty-seven is not FDA-approved."
    assert pronounce("GHK-Cu fell from 200 ng/ml.") == "G H K copper fell from 200 nanograms per milliliter."
    assert pronounce("GLP-1 and CJC-1295, COVID-19") == "G L P one and C J C twelve ninety-five, COVID nineteen"
    assert pronounce("HIV/AIDS and/or 24/7 & 3/4") == "HIV or AIDS and or twenty-four seven and 3 out of 4"
    line = Line(beat="b1", text="BPC-157 at 5 mg", say="")
    assert line.spoken == "B P C one fifty-seven at 5 milligrams"
    assert script.spoken_problems(_script(("b1", "GHK-Cu, 80 ng/ml.", ""), ("b2", "a", ""), ("b3", "b", ""))) == []


def test_negated_medical_items_are_allowed():
    assert shots.shows_medical_items("doctor holding a syringe")
    assert not shots.shows_medical_items("glowing tendon fibers, no needles, no pills, not pill-shaped")
    assert not shots.shows_medical_items("doctor speaking with patient, without injections")


def test_a_beat_with_no_passing_shot_takes_its_best_subject_only_candidate():
    from video_studio.director.media import _subject_only

    style = StyleBible(look="aaa", palette="bbb", lighting="ccc", lens="ddd")
    s = [
        Shot(id=f"s{i}", beat="b1" if i < 3 else "b2", line=0, intent="xxx", source="stock_photo", query=f"q{i}")
        for i in (1, 2, 3)
    ]
    j = [_Judged(x) for x in s]
    j[0].fallback = [(4.6, _cand("weak"))]
    j[1].fallback = [(5.1, _cand("better"))]
    j[2].ranked = [(7.5, _cand("good"))]
    choices = _subject_only(ShotList(style=style, shots=s), _assign(j), j)
    picked = {c.shot: (c.candidate.id if c.candidate else None, c.reason) for c in choices}
    assert picked["s3"][0] == "good"
    assert picked["s2"][0] == "better" and picked["s2"][1].startswith("subject only")
    assert picked["s1"][0] is None  # one subject-only shot per beat is enough


def test_long_holds_are_split_with_the_nearest_other_shot():
    from video_studio.director.models import TimedShot

    timed = [TimedShot(shot="s1", start_ms=0, duration_ms=3000), TimedShot(shot="s2", start_ms=3000, duration_ms=11000)]
    out = timing.split_long(timed, ["s1", "s2", "s4"], starts=[0, 3000, 7400, 10500])
    assert [t.shot for t in out] == ["s1", "s2", "s1", "s2"]
    assert out[2].start_ms == 6666 and out[3].start_ms == 10500  # the second cut snaps to a word start
    assert out[-1].start_ms + out[-1].duration_ms == 14000
    assert all(t.duration_ms <= 5000 for t in out[1:])


def test_a_sentence_may_end_on_a_function_word(tmp_path):
    c = ctx(tmp_path)
    caps = [
        {"text": "where do smarts come from?", "start_ms": 0, "duration_ms": 900},
        {"text": "the arms of", "start_ms": 900, "duration_ms": 900},
    ]
    t = Timing(
        method="estimate", duration_ms=1800, captions=caps, shots=[{"shot": "s1", "start_ms": 0, "duration_ms": 1800}]
    )
    problems = timing.timing_problems(c, t)
    assert problems == ["caption 'the arms of' ends on 'of'"]


def test_splits_alternate_with_a_different_clip_and_borrowers_get_different_donors():
    from video_studio.director.models import TimedShot

    timed = [TimedShot(shot="s2", start_ms=0, duration_ms=10000)]
    out = timing.split_long(timed, ["s1", "s2", "s3"], [], clip={"s1": "same", "s2": "same", "s3": "other"})
    assert [t.shot for t in out] == ["s2", "s3"]
    style = StyleBible(look="aaa", palette="bbb", lighting="ccc", lens="ddd")
    s = [Shot(id=f"s{i}", beat=f"b{i}", line=0, intent="xxx", source="stock_photo", query=f"q{i}") for i in range(1, 8)]
    choices = [
        ShotChoice(shot=x.id, attempts=1, candidate=_cand(x.id) if x.id in ("s1", "s2", "s5", "s6", "s7") else None)
        for x in s
    ]
    lent = _borrow(ShotList(style=style, shots=s), choices)
    assert lent[2].candidate.id == "s2" and lent[3].candidate.id == "s1"  # s4 does not borrow s2 again


def test_over_long_lines_are_split_at_the_break_nearest_the_middle():
    long = Line(
        beat="b2",
        text="It has no bones and lives only a year or two, yet it solves puzzles, opens jars and "
        "escapes locked tanks late at night.",
        claims=["C1"],
    )
    parts = script.split_line(long)
    assert [p.text for p in parts] == [
        "It has no bones and lives only a year or two,",
        "Yet it solves puzzles, opens jars and escapes locked tanks late at night.",
    ]
    assert all(p.beat == "b2" and p.claims == ["C1"] for p in parts)
    short = Line(beat="b1", text="Octopus arms think.")
    assert script.split_line(short) == [short]


def test_a_line_counts_as_heard_despite_misheard_names():
    said = "semaglutide sold as ozempic cut weight by fifteen percent in the step one trial"
    heard = "semagludide sold as ozenpik cut weight by 15 percent in the step one trial"
    assert assemble.was_heard(said, heard)
    assert not assemble.was_heard("octopus arms think on their own", heard)


def test_a_rewrite_that_drops_the_animal_label_gets_it_back():
    from tests.test_research_guard import sheet as research_sheet
    from video_studio.research.sources import PRECLINICAL

    sheet = research_sheet()
    pre = next(cid for cid, (_t, level) in sheet.claim_map().items() if level in PRECLINICAL)
    human = next(cid for cid, (_t, level) in sheet.claim_map().items() if level not in PRECLINICAL)
    assert script._relabel("Tendons healed faster.", [pre], sheet).startswith("In ")
    assert script._relabel("Tendons healed faster.", [human], sheet) == "Tendons healed faster."
    assert script._relabel("In rats, tendons healed faster.", [pre], sheet) == "In rats, tendons healed faster."


def test_fact_check_corrections_are_re_judged_and_sent_back_to_the_writer(tmp_path):
    from tests.director_fixtures import critique

    replies = [{"step": "critic:after-verify", "reply": critique(5.0, "the hook promises $100")}]
    d, chat = deps(replies)
    c = Ctx(
        topic="compound interest",
        job_dir=tmp_path,
        settings=settings(tmp_path),
        template=get_template("calm"),
        director=Director(d.chat, config()),
        deps=d,
    )
    plan = _plan(["What if $100 a month became six figures?", "b x", "c y"])
    c.artifacts.update(outline=OUTLINE, angle=plan)
    lines = _script(
        ("b1", "What if $100 a month became six figures?", ""),
        ("b2", "$200 a month from 25 wins.", ""),
        ("b3", "Start now.", ""),
    )
    rows = [
        {
            "text": "$100 a month from 25 wins.",
            "action": "rewritten",
            "final_text": "$200 a month from 25 wins.",
            "reason": "false at real returns",
            "verdict": "imprecise",
        }
    ]
    gate = script.gate_verify(c, Verification(method="factcheck", rows=rows, script=lines))
    assert not gate.passed and chat.calls == ["critic:after-verify"]
    assert "after the fact-check corrections the script scores 5.0" in gate.feedback
    assert "'$100 a month from 25 wins.' -> '$200 a month from 25 wins.'" in gate.feedback


def test_unresearched_backstop_checks_script_hook_and_shot_text(tmp_path):
    from video_studio.providers.base import ProviderError

    c = ctx(tmp_path, angle=_plan(["Octopus arms think.", "Brains in arms?", "Eight minds."], on_screen="Arms think"))
    clean = _script(("b1", "Octopus arms think.", ""), ("b2", "a b", ""), ("b3", "c d", ""))
    script.unresearched_backstop(c, script.script_texts(c, clean))  # research off: nothing to back up
    c.deps.researcher = object()
    script.unresearched_backstop(c, script.script_texts(c, clean))
    for bad in (
        _script(("b1", "Octopus arms think.", ""), ("b2", "Then inject it daily.", ""), ("b3", "c d", "")),
        _script(("b1", "Octopus arms think.", "Semaglutide arms think."), ("b2", "a b", ""), ("b3", "c d", "")),
    ):
        with pytest.raises(ProviderError, match="about a medical subject") as exc:
            script.unresearched_backstop(c, script.script_texts(c, bad))
        assert not exc.value.retryable
    c.artifacts["angle"] = _plan(["Octopus arms think.", "Brains in arms?", "Eight minds."], on_screen="Like BPC-157?")
    # The refusal names the reason, not the substance (SEC-9: no echo of text the caller can steer).
    with pytest.raises(ProviderError, match="it names a regulated substance") as exc:
        script.unresearched_backstop(c, script.script_texts(c, clean))
    assert "BPC-157" not in str(exc.value)
    c.sheet = object()  # researched: the fact-check covers it
    script.unresearched_backstop(c, script.script_texts(c, clean))


def _numbered_sheet():
    from tests.test_research_guard import sheet as research_sheet
    from video_studio.research.factsheet import Claim

    s = research_sheet()
    extra = Claim(
        id="C3",
        text="In 12 rats, tendons healed 40% faster.",
        sources=["PMID:1"],
        evidence_level="animal",
        kind="finding",
    )
    return s.model_copy(update={"claims": [*s.claims, extra]})


def test_researched_on_screen_text_and_title_are_fact_checked_at_their_gates(tmp_path):
    c = ctx(tmp_path, outline=OUTLINE)
    c.sheet = _numbered_sheet()
    assert script.shown_text_problems(c, "overlay", "40% faster", ["C3"]) == []
    assert "unsupported_number" in " ".join(script.shown_text_problems(c, "overlay", "40% faster", ["C1"]))
    # hook overlay: content rules at the angle gate
    hook_bad = plan.hook_problems(
        c, _plan(["Rats healed faster.", "Brains in arms?", "Eight minds."], on_screen="Inject daily")
    )
    assert any("on-screen hook" in p and "injection_instruction" in p for p in hook_bad)
    # title: at the script gate
    titled = DirectorScript(
        title="90% faster healing",
        lines=[Line(beat="b1", text="In rats, BPC-157 healed tendons.", claims=["C1"])] * 3,
    )
    assert any("title" in p and "unsupported_number" in p for p in script.script_problems(c, titled))
    # shot overlay: at the shot gate, against the claims of the shot's own line
    lines = DirectorScript(
        title="t",
        lines=[
            Line(beat="b1", text="In 12 rats, tendons healed 40% faster.", claims=["C3"]),
            Line(beat="b2", text="No human trials of BPC-157 have reported results.", claims=["C2"]),
            Line(beat="b3", text="BPC-157 is not an FDA-approved drug.", claims=["R1"]),
        ],
    )
    c.artifacts["verify"] = Verification(method="research", script=lines)
    style = StyleBible(look="clean", palette="teal", lighting="soft", lens="35mm")
    sl = ShotList(
        style=style,
        shots=[
            Shot(
                id="s1", beat="b1", line=0, intent="lab", source="stock_video", query="lab rat", on_screen="40% faster"
            ),
            Shot(
                id="s2",
                beat="b2",
                line=1,
                intent="lab",
                source="stock_video",
                query="empty clinic",
                on_screen="40% faster",
            ),
            Shot(
                id="s3",
                beat="b3",
                line=2,
                intent="lab",
                source="stock_video",
                query="fda building",
                on_screen="No cure",
            ),
        ],
    )
    problems = shots.shot_problems(c, sl)
    assert not any(p.startswith("script: ") and "s1" in p for p in problems)
    assert any("s2 on-screen text" in p and "unsupported_number" in p for p in problems)
    assert any("s3 on-screen text" in p and "absolute_claim" in p for p in problems)


def _assembly_ctx(tmp_path):
    from video_studio.director.models import AssetSet, TimedShot, Voice, VoiceLine

    lines = DirectorScript(
        title="BPC-157: what the evidence says",
        lines=[
            Line(beat="b1", text="In 12 rats, tendons healed 40% faster.", claims=["C3"]),
            Line(beat="b2", text="No human trials of BPC-157 have reported results.", claims=["C2"]),
            Line(beat="b3", text="BPC-157 is not an FDA-approved drug.", claims=["R1"]),
        ],
    )
    style = StyleBible(look="clean", palette="teal", lighting="soft", lens="35mm")
    overlays = ["", "90% faster", "40% slower? no: cures"]
    sl = ShotList(
        style=style,
        shots=[
            Shot(
                id=f"s{i + 1}", beat=f"b{i + 1}", line=i, intent="xxx", source="stock_photo", query=f"q{i}", on_screen=o
            )
            for i, o in enumerate(overlays)
        ]
        + [
            Shot(
                id="s4", beat="b3", line=2, intent="xxx", source="stock_photo", query="q3", on_screen="Not FDA approved"
            )
        ],
    )
    cand = Candidate(id="c", source="pexels_photo", kind="image", thumb="t.jpg", license="Pexels License")
    choices = [ShotChoice(shot=s.id, attempts=1, candidate=cand, file="m.jpg", sha256="0" * 64) for s in sl.shots]
    voice = Voice(
        voice="v",
        speed=1.0,
        wpm=150,
        loudness_lufs=-16,
        file="audio/narration.wav",
        sha256="0" * 64,
        lines=[
            VoiceLine(beat=f"b{i + 1}", file="x.wav", start_ms=i * 3000, duration_ms=2800, words=6) for i in range(3)
        ],
    )
    tim = Timing(
        method="estimate",
        shots=[TimedShot(shot=f"s{i + 1}", start_ms=i * 2500, duration_ms=2500) for i in range(4)],
        captions=[],
        duration_ms=10_000,
    )
    c = ctx(
        tmp_path,
        voice=voice,
        timing=tim,
        shots=sl,
        vision=AssetSet(choices=choices),
        verify=Verification(method="research", script=lines),
        angle=_plan(["Rats healed faster.", "Brains in arms?", "Eight minds."], on_screen="40% faster"),
    )
    c.sheet = _numbered_sheet()
    return c, lines


def test_assembly_drops_an_overlay_the_fact_check_rejects_and_never_ships_a_bad_title(tmp_path):
    from video_studio.providers.base import ProviderError

    c, lines = _assembly_ctx(tmp_path)
    dropped: list[str] = []
    tl = assemble.build_timeline(c, 0.0, False, dropped)
    texts = [card.heading for card in tl.cards() if card.role == "text"]
    # the hook overlay's 40% is in the hook line's claim; s2's 90% and s3's "cures" are not shown
    assert texts == ["40% faster", "Not FDA approved"]
    assert len(dropped) == 3 and any("s2" in d for d in dropped) and any("absolute_claim" in d for d in dropped)
    bad = lines.model_copy(update={"title": "Cures in 3 weeks"})
    c.artifacts["verify"] = Verification(method="research", script=bad)
    with pytest.raises(ProviderError, match="title did not pass the medical fact-check") as exc:
        assemble.build_timeline(c, 0.0, False)
    assert not exc.value.retryable


def test_say_may_only_respell_names():
    assert script.pronunciation_only("GHK-Cu falls.", "G H K copper falls.")
    assert script.pronunciation_only("BPC-157 is not FDA-approved.", "B P C one fifty-seven is not F D A approved.")
    assert script.pronunciation_only("Rats healed faster.", "Rats healed faster.")
    assert not script.pronunciation_only("BPC-157 helped rats.", "B P C one fifty-seven cured rats.")
    assert not script.pronunciation_only("Tendons healed 40% faster.", "Tendons healed ninety percent faster.")
    assert not script.pronunciation_only("BPC-157 is approved.", "B P C one fifty-seven is not approved.")
    assert not script.pronunciation_only("GHK-Cu falls.", "G H K copper falls in 3 days.")


def test_researched_verify_drops_a_say_that_changes_the_meaning(tmp_path):
    from tests.test_research_guard import sheet as research_sheet

    reply = {
        "sentences": [{"index": i, "verdict": "supported", "reason": "ok"} for i in range(3)],
    }
    d, chat = deps([{"step": "verify", "reply": reply}])
    c = Ctx(
        topic="BPC-157",
        job_dir=tmp_path,
        settings=settings(tmp_path),
        template=get_template("calm"),
        director=Director(d.chat, config()),
        deps=d,
    )
    c.sheet = research_sheet()
    draft = DirectorScript(
        title="BPC-157: what the evidence says",
        lines=[
            Line(
                beat="b1",
                text="BPC-157 is not an FDA-approved drug.",
                say="B P C one fifty-seven is not an F D A approved drug.",
                claims=["R1"],
            ),
            Line(
                beat="b2",
                text="In rats, BPC-157 improved tendon healing.",
                say="In people, it cured tendons.",
                claims=["C1"],
            ),
            Line(beat="b3", text="No human trials of BPC-157 have reported results.", claims=["C2"]),
        ],
    )
    c.artifacts["script"] = draft
    v = script.run_verify(c, "")
    assert v.script.lines[0].say == draft.lines[0].say  # spelling only: kept
    assert (
        v.script.lines[1].say == ""
        and v.script.lines[1].spoken == "In rats, B P C one fifty-seven improved tendon healing."
    )
    assert v.rows[1]["say_dropped"] == "In people, it cured tendons." and "say_dropped" not in v.rows[0]


def test_assembly_fails_visibly_when_the_real_length_exceeds_the_plan(tmp_path):
    from video_studio.providers.base import ProviderError

    c, _ = _assembly_ctx(tmp_path)
    c.max_duration_ms = 14_000  # 10 s of timeline + the 4 s sources card fits
    assert assemble.build_timeline(c, 0.0, False).duration_ms == 14_000
    c.max_duration_ms = 13_000
    with pytest.raises(ProviderError, match=r"came out at 14.0 s, longer than your plan's maximum of 13 s") as exc:
        assemble.build_timeline(c, 0.0, False)
    assert not exc.value.retryable


def test_researched_verify_writes_verification_json_in_the_one_shot_shape(tmp_path):
    import json

    from tests.test_research_guard import sheet as research_sheet

    c = ctx(tmp_path, outline=OUTLINE)
    c.sheet = research_sheet()
    good = DirectorScript(
        title="BPC-157: what the evidence says",
        lines=[
            Line(beat="b1", text="Here is what BPC-157 research shows.", claims=[]),
            Line(beat="b2", text="In rats, BPC-157 improved tendon healing.", claims=["C1"]),
            Line(
                beat="b3", text="BPC-157 is not an FDA-approved drug.", say="It is not F D A approved.", claims=["R1"]
            ),
        ],
    )
    rows = [
        {
            "text": line.text,
            "claims": line.claims,
            "verdict": "supported",
            "reason": "",
            "action": "kept",
            "final_text": line.text,
        }
        for line in good.lines
    ]
    bad = good.model_copy(update={"lines": good.lines[:2]})  # the regulatory sentence is gone
    assert not script.gate_verify(c, Verification(method="research", rows=rows[:2], coverage=1.0, script=bad)).passed
    assert script.gate_verify(c, Verification(method="research", rows=rows, coverage=1.0, script=good)).passed
    data = json.loads((tmp_path / "verification.json").read_text())
    assert set(data) >= {"passed", "min_coverage", "attempts", "final", "usage"}
    assert data["passed"] and data["min_coverage"] == 0.7 and isinstance(data["usage"], list)
    assert [a["attempt"] for a in data["attempts"]] == [1, 2]
    assert any("regulatory_missing" in v for v in data["attempts"][0]["violations"])
    assert data["attempts"][1]["violations"] == [] and data["attempts"][1]["sentences"] == rows
    assert data["final"]["sentences"][1] == {"text": "In rats, BPC-157 improved tendon healing.", "claims": ["C1"]}


def test_subprocess_timeouts_become_clear_provider_errors(tmp_path, monkeypatch):
    import subprocess

    from video_studio.director import measure, voice
    from video_studio.providers.base import ProviderError

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(ProviderError, match="ffmpeg audio step timed out after 300 s") as exc:
        voice._ffmpeg(["-i", "x.wav", "y.wav"])
    assert exc.value.retryable
    with pytest.raises(ProviderError, match="measurement timed out after 600 s") as exc:
        measure.integrated_loudness(tmp_path / "x.mp4")
    assert exc.value.retryable
    with pytest.raises(ProviderError, match="measurement timed out after 60 s"):
        measure.media_duration_s(tmp_path / "x.mp4")
    c = ctx(tmp_path)
    c.deps.aligner = lambda: object()
    with pytest.raises(ProviderError, match="timed out after 300 s extracting the audio"):
        assemble._transcript(c, tmp_path / "x.mp4")


def test_timing_with_no_usable_visual_fails_with_a_clear_reason(tmp_path):
    from video_studio.director.models import AssetSet, Voice, VoiceLine
    from video_studio.providers.base import ProviderError

    lines = _script(("b1", "One two three.", ""), ("b2", "Four five six.", ""), ("b3", "Seven eight nine.", ""))
    style = StyleBible(look="clean", palette="teal", lighting="soft", lens="35mm")
    sl = ShotList(
        style=style,
        shots=[
            Shot(id=f"s{i + 1}", beat=f"b{i + 1}", line=i, intent="xxx", source="stock_photo", query=f"q{i}")
            for i in range(3)
        ],
    )
    voice = Voice(
        voice="v",
        speed=1.0,
        wpm=150,
        loudness_lufs=-16,
        file="audio/narration.wav",
        sha256="0" * 64,
        lines=[
            VoiceLine(beat=f"b{i + 1}", file="x.wav", start_ms=i * 3000, duration_ms=2800, words=3) for i in range(3)
        ],
    )
    none = AssetSet(choices=[ShotChoice(shot=s.id, attempts=2, candidate=None, dropped=True) for s in sl.shots])
    c = ctx(tmp_path, voice=voice, shots=sl, vision=none, verify=Verification(method="factcheck", script=lines))
    c.settings.director_align = "off"
    with pytest.raises(ProviderError, match="No usable visual was found for any shot") as exc:
        timing.run_timing(c, "")
    assert not exc.value.retryable


def test_extended_script_and_verify_reject_infeasible_shot_budget(tmp_path):
    brief = BRIEF.model_copy(update={"length_s": 180})
    c = ctx(tmp_path, brief=brief, outline=OUTLINE)
    lines = _script(*[("b1", "word " * 13, "")] * 31)
    assert "script requires at least 62 shots" in " ".join(script.script_problems(c, lines))
    v = Verification(method="factcheck", script=lines)
    assert "script requires at least 62 shots" in " ".join(script.gate_verify(c, v).problems)
    c.artifacts["brief"] = BRIEF
    assert script.extended_pacing_problems(c, lines) == []


def test_extended_shot_preflight_stops_before_provider_call(tmp_path):
    from video_studio.providers.base import ProviderError

    brief = BRIEF.model_copy(update={"length_s": 180})
    lines = _script(*[("b1", "word " * 13, "")] * 31)
    c = ctx(tmp_path, brief=brief, verify=Verification(method="factcheck", script=lines))
    with pytest.raises(ProviderError, match="at least 62 shots") as exc:
        shots.run_shots(c, "")
    assert not exc.value.retryable
    assert c.deps.chat.calls == []


def test_extended_estimate_counts_narrated_words_not_caption_words():
    lines = _script(("b1", "GDP grows.", "gross domestic product grows"), ("b2", "a b c", ""), ("b3", "d e f", ""))
    shot = Shot(id="s1", beat="b1", line=0, intent="chart", source="stock_photo", query="chart")
    assert shots.shot_seconds([shot], lines) == {"s1": 1.0}
    assert shots.shot_seconds([shot], lines, use_spoken=True) == {"s1": 1.6}


def test_sparse_asr_captions_preserve_every_phrase_without_overlap():
    text = "Octopus arms can think. Their neurons control movement. Each arm explores."
    cues = timing.line_captions(text, 1000, 5000, [Word("Octopus", 1200, 1600)], 3)
    assert " ".join(c.text for c in cues) == text
    assert cues[0].start_ms == 1200
    assert cues[-1].start_ms + cues[-1].duration_ms == 5000
    assert all(a.start_ms + a.duration_ms <= b.start_ms for a, b in zip(cues, cues[1:], strict=False))


@pytest.mark.parametrize("duration", [0, -100])
def test_timing_gate_rejects_nonpositive_shots_even_when_total_matches(tmp_path, duration):
    c = ctx(tmp_path)
    t = Timing(
        method="estimate",
        duration_ms=3000,
        captions=[],
        shots=[
            {"shot": "s1", "start_ms": 0, "duration_ms": 1000},
            {"shot": "s2", "start_ms": 1000, "duration_ms": duration},
            {"shot": "s3", "start_ms": 1000 + duration, "duration_ms": 2000 - duration},
        ],
    )
    assert any("nonpositive duration" in problem for problem in timing.timing_problems(c, t))
    assert not timing.gate_timing(c, t).passed
