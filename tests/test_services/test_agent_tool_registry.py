"""Guards for the agent toolkit wiring.

* Every niche in NICHE_TEMPLATE_MAP must resolve to a real caption template
  (an unknown name makes apply_captions fail for that niche).
* Every tool the agent is told about must have a handler, and every handler
  must be advertised (a schema/handler mismatch silently drops a tool).
"""

from __future__ import annotations

import ast

import pytest

from aividio.agent.orchestrator import AgentOrchestrator
from aividio.agent.tools import NICHE_TEMPLATE_MAP, AgentToolkit
from aividio.captions.templates import TEMPLATE_ALIASES, TEMPLATES, get_template


@pytest.mark.parametrize("niche,template", sorted(NICHE_TEMPLATE_MAP.items()))
def test_every_niche_maps_to_a_real_template(niche, template):
    assert get_template(template).name in TEMPLATES


def test_aliases_point_at_registered_templates():
    for alias, target in TEMPLATE_ALIASES.items():
        assert target in TEMPLATES, f"alias {alias!r} -> unknown {target!r}"
        assert get_template(alias).name == target


def _handler_names() -> set[str]:
    toolkit = object.__new__(AgentToolkit)  # tool_map only binds methods
    reply = toolkit.execute("__no_such_tool__", {})
    return set(ast.literal_eval(reply.split("Available: ", 1)[1]))


def _schema_names() -> set[str]:
    orchestrator = object.__new__(AgentOrchestrator)
    return {t["name"] for t in orchestrator._build_tool_definitions()}


def test_every_advertised_tool_has_a_handler():
    missing = _schema_names() - _handler_names()
    assert not missing, f"tools advertised to the agent with no handler: {missing}"


@pytest.mark.parametrize("name", [
    "generate_clips", "list_caption_templates", "get_channel_profile",
    "suggest_publish_times", "schedule_publish",
])
def test_new_tools_are_advertised_and_handled(name):
    assert name in _schema_names()
    assert name in _handler_names()


def test_generate_clips_returns_paths_without_touching_clip_schema(monkeypatch, tmp_path):
    from aividio.services.clipsmachine import engine

    seen = {}

    def fake_run(req):
        seen["req"] = req
        return engine.ClipResult(source_id="abc", clip_files=["a.mp4", "b.mp4"])

    monkeypatch.setattr(engine, "generate_clips", fake_run)
    toolkit = object.__new__(AgentToolkit)
    toolkit.ctx = type("Ctx", (), {"work_dir": tmp_path, "clip_artifacts": []})()

    reply = toolkit.generate_clips(source="https://youtu.be/x", count=2, reframe="crop")

    assert "Generated 2 vertical clip(s)" in reply
    assert toolkit.last_clip_files == ["a.mp4", "b.mp4"]
    assert toolkit.ctx.clip_artifacts == []  # clip-job schema left alone
    assert seen["req"].num_clips == 2 and seen["req"].reframe == "crop"
    assert seen["req"].out_dir == str(tmp_path / "clips")
