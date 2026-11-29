"""The plan stages of the character explainer pipeline (VS-14-004): brief, research, cast, script, shotplan.

Every model reply is a recorded fake, replayed by the director's ReplayChat through the real Director (model per
role, cost cap, usage). No live model call and no network. A ReplayChat raises when a stage asks for a reply that
was not recorded, so each test also pins how many calls a stage makes."""

import copy
import json

import pytest

from tests.test_anim_contracts import EPISODE_SCHEMA, VERIFY_KIT, schema_errors
from video_studio import cli, cli_anim
from video_studio.anim import plan
from video_studio.anim.contracts import (
    FORMAT,
    RETRIES,
    Brief,
    Canvas,
    Cast,
    Claims,
    DialogueScript,
    Episode,
    count_words,
    episode_problems,
)
from video_studio.anim.plan import PlanError, ShotPlanReply, build_episode, script_problems
from video_studio.director.llm import CapReached, Director, DirectorConfig, ReplayChat
from video_studio.providers.base import ProviderError

MODELS = {"writer": "w/m", "judge": "j/m", "vision": "v/m", "cheap": "c/m", "verify": "f/m", "orchestrator": "o/m"}
TOPIC = "How a toilet flushes"


def director(replies: list[dict], cost: float = 0.001, **config) -> Director:
    return Director(ReplayChat(replies, cost_per_call=cost), DirectorConfig(models=MODELS, **config))


def said(step: str, reply: dict) -> dict:
    return {"step": step, "reply": reply}


# --- recorded replies ---------------------------------------------------------------------------------------------


def brief_reply(**changes) -> dict:
    return {
        "goal": "The viewer can say why the bowl empties",
        "tone": "dry and playful",
        "length_s": 150,
        "key_message": "A siphon, not a pump, empties the bowl",
        "process_steps": [
            "The handle lifts the flapper",
            "Tank water falls into the bowl",
            "The siphon pulls the bowl empty",
            "The fill valve refills the tank",
        ],
    } | changes


def research_reply(n: int = 3, **changes) -> dict:
    claims = [
        {
            "id": f"c{i}",
            "text": f"Fact number {i} about how the siphon empties the bowl.",
            "source_url": f"https://example.org/toilet/{i}",
            "checked": True,  # the writer may not certify its own claims; code ignores this
        }
        for i in range(1, n + 1)
    ]
    return {"claims": claims} | changes


def verdicts(ids=("c1", "c2", "c3"), unsupported: dict | None = None) -> dict:
    bad = unsupported or {}
    return {"verdicts": [{"id": i, "supported": i not in bad, "reason": bad.get(i, "")} for i in ids]}


def cast_reply(n: int = 3) -> dict:
    names = ["flap", "bend", "floaty", "tanker", "handle", "bowl", "rim", "jet", "valve", "chain"]
    return {
        "characters": [
            {
                "id": name,
                "name": name.title(),
                "stands_for": f"the {name} of the toilet",
                "personality": "tired but proud of the work",
                "design": f"A round flat {name} figure with big eyes and short arms.",
                "is_new": False,  # the model may not claim a rig exists; code writes true
            }
            for name in names[:n]
        ],
        "locations": [
            {"id": "tank", "description": "Inside the tank, above the water line."},
            {"id": "bowl_room", "description": "The bowl seen from the side, cut open."},
        ],
    }


def script_reply(scenes: int = 3, lines_per_scene: int = 10, speakers=("flap", "bend", "floaty")) -> dict:
    """30 lines of 10 words each by default: 300 spoken words, inside format.words (220 to 520)."""
    out, n = [], 0
    for s in range(1, scenes + 1):
        lines = []
        for _ in range(lines_per_scene):
            n += 1
            lines.append(
                {
                    "line_id": f"l{n}",
                    "speaker_id": speakers[n % len(speakers)],
                    "text": f"Water number {n} falls into the bowl right now, friend.",
                    "emotion": "dry",
                    "claims": ["c1"] if n == 1 else [],
                    "stage_direction": "shrugs" if n == 2 else "",
                }
            )
        out.append(
            {
                "id": f"sc{s}",
                "location_id": "tank" if s % 2 else "bowl_room",
                "purpose": f"Step {s} of the flush happens",
                "lines": lines,
            }
        )
    return {"title": "The Flush", "word_count": 1, "scenes": out}  # word_count is counted by code


def critique(total: float, feedback: str = "") -> dict:
    return {"scores": {"funny": total}, "total": total, "problems": ["l3 is flat"], "feedback": feedback}


def shotplan_reply(script: dict, per_shot: int = 1) -> dict:
    """One shot per `per_shot` lines of a scene. Frame numbers a model writes are ignored."""
    shots = []
    for scene in script["scenes"]:
        lines = scene["lines"]
        for i in range(0, len(lines), per_shot):
            group = lines[i : i + per_shot]
            speakers = list(dict.fromkeys(line["speaker_id"] for line in group))
            shots.append(
                {
                    "scene_id": scene["id"],
                    "line_ids": [line["line_id"] for line in group],
                    "shot_type": "medium",
                    "zoom_start": 1,
                    "zoom_end": 1.05,
                    "characters_present": speakers,
                    "actions": [{"actor_id": speakers[0], "primitive": "point", "line_id": group[0]["line_id"]}],
                    "story_purpose": f"Show {group[0]['line_id']}",
                    "start_frame": 999,
                    "duration_frames": 1,
                }
            )
    return {"logline": "Three toilet parts argue about who really does the flushing.", "shots": shots}


@pytest.fixture
def brief_doc() -> Brief:
    return plan.brief(TOPIC, director([said("anim:brief", brief_reply())]).ask)


@pytest.fixture
def claims_doc() -> Claims:
    claims = [{**c, "checked": True} for c in research_reply()["claims"]]
    return Claims.model_validate({"claims": claims})


@pytest.fixture
def cast_doc() -> Cast:
    reply = cast_reply()
    return Cast.model_validate(
        {
            "show_id": "default_show",
            "characters": [
                {**c, "voice_profile_id": f"{c['id']}_voice_tbd", "is_new": True} for c in reply["characters"]
            ],
            "locations": [{**loc, "is_new": True} for loc in reply["locations"]],
        }
    )


def as_script(reply: dict) -> DialogueScript:
    doc = copy.deepcopy(reply)
    for scene in doc["scenes"]:
        for line in scene["lines"]:
            if not line.get("stage_direction"):
                line.pop("stage_direction", None)
    doc["word_count"] = max(1, sum(count_words(line["text"]) for s in doc["scenes"] for line in s["lines"]))
    return DialogueScript.model_validate(doc)


@pytest.fixture
def script_doc() -> DialogueScript:
    return as_script(script_reply())


# --- the attempt loop (shown on brief) ----------------------------------------------------------------------------


def test_brief_is_valid_and_code_writes_topic_and_audience() -> None:
    d = director([said("anim:brief", brief_reply(topic="something else", audience="robots"))])
    out = plan.brief(TOPIC, d.ask, audience="curious teens")
    assert (out.topic, out.audience, out.length_s) == (TOPIC, "curious teens", 150)
    assert schema_errors("brief", out.to_contract()) == []
    assert d.chat.calls == ["anim:brief"]
    assert d.spent > 0  # the director's budget recorded the call


def test_brief_length_outside_the_format_is_sent_back_with_the_reason() -> None:
    # 60 s is valid for the schema (30 to 300) but not for this format (90 to 240).
    d = director([said("anim:brief", brief_reply(length_s=60)), said("anim:brief:retry", brief_reply(length_s=120))])
    assert plan.brief(TOPIC, d.ask).length_s == 120
    retry_prompt = d.chat.last_user["anim:brief:retry"]
    assert "length_s is 60; it must be between 90 and 240 seconds" in retry_prompt
    assert '"length_s":60' in retry_prompt  # the previous reply goes back with the problems


def test_a_stage_makes_one_attempt_plus_its_retries_then_fails_in_plain_words() -> None:
    bad = brief_reply(process_steps=["only one step", "and a second"])
    d = director([said("anim:brief", bad)] + [said("anim:brief:retry", bad)] * RETRIES["brief"])
    with pytest.raises(PlanError) as failed:
        plan.brief(TOPIC, d.ask)
    assert d.chat.calls == ["anim:brief", "anim:brief:retry", "anim:brief:retry"]
    assert failed.value.attempts == 3 and failed.value.retryable is False
    message = str(failed.value)
    assert message.startswith("The brief stage did not give a valid result after 3 attempt(s).")
    assert "process_steps" in message and "Traceback" not in message


def test_no_extra_attempt_is_made_after_the_last_retry() -> None:
    bad = brief_reply(length_s=10)
    d = director([said("anim:brief", bad), said("anim:brief:retry", bad)])
    with pytest.raises(PlanError):
        plan.brief(TOPIC, d.ask, retries=1)  # a third call would raise "no recorded reply left"
    assert len(d.chat.calls) == 2


def test_a_reply_of_the_wrong_shape_uses_an_attempt_and_names_what_is_wrong() -> None:
    no_goal = {k: v for k, v in brief_reply().items() if k != "goal"}
    d = director([said("anim:brief", no_goal), said("anim:brief:retry", brief_reply())])
    assert plan.brief(TOPIC, d.ask).goal
    assert "goal: Field required" in d.chat.last_user["anim:brief:retry"]


def test_a_transient_provider_failure_is_retried_and_a_final_one_is_not() -> None:
    calls = []

    def flaky(step, role, system, user, schema, temperature=0.3):
        calls.append(step)
        if len(calls) == 1:
            raise ProviderError("OpenRouter failed during anim:brief: HTTP 503", retryable=True)
        return schema.model_validate(brief_reply())

    assert plan.brief(TOPIC, flaky).length_s == 150
    assert calls == ["anim:brief", "anim:brief:retry"]

    def dead(step, role, system, user, schema, temperature=0.3):
        calls.append("dead")
        raise ProviderError("OpenRouter responded with HTTP 401", retryable=False)

    with pytest.raises(ProviderError, match="HTTP 401"):
        plan.brief(TOPIC, dead)
    assert calls.count("dead") == 1


def test_the_cost_cap_stops_a_stage_before_any_call() -> None:
    d = director([said("anim:brief", brief_reply())], max_usd=0.001)
    with pytest.raises(CapReached):
        plan.brief(TOPIC, d.ask)
    assert d.chat.calls == []


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"target_duration_s": 30}, "between 90 and 240 seconds"),
        ({"target_duration_s": 600}, "between 90 and 240 seconds"),
    ],
)
def test_brief_refuses_a_target_length_outside_the_format_without_a_call(kwargs: dict, expected: str) -> None:
    d = director([])
    with pytest.raises(PlanError, match=expected):
        plan.brief(TOPIC, d.ask, **kwargs)
    assert d.chat.calls == []


def test_brief_refuses_an_empty_topic_without_a_call() -> None:
    with pytest.raises(PlanError, match="at least 3 characters"):
        plan.brief("  a ", director([]).ask)


# --- research -----------------------------------------------------------------------------------------------------


def test_research_marks_claims_checked_only_after_the_fact_check(brief_doc: Brief) -> None:
    d = director([said("anim:research", research_reply()), said("anim:research:check", verdicts())])
    out = plan.research(brief_doc, d.ask)
    assert [c.checked for c in out.claims] == [True, True, True]
    assert schema_errors("claims", out.to_contract()) == []
    assert d.chat.calls == ["anim:research", "anim:research:check"]
    assert "c2. Fact number 2" in d.chat.last_user["anim:research:check"]


def test_a_claim_the_fact_check_does_not_support_is_sent_back(brief_doc: Brief) -> None:
    # The writer's own "checked": true is ignored: c2 is refused although the writer certified it.
    d = director(
        [
            said("anim:research", research_reply()),
            said("anim:research:check", verdicts(unsupported={"c2": "a popular myth"})),
            said("anim:research:retry", research_reply(2)),
            said("anim:research:check", verdicts(("c1", "c2"))),
        ]
    )
    out = plan.research(brief_doc, d.ask)
    assert [c.id for c in out.claims] == ["c1", "c2"] and all(c.checked for c in out.claims)
    feedback = d.chat.last_user["anim:research:retry"]
    assert "claim c2 was not confirmed by the fact check (a popular myth); correct it or remove it" in feedback


def test_a_claim_with_no_verdict_is_not_checked(brief_doc: Brief) -> None:
    replies = [said("anim:research", research_reply()), said("anim:research:check", verdicts(("c1", "c3")))]
    replies += [replies[0] | {"step": "anim:research:retry"}, replies[1]] * RETRIES["research"]
    d = director(replies)
    with pytest.raises(PlanError, match="claim c2 got no verdict from the fact check"):
        plan.research(brief_doc, d.ask)
    assert d.chat.calls.count("anim:research:check") == 3


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: r["claims"][0].update(source_url="http://example.org/plain"), "claims/0/source_url"),
        (lambda r: r["claims"][0].pop("source_url"), "claims/0/source_url"),
        (lambda r: r["claims"][1].update(id="c1"), "claim id c1 is used twice"),
        (lambda r: r["claims"][0].update(id="Claim One"), "claims/0/id"),
        (lambda r: r.update(claims=[]), "claims"),
    ],
    ids=["http source", "no source", "duplicate id", "bad id", "no claims"],
)
def test_research_code_checks_run_before_the_fact_check(brief_doc: Brief, change, expected: str) -> None:
    bad = research_reply()
    change(bad)
    d = director(
        [
            said("anim:research", bad),
            said("anim:research:retry", research_reply()),
            said("anim:research:check", verdicts()),
        ]
    )
    plan.research(brief_doc, d.ask)
    assert d.chat.calls == ["anim:research", "anim:research:retry", "anim:research:check"]
    assert expected in d.chat.last_user["anim:research:retry"]


def test_a_medical_fact_sheet_is_refused_and_not_retried(brief_doc: Brief) -> None:
    reply = research_reply()
    reply["claims"][0]["text"] = "Adults should take 500 mg of it every morning."
    d = director([said("anim:research", reply)])
    with pytest.raises(PlanError, match="This topic is medical") as refused:
        plan.research(brief_doc, d.ask)
    assert d.chat.calls == ["anim:research"]
    assert "500" not in str(refused.value)  # the refusal never repeats the text


def test_nothing_is_marked_checked_when_the_cost_cap_stops_the_fact_check(brief_doc: Brief) -> None:
    d = director([said("anim:research", research_reply())], cost=0.05, max_usd=0.06)
    with pytest.raises(CapReached):
        plan.research(brief_doc, d.ask)
    assert d.chat.calls == ["anim:research"]


# --- cast ---------------------------------------------------------------------------------------------------------


def test_cast_marks_every_character_and_location_new(brief_doc: Brief, claims_doc: Claims) -> None:
    d = director([said("anim:cast", cast_reply())])
    out = plan.cast(brief_doc, claims_doc, d.ask, show_id="pipe_show")
    assert out.show_id == "pipe_show"
    assert all(c.is_new for c in out.characters) and all(loc.is_new for loc in out.locations)
    assert out.characters[0].voice_profile_id == "flap_voice_tbd"
    assert out.doodle_sheet is None and "doodle_sheet" not in out.to_contract()
    assert schema_errors("cast", out.to_contract()) == []
    assert "between 2 and 8 characters" in d.chat.last_user["anim:cast"]


def test_doodle_cast_writes_one_narrator_sheet(brief_doc: Brief, claims_doc: Claims) -> None:
    d = director([said("anim:cast", cast_reply())])
    out = plan.cast(brief_doc, claims_doc, d.ask, template="doodle")
    assert out.doodle_sheet is not None
    assert out.doodle_sheet.character_id == "narrator"
    assert schema_errors("cast", out.to_contract()) == []


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (9, "the cast has 9 characters; this format needs between 2 and 8 speaking roles"),
        (1, "characters: List should have at least 2 items"),
    ],
)
def test_cast_size_outside_the_speaking_roles_is_sent_back(
    brief_doc: Brief, claims_doc: Claims, n: int, expected: str
) -> None:
    d = director([said("anim:cast", cast_reply(n)), said("anim:cast:retry", cast_reply(8))])
    assert len(plan.cast(brief_doc, claims_doc, d.ask).characters) == 8
    assert expected in d.chat.last_user["anim:cast:retry"]


def test_cast_duplicate_ids_fail_after_the_retries(brief_doc: Brief, claims_doc: Claims) -> None:
    bad = cast_reply()
    bad["characters"][1]["id"] = "flap"
    bad["locations"][1]["id"] = "tank"
    d = director([said("anim:cast", bad)] + [said("anim:cast:retry", bad)] * RETRIES["cast"])
    with pytest.raises(PlanError) as failed:
        plan.cast(brief_doc, claims_doc, d.ask)
    assert failed.value.problems == ["character id flap is used twice", "location id tank is used twice"]
    assert len(d.chat.calls) == 3


def test_cast_refuses_a_bad_show_id_without_a_call(brief_doc: Brief, claims_doc: Claims) -> None:
    d = director([])
    with pytest.raises(PlanError, match="show id"):
        plan.cast(brief_doc, claims_doc, d.ask, show_id="My Show")
    assert d.chat.calls == []


# --- script: the code checks ---------------------------------------------------------------------------------------


def test_a_good_script_has_no_problems(script_doc: DialogueScript, claims_doc: Claims, cast_doc: Cast) -> None:
    assert script_doc.word_count == 300
    assert script_problems(script_doc, claims_doc, cast_doc) == []


def _edit_script(change) -> DialogueScript:
    reply = script_reply()
    change(reply)
    return as_script(reply)


def _long_line(reply: dict) -> None:
    reply["scenes"][0]["lines"][0]["text"] = " ".join(["glug"] * 50)


SCRIPT_NEGATIVES = [
    (lambda r: r.update(scenes=r["scenes"][:2]), "the script has 200 spoken words; it must have between 220 and 520"),
    (
        lambda r: [
            line.update(text=line["text"] + " Again and again, down it goes!")
            for s in r["scenes"]
            for line in s["lines"]
        ],
        "the script has 480 spoken words",
    ),
    (
        lambda r: r["scenes"][0]["lines"][3].update(speaker_id="plunger"),
        "line l4 is spoken by plunger, who is not in the cast",
    ),
    (
        lambda r: r["scenes"][1]["lines"][0].update(claims=["c9"]),
        "line l11 cites claim c9, which is not on the fact sheet",
    ),
    (
        lambda r: r["scenes"][2].update(location_id="garden"),
        "scene sc3 is at garden, which is not a location of the cast",
    ),
    (lambda r: r["scenes"][1]["lines"][0].update(line_id="l1"), "line id l1 is used twice"),
    (lambda r: r["scenes"][1].update(id="sc1"), "scene id sc1 is used twice"),
    (_long_line, "line l1 has 50 words; a line must fit one shot of 20 seconds (at most 49 words)"),
    (lambda r: r.update(title="Go"), "the title must have at least 3 characters"),
]


@pytest.mark.parametrize(("change", "expected"), SCRIPT_NEGATIVES, ids=[e[:32] for _, e in SCRIPT_NEGATIVES])
def test_script_problems_names_each_broken_rule(claims_doc: Claims, cast_doc: Cast, change, expected: str) -> None:
    script = _edit_script(change)
    if expected.startswith("the script has 480"):
        # 480 is inside the format; a format with a lower ceiling shows the upper bound.
        fmt = FORMAT.model_copy(update={"words": FORMAT.words.model_copy(update={"max": 400})})
        assert "the script has 480 spoken words; it must have between 220 and 400" in script_problems(
            script, claims_doc, cast_doc, fmt
        )
        assert script_problems(script, claims_doc, cast_doc) == []
        return
    assert expected in script_problems(script, claims_doc, cast_doc)


def test_a_cited_claim_must_be_checked(script_doc: DialogueScript, claims_doc: Claims, cast_doc: Cast) -> None:
    unchecked = Claims(claims=[c.model_copy(update={"checked": c.id != "c1"}) for c in claims_doc.claims])
    assert script_problems(script_doc, unchecked, cast_doc) == ["line l1 cites claim c1, which was not checked"]


@pytest.mark.parametrize(
    ("speakers", "roles", "ok"),
    [
        (("flap", "bend", "floaty"), (2, 8), True),
        (("flap",), (2, 8), False),
        (("flap", "bend", "floaty"), (1, 2), False),
        (("flap", "bend"), (2, 2), True),
    ],
)
def test_speaking_roles_must_be_inside_the_format(claims_doc: Claims, cast_doc: Cast, speakers, roles, ok) -> None:
    script = as_script(script_reply(speakers=speakers))
    low, high = roles
    fmt = FORMAT.model_copy(
        update={"speaking_roles": FORMAT.speaking_roles.model_copy(update={"min": low, "max": high})}
    )
    found = [p for p in script_problems(script, claims_doc, cast_doc, fmt) if "speaking roles" in p]
    assert (found == []) is ok
    if not ok:
        assert found == [f"{len(speakers)} characters speak; this format needs between {low} and {high} speaking roles"]


def test_a_wrong_word_count_in_a_stored_script_is_a_problem(claims_doc: Claims, cast_doc: Cast) -> None:
    script = as_script(script_reply()).model_copy(update={"word_count": 250})
    assert script_problems(script, claims_doc, cast_doc) == ["word_count says 250, but the lines have 300 words"]


# --- script: the stage ---------------------------------------------------------------------------------------------


def test_script_counts_the_words_itself_and_passes_the_critic(brief_doc, claims_doc, cast_doc) -> None:
    d = director([said("anim:script", script_reply()), said("anim:script:critic", critique(8.2))])
    out = plan.script(brief_doc, claims_doc, cast_doc, d.ask)
    assert out.word_count == 300  # the reply said 1
    written = out.to_contract()
    assert schema_errors("dialogue_script", written) == []
    lines = written["scenes"][0]["lines"]
    assert "stage_direction" not in lines[0] and lines[1]["stage_direction"] == "shrugs"
    assert d.chat.calls == ["anim:script", "anim:script:critic"]


def test_a_failed_code_check_goes_back_to_the_writer_before_any_critic_call(brief_doc, claims_doc, cast_doc) -> None:
    bad = script_reply()
    bad["scenes"][0]["lines"][3]["speaker_id"] = "plunger"
    bad["scenes"][0]["lines"][4]["claims"] = ["c9"]
    d = director(
        [
            said("anim:script", bad),
            said("anim:script:retry", script_reply()),
            said("anim:script:critic", critique(9)),
        ]
    )
    plan.script(brief_doc, claims_doc, cast_doc, d.ask)
    assert d.chat.calls == ["anim:script", "anim:script:retry", "anim:script:critic"]
    feedback = d.chat.last_user["anim:script:retry"]
    assert "line l4 is spoken by plunger, who is not in the cast" in feedback
    assert "line l5 cites claim c9, which is not on the fact sheet" in feedback


def test_a_low_critic_score_sends_its_feedback_to_the_writer(brief_doc, claims_doc, cast_doc) -> None:
    d = director(
        [
            said("anim:script", script_reply()),
            said("anim:script:critic", critique(5.0, "Give Bend a running joke.")),
            said("anim:script:retry", script_reply()),
            said("anim:script:critic", critique(8.0)),
        ]
    )
    plan.script(brief_doc, claims_doc, cast_doc, d.ask)
    feedback = d.chat.last_user["anim:script:retry"]
    assert "judge score 5.0 is below 7.5" in feedback and "Give Bend a running joke." in feedback


def test_a_script_the_critic_never_accepts_fails_after_the_retries(brief_doc, claims_doc, cast_doc) -> None:
    replies = [said("anim:script", script_reply()), said("anim:script:critic", critique(4.0))]
    replies += [said("anim:script:retry", script_reply()), said("anim:script:critic", critique(4.0))] * RETRIES[
        "script"
    ]
    d = director(replies)
    with pytest.raises(PlanError, match="judge score 4.0 is below 7.5") as failed:
        plan.script(brief_doc, claims_doc, cast_doc, d.ask)
    assert failed.value.attempts == 4
    assert d.chat.calls.count("anim:script:critic") == 4


def test_the_critic_is_skipped_at_the_cost_cap_and_can_be_turned_off(brief_doc, claims_doc, cast_doc) -> None:
    # The writer call fits under the cap; the judge call after it does not.
    d = director([said("anim:script", script_reply())], cost=0.05, max_usd=0.06)
    assert plan.script(brief_doc, claims_doc, cast_doc, d.ask).word_count == 300
    assert d.chat.calls == ["anim:script"]
    d = director([said("anim:script", script_reply())])
    plan.script(brief_doc, claims_doc, cast_doc, d.ask, critic_threshold=None)
    assert d.chat.calls == ["anim:script"]


def test_a_script_that_turns_medical_is_refused(brief_doc, claims_doc, cast_doc) -> None:
    bad = script_reply()
    bad["scenes"][0]["lines"][0]["text"] = "Just take 200 mg of it before breakfast, friend."
    d = director([said("anim:script", bad)])
    with pytest.raises(PlanError, match="This topic is medical"):
        plan.script(brief_doc, claims_doc, cast_doc, d.ask)
    assert d.chat.calls == ["anim:script"]


# --- shotplan -----------------------------------------------------------------------------------------------------

CANVAS = Canvas(width=1920, height=1080)


def built(reply: dict, script: DialogueScript, cast: Cast, **kw):
    return build_episode(ShotPlanReply.model_validate(reply), script, cast, CANVAS, 24, **kw)


def assert_kit_accepts(episode: Episode) -> dict:
    doc = episode.to_contract()
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, doc)
    VERIFY_KIT.verify_episode_references(doc)
    return doc


def test_shotplan_writes_a_draft_episode_the_kit_accepts(script_doc: DialogueScript, cast_doc: Cast) -> None:
    d = director([said("anim:shotplan", shotplan_reply(script_reply()))])
    episode = plan.shotplan(script_doc, cast_doc, d.ask)
    doc = assert_kit_accepts(episode)
    assert (doc["status"], doc["fps"], doc["canvas"]) == ("draft", 24, {"width": 1920, "height": 1080})
    assert (doc["episode_id"], doc["title"], doc["show_id"]) == ("ep_the_flush", "The Flush", "default_show")
    assert len(doc["shots"]) == 30 and FORMAT.shots.count.holds(len(doc["shots"]))
    assert {a["kind"] for a in doc["assets"]} == {"rig", "background"} and len(doc["assets"]) == 5
    assert all(a["rights"]["human_checked"] is False and a["content_hash_sha256"] is None for a in doc["assets"])
    assert doc["publication"]["human_release_approved"] is False


def test_code_writes_every_frame_number(script_doc: DialogueScript, cast_doc: Cast) -> None:
    episode, problems = built(shotplan_reply(script_reply()), script_doc, cast_doc)
    assert problems == []
    first, second = episode.shots[0], episode.shots[1]
    # 10 words at 150 words a minute are 4 s = 96 frames at 24 fps, plus a 6-frame gap. The reply said 999 and 1.
    assert (first.start_frame, first.duration_frames) == (0, 102)
    assert (first.dialogue[0].start_frame, first.dialogue[0].duration_frames) == (0, 96)
    assert second.start_frame == 102
    assert episode.duration_frames == 30 * 102
    assert max(s.duration_frames for s in episode.shots) <= FORMAT.shots.max_duration_s * 24
    assert all(line.audio_ref is None for s in episode.shots for line in s.dialogue)
    assert episode.format == "long"  # 127.5 s


def test_talk_is_added_for_each_line_and_planned_actions_follow_their_line(script_doc, cast_doc) -> None:
    reply = shotplan_reply(script_reply())
    reply["shots"][0]["actions"].append({"actor_id": "bend", "primitive": "blink", "line_id": ""})
    episode, problems = built(reply, script_doc, cast_doc)
    assert problems == []
    actions = [(a.actor_id, a.primitive, a.start_frame, a.duration_frames) for a in episode.shots[0].actions]
    assert actions == [("bend", "point", 0, 96), ("bend", "blink", 0, 102), ("bend", "talk", 0, 96)]


def test_a_silent_shot_lasts_its_hold(script_doc: DialogueScript, cast_doc: Cast) -> None:
    reply = shotplan_reply(script_reply())
    reply["shots"].insert(
        0,
        {
            "scene_id": "sc1",
            "line_ids": [],
            "shot_type": "wide",
            "characters_present": [],
            "story_purpose": "Establish the tank",
            "hold_s": 1.5,
        },
    )
    episode, problems = built(reply, script_doc, cast_doc)
    assert problems == []
    assert (episode.shots[0].duration_frames, episode.shots[0].dialogue, episode.shots[1].start_frame) == (36, [], 36)
    assert_kit_accepts(episode)


def _shots(change, per_shot: int = 1) -> dict:
    reply = shotplan_reply(script_reply(), per_shot)
    change(reply["shots"])
    return reply


def _silent(hold: float) -> dict:
    return {
        "scene_id": "sc1",
        "line_ids": [],
        "characters_present": [],
        "story_purpose": "A quiet beat",
        "hold_s": hold,
    }


SHOTPLAN_NEGATIVES = [
    (
        lambda s: s[0]["actions"].append({"actor_id": "bend", "primitive": "dance"}),
        "action 'dance' of bend is not on the action list (hold, idle, blink, talk,",
    ),
    (
        lambda s: s[0]["actions"].append({"actor_id": "flap", "primitive": "walk"}),
        "shot_01: flap acts (walk) but is not in characters_present",
    ),
    (
        lambda s: s[0].update(characters_present=["flap"]),
        "shot_01: bend speaks line l1 but is not in characters_present",
    ),
    (lambda s: s[0].update(characters_present=["bend", "plunger"]), "shot_01: plunger is not in the cast"),
    (lambda s: s.pop(4), "line l5 of the script is in no shot"),
    (lambda s: s[1]["line_ids"].append("l1"), "line l1 is in more than one shot"),
    (lambda s: s[0]["line_ids"].append("l99"), "line l99 is not in the script"),
    (lambda s: s.insert(0, s.pop(1)), "the shots must use the script lines in script order"),
    (lambda s: s[0].update(scene_id="sc2"), "shot_01: line l1 belongs to scene sc1, not sc2"),
    (lambda s: s[0].update(scene_id="sc9"), "shot_01: scene sc9 is not in the script"),
    (
        lambda s: s[0].update(shot_type="aerial"),
        "shot_01: shot_type 'aerial' is not one of wide, medium, closeup, insert, over_shoulder",
    ),
    (lambda s: s[0]["actions"][0].update(line_id="l7"), "shot_01: action point names line l7, which is not in it"),
    (lambda s: s.insert(0, _silent(30)), "shot_01: hold_s is 30; a shot with no line lasts between 0.5 and 20 seconds"),
    (
        lambda s: s.insert(0, _silent(0.1)),
        "shot_01: hold_s is 0.1; a shot with no line lasts between 0.5 and 20 seconds",
    ),
]


@pytest.mark.parametrize(("change", "expected"), SHOTPLAN_NEGATIVES, ids=[e[:36] for _, e in SHOTPLAN_NEGATIVES])
def test_build_episode_names_each_broken_rule(script_doc, cast_doc, change, expected: str) -> None:
    episode, problems = built(_shots(change), script_doc, cast_doc)
    assert episode is None
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize(
    ("per_shot", "count_range", "expected"),
    [
        (2, (24, 60), "the plan has 15 shots; it must have between 24 and 60"),
        (1, (24, 28), "the plan has 30 shots; it must have between 24 and 28"),
        (1, (24, 30), None),
        (1, (30, 60), None),
    ],
)
def test_shot_count_must_be_inside_the_format(script_doc, cast_doc, per_shot, count_range, expected) -> None:
    low, high = count_range
    shots = FORMAT.shots.model_copy(update={"count": FORMAT.shots.count.model_copy(update={"min": low, "max": high})})
    fmt = FORMAT.model_copy(update={"shots": shots})
    episode, problems = built(shotplan_reply(script_reply(), per_shot), script_doc, cast_doc, fmt=fmt)
    assert problems == ([expected] if expected else [])
    assert (episode is None) is bool(expected)


def test_no_shot_may_be_longer_than_the_format_allows(script_doc: DialogueScript, cast_doc: Cast) -> None:
    # Five 10-word lines are 5 x 102 frames = 21.25 s; four are 17 s.
    def merge(n: int):
        def change(shots: list) -> None:
            head = shots[0]
            for extra in shots[1:n]:
                head["line_ids"] += extra["line_ids"]
            head["characters_present"] = ["flap", "bend", "floaty"]
            del shots[1:n]

        return change

    episode, problems = built(_shots(merge(5)), script_doc, cast_doc)
    assert problems == ["shot_01 lasts 21.2 seconds; no shot may be longer than 20 seconds, so split it"]
    episode, problems = built(_shots(merge(4)), script_doc, cast_doc)
    assert problems == [] and episode.shots[0].duration_frames == 408 <= 480


def test_a_camera_value_outside_the_schema_is_a_validation_error(script_doc, cast_doc) -> None:
    reply = shotplan_reply(script_reply())
    reply["shots"][0]["zoom_end"] = 9
    bad = [said("anim:shotplan", reply)] + [said("anim:shotplan:retry", reply)] * RETRIES["shotplan"]
    with pytest.raises(PlanError, match="shots/0/camera/zoom_end"):
        plan.shotplan(script_doc, cast_doc, director(bad).ask)


def test_an_unknown_action_is_sent_back_and_never_dropped(script_doc: DialogueScript, cast_doc: Cast) -> None:
    bad = _shots(lambda s: s[2]["actions"].append({"actor_id": s[2]["characters_present"][0], "primitive": "moonwalk"}))
    d = director([said("anim:shotplan", bad), said("anim:shotplan:retry", shotplan_reply(script_reply()))])
    episode = plan.shotplan(script_doc, cast_doc, d.ask)
    assert "action 'moonwalk'" in d.chat.last_user["anim:shotplan:retry"]
    assert "moonwalk" not in json.dumps(episode.to_contract())
    stuck = director([said("anim:shotplan", bad)] + [said("anim:shotplan:retry", bad)] * RETRIES["shotplan"])
    with pytest.raises(PlanError, match="moonwalk") as failed:
        plan.shotplan(script_doc, cast_doc, stuck.ask)
    assert failed.value.attempts == 4 and len(stuck.chat.calls) == 4


def test_shotplan_refuses_bad_settings_without_a_call(script_doc: DialogueScript, cast_doc: Cast) -> None:
    d = director([])
    with pytest.raises(PlanError, match="language"):
        plan.shotplan(script_doc, cast_doc, d.ask, language="english")
    with pytest.raises(PlanError, match="frame rate"):
        plan.shotplan(script_doc, cast_doc, d.ask, fps=12)
    assert d.chat.calls == []


def test_a_script_that_does_not_fit_the_cast_spends_no_attempt(script_doc: DialogueScript, cast_doc: Cast) -> None:
    # cast.json was written again after script.json: floaty is gone and so is the bowl room.
    smaller = cast_doc.model_copy(update={"characters": cast_doc.characters[:2], "locations": cast_doc.locations[:1]})
    d = director([])
    with pytest.raises(PlanError) as refused:
        plan.shotplan(script_doc, smaller, d.ask)
    assert d.chat.calls == []
    message = str(refused.value)
    assert message.startswith("The script and the cast do not fit together, so no shot plan was made:")
    assert "who is not in the cast" in message and message.endswith("Run the script stage again for this cast.")
    assert "scene sc2 is at bowl_room, which is not a location of the cast" in refused.value.problems
    assert plan.shotplan_input_problems(script_doc, cast_doc) == []


def test_a_failed_call_does_not_send_an_older_reply_back(brief_doc: Brief) -> None:
    replies = iter([research_reply(), None, research_reply()])
    prompts = []

    def ask(step, role, system, user, schema, temperature=0.3):
        if step == "anim:research:check":
            return schema.model_validate(verdicts(unsupported={"c1": "wrong"}) if len(prompts) == 1 else verdicts())
        prompts.append(user)
        reply = next(replies)
        if reply is None:
            raise ProviderError("OpenRouter failed during anim:research: HTTP 503", retryable=True)
        return schema.model_validate(reply)

    plan.research(brief_doc, ask)
    assert "Previous reply:" in prompts[1] and "claim c1 was not confirmed" in prompts[1]
    assert "Previous reply:" not in prompts[2] and "HTTP 503" in prompts[2]


def test_other_canvas_and_frame_rate_still_give_a_valid_episode(script_doc: DialogueScript, cast_doc: Cast) -> None:
    d = director([said("anim:shotplan", shotplan_reply(script_reply()))])
    episode = plan.shotplan(
        script_doc,
        cast_doc,
        d.ask,
        canvas=Canvas(width=1080, height=1920),
        fps=30,
        language="en-US",
        episode_id="flush_v",
    )
    doc = assert_kit_accepts(episode)
    assert (doc["fps"], doc["canvas"]["height"], doc["language"], doc["episode_id"]) == (30, 1920, "en-US", "flush_v")
    assert episode.shots[0].duration_frames == 120 + 8  # 4 s and a 0.25 s gap at 30 fps


# --- end to end ----------------------------------------------------------------------------------------------------


def chain_replies() -> list[dict]:
    script = script_reply()
    return [
        said("anim:brief", brief_reply()),
        said("anim:research", research_reply()),
        said("anim:research:check", verdicts()),
        said("anim:cast", cast_reply()),
        said("anim:script", script),
        said("anim:script:critic", critique(8.4)),
        said("anim:shotplan", shotplan_reply(script)),
    ]


def test_topic_to_draft_episode_end_to_end() -> None:
    d = director(chain_replies())
    brief = plan.brief(TOPIC, d.ask)
    claims = plan.research(brief, d.ask)
    cast = plan.cast(brief, claims, d.ask)
    script = plan.script(brief, claims, cast, d.ask)
    episode = plan.shotplan(script, cast, d.ask)
    for name, doc in (("brief", brief), ("claims", claims), ("cast", cast), ("dialogue_script", script)):
        assert schema_errors(name, doc.to_contract()) == []
    final = assert_kit_accepts(episode)
    assert final["status"] == "draft" and episode_problems(episode) == []
    spoken = [line["line_id"] for shot in final["shots"] for line in shot["dialogue"]]
    assert spoken == [line.line_id for _, line in script.lines()]
    assert {c["id"] for c in final["characters"]} == {c.id for c in cast.characters}
    assert d.chat.calls == [r["step"] for r in chain_replies()]
    assert round(d.spent, 3) == 0.007  # seven calls through the director's budget


# --- the commands ---------------------------------------------------------------------------------------------------


@pytest.fixture
def anim_cli(monkeypatch):
    """`video-studio anim ...` with the model replaced by recorded replies."""

    def use(replies: list[dict]) -> Director:
        d = director(replies)
        monkeypatch.setattr(cli_anim, "build_director", lambda: d)
        return d

    return use


def test_the_five_commands_write_the_files_named_in_the_pipeline(tmp_path, anim_cli, capsys) -> None:
    d = anim_cli(chain_replies())
    job = tmp_path / "tenants" / "t1" / "jobs" / "j1" / "anim"
    at = ["--job-dir", str(job)]
    assert cli.main(["anim", "brief", *at, "--topic", TOPIC]) == 0
    assert cli.main(["anim", "research", *at]) == 0
    assert cli.main(["anim", "cast", *at]) == 0
    assert cli.main(["anim", "script", *at]) == 0
    assert cli.main(["anim", "shotplan", *at]) == 0
    assert d.chat.calls == [r["step"] for r in chain_replies()]
    files = {"brief": "brief.json", "claims": "claims.json", "cast": "cast.json", "dialogue_script": "script.json"}
    for name, filename in files.items():
        assert schema_errors(name, json.loads((job / filename).read_text())) == [], filename
    episode = json.loads((job / "episode.draft.json").read_text())
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, episode)
    VERIFY_KIT.verify_episode_references(episode)
    assert sorted(p.name for p in job.iterdir()) == sorted([*files.values(), "episode.draft.json"])
    out = capsys.readouterr().out
    assert f"wrote {job / 'episode.draft.json'}" in out and "model cost $" in out


def test_the_file_names_are_the_output_paths_of_the_pipeline_definition() -> None:
    from tests.test_anim_contracts import PIPELINE

    paths = {s["id"]: [o["path"] for o in s["outputs"]] for s in PIPELINE["stages"]}
    assert paths["brief"] == [cli_anim.BRIEF] and paths["research"] == [cli_anim.CLAIMS]
    assert paths["cast"] == [cli_anim.CAST] and paths["script"] == [cli_anim.SCRIPT]
    assert paths["shotplan"] == [cli_anim.EPISODE]


def test_a_missing_upstream_file_says_which_command_to_run(tmp_path, anim_cli, capsys) -> None:
    d = anim_cli([])
    assert cli.main(["anim", "research", "--job-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert f"error: {tmp_path / 'brief.json'} is missing; run `video-studio anim brief" in err
    assert d.chat.calls == [] and list(tmp_path.iterdir()) == []


def test_a_damaged_upstream_file_is_refused(tmp_path, anim_cli, capsys) -> None:
    anim_cli([])
    (tmp_path / "brief.json").write_text("{not json")
    assert cli.main(["anim", "research", "--job-dir", str(tmp_path)]) == 1
    assert "is not a valid file (it is not JSON)" in capsys.readouterr().err
    (tmp_path / "brief.json").write_text(json.dumps({"topic": "x"}))
    assert cli.main(["anim", "research", "--job-dir", str(tmp_path)]) == 1
    assert "is not a valid file (topic:" in capsys.readouterr().err


def test_a_failed_stage_writes_no_file_and_exits_1(tmp_path, anim_cli, capsys) -> None:
    bad = brief_reply(length_s=20)
    anim_cli([said("anim:brief", bad)] + [said("anim:brief:retry", bad)] * RETRIES["brief"])
    assert cli.main(["anim", "brief", "--job-dir", str(tmp_path), "--topic", TOPIC]) == 1
    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.startswith("error: ")]
    assert len(lines) == 1
    assert lines[0].startswith("error: The brief stage did not give a valid result after 3 attempt(s).")
    assert list(tmp_path.iterdir()) == []


def test_without_a_model_key_the_command_says_what_to_set(tmp_path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace

    from video_studio import config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(openrouter_api_key=""))
    assert cli.main(["anim", "brief", "--job-dir", str(tmp_path), "--topic", TOPIC]) == 1
    assert "set VS_OPENROUTER_API_KEY" in capsys.readouterr().err


def test_shotplan_options_reach_the_episode(tmp_path, anim_cli, capsys) -> None:
    script = script_reply()
    anim_cli([said("anim:shotplan", shotplan_reply(script))])
    (tmp_path / "script.json").write_text(json.dumps(as_script(script).to_contract()))
    cast = Cast.model_validate(
        {
            "show_id": "pipe_show",
            "characters": [
                {**c, "voice_profile_id": f"{c['id']}_voice_tbd", "is_new": True} for c in cast_reply()["characters"]
            ],
            "locations": [{**loc, "is_new": True} for loc in cast_reply()["locations"]],
        }
    )
    (tmp_path / "cast.json").write_text(json.dumps(cast.to_contract()))
    argv = ["anim", "shotplan", "--job-dir", str(tmp_path), "--canvas", "1080x1920", "--fps", "30"]
    assert cli.main([*argv, "--language", "en-US", "--episode-id", "flush_vertical"]) == 0
    doc = json.loads((tmp_path / "episode.draft.json").read_text())
    assert (doc["canvas"], doc["fps"], doc["language"]) == ({"width": 1080, "height": 1920}, 30, "en-US")
    assert (doc["episode_id"], doc["show_id"]) == ("flush_vertical", "pipe_show")
    for bad in ("100x100", "wide", "1920"):
        assert cli.main(["anim", "shotplan", "--job-dir", str(tmp_path), "--canvas", bad]) == 1
        assert "--canvas must be WIDTHxHEIGHT" in capsys.readouterr().err
