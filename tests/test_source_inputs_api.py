"""End-to-end API, worker, tenant-isolation, and MCP tests for VS-08-011 multimodal sources.

Covers:
- Resumable PDF upload (`POST/PATCH/POST /v1/uploads` -> kind="pdf", active-content/magic-byte rejection)
- `POST /v1/jobs` with `source` for all 4 input types (article URL, PDF upload, social post text, audio upload)
  plus shorthand payloads (`{url}`, `{pdf_upload_id}`, `{audio_upload_id}`, `{text}`)
- `POST /v1/jobs/estimate` with `source`
- URL validation via `providers/netguard.py` (blocks http://, loopback, RFC1918, link-local, credentials)
- Real worker execution rendering playable 1080x1920 H.264 + AAC MP4s + captions.srt/vtt for every input type
- Upload deletion protection while a source job is queued (`uses_upload`)
- Strict HTTP 404 tenant isolation on another tenant's PDF upload, audio upload, and source jobs
- `create_source_job` MCP tool through the real FastAPI app
"""

from __future__ import annotations

import math
import shutil
import socket
import struct
import uuid
import wave
import zlib
from pathlib import Path

import anyio
import httpx
import pytest

from video_studio import source_inputs
from video_studio.align import Word
from video_studio.client import Client, ClientConfig
from video_studio.config import get_settings
from video_studio.jobs import execute
from video_studio.providers import netguard
from video_studio.render import verify_output
from video_studio.storage import job_dir
from video_studio.timeline import Timeline

pytestmark = pytest.mark.db


def _build_flate_pdf(page_streams: list[bytes], *, extra_catalog: bytes = b"") -> bytes:
    objects: list[bytes] = []
    n_pages = len(page_streams)
    page_ids = [3 + 2 * i for i in range(n_pages)]
    stream_ids = [4 + 2 * i for i in range(n_pages)]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids).encode("ascii")
    objects.append(b"<< /Type /Catalog /Pages 2 0 R " + extra_catalog + b" >>")
    objects.append(f"<< /Type /Pages /Count {n_pages} /Kids [{kids.decode('ascii')}] >>".encode("ascii"))
    for sid, raw in zip(stream_ids, page_streams, strict=True):
        comp = zlib.compress(raw)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {sid} 0 R >>".encode("ascii"))
        objects.append(
            f"<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii") + comp + b"\nendstream"
        )
    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")
    xref = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _wav_bytes(*, duration_ms: int = 2400, sr: int = 24000) -> bytes:
    import io

    n = int(round(duration_ms * sr / 1000.0))
    pcm = bytearray(n * 2)
    for i in range(n):
        t = i / sr
        env = 0.35 + 0.65 * abs(math.sin(2.0 * math.pi * 3.0 * t))
        sig = 0.6 * math.sin(2.0 * math.pi * 210.0 * t) + 0.4 * math.sin(2.0 * math.pi * 420.0 * t)
        struct.pack_into("<h", pcm, i * 2, int(round(0.28 * env * sig * 32767.0)))
    bio = io.BytesIO()
    with wave.open(bio, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return bio.getvalue()


def _upload_bytes(client, headers: dict, filename: str, payload: bytes, *, complete: bool = True) -> dict:
    r = client.post("/v1/uploads", headers=headers, json={"filename": filename, "size_bytes": len(payload)})
    assert r.status_code == 201, r.text
    up = r.json()
    r = client.patch(
        f"/v1/uploads/{up['id']}",
        headers={**headers, "Upload-Offset": "0"},
        content=payload,
    )
    assert r.status_code == 200, r.text
    if not complete:
        return r.json()
    r = client.post(f"/v1/uploads/{up['id']}/complete", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_pdf_upload_validation_positive_and_negative(client, make_tenant):
    _, h_a = make_tenant("pdf-a")
    _, h_b = make_tenant("pdf-b")

    valid_pdf = _build_flate_pdf(
        [b"BT /F1 12 Tf (Quarterly Revenue Summary) Tj T* (Cloud margins climbed twenty percent this quarter.) Tj ET"]
    )
    up = _upload_bytes(client, h_a, "report.pdf", valid_pdf)
    assert up["kind"] == "pdf"
    assert up["status"] == "ready"
    assert up["content_type"] == "application/pdf"
    assert up["sha256"]

    # Tenant isolation on PDF upload -> 404
    assert client.get(f"/v1/uploads/{up['id']}", headers=h_b).status_code == 404
    assert client.delete(f"/v1/uploads/{up['id']}", headers=h_b).status_code == 404

    # Negative: fake non-PDF bytes with .pdf extension -> 422 rejected
    r_init = client.post("/v1/uploads", headers=h_a, json={"filename": "fake.pdf", "size_bytes": 16})
    assert r_init.status_code == 201
    fake_id = r_init.json()["id"]
    assert (
        client.patch(
            f"/v1/uploads/{fake_id}", headers={**h_a, "Upload-Offset": "0"}, content=b"NOT_A_PDF_HEADER"
        ).status_code
        == 200
    )
    r_bad = client.post(f"/v1/uploads/{fake_id}/complete", headers=h_a)
    assert r_bad.status_code == 422

    # Negative: PDF with /JavaScript active content -> 422 rejected
    js_pdf = _build_flate_pdf([b"BT (Hello world.) Tj ET"], extra_catalog=b"/OpenAction << /S /JavaScript /JS (x) >>")
    r_js = client.post("/v1/uploads", headers=h_a, json={"filename": "evil.pdf", "size_bytes": len(js_pdf)})
    assert r_js.status_code == 201
    js_id = r_js.json()["id"]
    assert (
        client.patch(f"/v1/uploads/{js_id}", headers={**h_a, "Upload-Offset": "0"}, content=js_pdf).status_code == 200
    )
    assert client.post(f"/v1/uploads/{js_id}/complete", headers=h_a).status_code == 422

    # Negative: PDF exceeding 25 MiB cap -> 413
    r_big = client.post("/v1/uploads", headers=h_a, json={"filename": "huge.pdf", "size_bytes": 26 * 1024 * 1024})
    assert r_big.status_code == 413


def test_jobs_source_admission_netguard_idempotency_and_tenant_isolation(client, make_tenant, monkeypatch):
    _, h_a = make_tenant("src-a")
    _, h_b = make_tenant("src-b")

    # Prevent real background execution during admission tests
    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: queued.append(jid))

    # Realistic DNS map for netguard SSRF tests
    dns_map = {
        "news.example": "93.184.216.34",
        "127.0.0.1": "127.0.0.1",
        "169.254.169.254": "169.254.169.254",
        "private.internal": "10.0.0.5",
    }

    def fake_resolve(host: str, port: int, *args, **kwargs):
        del args, kwargs
        ip = dns_map.get(host)
        if ip is None:
            raise socket.gaierror("unknown host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(netguard, "_resolve", fake_resolve)

    valid_pdf = _build_flate_pdf(
        [b"BT /F1 12 Tf (Launch Brief) Tj T* (Product launch reached fifty thousand teams globally.) Tj ET"]
    )
    pdf_up = _upload_bytes(client, h_a, "launch.pdf", valid_pdf)
    pending_pdf = _upload_bytes(client, h_a, "pending.pdf", valid_pdf, complete=False)
    aud_up = _upload_bytes(client, h_a, "clip.wav", _wav_bytes(duration_ms=2200))

    # 1. Article URL accepted + idempotent replay + conflict on different source
    r1 = client.post(
        "/v1/jobs",
        headers={**h_a, "Idempotency-Key": "src-idem-1"},
        json={"source": {"kind": "url", "url": "https://news.example/story"}},
    )
    assert r1.status_code == 202, r1.text
    j1 = r1.json()
    assert j1["options"]["source"] == {"kind": "url", "url": "https://news.example/story"}

    r1_replay = client.post(
        "/v1/jobs",
        headers={**h_a, "Idempotency-Key": "src-idem-1"},
        json={"source": {"url": "https://news.example/story"}},
    )
    assert r1_replay.status_code == 202
    assert r1_replay.json()["id"] == j1["id"]

    r1_conflict = client.post(
        "/v1/jobs",
        headers={**h_a, "Idempotency-Key": "src-idem-1"},
        json={"source": {"kind": "url", "url": "https://news.example/other"}},
    )
    assert r1_conflict.status_code == 409

    # 2. SSRF URL rejections through providers/netguard.py -> 422
    for bad_url in (
        "http://news.example/story",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://private.internal/secret",
        "https://user:pass@news.example/story",
    ):
        r_ssrf = client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "url", "url": bad_url}})
        assert r_ssrf.status_code == 422, f"expected 422 for {bad_url}, got {r_ssrf.status_code}: {r_ssrf.text}"

    # 3. PDF upload accepted (and shorthand), upload protected from delete while job is queued
    r_pdf = client.post(
        "/v1/jobs",
        headers=h_a,
        json={"source": {"pdf_upload_id": pdf_up["id"]}},
    )
    assert r_pdf.status_code == 202, r_pdf.text
    j_pdf = r_pdf.json()
    assert j_pdf["options"]["source"] == {"kind": "pdf", "upload_id": pdf_up["id"]}
    assert client.delete(f"/v1/uploads/{pdf_up['id']}", headers=h_a).status_code == 409

    # 4. Social post text accepted (shorthand + explicit)
    r_soc = client.post(
        "/v1/jobs",
        headers=h_a,
        json={"source": {"text": "1/2 Cloud pipelines ship daily.\n\n2/2 Security audits keep data isolated."}},
    )
    assert r_soc.status_code == 202, r_soc.text
    assert r_soc.json()["options"]["source"]["kind"] == "social_post"

    # 5. Audio upload accepted
    r_aud = client.post(
        "/v1/jobs",
        headers=h_a,
        json={"source": {"kind": "audio", "upload_id": aud_up["id"], "language": "en"}},
    )
    assert r_aud.status_code == 202, r_aud.text
    assert r_aud.json()["options"]["source"] == {"kind": "audio", "upload_id": aud_up["id"], "language": "en"}

    # 6. Estimate works for every source kind
    for src_payload in (
        {"kind": "url", "url": "https://news.example/story"},
        {"kind": "pdf", "upload_id": pdf_up["id"]},
        {"kind": "social_post", "text": "Shipping multimodal video pipelines."},
        {"kind": "audio", "upload_id": aud_up["id"]},
    ):
        r_est = client.post("/v1/jobs/estimate", headers=h_a, json={"source": src_payload})
        assert r_est.status_code == 200, r_est.text
        assert r_est.json()["quota"]["allowed"] is True

    # 7. Negative validation checks
    # Pending upload -> 409
    assert (
        client.post(
            "/v1/jobs", headers=h_a, json={"source": {"kind": "pdf", "upload_id": pending_pdf["id"]}}
        ).status_code
        == 409
    )
    # Wrong upload kind (audio as pdf, pdf as audio, pdf as source_upload_id) -> 422
    assert (
        client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "pdf", "upload_id": aud_up["id"]}}).status_code
        == 422
    )
    assert (
        client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "audio", "upload_id": pdf_up["id"]}}).status_code
        == 422
    )
    assert client.post("/v1/jobs", headers=h_a, json={"source_upload_id": pdf_up["id"]}).status_code == 422
    # Mutual exclusivity with script / voice+speed on audio -> 422
    assert (
        client.post(
            "/v1/jobs",
            headers=h_a,
            json={
                "source": {"kind": "url", "url": "https://news.example/story"},
                "script": "Twenty chars of custom text.",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/jobs",
            headers=h_a,
            json={"source": {"kind": "audio", "upload_id": aud_up["id"]}, "speed": 1.1},
        ).status_code
        == 422
    )
    # Empty / too-long social post -> 422
    assert (
        client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "social_post", "text": "   "}}).status_code == 422
    )
    assert (
        client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "social_post", "text": "a" * 10001}}).status_code
        == 422
    )
    # Malformed upload UUID -> 422
    assert (
        client.post("/v1/jobs", headers=h_a, json={"source": {"kind": "pdf", "upload_id": "not-a-uuid"}}).status_code
        == 422
    )

    # 8. Strict tenant isolation (another tenant's key gets 404 on every resource)
    assert (
        client.post("/v1/jobs", headers=h_b, json={"source": {"kind": "pdf", "upload_id": pdf_up["id"]}}).status_code
        == 404
    )
    assert (
        client.post("/v1/jobs", headers=h_b, json={"source": {"kind": "audio", "upload_id": aud_up["id"]}}).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/jobs/estimate", headers=h_b, json={"source": {"kind": "pdf", "upload_id": pdf_up["id"]}}
        ).status_code
        == 404
    )
    assert client.get(f"/v1/jobs/{j1['id']}", headers=h_b).status_code == 404
    assert client.get(f"/v1/jobs/{j_pdf['id']}", headers=h_b).status_code == 404
    assert client.get(f"/v1/jobs/{j_pdf['id']}/files", headers=h_b).status_code == 404


def test_e2e_worker_renders_all_four_source_types_and_mcp(client, make_tenant, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe required for real MP4 render test")

    tenant_id, h_a = make_tenant("e2e-src")
    _, h_b = make_tenant("e2e-other")

    # Queue manually so we can run execute() cleanly with mocked article transport & audio transcriber
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _jid: None)

    article_html = (
        "<html><head><title>Cloud AI Latency Report</title></head><body>"
        "<article><h1>Cloud AI Latency Report</h1>"
        "<p>Quantized neural servers cut API latency by sixty percent across global clusters.</p>"
        "<p>Security audits guarantee strict tenant isolation for every automated render pipeline.</p>"
        "</article></body></html>"
    )
    real_render = source_inputs.render_source_input_to_video

    class _FakeTranscriber:
        def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
            del wav_path, language
            return [
                Word("Revenue", 80, 480),
                Word("growth", 500, 950),
                Word("climbed.", 970, 1400),
                Word("Rocket", 1450, 1800),
                Word("launch", 1820, 2150),
                Word("succeeded.", 2170, 2350),
            ]

    def _patched_render(*args, **kwargs):
        kwargs.setdefault(
            "transport",
            httpx.MockTransport(
                lambda req: httpx.Response(200, text=article_html, headers={"Content-Type": "text/html"})
            ),
        )
        kwargs.setdefault("transcriber", _FakeTranscriber())
        kwargs.setdefault("max_scenes", 2)
        return real_render(*args, **kwargs)

    monkeypatch.setattr(source_inputs, "render_source_input_to_video", _patched_render)

    pdf_bytes = _build_flate_pdf(
        [
            b"BT /F1 12 Tf (Quarterly Revenue Brief) Tj T* "
            b"(Quarterly revenue margins climbed twenty eight percent after cloud rollout.) Tj T* "
            b"(Security isolation protected every customer upload in production.) Tj ET"
        ]
    )
    pdf_up = _upload_bytes(client, h_a, "quarterly.pdf", pdf_bytes)
    aud_up = _upload_bytes(client, h_a, "take.wav", _wav_bytes(duration_ms=2400))

    cases = [
        ("url", {"kind": "url", "url": "https://news.example/cloud-latency"}),
        ("pdf", {"kind": "pdf", "upload_id": pdf_up["id"]}),
        (
            "social_post",
            {
                "kind": "social_post",
                "text": (
                    "1/2 Cloud AI pipelines ship faster video timelines.\n\n2/2 Global network teams save hours daily."
                ),
                "author_handle": "@studio",
                "platform": "x",
            },
        ),
        ("audio", {"kind": "audio", "upload_id": aud_up["id"], "language": "en"}),
    ]

    settings = get_settings()
    for kind, src in cases:
        r = client.post("/v1/jobs", headers=h_a, json={"source": src})
        assert r.status_code == 202, r.text
        jid = uuid.UUID(r.json()["id"])

        status_out = execute(jid, settings, None, final_attempt=True)
        assert status_out.value == "succeeded"

        r_job = client.get(f"/v1/jobs/{jid}", headers=h_a)
        assert r_job.status_code == 200
        job_data = r_job.json()
        assert job_data["status"] == "succeeded"
        assert job_data["result"]["source_kind"] == kind

        # Verify downloadable files exist & other tenant gets 404
        r_files = client.get(f"/v1/jobs/{jid}/files", headers=h_a)
        assert r_files.status_code == 200
        files = r_files.json()["files"]
        assert "output.mp4" in files
        assert "captions.srt" in files
        assert "timeline.json" in files
        assert client.get(f"/v1/jobs/{jid}/files", headers=h_b).status_code == 404

        # Cold ffprobe verification via render.verify_output
        jdir = job_dir(settings.data_dir, uuid.UUID(tenant_id), jid)
        tl = Timeline.model_validate_json((jdir / "timeline.json").read_text(encoding="utf-8"))
        summary = verify_output(jdir / "output.mp4", tl, tolerance_ms=150)
        assert summary["width"] == 1080
        assert summary["height"] == 1920
        assert summary["video_codec"] == "h264"
        assert summary["audio_codec"] == "aac"
        assert abs(summary["duration_ms"] - tl.duration_ms) <= 150
        assert (jdir / "captions.srt").read_text(encoding="utf-8").strip()

    # Verify MCP tool create_source_job against the real FastAPI app
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    def _factory() -> Client:
        cfg = ClientConfig("http://testserver", h_a["Authorization"][7:])
        client.headers.update(h_a)
        return Client(cfg, http=client)

    server = build_server(_factory)

    async def _call_mcp():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(
                "create_source_job",
                {"kind": "social_post", "text": "1/2 MCP drives multimodal video creation."},
            )

    res = anyio.run(_call_mcp)
    assert not res.isError
    assert "social_post" in res.content[0].text
