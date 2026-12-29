from __future__ import annotations

from pathlib import Path

import publish as pub


class TestResolveMetadata:
    def test_merges_and_dedupes_tags(self):
        channel = {"publishing": {"privacy": "unlisted", "category_id": 22,
                                  "default_tags": ["jung", "philosophy"]},
                   "guardrails": {}}
        script = {"title": "T", "description": "D", "tags": ["a", "jung"]}
        m = pub.resolve_metadata(script, channel)
        assert m["tags"] == ["a", "jung", "philosophy"]   # merged, deduped, ordered
        assert m["category_id"] == "22"
        assert m["privacy"] == "unlisted"
        assert m["description"] == "D"

    def test_guardrail_forces_private(self):
        channel = {"publishing": {"privacy": "public"},
                   "guardrails": {"human_review_required": True}}
        # even an explicit override can't bypass the review guardrail
        assert pub.resolve_metadata({}, channel, privacy_override="public")["privacy"] == "private"

    def test_title_default_and_truncation(self):
        assert pub.resolve_metadata({}, {})["title"] == "Untitled"
        long = pub.resolve_metadata({"title": "x" * 150}, {})
        assert len(long["title"]) == 100


class TestBuildRequestBody:
    def test_shape(self):
        meta = {"title": "T", "description": "D", "tags": ["a"], "category_id": "22", "privacy": "private"}
        body = pub.build_request_body(meta)
        assert body["snippet"] == {"title": "T", "description": "D", "tags": ["a"], "categoryId": "22"}
        assert body["status"]["privacyStatus"] == "private"
        assert body["status"]["selfDeclaredMadeForKids"] is False


class TestPublishedState:
    def test_round_trip(self, tmp_path):
        sp = tmp_path / "published.json"
        assert pub.already_published(sp, "base") is None
        pub.record_published(sp, "base", "VID1")
        assert pub.already_published(sp, "base") == "VID1"
        pub.record_published(sp, "other", "VID2")   # additive, idempotent
        assert pub.already_published(sp, "base") == "VID1"
        assert pub.already_published(sp, "other") == "VID2"

    def test_corrupt_state_returns_none(self, tmp_path):
        sp = tmp_path / "published.json"
        sp.write_text("not json{")
        assert pub.already_published(sp, "base") is None


class TestUploadVideo:
    def test_returns_video_id(self, mocker):
        mocker.patch.object(pub, "_media_file_upload", return_value="MEDIA")
        req = mocker.Mock()
        req.next_chunk.side_effect = [
            (mocker.Mock(**{"progress.return_value": 0.5}), None),  # progress tick
            (None, {"id": "vid123"}),                               # done
        ]
        youtube = mocker.Mock()
        youtube.videos.return_value.insert.return_value = req
        assert pub.upload_video(youtube, Path("v.mp4"), {"snippet": {}}) == "vid123"
        assert req.next_chunk.call_count == 2


class TestMain:
    def _cfg(self, tmp_path, extra=""):
        cfg = tmp_path / "config.yml"
        cfg.write_text("channel:\n  slug: s\n"
                       "publishing:\n  privacy: private\n  category_id: 22\n"
                       "guardrails:\n  human_review_required: true\n" + extra)
        return cfg

    def test_uploads_and_records(self, mocker, tmp_path):
        mocker.patch.object(pub, "ROOT", tmp_path)
        cfg = self._cfg(tmp_path)
        sj = tmp_path / "base.json"
        sj.write_text('{"title": "My Title", "description": "D", "tags": ["t1"]}')
        vid = tmp_path / "base.mp4"
        vid.write_bytes(b"x")
        mocker.patch.object(pub, "get_youtube_service", return_value=mocker.Mock())
        up = mocker.patch.object(pub, "upload_video", return_value="VID9")
        mocker.patch.object(pub.sys, "argv",
                            ["publish.py", str(vid), "--config", str(cfg), "--script", str(sj)])
        assert pub.main() == 0
        body = up.call_args[0][2]
        assert body["snippet"]["title"] == "My Title"
        assert body["status"]["privacyStatus"] == "private"
        assert pub.already_published(pub.state_path_for("s"), "base") == "VID9"

    def test_skips_when_already_published(self, mocker, tmp_path):
        mocker.patch.object(pub, "ROOT", tmp_path)
        cfg = self._cfg(tmp_path)
        vid = tmp_path / "base.mp4"
        vid.write_bytes(b"x")
        sp = pub.state_path_for("s")
        sp.parent.mkdir(parents=True)
        sp.write_text('{"base": "OLDVID"}')
        up = mocker.patch.object(pub, "upload_video")
        svc = mocker.patch.object(pub, "get_youtube_service")
        mocker.patch.object(pub.sys, "argv", ["publish.py", str(vid), "--config", str(cfg)])
        assert pub.main() == 0
        up.assert_not_called()
        svc.assert_not_called()    # never even authenticates
