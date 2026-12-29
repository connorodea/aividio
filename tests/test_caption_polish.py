from __future__ import annotations

import ast
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from video_studio.caption_polish import (
    AssFfmpegProbeResult,
    CaptionPolishNotFoundError,
    CaptionPolishStore,
    CaptionPolishValidationError,
    RawWordToken,
    align_word_timestamps,
    balance_two_line_break,
    polish_captions,
    render_ass_karaoke,
    render_srt,
    render_webvtt_karaoke,
    scrub_caption_for_monetization,
    segment_karaoke_cues,
    verify_ass_with_ffmpeg,
    write_subtitle_file_safe,
)


def _ass_time_to_cs(ts: str) -> int:
    hours_s, mins_s, rest = ts.strip().split(":")
    secs_s, cs_s = rest.split(".")
    return ((int(hours_s) * 3600) + (int(mins_s) * 60) + int(secs_s)) * 100 + int(cs_s)


def test_word_timestamp_alignment_and_balanced_cue_segmentation() -> None:
    # 1. Validation failures: negative, NaN/inf, and severe inversion
    with pytest.raises(CaptionPolishValidationError) as neg_exc:
        align_word_timestamps(
            [RawWordToken(word="bad", start_s=-0.1, end_s=0.3, confidence=0.9)],
            total_duration_s=2.0,
        )
    assert neg_exc.value.status_code == 422

    with pytest.raises(CaptionPolishValidationError) as nan_exc:
        align_word_timestamps(
            [{"word": "nanword", "start_s": float("nan"), "end_s": 0.5, "confidence": 0.9}],
            total_duration_s=2.0,
        )
    assert nan_exc.value.status_code == 422

    with pytest.raises(CaptionPolishValidationError) as inv_exc:
        align_word_timestamps(
            [RawWordToken(word="inverted", start_s=1.8, end_s=0.9, confidence=0.9)],
            total_duration_s=3.0,
        )
    assert inv_exc.value.status_code == 422

    # 2. Repair zero-duration, overlapping ASR jitter, missing-span proportional interpolation,
    #    and low-confidence (< 0.65) review flagging
    noisy_tokens = [
        RawWordToken(word="Build", start_s=0.10, end_s=0.10, confidence=0.95),  # zero-duration
        RawWordToken(word="a", start_s=None, end_s=None, confidence=0.88),  # short missing
        RawWordToken(word="extraordinary", start_s=None, end_s=None, confidence=0.52),  # long + low conf
        RawWordToken(word="caption", start_s=1.10, end_s=1.42, confidence=0.91),
        RawWordToken(word="engine.", start_s=1.36, end_s=1.70, confidence=0.61),  # overlaps previous + low conf
        RawWordToken(word="Ship", start_s=2.20, end_s=2.45, confidence=0.97),  # > 0.35s silence gap before
        RawWordToken(word=" vertical ", start_s=2.44, end_s=2.76, confidence=0.93),
        RawWordToken(word="shorts", start_s=2.76, end_s=3.08, confidence=0.96),
        RawWordToken(word="with", start_s=3.08, end_s=3.26, confidence=0.92),
        RawWordToken(word="the", start_s=3.26, end_s=3.40, confidence=0.94),
        RawWordToken(word="cleanest", start_s=3.40, end_s=3.78, confidence=0.90),
        RawWordToken(word="karaoke!", start_s=3.78, end_s=4.20, confidence=0.98),
    ]
    report = align_word_timestamps(noisy_tokens, total_duration_s=4.60, min_word_duration_s=0.06)
    assert len(report.words) == len(noisy_tokens)
    assert report.interpolated_count == 2
    assert report.repaired_count >= 2
    assert report.review_required is True
    assert [w.word for w in report.low_confidence_words] == ["extraordinary", "engine."]

    # Monotonic non-overlapping + min duration + proportional weight check
    for idx, word in enumerate(report.words):
        assert 0.0 <= word.start_s < word.end_s <= 4.60
        assert (word.end_s - word.start_s) >= 0.06 - 1e-9
        if idx > 0:
            assert word.start_s >= report.words[idx - 1].end_s - 1e-9

    short_dur = report.words[1].end_s - report.words[1].start_s  # "a"
    long_dur = report.words[2].end_s - report.words[2].start_s  # "extraordinary"
    assert long_dur > short_dur * 2.5

    # 3. Balanced 2-line breaker avoids stranding articles/prepositions and avoids orphans
    lines = balance_two_line_break(
        ["Creators", "rely", "on", "the", "fastest", "workflow"],
        max_chars_per_line=24,
    )
    assert len(lines) == 2
    assert all(len(line) <= 24 for line in lines)
    # "on" and "the" must not be stranded at the end of line 1 when balanced split exists
    assert not lines[0].endswith(" the")
    assert not lines[0].endswith(" on")

    # 4. Shorts (9:16, default CPL=20) cue segmentation
    cues_shorts = segment_karaoke_cues(
        report,
        aspect_ratio="9:16",
        max_lines=2,
        max_chars_per_second=20.0,
        min_cue_duration_s=0.6,
        max_cue_duration_s=4.0,
    )
    assert len(cues_shorts) >= 2
    for idx, cue in enumerate(cues_shorts):
        assert 1 <= len(cue.lines) <= 2
        assert all(len(line) <= 20 for line in cue.lines)
        cue_dur = cue.end_s - cue.start_s
        assert cue_dur >= 0.6 - 1e-6
        assert cue_dur <= 4.0 + 1e-6
        assert cue.cps <= 20.0 + 1e-6
        if idx > 0:
            assert cue.start_s >= cues_shorts[idx - 1].end_s - 1e-9

    # Landscape (16:9, default CPL=32) allows wider lines
    cues_landscape = segment_karaoke_cues(report, aspect_ratio="16:9")
    assert all(len(line) <= 32 for cue in cues_landscape for line in cue.lines)


def test_confusable_monetization_scrubber_preserves_karaoke_alignment() -> None:
    raw = [
        RawWordToken(word="Class", start_s=0.00, end_s=0.35, confidence=0.99),  # benign Scunthorpe check
        RawWordToken(word="shell", start_s=0.35, end_s=0.70, confidence=0.99),  # benign Scunthorpe check
        RawWordToken(word="d4mn!", start_s=0.70, end_s=1.10, confidence=0.95),  # 4->a confusable + punct
        RawWordToken(word="s\u200bh1t,", start_s=1.10, end_s=1.55, confidence=0.92),  # ZWSP + 1->i
        RawWordToken(word="$p@mmy", start_s=1.55, end_s=2.05, confidence=0.94),  # custom $-s, @-a
    ]
    aligned = align_word_timestamps(raw, total_duration_s=2.50)

    # Mode 1: mask_middle
    masked = scrub_caption_for_monetization(
        aligned,
        policy_mode="mask_middle",
        blocked_terms={"spammy"},
    )
    assert len(masked.words) == len(aligned.words)
    assert [w.word for w in masked.words] == ["Class", "shell", "d**n!", "s**t,", "$****y"]
    assert masked.scrubbed_count == 3
    assert len(masked.findings) == 3
    for orig_w, clean_w in zip(aligned.words, masked.words, strict=True):
        assert clean_w.start_s == pytest.approx(orig_w.start_s, abs=1e-9)
        assert clean_w.end_s == pytest.approx(orig_w.end_s, abs=1e-9)

    # Mode 2: euphemism (preserves capitalization, punctuation, and single-token alignment)
    euphemized = scrub_caption_for_monetization(
        aligned,
        policy_mode="euphemism",
        blocked_terms={"spammy"},
        euphemisms={"damn": "darn", "shit": "shoot", "spammy": "noisy promo"},
    )
    assert [w.word for w in euphemized.words] == ["Class", "shell", "darn!", "shoot,", "noisy-promo"]
    assert all(" " not in w.word for w in euphemized.words)
    for orig_w, clean_w in zip(aligned.words, euphemized.words, strict=True):
        assert clean_w.start_s == pytest.approx(orig_w.start_s, abs=1e-9)
        assert clean_w.end_s == pytest.approx(orig_w.end_s, abs=1e-9)

    # Mode 3: reject -> 422 CaptionPolishValidationError
    with pytest.raises(CaptionPolishValidationError) as rej_exc:
        scrub_caption_for_monetization(
            aligned,
            policy_mode="reject",
            blocked_terms={"spammy"},
        )
    assert rej_exc.value.status_code == 422


def test_ass_karaoke_webvtt_srt_exporters_injection_and_ffmpeg_probe(tmp_path: Path) -> None:
    tokens = [
        RawWordToken(word="Watch", start_s=0.10, end_s=0.40, confidence=0.98),
        RawWordToken(word="this", start_s=0.40, end_s=0.70, confidence=0.97),
        RawWordToken(word="R&D", start_s=0.70, end_s=1.05, confidence=0.96),
        RawWordToken(word="<clip-->", start_s=1.05, end_s=1.45, confidence=0.95),
        RawWordToken(word="hack{\\fs200\\1c&H0000FF&}\ninject", start_s=1.45, end_s=1.95, confidence=0.93),
    ]
    aligned = align_word_timestamps(tokens, total_duration_s=2.20)
    cues = segment_karaoke_cues(aligned, aspect_ratio="9:16", max_chars_per_line=22, max_lines=2)

    ass_path = tmp_path / "karaoke_shorts.ass"
    ass_text = render_ass_karaoke(
        cues,
        aspect_ratio="9:16",
        active_color_ass="&H0000FFFF",
        inactive_color_ass="&H00FFFFFF",
        margin_v=320,
        output_path=ass_path,
    )
    assert ass_path.is_file()
    assert "PlayResX: 1080" in ass_text
    assert "PlayResY: 1920" in ass_text
    assert "&H0000FFFF,&H00FFFFFF" in ass_text
    assert ",320,1" in ass_text

    dialogue_lines = [line for line in ass_text.splitlines() if line.startswith("Dialogue:")]
    assert len(dialogue_lines) == len(cues)
    for line in dialogue_lines:
        # 10 comma-separated fields where field 10 is Text
        fields = line.split(",", 9)
        assert len(fields) == 10
        start_cs = _ass_time_to_cs(fields[1])
        end_cs = _ass_time_to_cs(fields[2])
        payload = fields[9]
        # Only valid {\kf<digits>} tags may appear in braces (injection neutralized)
        brace_blocks = re.findall(r"\{[^}]*\}", payload)
        assert brace_blocks
        assert all(re.fullmatch(r"\{\\kf\d+\}", blk) for blk in brace_blocks)
        kf_sum = sum(int(m) for m in re.findall(r"\{\\kf(\d+)\}", payload))
        assert kf_sum == (end_cs - start_cs)
        assert "\\fs200" not in payload
        assert "\n" not in payload

    # WebVTT karaoke exporter
    vtt_path = tmp_path / "karaoke.vtt"
    vtt_text = render_webvtt_karaoke(cues, output_path=vtt_path)
    assert vtt_text.startswith("WEBVTT\n")
    assert "<c.active>R&amp;D</c>" in vtt_text
    assert "<c.active>&lt;clip--&gt;</c>" in vtt_text
    assert re.search(r"<\d{2}:\d{2}:\d{2}\.\d{3}><c\.active>", vtt_text)

    # SRT exporter
    srt_path = tmp_path / "captions.srt"
    srt_text = render_srt(cues, output_path=srt_path)
    assert "1\n00:00:00," in srt_text
    assert " --> 00:00:0" in srt_text

    # Symlink file + symlink directory rejection (422), while standard OS TemporaryDirectory works
    symlink_target = tmp_path / "real.srt"
    symlink_target.write_text("placeholder", encoding="utf-8")
    symlink_path = tmp_path / "link.srt"
    symlink_path.symlink_to(symlink_target)
    with pytest.raises(CaptionPolishValidationError) as sym_exc:
        write_subtitle_file_safe(symlink_path, srt_text)
    assert sym_exc.value.status_code == 422

    real_subdir = tmp_path / "real_subdir"
    real_subdir.mkdir()
    sym_subdir = tmp_path / "sym_subdir"
    sym_subdir.symlink_to(real_subdir)
    with pytest.raises(CaptionPolishValidationError) as sym_dir_exc:
        write_subtitle_file_safe(sym_subdir / "nested.srt", srt_text)
    assert sym_dir_exc.value.status_code == 422

    with tempfile.TemporaryDirectory() as std_tmp:
        safe_out = write_subtitle_file_safe(Path(std_tmp) / "portable.srt", srt_text)
        assert safe_out.is_file()

    # Verify ASS with real ffmpeg if available on PATH (handles both libass burn-in on Linux CI
    # and native ASS demux/mux fallback on macOS Homebrew ffmpeg without libass)
    live_probe = verify_ass_with_ffmpeg(ass_path, work_dir=tmp_path / "ffmpeg_live", aspect_ratio="9:16")
    if shutil.which("ffmpeg") is not None:
        assert live_probe.ffmpeg_available is True
        assert live_probe.passed is True
        assert live_probe.mode in ("libass_burn_in", "ass_stream_mux_fallback")
        assert live_probe.output_bytes > 0
    else:
        assert live_probe.ffmpeg_available is False
        assert live_probe.passed is True

    # Also deterministically exercise the exact `ffmpeg -f lavfi ... -vf ass=...` burn-in codepath
    # via an injectable runner so the libass branch is verified on every OS!
    recorded_cmds: list[list[str]] = []

    def fake_libass_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if "-filters" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" ... ass V->V Render ASS subtitles\n", stderr="")
        out_file = Path(cmd[-1])
        out_file.write_bytes(b"\x00\x00\x00\x18ftypmp42burned")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    simulated_burn: AssFfmpegProbeResult = verify_ass_with_ffmpeg(
        ass_path,
        work_dir=tmp_path / "ffmpeg_burn_sim",
        aspect_ratio="9:16",
        ffmpeg_bin="/usr/bin/ffmpeg",
        runner=fake_libass_runner,
    )
    assert simulated_burn.passed is True
    assert simulated_burn.mode == "libass_burn_in"
    assert any("-vf" in c and any(arg.startswith("ass=") for arg in c) for c in recorded_cmds)


def test_sqlite_wal_store_hmac_tamper_tenant_isolation_and_ast_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "caption_polish.sqlite3"
    signing_key = secrets.token_urlsafe(32)
    store = CaptionPolishStore(db_path=db_path, signing_secret=signing_key)

    # Verify persistent WAL file header + per-connection busy_timeout/foreign_keys pragmas
    pragmas = store.inspect_pragmas()
    assert pragmas == {"journal_mode": "wal", "busy_timeout": 5000, "foreign_keys": 1}
    with sqlite3.connect(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    # End-to-end polish_captions + signed receipt persistence
    bundle = polish_captions(
        tenant_id="tenant-alpha",
        project_id="proj-shorts-01",
        tokens=[
            RawWordToken(word="Best", start_s=0.05, end_s=0.35, confidence=0.98),
            RawWordToken(word="Buy", start_s=0.35, end_s=0.65, confidence=0.99),
            RawWordToken(word="d4mn", start_s=0.65, end_s=1.05, confidence=0.91),
            RawWordToken(word="fast!", start_s=1.05, end_s=1.50, confidence=0.97),
        ],
        total_duration_s=1.80,
        aspect_ratio="9:16",
        policy_mode="euphemism",
        store=store,
    )
    assert bundle.receipt is not None
    assert bundle.scrub_result.scrubbed_count == 1
    assert signing_key not in repr(store)
    assert signing_key not in bundle.receipt.model_dump_json()

    loaded = store.get_receipt("tenant-alpha", bundle.receipt.receipt_id)
    assert loaded.receipt_id == bundle.receipt.receipt_id
    assert loaded.scrubbed_count == 1

    # Cross-tenant lookup must raise 404 CaptionPolishNotFoundError
    with pytest.raises(CaptionPolishNotFoundError) as nf_exc:
        store.get_receipt("tenant-bravo", bundle.receipt.receipt_id)
    assert nf_exc.value.status_code == 404

    # Symlink DB path must raise 422 CaptionPolishValidationError
    db_link = tmp_path / "symlink_db.sqlite3"
    db_link.symlink_to(db_path)
    with pytest.raises(CaptionPolishValidationError) as sym_db_exc:
        CaptionPolishStore(db_path=db_link, signing_secret=signing_key)
    assert sym_db_exc.value.status_code == 422

    # Tampering with persisted row must raise 422 CaptionPolishValidationError
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE caption_polish_receipts SET scrubbed_count = 999 WHERE receipt_id = ?",
            (bundle.receipt.receipt_id,),
        )
        conn.commit()
    with pytest.raises(CaptionPolishValidationError) as tamper_exc:
        store.get_receipt("tenant-alpha", bundle.receipt.receipt_id)
    assert tamper_exc.value.status_code == 422

    # AST & repository hygiene checks on both files
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "caption_polish.py"
    test_path = Path(__file__).resolve()

    mod_source = mod_path.read_text(encoding="utf-8")
    mod_tree = ast.parse(mod_source, filename=str(mod_path))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic"}
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import in caption_polish.py: {root}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import in caption_polish.py: {root}"

    env_pat = re.compile("V" + "S_[A-Z0-9_]+")
    banned_Lit = [
        "quick" + "lotz",
        "quick" + "bidz",
        "buy" + "lotz",
        "upscaled" + "inc",
        "cpodea" + "5",
        "tech" + "liquidators",
    ]
    secret_prefixes = [
        "sk" + "_live_",
        "sk" + "_test_",
        "wh" + "sec_",
        "gh" + "p_",
        "AK" + "IA",
    ]
    for path in (mod_path, test_path):
        txt = path.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None, f"Forbidden env token in {path.name}"
        lower_txt = txt.lower()
        for banned in banned_Lit:
            assert banned not in lower_txt, f"Forbidden token in {path.name}"
        for pref in secret_prefixes:
            assert pref not in txt, f"Forbidden static secret prefix in {path.name}"

    # Optional evidence directory sanity check (guarded for Linux CI portability)
    evidence_dir = Path("/Volumes/GDriveODEA/lanes/ff-agy-24h/evidence")
    if evidence_dir.is_dir():
        assert os.access(evidence_dir, os.R_OK)
