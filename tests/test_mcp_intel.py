"""End-to-end MCP tool tests for trend & idea research (VS-09-008)."""

from __future__ import annotations

import json

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from tests._youtube_research import VIDEO_ID, YOUTUBE_KEY  # noqa: E402
from tests._youtube_research import install_youtube as install_youtube  # noqa: E402
from video_studio import reference_service  # noqa: E402
from video_studio.api import app  # noqa: E402
from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.config import get_settings  # noqa: E402
from video_studio.db import ApiKey, Base, ChannelProfile, Job, JobStatus, Tenant, create_tenant, get_session, utcnow  # noqa: E402
from video_studio.intel.profile import assemble_profile, save_profile  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402


def _server(test_client: TestClient, headers: dict[str, str]):
    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        test_client.headers.update(headers)
        return Client(cfg, http=test_client)

    return build_server(factory)


def _call(server, tool: str, /, **arguments):
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(tool, arguments)

    return anyio.run(go)


def _json(result):
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


def _json_list(result):
    assert not result.isError, result.content
    return [json.loads(block.text) for block in result.content]


def _err(result):
    assert result.isError, result.content
    return json.loads(result.content[0].text)["error"]


@pytest.fixture
def mcp_intel_api(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", YOUTUBE_KEY)
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'mcp_intel.sqlite'}")
    Base.metadata.create_all(
        engine, tables=[Tenant.__table__, ApiKey.__table__, ChannelProfile.__table__, Job.__table__]
    )

    def request_db():
        with Session(engine) as db:
            yield db

    def tenant():
        with Session(engine) as db:
            row, api_key = create_tenant(db, "McpIntel", "free")
            tid = row.id
            db.commit()
        return tid, {"Authorization": f"Bearer {api_key}"}

    monkeypatch.setitem(app.dependency_overrides, get_session, request_db)
    with TestClient(app) as test_client:
        yield test_client, tenant, engine
    test_client.headers.pop("Authorization", None)
    engine.dispose()


def test_mcp_intel_tools_lifecycle_and_tenant_isolation(mcp_intel_api, install_youtube):
    test_client, tenant, engine = mcp_intel_api
    owner_id, owner_headers = tenant()
    _, other_headers = tenant()
    install_youtube()

    owner = _server(test_client, owner_headers)
    other = _server(test_client, other_headers)

    trend = _json(_call(owner, "research_trends", queries=["workshop"], per_query=2))
    tid = trend["id"]
    assert trend["source_provider"] == "youtube_data_api_v3"
    assert trend["suggestions"][0]["source"]["video_id"] == VIDEO_ID

    assert [r["id"] for r in _json_list(_call(owner, "list_trend_reports"))] == [tid]
    assert _json(_call(owner, "get_trend_report", report_id=tid))["id"] == tid

    # Cross-tenant 404
    err = _err(_call(other, "get_trend_report", report_id=tid))
    assert err["code"] == "not_found" and err["status"] == 404
    err_del = _err(_call(other, "delete_trend_report", report_id=tid))
    assert err_del["code"] == "not_found" and err_del["status"] == 404

    assert _json(_call(owner, "delete_trend_report", report_id=tid)) == {"deleted": True, "report_id": tid}

    # Outliers + reference + quota
    out = _json(_call(owner, "discover_outliers", queries=["workshop"], per_query=2))
    oid = out["id"]
    assert [r["id"] for r in _json_list(_call(owner, "list_outlier_reports"))] == [oid]
    assert _json(_call(owner, "get_outlier_report", report_id=oid))["id"] == oid
    assert _err(_call(other, "get_outlier_report", report_id=oid))["status"] == 404
    assert _json(_call(owner, "delete_outlier_report", report_id=oid)) == {"deleted": True, "report_id": oid}

    ref = _json(_call(owner, "inspect_reference_video", url=VIDEO_ID))
    assert ref["video_id"] == VIDEO_ID and len(ref["chapters"]) == 2

    quota = _json(_call(owner, "get_research_quota"))
    assert quota["key_source"] == "server" and quota["units_used"] == 210

    # Reference profiles MCP tools + cross-tenant 404 isolation
    prof = assemble_profile(
        duration_s=10.0,
        width=1920,
        height=1080,
        fps=30.0,
        cut_times_s=[3.0, 6.0],
        captions_text="one two three four five six",
        chapters=[0.0, 5.0],
    )
    with Session(engine) as db:
        job = Job(
            tenant_id=owner_id,
            kind=reference_service.KIND,
            topic="Reference video",
            status=JobStatus.SUCCEEDED,
            result={"media_ms": 10000, "wpm": prof.wpm, "cuts_per_min": prof.cuts_per_min},
            finished_at=utcnow(),
        )
        db.add(job)
        db.commit()
        pid = str(job.id)
    save_profile(get_settings().data_dir, owner_id, prof, profile_id=pid)

    assert [r["id"] for r in _json_list(_call(owner, "list_reference_profiles"))] == [pid]
    got_prof = _json(_call(owner, "get_reference_profile", profile_id=pid))
    assert got_prof["id"] == pid and got_prof["profile"]["chapter_count"] == 2
    assert _err(_call(other, "get_reference_profile", profile_id=pid))["status"] == 404
    assert _err(_call(other, "delete_reference_profile", profile_id=pid))["status"] == 404
    assert _json(_call(owner, "delete_reference_profile", profile_id=pid)) == {"deleted": True, "profile_id": pid}
    assert _err(_call(owner, "get_reference_profile", profile_id=pid))["status"] == 404
    assert _json_list(_call(owner, "list_format_profiles")) == []
    assert _err(_call(owner, "measure_topic_demand", topics=["joinery"]))["status"] == 503
    assert _err(_call(owner, "research_niche", niche="woodworking"))["status"] == 503


def test_mcp_opportunity_ranker_and_format_envelopes_tenant_isolation(mcp_intel_api):
    test_client, tenant, _engine = mcp_intel_api
    _, owner_headers = tenant()
    _, other_headers = tenant()

    owner = _server(test_client, owner_headers)
    other = _server(test_client, other_headers)

    env = _json(
        _call(
            owner,
            "upsert_format_envelope",
            format_name="illustrated-explainer",
            programmatic_min_usd=5.0,
            programmatic_max_usd=25.0,
            generative_min_usd=40.0,
            generative_max_usd=120.0,
            preferred_mode="programmatic",
        )
    )
    assert env["format"] == "illustrated-explainer"
    assert [e["format"] for e in _json_list(_call(owner, "list_format_envelopes"))] == ["illustrated-explainer"]
    assert (
        _json(_call(owner, "get_format_envelope", format_name="illustrated-explainer"))["format"]
        == "illustrated-explainer"
    )

    # Cross-tenant 404 on format envelope
    assert _err(_call(other, "get_format_envelope", format_name="illustrated-explainer"))["status"] == 404
    assert _err(_call(other, "delete_format_envelope", format_name="illustrated-explainer"))["status"] == 404

    report = _json(
        _call(
            owner,
            "rank_opportunities",
            use_offline_provider=True,
            candidates=[
                {
                    "topic": "How canal locks work",
                    "audience": "STEM viewers",
                    "original_angle": "Cutaway gravity flow diagram",
                    "format": "illustrated-explainer",
                    "views": 300000,
                    "age_days": 14,
                    "channel_subscribers": 200000,
                }
            ],
        )
    )
    rid = report["id"]
    assert len(report["ranked"]) == 1
    assert [r["id"] for r in _json_list(_call(owner, "list_opportunity_reports"))] == [rid]
    assert _json(_call(owner, "get_opportunity_report", report_id=rid))["id"] == rid

    # Cross-tenant 404 on opportunity report
    assert _err(_call(other, "get_opportunity_report", report_id=rid))["status"] == 404
    assert _err(_call(other, "delete_opportunity_report", report_id=rid))["status"] == 404

    assert _json(_call(owner, "delete_opportunity_report", report_id=rid)) == {"deleted": True, "report_id": rid}
    assert _json(_call(owner, "delete_format_envelope", format_name="illustrated-explainer")) == {
        "deleted": True,
        "format": "illustrated-explainer",
    }
