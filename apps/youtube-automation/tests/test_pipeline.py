from __future__ import annotations

import os
from pathlib import Path

import pytest

import pipeline as pl


class TestLatestScript:
    def test_none_when_empty(self, tmp_path):
        assert pl.latest_script(tmp_path) is None

    def test_picks_newest_by_mtime_not_alphabetical(self, tmp_path):
        # Regression: pipeline used sorted(glob)[-1], which picks the
        # alphabetically-last name — a stale script when a channel has history.
        # Here the alphabetically-last file is the OLDER one; mtime must win.
        old = tmp_path / "zzz_shadow.json"
        old.write_text("{}")
        new = tmp_path / "aaa_individuation.json"
        new.write_text("{}")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        assert pl.latest_script(tmp_path) == new

    def test_single_file(self, tmp_path):
        p = tmp_path / "only.json"
        p.write_text("{}")
        assert pl.latest_script(tmp_path) == p


class TestSlugify:
    @pytest.mark.parametrize("text,expected", [
        ("Hello World!", "hello-world"),
        ("the shadow & the self", "the-shadow-the-self"),
    ])
    def test_basic(self, text, expected):
        assert pl.slugify(text) == expected

    def test_empty_is_untitled(self):
        assert pl.slugify("###") == "untitled"


class TestRun:
    def test_invokes_subprocess_checked(self, mocker):
        sp = mocker.patch.object(pl.subprocess, "run")
        pl.run(["echo", "hi"])
        sp.assert_called_once()
        _, kwargs = sp.call_args
        assert kwargs.get("check") is True


class TestRunOptional:
    def test_returns_true_on_success(self, mocker):
        mocker.patch.object(pl.subprocess, "run", return_value=mocker.Mock(returncode=0))
        assert pl.run_optional(["x"], "stage") is True

    def test_returns_false_and_warns_on_failure(self, mocker, capsys):
        mocker.patch.object(pl.subprocess, "run", return_value=mocker.Mock(returncode=2))
        assert pl.run_optional(["x"], "stage") is False
        assert "stage failed" in capsys.readouterr().out

    def test_does_not_pass_check(self, mocker):
        # best-effort stages must not raise on non-zero, so check is always False
        sp = mocker.patch.object(pl.subprocess, "run", return_value=mocker.Mock(returncode=0))
        pl.run_optional(["x"], "stage")
        assert sp.call_args.kwargs.get("check") is False


def _cmds(mock):
    """Return the command lists passed to a mocked run/run_optional."""
    return [call.args[0] for call in mock.call_args_list]


def _has_stage(mock, script_name):
    return any(any(script_name in part for part in cmd) for cmd in _cmds(mock))


class TestMainWiring:
    """main() orchestration — heavy on subprocess plumbing, so run/run_optional
    are mocked and we assert which stages fire with which flags."""

    def _setup(self, tmp_path, mocker, *, make_srt=False, make_video=False):
        mocker.patch.object(pl, "ROOT", tmp_path)
        slug, base = "s", "base"
        cfg = tmp_path / "config.yml"
        cfg.write_text(
            "channel:\n  slug: s\n  name: Show\n"
            "format_spec_ref: specs/x.json\n"
            "publishing:\n  privacy: private\n"
        )
        (tmp_path / "scripts" / slug).mkdir(parents=True)
        (tmp_path / "scripts" / slug / f"{base}.json").write_text('{"title": "T"}')
        vd = tmp_path / "voiceovers" / slug
        vd.mkdir(parents=True)
        (vd / f"{base}.mp3").write_bytes(b"x")
        (vd / f"{base}.timing.json").write_text('{"chapters": []}')
        if make_srt:
            (tmp_path / "captions" / slug).mkdir(parents=True)
            (tmp_path / "captions" / slug / f"{base}.srt").write_text("1\n")
        if make_video:
            (tmp_path / "videos" / slug).mkdir(parents=True)
            (tmp_path / "videos" / slug / f"{base}.mp4").write_bytes(b"x")
        return cfg

    def _argv(self, mocker, cfg, *extra):
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-script",
                             "--skip-voice", *extra])

    def test_default_runs_captions_video_thumbnail_no_publish(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run = mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg)
        assert pl.main() == 0
        assert _has_stage(run_opt, "captions_gen.py")
        assert _has_stage(run_opt, "thumbnail_gen.py")
        assert _has_stage(run, "video_assemble.py")
        assert not _has_stage(run, "publish.py")          # opt-in only

    def test_video_soft_muxes_captions_when_srt_exists(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker, make_srt=True)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg)
        pl.main()
        video_cmd = next(c for c in _cmds(run) if any("video_assemble.py" in p for p in c))
        assert "--captions" in video_cmd

    def test_skip_captions_omits_stage_and_mux(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker, make_srt=True)
        run = mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg, "--skip-captions")
        pl.main()
        assert not _has_stage(run_opt, "captions_gen.py")
        video_cmd = next(c for c in _cmds(run) if any("video_assemble.py" in p for p in c))
        assert "--captions" not in video_cmd            # even though an srt exists on disk

    def test_publish_uploads_with_privacy(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker, make_video=True)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg, "--skip-video", "--publish", "--privacy", "unlisted")
        pl.main()
        pub_cmd = next(c for c in _cmds(run) if any("publish.py" in p for p in c))
        assert pub_cmd[-2:] == ["--privacy", "unlisted"]

    def test_publish_skipped_when_video_missing(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)   # no video on disk
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg, "--skip-video", "--publish")
        assert pl.main() == 0
        assert not _has_stage(run, "publish.py")

    def test_no_timing_skips_captions(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        (tmp_path / "voiceovers" / "s" / "base.timing.json").unlink()
        mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg)
        # --skip-voice still passes because the mp3 exists; only timing is gone
        pl.main()
        assert not _has_stage(run_opt, "captions_gen.py")

    def test_broll_plan_runs_by_default(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg)
        pl.main()
        assert _has_stage(run_opt, "broll_plan.py")

    def test_no_broll_plan_flag_skips_it(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg, "--no-broll-plan")
        pl.main()
        assert not _has_stage(run_opt, "broll_plan.py")

    def test_caption_source_stt_uses_audio_not_timing(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        self._argv(mocker, cfg, "--caption-source", "stt")
        pl.main()
        cap_cmd = next(c for c in _cmds(run_opt) if any("captions_gen.py" in p for p in c))
        assert cap_cmd[cap_cmd.index("--source") + 1] == "stt"
        assert "--audio" in cap_cmd and "base.mp3" in cap_cmd[cap_cmd.index("--audio") + 1]
        assert "--timing" not in cap_cmd

    def test_caption_source_stt_skips_without_mp3(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        (tmp_path / "voiceovers" / "s" / "base.mp3").unlink()   # no narration to transcribe
        mocker.patch.object(pl, "run")
        run_opt = mocker.patch.object(pl, "run_optional", return_value=True)
        # don't --skip-voice (mp3 is gone); the mocked voice stage creates nothing
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-script",
                             "--caption-source", "stt"])
        pl.main()
        assert not _has_stage(run_opt, "captions_gen.py")

    def test_niche_research_passes_flag_to_script_gen(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        # Exercise the script stage (no --skip-script); scripts/s/base.json pre-exists
        # so the post-run glob succeeds even though run is mocked.
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-voice",
                             "--niche-research"])
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert "--niche-research" in script_cmd

    def test_provider_passes_flag_to_script_gen(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-voice",
                             "--provider", "fireworks"])
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert script_cmd[script_cmd.index("--provider") + 1] == "fireworks"

    def test_no_provider_flag_by_default(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-voice"])
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert "--provider" not in script_cmd

    def test_no_niche_research_flag_by_default(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run = mocker.patch.object(pl, "run")
        mocker.patch.object(pl, "run_optional", return_value=True)
        # Same as above but without --niche-research; flag must NOT appear in cmd.
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-voice"])
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert "--niche-research" not in script_cmd


class TestCompetitorChannelUrl:
    def test_derives_a_url_from_the_first_configured_rival(self):
        channel = {"competitors": {"channel_ids": ["UC1", "UC2"]}}
        assert pl.competitor_channel_url(channel) == \
            "https://www.youtube.com/channel/UC1"

    def test_skips_blank_entries(self):
        channel = {"competitors": {"channel_ids": ["", "  ", "UC2"]}}
        assert pl.competitor_channel_url(channel).endswith("UC2")

    @pytest.mark.parametrize("channel", [
        {}, {"competitors": {}}, {"competitors": {"channel_ids": []}},
        {"competitors": {"channel_ids": [None, 5]}},
    ])
    def test_no_competitors_means_no_url(self, channel):
        assert pl.competitor_channel_url(channel) is None


class TestCohortSpecPath:
    def test_names_the_spec_after_the_channel(self, tmp_path):
        channel = {"competitors": {"channel_ids": ["UC1"]}}
        assert pl.cohort_spec_path(channel, tmp_path) == \
            tmp_path / "specs" / "cohort_UC1.json"

    def test_none_without_competitors(self, tmp_path):
        assert pl.cohort_spec_path({}, tmp_path) is None


class TestVariantHelpers:
    def test_finds_and_sorts_variants_for_this_base(self, tmp_path):
        directory = tmp_path / "thumbnails" / "s" / "variants"
        directory.mkdir(parents=True)
        for name in ("base_2.jpg", "base_1.jpg", "other_1.jpg"):
            (directory / name).write_bytes(b"x")
        got = pl.variant_paths("s", "base", tmp_path)
        assert [p.rsplit("/", 1)[-1] for p in got] == ["base_1.jpg", "base_2.jpg"]

    def test_no_variants_is_empty(self, tmp_path):
        assert pl.variant_paths("s", "base", tmp_path) == []

    def test_first_variant_is_deterministic(self):
        assert pl.first_variant(["a", "b"]) == "a"
        assert pl.first_variant([]) is None


class TestMonidSpend:
    def test_reads_the_ledger_the_stages_wrote(self, tmp_path):
        ledger = tmp_path / "channels" / "s" / "state" / "monid_spend.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text('{"cost_usd": 0.006}\n{"cost_usd": 0.055}\n')
        assert pl.monid_spend("s", tmp_path) == pytest.approx(0.061)

    def test_no_ledger_is_zero(self, tmp_path):
        assert pl.monid_spend("s", tmp_path) == 0.0


class TestMonidStageWiring:
    """The six paid stages: opt-in, dependency-ordered, and best-effort."""

    def _setup(self, tmp_path, mocker, *, with_competitors=True, cohort_exists=False,
               variants=0):
        mocker.patch.object(pl, "ROOT", tmp_path)
        cfg = tmp_path / "config.yml"
        competitors = ("competitors:\n  channel_ids:\n    - UC1\n"
                       if with_competitors else "")
        cfg.write_text("channel:\n  slug: s\n  name: Show\n"
                       "format_spec_ref: specs/x.json\n"
                       "publishing:\n  privacy: private\n" + competitors)
        (tmp_path / "scripts" / "s").mkdir(parents=True)
        (tmp_path / "scripts" / "s" / "base.json").write_text('{"title": "T"}')
        vd = tmp_path / "voiceovers" / "s"
        vd.mkdir(parents=True)
        (vd / "base.mp3").write_bytes(b"x")
        (vd / "base.timing.json").write_text('{"chapters": []}')
        if cohort_exists:
            (tmp_path / "specs").mkdir(parents=True, exist_ok=True)
            (tmp_path / "specs" / "cohort_UC1.json").write_text('{"cohort_size": 9}')
        if variants:
            directory = tmp_path / "thumbnails" / "s" / "variants"
            directory.mkdir(parents=True)
            for i in range(1, variants + 1):
                (directory / f"base_{i}.jpg").write_bytes(b"x")
        return cfg

    def _argv(self, mocker, cfg, *extra):
        mocker.patch.object(pl.sys, "argv",
                            ["pipeline.py", str(cfg), "--skip-spec", "--skip-voice",
                             "--skip-video", *extra])

    def _run_mocks(self, mocker):
        return (mocker.patch.object(pl, "run"),
                mocker.patch.object(pl, "run_optional", return_value=True))

    def test_none_of_them_fire_by_default(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script")
        assert pl.main() == 0
        for script in ("competitor_mine.py", "audience_signals.py", "cohort_spec.py",
                       "thumbnail_variants.py", "benchmarks.py"):
            assert not _has_stage(run_opt, script)
            assert not _has_stage(run, script)

    def test_every_paid_stage_is_best_effort_never_checked(self, mocker, tmp_path):
        # A paid API must never be able to abort a render, so all of them go
        # through run_optional (no check=True) rather than run.
        cfg = self._setup(tmp_path, mocker)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--competitor-mine",
                   "--audience-signals", "--niche-norms", "--thumbnail-variants",
                   "--benchmarks")
        assert pl.main() == 0
        for script in ("competitor_mine.py", "audience_signals.py", "cohort_spec.py",
                       "thumbnail_variants.py", "benchmarks.py"):
            assert _has_stage(run_opt, script)
            assert not _has_stage(run, script)

    def test_audience_signals_implies_competitor_mine(self, mocker, tmp_path, capsys):
        # It has nothing to read without a mined cohort.
        cfg = self._setup(tmp_path, mocker)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--audience-signals")
        assert pl.main() == 0
        assert _has_stage(run_opt, "competitor_mine.py")
        assert "implies --competitor-mine" in capsys.readouterr().out

    def test_mining_runs_before_signals_which_run_before_the_script(
            self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker)
        order = []
        mocker.patch.object(pl, "run", side_effect=lambda cmd: order.append(cmd))
        mocker.patch.object(pl, "run_optional",
                            side_effect=lambda cmd, label: order.append(cmd) or True)
        self._argv(mocker, cfg, "--competitor-mine", "--audience-signals")
        assert pl.main() == 0
        names = [next((p for p in cmd if p.endswith(".py")), "") for cmd in order]
        stages = [Path(n).name for n in names if n]
        assert stages.index("competitor_mine.py") < stages.index("audience_signals.py")
        assert stages.index("audience_signals.py") < stages.index("script_gen.py")

    def test_an_existing_cohort_spec_is_reused_not_refetched(
            self, mocker, tmp_path, capsys):
        # Narration norms are a property of the niche, not of tonight's run.
        cfg = self._setup(tmp_path, mocker, cohort_exists=True)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--niche-norms")
        assert pl.main() == 0
        assert not _has_stage(run_opt, "cohort_spec.py")
        assert "reusing cohort spec" in capsys.readouterr().out

    def test_niche_norms_without_competitors_is_skipped_with_a_reason(
            self, mocker, tmp_path, capsys):
        cfg = self._setup(tmp_path, mocker, with_competitors=False)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--niche-norms")
        assert pl.main() == 0
        assert not _has_stage(run_opt, "cohort_spec.py")
        assert "no competitors.channel_ids" in capsys.readouterr().out

    def test_script_gen_receives_the_intelligence_flags(self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker, cohort_exists=True)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--niche-research", "--validate-topic",
                   "--competitor-mine", "--audience-signals", "--niche-norms")
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert "--niche-research" in script_cmd
        assert "--validate-topic" in script_cmd
        assert "--use-competitors" in script_cmd
        assert "--audience-signals" in script_cmd
        assert "--cohort-spec" in script_cmd

    def test_a_missing_cohort_spec_is_not_passed_to_script_gen(self, mocker, tmp_path):
        # A dangling path would be noise on every single run.
        cfg = self._setup(tmp_path, mocker, cohort_exists=False)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--niche-norms")
        assert pl.main() == 0
        script_cmd = next(c for c in _cmds(run) if any("script_gen.py" in p for p in c))
        assert "--cohort-spec" not in script_cmd

    def test_validate_topic_without_niche_research_warns(self, mocker, tmp_path, capsys):
        cfg = self._setup(tmp_path, mocker)
        self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--validate-topic")
        assert pl.main() == 0
        assert "no effect without --niche-research" in capsys.readouterr().out

    def test_a_generated_variant_becomes_the_thumbnail_background(
            self, mocker, tmp_path):
        cfg = self._setup(tmp_path, mocker, variants=3)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--thumbnail-variants")
        assert pl.main() == 0
        thumb = next(c for c in _cmds(run_opt) if any("thumbnail_gen.py" in p for p in c))
        assert "--background" in thumb
        assert thumb[thumb.index("--background") + 1].endswith("base_1.jpg")

    def test_no_variants_falls_back_to_the_flat_palette(self, mocker, tmp_path, capsys):
        cfg = self._setup(tmp_path, mocker, variants=0)
        run, run_opt = self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--thumbnail-variants")
        assert pl.main() == 0
        thumb = next(c for c in _cmds(run_opt) if any("thumbnail_gen.py" in p for p in c))
        assert "--background" not in thumb
        assert "lettering the flat palette" in capsys.readouterr().out

    def test_benchmarks_run_after_publish(self, mocker, tmp_path):
        # The point is where a video starts relative to the niche, which is
        # only meaningful once it exists.
        cfg = self._setup(tmp_path, mocker)
        (tmp_path / "videos" / "s").mkdir(parents=True)
        (tmp_path / "videos" / "s" / "base.mp4").write_bytes(b"x")
        order = []
        mocker.patch.object(pl, "run", side_effect=lambda cmd: order.append(cmd))
        mocker.patch.object(pl, "run_optional",
                            side_effect=lambda cmd, label: order.append(cmd) or True)
        self._argv(mocker, cfg, "--skip-script", "--benchmarks", "--publish")
        assert pl.main() == 0
        stages = [Path(next((p for p in cmd if p.endswith(".py")), "x")).name
                  for cmd in order]
        assert stages.index("publish.py") < stages.index("benchmarks.py")

    def test_spend_is_reported_only_when_a_paid_stage_ran(self, mocker, tmp_path, capsys):
        cfg = self._setup(tmp_path, mocker)
        ledger = tmp_path / "channels" / "s" / "state" / "monid_spend.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text('{"cost_usd": 0.061}\n')
        self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script", "--competitor-mine")
        assert pl.main() == 0
        assert "$0.061 recorded" in capsys.readouterr().out

    def test_no_spend_line_on_a_free_run(self, mocker, tmp_path, capsys):
        cfg = self._setup(tmp_path, mocker)
        self._run_mocks(mocker)
        self._argv(mocker, cfg, "--skip-script")
        assert pl.main() == 0
        assert "monid:" not in capsys.readouterr().out
