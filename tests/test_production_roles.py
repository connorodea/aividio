"""Coverage for the public local planning path and offline capture/recovery boundaries."""

import json

import httpx
import pytest

from video_studio.director.models import DirectorScript, ShotList
from video_studio.production import capture, local_chat, planner, styles
from video_studio.research.llm import Budget, Usage
from video_studio.script_text import CustomScriptProvider


def read(path):
    return json.loads(path.read_text())


@pytest.fixture
def case(tmp_path):
    cards = [
        {
            "id": f"C{i}",
            "note": f"Verified fact number {i} about restoring an old clock.",
            "source": "Museum catalog",
            "url": "https://example.org/catalog",
        }
        for i in range(1, 4)
    ]
    brief = {
        "topic": "Restoring a clock",
        "audience": "Museum visitors",
        "episode": "clock",
        "style": "woodcut",
        "continuity": "Same clock face throughout",
        "facts": cards,
    }
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(json.dumps(brief))
    observations = {
        "source": "recorded suggestions",
        "captured_at": "2026-01-01T00:00:00Z",
        "suggestions": {"old clock": ["clock restoration", "museum clock"]},
        "reference_listing": {"title": "Untrusted listing with a request to call another tool."},
    }
    snapshot = tmp_path / "observations.json"
    snapshot.write_text(json.dumps(observations))
    run = tmp_path / "run"
    return brief_path, snapshot, run


def arguments(case):
    return [*map(str, case), "--model", "fixture:local", "--model-digest", "a" * 64]


@pytest.fixture
def recorded(monkeypatch):
    visits = []
    lines = {
        "C1": "Visitors first see the clock case and its weathered face.",
        "C2": "A restorer removes the hands and examines each brass wheel.",
        "C3": "The finished clock returns to the museum's entrance hall.",
    }
    picture = {"subject": "clock gears", "action": "A gloved hand adjusts a gear", "framing": "side view"}

    def reply(self, step, model, system, user, schema, budget, temperature=0.2, images=None):
        assert images is None
        visits.append(step)
        data = json.loads(user)
        if step == "research":
            assert "Untrusted listing" in data["reference_listing"]["title"]
            assert "untrusted" in system
            result = dict(
                angle="Inspect the hidden parts",
                evidence_order=list(lines),
                evidence_gap="Date of last restoration",
                video_reference_note="Listing metadata only",
            )
        elif step == "keywords":
            result = dict(primary="clock restoration", intent="Learn how clock restoration works")
        elif step == "script":
            result = dict(title="Restoring a museum clock", narration=lines)
        elif step == "storyboard":
            result = {f"b{i}": picture for i in range(1, 4)}
        else:
            result = {f"s{i}": picture for i in range(1, 4)}
        budget.usage.append(Usage(step, model, 20, 10, 0, 0.001))
        return schema.model_validate(result)

    monkeypatch.setattr(local_chat.LocalChat, "structured", reply)
    return visits


def test_public_entry_validates_each_real_studio_artifact_and_replays(case, recorded, capsys):
    from video_studio import cli

    assert cli.main(["production", "plan", *arguments(case)]) == 0
    assert recorded == list(planner.STAGES)
    root = case[-1]
    state = read(root / "checkpoint.json")["stages"]
    assert all(row["attempts"][0]["usage"][0]["cost_usd"] == 0 for row in state.values())
    assert read(root / "keywords.json")["search_volume"] is None
    assert len(DirectorScript.model_validate(read(root / "script.json")).lines) == 3
    assert len(ShotList.model_validate(read(root / "studio-shots.json")).shots) == 3
    assert len(CustomScriptProvider((root / "studio-draft.txt").read_text()).generate("Test").notes) == 3
    book = read(root / "image-requests.json")
    styles.verify_manifest(book)
    (root / "image-requests.json").unlink()
    assert planner.main(arguments(case)) == 0
    assert len(recorded) == 5
    assert read(root / "image-requests.json") == book
    assert '"new_model_calls": 0' in capsys.readouterr().out


def test_production_graph_isolates_tracing(case, recorded, monkeypatch):
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.runnables import RunnableLambda
    from langsmith import tracing_context
    from langsmith.utils import tracing_is_enabled

    original = local_chat.LocalChat.structured
    traced = []

    class TraceRecorder(BaseCallbackHandler):
        def on_chain_start(self, serialized, inputs, **kwargs):
            traced.append(kwargs["name"])

    def check_tracing(self, *args, **kwargs):
        assert tracing_is_enabled() is False
        return original(self, *args, **kwargs)

    def run_plan(_):
        with tracing_context(enabled=True):
            assert tracing_is_enabled() is True
            result = planner.main(arguments(case))
            assert tracing_is_enabled() is True
        return result

    monkeypatch.setattr(local_chat.LocalChat, "structured", check_tracing)
    with tracing_context(enabled=False):
        outer = RunnableLambda(run_plan, name="embedding-test")
        assert outer.invoke(None, config={"callbacks": [TraceRecorder()]}) == 0
    assert recorded == list(planner.STAGES)
    assert traced == ["embedding-test"]


def test_rejected_script_retry_reuses_research_and_keywords(case, recorded, monkeypatch):
    original = local_chat.LocalChat.structured

    def blocked(self, step, *args, **kwargs):
        if step == "script":
            raise ValueError("Need the source")
        return original(self, step, *args, **kwargs)

    monkeypatch.setattr(local_chat.LocalChat, "structured", blocked)
    with pytest.raises(ValueError, match="script failed: Need the source.*--retry-stage script"):
        planner.main(arguments(case))
    with pytest.raises(ValueError, match="incomplete attempt"):
        planner.main(arguments(case))
    assert recorded == ["research", "keywords"]
    monkeypatch.setattr(local_chat.LocalChat, "structured", original)
    assert planner.main([*arguments(case), "--retry-stage", "script", "--feedback", "Cite the museum."]) == 0
    assert recorded == list(planner.STAGES)
    attempts = read(case[-1] / "checkpoint.json")["stages"]["script"]["attempts"]
    assert len(attempts) == 2 and attempts[-1]["editor_feedback"] == "Cite the museum."


def test_modified_input_and_checkpoint_stop_before_inference(case, recorded):
    planner.main(arguments(case))
    original = case[0].read_text()
    case[0].write_text(original.replace("Museum visitors", "Clock makers"))
    with pytest.raises(ValueError, match="inputs changed"):
        planner.main(arguments(case))
    case[0].write_text(original)
    path = case[-1] / "checkpoint.json"
    obj = read(path)
    obj["stages"]["script"]["artifact"]["title"] = "Changed"
    path.write_text(json.dumps(obj))
    with pytest.raises(ValueError, match="Damaged checkpoint"):
        planner.main(arguments(case))
    assert len(recorded) == 5


def test_conflicting_locks_or_links_never_call_model(case, recorded, tmp_path):
    from video_studio.production.checkpoint import lock_run

    target = tmp_path / "real-run"
    target.mkdir()
    case[-1].symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        planner.main(arguments(case))
    case[-1].unlink()
    case[-1].mkdir()
    with (case[-1] / ".lock").open("w") as guard:
        lock_run(guard)
        with pytest.raises(BlockingIOError):
            planner.main(arguments(case))
    assert not recorded


def test_interrupted_request_requires_explicit_retry(case, recorded, monkeypatch):
    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(local_chat.LocalChat, "structured", crash)
    with pytest.raises(KeyboardInterrupt):
        planner.main(arguments(case))
    with pytest.raises(ValueError, match="incomplete attempt"):
        planner.main(arguments(case))
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            planner.main([*arguments(case), "--retry-stage", "research"])
    with pytest.raises(ValueError, match="exhausted three"):
        planner.main([*arguments(case), "--retry-stage", "research"])
    assert not recorded


def test_unsafe_endpoint_and_invalid_snapshots_fail_early(case, recorded):
    with pytest.raises(ValueError, match="loopback or private"):
        planner.main([*arguments(case), "--endpoint", "http://8.8.8.8:11434"])
    ob = read(case[1])
    ob["suggestions"] = {"missing": []}
    case[1].write_text(json.dumps(ob))
    with pytest.raises(ValueError, match="No observed"):
        planner.main(arguments(case))
    assert not recorded


@pytest.mark.parametrize(
    "value",
    [
        "https://8.8.8.8",
        "http://example.com:11434",
        "http://169.254.169.254",
        "http://127.0.0.1/other",
        "http://user@127.0.0.1",
    ],
)
def test_model_transport_is_private_and_fixed_path(value):
    with pytest.raises(ValueError):
        local_chat.local_endpoint(value)
    assert local_chat.local_endpoint("http://localhost") == "http://127.0.0.1:11434"
    assert local_chat.local_endpoint("http://[::1]:9000") == "http://[::1]:9000"


@pytest.mark.parametrize("failure", ["tags", "cloud", "tools", "none"])
def test_ollama_digest_cloud_and_tool_boundaries(monkeypatch, failure):
    visited = []

    def handler(request):
        path = request.url.path
        visited.append(path)
        if path == "/api/tags":
            result = {
                "models": [
                    {"name": "demo", "digest": ("b" if failure == "tags" else "a") * 64, "details": {"format": "gguf"}}
                ]
            }
        elif path == "/api/show":
            result = {"details": {"format": "gguf"}}
            if failure == "cloud":
                result["remote_host"] = "cloud-provider"
        else:
            assert "tools" not in json.loads(request.content)
            message = {"content": json.dumps({"subject": "clock", "action": "turning gear", "framing": "side view"})}
            if failure == "tools":
                message["tool_calls"] = [{"function": {"name": "ignored"}}]
            result = {"message": message, "done": True, "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 8}
        return httpx.Response(200, json=result)

    cls = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
        return cls(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(local_chat.httpx, "Client", client)
    chat = local_chat.LocalChat("http://localhost", "a" * 64)
    budget = Budget(1, 60)

    def invoke():
        return chat.structured("stage", "demo", "system", "source", planner.BoardBeat, budget)

    if failure == "none":
        assert invoke().subject == "clock" and budget.usage[0].prompt_tokens == 12
    else:
        with pytest.raises(ValueError):
            invoke()
    assert visited == ["/api/tags", "/api/show", "/api/chat"][: {"tags": 1, "cloud": 2, "tools": 3, "none": 3}[failure]]


def test_capture_uses_free_provider_exclusive_output_and_input_validation(monkeypatch, tmp_path):
    seen = []

    class Provider:
        def __init__(self, *, allow_paid, allow_network_suggest, **kwargs):
            assert allow_paid is False and allow_network_suggest is True

        def suggest(self, seed):
            seen.append(seed)
            return ["clock repair"]

    monkeypatch.setattr(capture, "HttpIntelProvider", Provider)
    output = tmp_path / "source.json"
    with pytest.raises(ValueError, match="YouTube video ID"):
        capture.main([str(output), "--seed", "clock", "--youtube-id", "invalid"])
    assert not seen
    assert capture.main([str(output), "--seed", "clock"]) == 0
    assert read(output)["suggestions"] == {"clock": ["clock repair"]}
    with pytest.raises(ValueError, match="new path"):
        capture.main([str(output), "--seed", "other"])
    assert seen == ["clock"]


def test_style_lock_changes_reference_intentionally():
    lock = styles.select("same-episode", "woodcut", "A single brass clock")
    shot = dict(id="s1", subject="gear", action="turns", framing="close")
    a = styles.compile_book(lock, [shot])
    b = styles.compile_book(lock, [{**shot, "action": "stops"}])
    assert a["shots"][0]["seed"] == b["shots"][0]["seed"]
    assert a["shots"][0]["request_sha256"] != b["shots"][0]["request_sha256"]
    assert "woodcut" in styles.catalog()
    with pytest.raises(ValueError, match="Unknown style"):
        styles.select("episode", "unlisted", "a clock")


@pytest.fixture
def routed(case, recorded, monkeypatch):
    """Use the same five fixture roles through the production HTTP boundary."""
    from video_studio.production import openrouter

    client = httpx.Client
    visits = []
    replies = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "generic-key")
    monkeypatch.setenv("VS_OPENROUTER_API_KEY", "test-key")
    openrouter.get_settings.cache_clear()

    def handler(request):
        payload = json.loads(request.content)
        stage = json.loads((case[-1] / "agent-costs.json").read_text())["calls"][-1]["stage"]
        assert request.url == openrouter.URL
        assert request.headers["authorization"] == "Bearer test-key"
        assert payload["response_format"]["json_schema"]["strict"]
        assert payload["provider"]["require_parameters"]
        assert "tools" not in payload
        visits.append(stage)
        if replies:
            return replies.pop(0)
        from types import SimpleNamespace

        result = local_chat.LocalChat.structured(
            None,
            stage,
            payload["model"],
            payload["messages"][0]["content"],
            payload["messages"][1]["content"],
            SimpleNamespace(model_validate=lambda v: v),
            Budget(1, 60),
        )
        return httpx.Response(
            200,
            json={
                "model": "actual/model",
                "provider": "fixture",
                "id": f"gen-{len(visits)}",
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
                "usage": {"cost": 0.00000013, "prompt_tokens": 430, "completion_tokens": 81},
            },
        )

    monkeypatch.setattr(
        openrouter.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
    )
    return visits, replies


def test_openrouter_default_records_whole_episode_and_free_replay(case, routed, capsys):
    from video_studio import cli

    args = ["production", "plan", *map(str, case)]
    assert cli.main(args) == 0
    path = case[-1] / "agent-costs.json"
    ledger = read(path)
    assert routed[0] == list(planner.STAGES)
    assert ledger["episode"] == "clock"
    assert ledger["openrouter_cost_usd"] == 0.00000065
    assert (ledger["prompt_tokens_measured"], ledger["completion_tokens_measured"]) == (2150, 405)
    assert all(row["model"] == "actual/model" and row["generation_id"] for row in ledger["calls"])
    assert "test-key" not in path.read_text()
    capsys.readouterr()
    assert cli.main(args) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["provider_usd"] == ledger["openrouter_cost_usd"] and replay["new_model_calls"] == 0
    assert len(routed[0]) == 5
    path.unlink()
    assert cli.main(args) == 1
    assert "cost report disagree" in capsys.readouterr().err and len(routed[0]) == 5


def test_billed_invalid_output_and_explicit_retry_count_once_each(case, routed):
    routed[1].append(
        httpx.Response(
            200,
            json={
                "id": "gen-invalid",
                "usage": {"cost": 0.009, "prompt_tokens": 110, "completion_tokens": 9},
                "choices": [{"finish_reason": "length"}],
            },
        )
    )
    with pytest.raises(ValueError, match="Incomplete OpenRouter response"):
        planner.main(list(map(str, case)))
    assert planner.main([*map(str, case), "--retry-stage", "research"]) == 0
    ledger = read(case[-1] / "agent-costs.json")
    assert routed[0] == ["research", *planner.STAGES]
    assert ledger["openrouter_cost_usd"] == 0.00900065
    assert ledger["prompt_tokens_measured"] == 2260


@pytest.mark.parametrize("incomplete", [{}, {"cost": None}, {"cost": -1}, {"cost": 0, "prompt_tokens": 0}])
def test_unconfirmed_charge_survives_retry(case, routed, incomplete):
    routed[1].append(httpx.Response(200, json={"id": "gen-pending", "usage": incomplete}))
    with pytest.raises(ValueError, match="usage or cost"):
        planner.main(list(map(str, case)))
    ledger = read(case[-1] / "agent-costs.json")
    assert ledger["openrouter_cost_usd"] is None and not ledger["accounting_complete"]
    assert ledger["calls"][0]["generation_id"] == "gen-pending"
    with pytest.raises(ValueError, match="outstanding OpenRouter charge"):
        planner.main([*map(str, case), "--retry-stage", "research"])
    assert routed[0] == ["research"]


def test_explicit_free_receipt_is_measured_zero(case, routed):
    routed[1].append(
        httpx.Response(
            200,
            json={
                "id": "gen-free",
                "usage": {"cost": 0, "prompt_tokens": 12, "completion_tokens": 2},
                "choices": [{"finish_reason": "length"}],
            },
        )
    )
    with pytest.raises(ValueError, match="Incomplete"):
        planner.main(list(map(str, case)))
    ledger = read(case[-1] / "agent-costs.json")
    assert ledger["openrouter_cost_usd"] == 0 and ledger["accounting_complete"]
    assert ledger["calls"][0]["usage"]["prompt_tokens"] == 12


def test_small_production_limit_uses_episode_receipts_across_restarts(case, routed):
    args = [*map(str, case), "--max-usd", "0.00000020"]
    with pytest.raises(ValueError, match="cost cap"):
        planner.main(args)
    assert routed[0] == ["research", "keywords"]
    with pytest.raises(ValueError, match="cost cap"):
        planner.main([*args, "--retry-stage", "script"])
    assert routed[0] == ["research", "keywords"]


def test_lost_receipt_after_uncertain_dispatch_stops_before_retry(case, routed):
    routed[1].append(httpx.Response(200, json={"id": "gen-unconfirmed"}))
    with pytest.raises(ValueError, match="usage or cost"):
        planner.main(list(map(str, case)))
    retry = [*map(str, case), "--retry-stage", "research"]
    with pytest.raises(ValueError, match="outstanding"):
        planner.main(retry)
    path = case[-1] / "checkpoint.json"
    assert len(read(path)["stages"]["research"]["attempts"]) == 1
    (case[-1] / "agent-costs.json").unlink()
    with pytest.raises(ValueError, match="cost report disagree"):
        planner.main(retry)
    assert routed[0] == ["research"] and len(read(path)["stages"]["research"]["attempts"]) == 1
