from __future__ import annotations

import hashlib
import importlib
import math
import shutil
import socket
import struct
import subprocess
import uuid
import wave
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio import ingest
from video_studio.align import Word
from video_studio.db import Batch, ChannelProfile, Job, JobStatus, Tenant, Upload, UploadStatus, utcnow
from video_studio.providers import netguard


def _si() -> Any:
    return importlib.import_module("video_studio.source_inputs")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_sqlite_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    for tbl in (Tenant.__table__, Batch.__table__, Upload.__table__, Job.__table__, ChannelProfile.__table__):
        tbl.create(engine)
    return Session(engine)


def _build_minimal_flate_pdf(
    page_streams: list[bytes],
    *,
    extra_catalog_bytes: bytes = b"",
) -> bytes:
    """Build a valid multi-page %PDF-1.4 document with /FlateDecode content streams."""
    objects: list[bytes] = []
    # Obj 1: Catalog, Obj 2: Pages
    n_pages = len(page_streams)
    page_obj_ids = [3 + 2 * i for i in range(n_pages)]
    stream_obj_ids = [4 + 2 * i for i in range(n_pages)]

    kids_refs = " ".join(f"{pid} 0 R" for pid in page_obj_ids).encode("ascii")
    objects.append(b"<< /Type /Catalog /Pages 2 0 R " + extra_catalog_bytes + b" >>")
    objects.append(f"<< /Type /Pages /Count {n_pages} /Kids [{kids_refs.decode('ascii')}] >>".encode("ascii"))

    for pid, sid, raw_content in zip(page_obj_ids, stream_obj_ids, page_streams, strict=True):
        del pid
        compressed = zlib.compress(raw_content)
        page_dict = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {sid} 0 R >>".encode("ascii")
        stream_obj = (
            f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + compressed
            + b"\nendstream"
        )
        objects.append(page_dict)
        objects.append(stream_obj)

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _write_speech_wav(path: Path, *, duration_ms: int = 4800, sr: int = 24000) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(round(duration_ms * sr / 1000.0))
    pcm = bytearray(n_samples * 2)
    for i in range(n_samples):
        t = i / sr
        cadence = 0.35 + 0.65 * abs(math.sin(2.0 * math.pi * 3.5 * t))
        tone = 0.6 * math.sin(2.0 * math.pi * 195.0 * t) + 0.4 * math.sin(2.0 * math.pi * 390.0 * t)
        val = int(round(0.28 * cadence * tone * 32767.0))
        struct.pack_into("<h", pcm, i * 2, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return _sha256_file(path)


def test_article_url_ingest_netguard_ssrf_redirects_size_cap_and_html_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    si = _si()

    dns_map: dict[str, str] = {
        "news.example": "93.184.216.34",
        "cdn-news.example": "93.184.216.35",
        "loop.example": "93.184.216.36",
        "huge.example": "93.184.216.37",
        "private10.example": "10.0.0.8",
        "meta.example": "169.254.169.254",
        "v6loop.example": "::1",
        "nat64loop.example": "64:ff9b::7f00:1",
    }

    def _fake_resolve(host: str, port: int, proto: int = 0) -> list[Any]:
        ip = dns_map.get(host)
        if ip is None:
            raise socket.gaierror("unknown host")
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]

    monkeypatch.setattr(netguard, "_resolve", _fake_resolve)

    article_html = """
    <html>
      <head>
        <title>Cloud Revenue &amp; AI Compute Efficiency Report</title>
        <style>.banner { display: none; }</style>
        <script>window.__SECRET__ = "ignore_script_noise";</script>
      </head>
      <body>
        <nav>Subscribe | Sign In | Cookie Banner</nav>
        <article>
          <h1>Cloud Compute Efficiency Doubles Quarterly Margin</h1>
          <p>Enterprise cloud teams cut GPU latency by forty percent using quantized inference pipelines.</p>
          <p>Quarterly revenue growth accelerated across automated video workflows while server costs dropped.</p>
          <p>Security audits confirmed strict network isolation protected every tenant workload in production.</p>
        </article>
        <footer>Copyright 2026 Ignored Footer Links</footer>
      </body>
    </html>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u == "https://news.example/start":
            return httpx.Response(302, headers={"Location": "https://cdn-news.example/story"})
        if u == "https://cdn-news.example/story":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=article_html)
        if u == "https://news.example/open-redirect-ssrf":
            return httpx.Response(302, headers={"Location": "https://meta.example/latest/meta-data/"})
        if u.startswith("https://loop.example/"):
            return httpx.Response(302, headers={"Location": "https://loop.example/next"})
        if u == "https://huge.example/big":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<p>" + (b"A" * 9000) + b"</p>")
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    plan = si.extract_article_source("https://news.example/start", transport=transport, max_scenes=3)

    assert plan.input_kind == "url"
    assert "Cloud" in plan.title
    assert plan.provenance.source == "article_url"
    assert plan.provenance.url == "https://cdn-news.example/story"
    assert len(plan.scenes) == 3
    combined = " ".join(s.narration for s in plan.scenes)
    assert "ignore_script_noise" not in combined
    assert "Cookie Banner" not in combined
    assert "Ignored Footer" not in combined
    assert any(s.motif in ("tech", "finance", "security") for s in plan.scenes)

    # Direct SSRF / scheme / credential / redirect-to-metadata / redirect-loop / max_bytes rejections
    blocked_urls = [
        "http://news.example/start",
        "https://user:secret@news.example/start",
        "https://127.0.0.1/admin",
        "https://private10.example/internal",
        "https://meta.example/latest",
        "https://v6loop.example/status",
        "https://nat64loop.example/status",
        "https://news.example/open-redirect-ssrf",
        "https://loop.example/start",
    ]
    for bad_url in blocked_urls:
        with pytest.raises(si.SourceInputValidationError):
            si.extract_article_source(bad_url, transport=transport)

    with pytest.raises(si.SourceInputValidationError):
        si.extract_article_source("https://huge.example/big", transport=transport, max_bytes=4096)


def test_pdf_ingest_flatedecode_utf16_escapes_and_zipbomb_active_content_guards(tmp_path: Path) -> None:
    si = _si()

    utf16_title_hex = ("FEFF" + "Quarterly Launch Briefing".encode("utf-16-be").hex()).upper()
    page1 = (
        f"BT /F1 18 Tf 72 720 Td <{utf16_title_hex}> Tj "
        "0 -28 Td [(Revenue) -220 (growth) -200 (reached) -200 (record) -200 (margins) -200 (in) -200 (Q3.)] TJ "
        "0 -24 Td (Automated AI pipelines\\040cut render latency \\(by 52%\\) across cloud clusters.) Tj ET"
    ).encode("ascii")
    page2 = (
        b"BT /F1 14 Tf 72 700 Td "
        b"(Rocket launch milestones remain on schedule for global network rollout next month.) Tj ET"
    )
    pdf_file = tmp_path / "briefing.pdf"
    pdf_file.write_bytes(_build_minimal_flate_pdf([page1, page2]))

    plan = si.extract_pdf_source(pdf_file, upload_id="pdf-up-001", max_scenes=3)
    assert plan.input_kind == "pdf"
    assert plan.provenance.source == "upload"
    assert plan.provenance.upload_id == "pdf-up-001"
    assert len(plan.scenes) >= 2
    joined = (plan.title + " " + " ".join(s.narration for s in plan.scenes)).lower()
    assert "revenue growth" in joined
    assert "52%" in joined
    assert "launch" in joined

    # Reject non-PDF magic header
    not_pdf = tmp_path / "not_a_pdf.pdf"
    not_pdf.write_bytes(b"HELLO WORLD NOT A PDF")
    with pytest.raises(si.SourceInputValidationError):
        si.extract_pdf_source(not_pdf)

    # Reject active-content /JavaScript PDF
    js_pdf = tmp_path / "active_js.pdf"
    js_pdf.write_bytes(
        _build_minimal_flate_pdf([page1], extra_catalog_bytes=b"/OpenAction << /S /JavaScript /JS (app.alert(1)) >>")
    )
    with pytest.raises(si.SourceInputValidationError):
        si.extract_pdf_source(js_pdf)

    # Reject > max_pages cap
    with pytest.raises(si.SourceInputValidationError):
        si.extract_pdf_source(pdf_file, max_pages=1)

    # Reject /FlateDecode decompression bomb exceeding max_decompressed_stream_bytes
    bomb_payload = b"BT (" + (b"X" * 200_000) + b") Tj ET"
    bomb_pdf = tmp_path / "bomb.pdf"
    bomb_pdf.write_bytes(_build_minimal_flate_pdf([bomb_payload]))
    with pytest.raises(si.SourceInputValidationError):
        si.extract_pdf_source(bomb_pdf, max_decompressed_stream_bytes=16_384)


def test_social_post_and_audio_upload_word_timed_visual_matching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    si = _si()

    thread_text = (
        "1/3 Our cloud AI system cut video render latency in half today https://example.com/blog #ai #cloud\n\n"
        "2/3 Revenue margins jumped 38 percent after launching automated scene workflows #growth #saas\n\n"
        "3/3 Security audits verified zero cross-tenant leaks across global network nodes #security"
    )
    social_plan = si.extract_social_post_source(
        thread_text,
        author_handle="studio_builder",
        platform="x",
        max_scenes=3,
    )
    assert social_plan.input_kind == "social_post"
    assert len(social_plan.scenes) == 3
    for sc in social_plan.scenes:
        assert "https://" not in sc.narration
    assert {sc.motif for sc in social_plan.scenes} >= {"tech", "finance", "security"}

    with pytest.raises(si.SourceInputValidationError):
        si.extract_social_post_source("   ")
    with pytest.raises(si.SourceInputValidationError):
        si.extract_social_post_source("x" * 12_000, max_chars=10_000)

    # Audio upload extraction: reject MP4 video disguised as audio upload
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    fake_audio_mp4 = tmp_path / "video_disguised.mp4"
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1E293B:s=320x240:r=15:d=1.0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(fake_audio_mp4),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with pytest.raises(si.SourceInputValidationError):
        si.extract_audio_source(fake_audio_mp4)

    # Valid speech WAV upload with deterministic word-level timings + default WhisperAligner fallback check
    wav_file = tmp_path / "voiceover.wav"
    _write_speech_wav(wav_file, duration_ms=4800)

    canned_words = [
        Word("Quarterly", 80, 480),
        Word("revenue", 490, 920),
        Word("growth", 930, 1450),
        Word("accelerated.", 1460, 1950),
        Word("Cloud", 2050, 2450),
        Word("AI", 2460, 2780),
        Word("compute", 2790, 3220),
        Word("launched", 3230, 3750),
        Word("globally.", 3760, 4550),
    ]

    class _FakeWhisperAligner:
        def words(self, wav_path: str | Path, language: str | None = "en") -> list[Word]:
            assert Path(wav_path).is_file()
            return canned_words

    import video_studio.align as align_mod

    monkeypatch.setattr(align_mod, "WhisperAligner", _FakeWhisperAligner)
    audio_plan = si.extract_audio_source(wav_file, upload_id="aud-up-77")
    assert audio_plan.input_kind == "audio"
    assert audio_plan.provenance.source == "upload"
    assert audio_plan.provenance.engine == "voiceover"
    assert audio_plan.provenance.upload_id == "aud-up-77"
    assert len(audio_plan.scenes) >= 2
    assert any(sc.motif == "finance" for sc in audio_plan.scenes)
    assert any(sc.motif in ("tech", "launch", "network") for sc in audio_plan.scenes)
    for sc in audio_plan.scenes:
        assert sc.words is not None and len(sc.words) >= 1


def test_end_to_end_render_all_four_input_types_and_404_tenant_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    si = _si()
    assert issubclass(si.SourceInputNotFoundError, LookupError)

    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda host, port, proto=0: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
    )
    html_doc = (
        "<html><head><title>AI Launch Digest</title></head><body>"
        "<p>Cloud compute pipelines reduced video render latency across global studio teams.</p>"
        "<p>Revenue growth climbed steadily after shipping automated audio captioning.</p>"
        "</body></html>"
    )
    mock_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"Content-Type": "text/html"}, text=html_doc)
    )

    db = _make_sqlite_session()
    tenant_a = Tenant(id=uuid.uuid4(), name="Tenant A", plan="pro", created_at=utcnow())
    tenant_b = Tenant(id=uuid.uuid4(), name="Tenant B", plan="pro", created_at=utcnow())
    db.add_all([tenant_a, tenant_b])

    storage_root = tmp_path / "storage"

    # Tenant A PDF upload
    pdf_up_id = uuid.uuid4()
    pdf_src = ingest.source_path(storage_root, tenant_a.id, pdf_up_id)
    pdf_src.parent.mkdir(parents=True, exist_ok=True)
    pdf_bytes = _build_minimal_flate_pdf(
        [
            b"BT /F1 16 Tf 72 720 Td (Science data metrics show 40% faster cloud AI throughput.) Tj ET",
            b"BT /F1 16 Tf 72 720 Td (Security shield controls keep every tenant workspace isolated.) Tj ET",
        ]
    )
    pdf_src.write_bytes(pdf_bytes)
    db.add(
        Upload(
            id=pdf_up_id,
            tenant_id=tenant_a.id,
            filename="report.pdf",
            content_type="application/pdf",
            size_bytes=len(pdf_bytes),
            received_bytes=len(pdf_bytes),
            status=UploadStatus.READY,
            sha256=_sha256_file(pdf_src),
            created_at=utcnow(),
            completed_at=utcnow(),
        )
    )

    # Tenant A WAV audio upload
    aud_up_id = uuid.uuid4()
    aud_src = ingest.source_path(storage_root, tenant_a.id, aud_up_id)
    aud_sha = _write_speech_wav(aud_src, duration_ms=3600)
    db.add(
        Upload(
            id=aud_up_id,
            tenant_id=tenant_a.id,
            filename="podcast_clip.wav",
            content_type="audio/wav",
            size_bytes=aud_src.stat().st_size,
            received_bytes=aud_src.stat().st_size,
            status=UploadStatus.READY,
            sha256=aud_sha,
            duration_ms=3600,
            has_audio=True,
            created_at=utcnow(),
            completed_at=utcnow(),
        )
    )

    # Tenant B upload & soft-deleted Tenant A upload for 404 tests
    b_up_id = uuid.uuid4()
    b_src = ingest.source_path(storage_root, tenant_b.id, b_up_id)
    b_src.parent.mkdir(parents=True, exist_ok=True)
    b_src.write_bytes(pdf_bytes)
    del_up_id = uuid.uuid4()
    del_src = ingest.source_path(storage_root, tenant_a.id, del_up_id)
    del_src.parent.mkdir(parents=True, exist_ok=True)
    del_src.write_bytes(pdf_bytes)

    job_b_id = uuid.uuid4()
    db.add_all(
        [
            Upload(
                id=b_up_id,
                tenant_id=tenant_b.id,
                filename="other.pdf",
                content_type="application/pdf",
                size_bytes=len(pdf_bytes),
                received_bytes=len(pdf_bytes),
                status=UploadStatus.READY,
                sha256=_sha256_file(b_src),
                created_at=utcnow(),
            ),
            Upload(
                id=del_up_id,
                tenant_id=tenant_a.id,
                filename="deleted.pdf",
                content_type="application/pdf",
                size_bytes=len(pdf_bytes),
                received_bytes=len(pdf_bytes),
                status=UploadStatus.DELETED,
                sha256=_sha256_file(del_src),
                created_at=utcnow(),
                deleted_at=utcnow(),
            ),
            Job(
                id=job_b_id,
                tenant_id=tenant_b.id,
                topic="Other tenant job",
                template="bold",
                status=JobStatus.SUCCEEDED,
                created_at=utcnow(),
            ),
        ]
    )
    db.commit()

    class _InjectedTranscriber:
        def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
            del wav_path, language
            return [
                Word("Revenue", 60, 520),
                Word("charts", 530, 1050),
                Word("climbed.", 1060, 1700),
                Word("Rocket", 1800, 2250),
                Word("launch", 2260, 2780),
                Word("succeeded.", 2790, 3450),
            ]

    specs = [
        ("url", si.ArticleUrlSource(url="https://news.example/digest")),
        ("pdf", si.PdfUploadSource(upload_id=str(pdf_up_id))),
        (
            "social",
            si.SocialPostSource(
                text="1/2 Cloud AI agents ship faster video timelines.\n\n2/2 Global network teams save hours daily.",
                author_handle="creator_one",
                platform="linkedin",
            ),
        ),
        ("audio", si.AudioUploadSource(upload_id=str(aud_up_id))),
    ]

    for slug, spec in specs:
        j_dir = storage_root / "jobs" / f"job_{slug}"
        res = si.render_source_input_to_video(
            spec,
            job_dir=j_dir,
            storage_root=storage_root,
            db=db,
            tenant_id=tenant_a.id,
            transport=mock_transport,
            transcriber=_InjectedTranscriber(),
            max_scenes=2,
        )
        assert res.output_mp4.is_file()
        assert (j_dir / "timeline.json").is_file()
        assert (j_dir / "verify.json").is_file()
        assert res.verify_summary["width"] == 1080
        assert res.verify_summary["height"] == 1920
        assert res.verify_summary["video_codec"] == "h264"
        assert res.verify_summary["audio_codec"] == "aac"
        assert abs(res.verify_summary["duration_ms"] - res.timeline.duration_ms) <= 150

    # Strict 404 isolation checks (never 403)
    for bad_uid in (str(b_up_id), str(del_up_id), str(uuid.uuid4()), "../escape", "bad\x00id"):
        with pytest.raises(si.SourceInputNotFoundError) as exc_info:
            si.resolve_tenant_source_upload(
                db,
                tenant_id=tenant_a.id,
                upload_id=bad_uid,
                storage_root=storage_root,
            )
        assert exc_info.value.status_code == 404

    with pytest.raises(si.SourceInputNotFoundError) as job_exc:
        si.resolve_tenant_source_job(
            db,
            tenant_id=tenant_a.id,
            job_id=job_b_id,
            storage_root=storage_root,
        )
    assert job_exc.value.status_code == 404

    # Symlink escape outside storage_root raises 404
    outside = tmp_path / "outside_escape"
    outside.mkdir()
    outside_file = outside / "secret.pdf"
    outside_file.write_bytes(pdf_bytes)
    sym_up_id = uuid.uuid4()
    sym_src = ingest.source_path(storage_root, tenant_a.id, sym_up_id)
    sym_src.parent.mkdir(parents=True, exist_ok=True)
    sym_src.symlink_to(outside_file)
    db.add(
        Upload(
            id=sym_up_id,
            tenant_id=tenant_a.id,
            filename="sym.pdf",
            content_type="application/pdf",
            size_bytes=len(pdf_bytes),
            received_bytes=len(pdf_bytes),
            status=UploadStatus.READY,
            sha256=_sha256_file(outside_file),
            created_at=utcnow(),
        )
    )
    db.commit()
    with pytest.raises(si.SourceInputNotFoundError) as sym_exc:
        si.resolve_tenant_source_upload(
            db,
            tenant_id=tenant_a.id,
            upload_id=str(sym_up_id),
            storage_root=storage_root,
        )
    assert sym_exc.value.status_code == 404
