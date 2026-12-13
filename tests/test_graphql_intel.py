"""GraphQL integration tests for trend/idea research and YouTube intel (VS-09-008)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests._youtube_research import VIDEO_ID, YOUTUBE_KEY
from tests._youtube_research import install_youtube as install_youtube
from video_studio.api import app
from video_studio.config import get_settings
from video_studio.db import ApiKey, Base, ChannelProfile, Tenant, create_tenant, get_session


@pytest.fixture
def gql_api(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", YOUTUBE_KEY)
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'gql_intel.sqlite'}")
    Base.metadata.create_all(engine, tables=[Tenant.__table__, ApiKey.__table__, ChannelProfile.__table__])

    def request_db():
        with Session(engine) as db:
            yield db

    def tenant():
        with Session(engine) as db:
            row, api_key = create_tenant(db, "GqlIntel", "free")
            tid = row.id
            db.commit()
        return tid, {"Authorization": f"Bearer {api_key}"}

    monkeypatch.setitem(app.dependency_overrides, get_session, request_db)
    with TestClient(app) as client:
        yield client, tenant
    engine.dispose()


def _gql(client: TestClient, headers: dict[str, str], query: str, variables: dict | None = None) -> dict:
    resp = client.post("/v1/graphql", headers=headers, json={"query": query, "variables": variables or {}})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_graphql_trends_outliers_reference_quota_and_tenant_isolation(gql_api, install_youtube):
    client, tenant = gql_api
    _, owner = tenant()
    _, other = tenant()
    install_youtube()

    created = _gql(
        client,
        owner,
        """
        mutation ($queries: [String!]!) {
          researchTrends(queries: $queries, perQuery: 2) {
            id
            sourceProvider
            sourceLicense
            quotaUnitsUsed
            suggestions {
              topic
              score
              source {
                provider
                licenseType
                videoId
                videoUrl
                channelTitle
                views
              }
            }
          }
        }
        """,
        {"queries": ["workshop"]},
    )
    assert "errors" not in created, created
    report = created["data"]["researchTrends"]
    rid = report["id"]
    assert report["sourceProvider"] == "youtube_data_api_v3"
    assert report["sourceLicense"] == "official_api"
    assert report["suggestions"][0]["source"]["videoId"] == VIDEO_ID

    # Cross-tenant query returns NOT_FOUND (404)
    cross = _gql(
        client,
        other,
        "query ($id: UUID!) { trendReport(id: $id) { id } }",
        {"id": rid},
    )
    assert cross["errors"][0]["extensions"]["code"] == "NOT_FOUND"
    assert cross["errors"][0]["extensions"]["status"] == 404

    # List & reference & quota
    summary = _gql(
        client,
        owner,
        """
        query ($url: String!) {
          trendReports { id suggestionCount sourceProvider }
          referenceVideo(url: $url) { videoId title chapters { startS title } }
          researchQuota { keySource unitsUsed unitsLeft dailyLimit }
        }
        """,
        {"url": VIDEO_ID},
    )
    assert "errors" not in summary, summary
    assert [r["id"] for r in summary["data"]["trendReports"]] == [rid]
    assert summary["data"]["referenceVideo"]["videoId"] == VIDEO_ID
    assert summary["data"]["researchQuota"]["keySource"] == "server"

    # Bad reference URL -> ArgumentError (public validation message)
    bad = _gql(client, owner, 'query { referenceVideo(url: "https://evil.example/watch?v=12345678901") { videoId } }')
    assert "provide a YouTube" in bad["errors"][0]["message"]

    # Delete trend report
    deleted = _gql(client, owner, "mutation ($id: UUID!) { deleteTrendReport(id: $id) }", {"id": rid})
    assert deleted["data"]["deleteTrendReport"] is True

    # Outlier discovery & delete
    out = _gql(
        client,
        owner,
        'mutation { discoverOutliers(queries: ["workshop"], perQuery: 2) { id candidates { videoId outlierScore } } }',
    )
    assert "errors" not in out, out
    oid = out["data"]["discoverOutliers"]["id"]
    cross_out = _gql(client, other, "query ($id: UUID!) { outlierReport(id: $id) { id } }", {"id": oid})
    assert cross_out["errors"][0]["extensions"]["status"] == 404
    assert _gql(client, owner, "mutation ($id: UUID!) { deleteOutlierReport(id: $id) }", {"id": oid})["data"] == {
        "deleteOutlierReport": True
    }
