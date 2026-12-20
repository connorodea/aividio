"""Faceless niche scout (UPS-692, slice 1): ranked niche ideas, each tied to the evidence it came from.

No network: the LLM is a fake that replays a fixed reply.
"""

import json
from pathlib import Path

import pytest

from video_studio import cli
from video_studio.config import Settings, get_settings
from video_studio.providers.base import ProviderError
from video_studio.research.llm import Budget
from video_studio.scout import Evidence, ScoutError, format_report_lines, load_evidence, run_scout, scout_niches


@pytest.fixture
def fresh_settings(monkeypatch):
    """get_settings() is cached; clear it before and after each test that changes VS_* env vars."""
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


class FakeChat:
    def __init__(self, reply: dict):
        self.reply = reply
        self.calls: list[dict] = []

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None):
        self.calls.append({"step": step, "model": model, "system": system, "user": user})
        return schema.model_validate(self.reply)


EVIDENCE = [
    Evidence(id="e1", title="Sleep myths explained", url="https://youtube.com/watch?v=a", text="sleep myths deep dive"),
    Evidence(id="e2", title="Lo-fi study mix", url="https://youtube.com/watch?v=b", text="study music no face"),
]


def _budget() -> Budget:
    return Budget(max_usd=1.0, max_seconds=600.0)


def test_ideas_are_ranked_with_sourced_first_and_evidence_resolved():
    chat = FakeChat(
        {
            "niches": [
                {
                    "name": "Plain sleep myths",
                    "format": "narrated explainer",
                    "why": "Backed by e1.",
                    "evidence_ids": ["e1"],
                },
                {
                    "name": "Study lo-fi",
                    "format": "music with captions",
                    "why": "Backed by e2 and e1.",
                    "evidence_ids": ["e2", "e1"],
                },
                {"name": "Guess the hobby", "format": "quiz", "why": "Model idea.", "evidence_ids": []},
            ]
        }
    )
    report = scout_niches("sleep", chat, _budget(), model="m", evidence=EVIDENCE)
    assert [n.name for n in report.niches] == ["Study lo-fi", "Plain sleep myths", "Guess the hobby"]
    assert [e.id for e in report.niches[0].evidence] == ["e2", "e1"]
    assert report.niches[2].sourced is False


def test_unknown_evidence_ids_are_dropped_not_invented():
    chat = FakeChat(
        {"niches": [{"name": "Ghost", "format": "explainer", "why": "From e9.", "evidence_ids": ["e9", "e1"]}]}
    )
    report = scout_niches("sleep", chat, _budget(), model="m", evidence=EVIDENCE)
    assert [e.id for e in report.niches[0].evidence] == ["e1"]


def test_figures_not_in_the_sources_drop_the_idea():
    chat = FakeChat(
        {
            "niches": [
                {"name": "Invented stat", "format": "explainer", "why": "Gets 40% more views.", "evidence_ids": ["e1"]},
                {"name": "Grounded", "format": "explainer", "why": "Two sources cover it.", "evidence_ids": ["e1"]},
            ]
        }
    )
    report = scout_niches("sleep", chat, _budget(), model="m", evidence=EVIDENCE)
    assert [n.name for n in report.niches] == ["Grounded"]
    assert report.dropped_unsupported == 1


def test_figures_in_the_evidence_text_are_allowed():
    ev = [Evidence(id="e1", title="Top 10 sleep tips", url="", text="ten tips, 2 minutes each")]
    chat = FakeChat({"niches": [{"name": "Tips", "format": "list", "why": "Top 10 tips fit.", "evidence_ids": ["e1"]}]})
    report = scout_niches("sleep", chat, _budget(), model="m", evidence=ev)
    assert [n.name for n in report.niches] == ["Tips"]


def test_without_evidence_every_idea_is_marked_untested():
    chat = FakeChat({"niches": [{"name": "Idea", "format": "explainer", "why": "A guess.", "evidence_ids": []}]})
    report = scout_niches("sleep", chat, _budget(), model="m", evidence=[])
    assert report.evidence_supplied is False
    assert report.niches[0].sourced is False
    lines = format_report_lines(report)
    assert any("untested" in line for line in lines)


def test_prompt_tells_the_model_to_cite_only_listed_ids_and_invent_nothing():
    chat = FakeChat({"niches": []})
    scout_niches("sleep", chat, _budget(), model="m", evidence=EVIDENCE)
    system = chat.calls[0]["system"]
    assert "evidence_ids" in system and "never invent" in system.lower()
    assert "e1" in chat.calls[0]["user"] and "e2" in chat.calls[0]["user"]


def test_empty_topic_is_rejected_in_plain_words():
    with pytest.raises(ScoutError, match="Give scout a topic"):
        scout_niches("   ", FakeChat({"niches": []}), _budget(), model="m", evidence=[])


def test_run_scout_defaults_to_the_haiku_setting(fresh_settings):
    chat = FakeChat({"niches": []})
    report = run_scout("sleep", api_key="k", chat=chat, budget=_budget())
    assert chat.calls[0]["model"] == Settings.model_fields["openrouter_model"].default == "anthropic/claude-haiku-5.5"
    assert report.topic == "sleep"


def test_load_evidence_reads_a_json_list(tmp_path: Path):
    path = tmp_path / "ev.json"
    path.write_text(json.dumps([{"id": "e1", "title": "T", "url": "https://x.test", "text": "t"}]))
    assert load_evidence(path) == [Evidence(id="e1", title="T", url="https://x.test", text="t")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("not json", "could not read the evidence file"),
        ('[{"id": "e1", "title": "a"}, {"id": "e1", "title": "b"}]', "Two evidence items share the id e1"),
        ('{"id": "e1"}', "evidence file must be a list"),
    ],
)
def test_load_evidence_errors_are_plain(tmp_path: Path, body, message):
    path = tmp_path / "ev.json"
    path.write_text(body)
    with pytest.raises(ScoutError, match=message):
        load_evidence(path)


def test_load_evidence_missing_file_is_plain(tmp_path: Path):
    with pytest.raises(ScoutError, match="could not find the evidence file"):
        load_evidence(tmp_path / "nope.json")


def test_format_lines_use_plain_words_only():
    chat = FakeChat(
        {"niches": [{"name": "Idea", "format": "explainer", "why": "Backed by e1.", "evidence_ids": ["e1"]}]}
    )
    lines = format_report_lines(scout_niches("sleep", chat, _budget(), model="m", evidence=EVIDENCE))
    text = "\n".join(lines).lower()
    for banned in ("api", "render", "tenant", "job", "token", "schema"):
        assert banned not in text, banned
    assert lines[0].startswith('Niche ideas for "sleep"')
    assert "1. Idea - explainer" in lines[1]
    assert "[e1] Sleep myths explained" in "\n".join(lines)


def test_provider_failure_is_reported_as_scout_error(monkeypatch):
    class Broken:
        def structured(self, *a, **k):
            raise ProviderError("OpenRouter responded with HTTP 402", retryable=False)

    with pytest.raises(ScoutError, match="OpenRouter responded with HTTP 402"):
        run_scout("sleep", api_key="k", chat=Broken(), budget=_budget())


def test_cli_scout_prints_plain_lines(fresh_settings, capsys, tmp_path):
    monkeypatch = fresh_settings
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VS_OPENROUTER_API_KEY", "test-key")
    chat = FakeChat(
        {
            "niches": [
                {"name": "Study lo-fi", "format": "music with captions", "why": "Backed by e2.", "evidence_ids": ["e2"]}
            ]
        }
    )
    monkeypatch.setattr("video_studio.scout.niches.OpenRouterChat", lambda key: chat)
    ev_path = tmp_path / "ev.json"
    ev_path.write_text(json.dumps([{"id": "e2", "title": "Lo-fi study mix", "url": "https://x.test", "text": "study"}]))
    assert cli.main(["scout", "study music", "--evidence", str(ev_path)]) == 0
    out = capsys.readouterr().out
    assert "1. Study lo-fi - music with captions" in out
    assert "[e2] Lo-fi study mix" in out


def test_cli_scout_without_a_key_says_what_to_do(fresh_settings, capsys, tmp_path):
    monkeypatch = fresh_settings
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VS_OPENROUTER_API_KEY", "")
    assert cli.main(["scout", "sleep"]) == 1
    err = capsys.readouterr().err
    assert "VS_OPENROUTER_API_KEY" in err and "try again" in err
