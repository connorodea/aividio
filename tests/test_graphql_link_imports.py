"""GraphQL parity tests for Link Imports (VS-09-007)."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from video_studio import link_import as li
from video_studio.providers import netguard

pytestmark = pytest.mark.db
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg required")

STATEMENT = "I own the copyright to this original video and authorize Video Studio to import it."


def _public_dns(_host: str, port: int, proto: int = 0):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def _gql(client, headers, query: str, variables: dict | None = None):
    resp = client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


class _StubAdapter:
    name = "yt-dlp"

    def __init__(self, path: Path) -> None:
        self._path = path

    def download(self, parsed, dest_dir, **_kwargs):
        dest = dest_dir / f"{uuid.uuid4().hex}.mp4"
        shutil.copyfile(self._path, dest)
        return li.DownloadedMedia(
            path=dest,
            filename="owner.mp4",
            downloader="yt-dlp",
            source_title="GraphQL Owner Video",
            source_author="Owner",
            external_video_id=parsed.external_video_id,
            drm_checked=True,
        )


@needs_ffmpeg
def test_graphql_link_imports_crud_rights_enforcement_and_tenant_isolation(client, make_tenant, tmp_path, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    mp4 = tmp_path / "gql.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(mp4),
        ],
        check=True,
    )
    monkeypatch.setattr(li, "download_adapter_override", _StubAdapter(mp4))

    _, h_a = make_tenant("gql-li-a", plan="pro")
    _, h_b = make_tenant("gql-li-b", plan="pro")

    # Query platforms + inspect mutation
    plats = _gql(
        client,
        h_a,
        "{ linkImportPlatforms { rightsAttestationRequired drmCircumventionAllowed limits { plan maxVideoSeconds } } }",
    )
    assert plats["data"]["linkImportPlatforms"]["rightsAttestationRequired"] is True
    assert plats["data"]["linkImportPlatforms"]["drmCircumventionAllowed"] is False

    insp = _gql(
        client,
        h_a,
        'mutation { inspectLinkImport(url: "https://youtu.be/dQw4w9WgXcQ") { platform externalVideoId downloader } }',
    )
    assert insp["data"]["inspectLinkImport"]["platform"] == "youtube"

    # Negative: rightsAttested=false returns GraphQL error with 422 status
    bad = _gql(
        client,
        h_a,
        """
        mutation($url: String!, $stmt: String!) {
          createLinkImport(url: $url, rightsAttested: false, rightsStatement: $stmt, attestedBy: "a@b.com") { id }
        }
        """,
        {"url": "https://youtu.be/dQw4w9WgXcQ", "stmt": STATEMENT},
    )
    assert bad.get("errors")

    # Positive create + query + provenance + cross-tenant 404 + delete
    created = _gql(
        client,
        h_a,
        """
        mutation($url: String!, $stmt: String!) {
          createLinkImport(url: $url, rightsAttested: true, rightsStatement: $stmt, attestedBy: "a@b.com") {
            id status platform rightsAttested rightsStatement uploadId
          }
        }
        """,
        {"url": "https://youtu.be/dQw4w9WgXcQ", "stmt": STATEMENT},
    )
    assert not created.get("errors"), created
    rec = created["data"]["createLinkImport"]
    assert rec["status"] == "succeeded" and rec["rightsAttested"] is True

    prov = _gql(
        client,
        h_a,
        "query($id: UUID!) { linkImportProvenance(id: $id) { rightsAttested rightsStatement drmChecked } }",
        {"id": rec["id"]},
    )
    assert prov["data"]["linkImportProvenance"]["rightsStatement"] == STATEMENT

    # Tenant B gets NOT_FOUND (404)
    cross = _gql(
        client,
        h_b,
        "query($id: UUID!) { linkImport(id: $id) { id } }",
        {"id": rec["id"]},
    )
    assert cross["errors"][0]["extensions"]["status"] == 404

    deleted = _gql(
        client,
        h_a,
        "mutation($id: UUID!) { deleteLinkImport(id: $id) }",
        {"id": rec["id"]},
    )
    assert deleted["data"]["deleteLinkImport"] is True
