"""MCP tool tests for owner-attested YouTube & social link imports (VS-09-007)."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio import link_import as li  # noqa: E402
from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402
from video_studio.providers import netguard  # noqa: E402

pytestmark = pytest.mark.db
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg required")

STATEMENT = "I own the copyright to this original video and authorize Video Studio to import it."


def _public_dns(_host: str, port: int, proto: int = 0):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def _server(client, headers):
    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        client.headers.update(headers)
        return Client(cfg, http=client)

    return build_server(factory)


def _call(server, tool: str, **arguments):
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(tool, arguments)

    return anyio.run(go)


class _StubAdapter:
    name = "yt-dlp"

    def __init__(self, path: Path) -> None:
        self._path = path

    def download(self, parsed, dest_dir, **_kwargs):
        dest = dest_dir / f"{uuid.uuid4().hex}.mp4"
        shutil.copyfile(self._path, dest)
        return li.DownloadedMedia(
            path=dest,
            filename="mcp_owner.mp4",
            downloader="yt-dlp",
            source_title="MCP Owner Clip",
            source_author="MCP Owner",
            external_video_id=parsed.external_video_id,
            drm_checked=True,
        )


@needs_ffmpeg
def test_mcp_link_imports_lifecycle_and_tenant_isolation(client, make_tenant, tmp_path, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    mp4 = tmp_path / "mcp.mp4"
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

    _, h_a = make_tenant("mcp-li-a", plan="pro")
    _, h_b = make_tenant("mcp-li-b", plan="pro")
    srv_a = _server(client, h_a)
    srv_b = _server(client, h_b)

    plats = _call(srv_a, "list_link_import_platforms")
    assert not plats.isError
    assert json.loads(plats.content[0].text)["rights_attestation_required"] is True

    insp = _call(srv_a, "inspect_link_import", url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert not insp.isError
    assert json.loads(insp.content[0].text)["platform"] == "youtube"

    # Negative: rights_attested=False -> structured MCP validation_error
    bad = _call(
        srv_a,
        "create_link_import",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        rights_attested=False,
        rights_statement=STATEMENT,
        attested_by="owner@example.com",
    )
    assert bad.isError
    assert json.loads(bad.content[0].text)["error"]["code"] == "validation_error"

    # Positive create
    created = _call(
        srv_a,
        "create_link_import",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        rights_attested=True,
        rights_statement=STATEMENT,
        attested_by="owner@example.com",
    )
    assert not created.isError, created.content
    rec = json.loads(created.content[0].text)
    assert rec["status"] == "succeeded"

    got = _call(srv_a, "get_link_import", import_id=rec["id"])
    assert not got.isError and json.loads(got.content[0].text)["id"] == rec["id"]

    prov = _call(srv_a, "get_link_import_provenance", import_id=rec["id"])
    assert not prov.isError and json.loads(prov.content[0].text)["rights_statement"] == STATEMENT

    listed = _call(srv_a, "list_link_imports", platform="youtube")
    assert not listed.isError
    assert rec["id"] in listed.content[0].text

    # Cross-tenant isolation: Tenant B gets not_found (404)
    cross = _call(srv_b, "get_link_import", import_id=rec["id"])
    assert cross.isError
    assert json.loads(cross.content[0].text)["error"]["code"] == "not_found"

    deleted = _call(srv_a, "delete_link_import", import_id=rec["id"])
    assert not deleted.isError and json.loads(deleted.content[0].text)["deleted"] is True
