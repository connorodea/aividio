"""Pexels candidate search for the director: subject filtering on Pexels' own descriptions, exclusions,
thumbnails, skipped previews and downloads. HTTP is a MockTransport; nothing leaves the machine."""

import io
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio.director.media import PexelsStock
from video_studio.director.models import Candidate
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 600), (20, 80, 140)).save(buf, format="JPEG")
    return buf.getvalue()


def _video(vid: int, slug: str) -> dict:
    return {
        "id": vid,
        "url": f"https://www.pexels.com/video/{slug}-{vid}/",
        "image": f"https://images.pexels.com/videos/{vid}/preview.jpg",
        "duration": 9,
        "user": {"name": "Ana"},
        "video_files": [
            {
                "file_type": "video/mp4",
                "width": 720,
                "height": 1280,
                "link": f"https://videos.pexels.com/{vid}-720.mp4",
            },
            {"file_type": "video/mp4", "width": 1080, "height": 1920, "link": f"https://videos.pexels.com/{vid}.mp4"},
        ],
    }


def _client(seen: list[str], broken_preview: int | None = None) -> httpx.Client:
    videos = [
        _video(1, "jellyfish-drifting-in-blue-water"),
        _video(2, "an-octopus-crawling-on-a-reef"),
        _video(3, "grilled-octopus-dish-with-lemon"),
        _video(4, "octopus-swimming-in-an-aquarium"),
    ]
    photos = [
        {
            "id": 9,
            "alt": "Close-up of an octopus on a rock",
            "photographer": "Lee",
            "url": "https://www.pexels.com/photo/9/",
            "width": 3000,
            "height": 4500,
            "src": {
                "original": "https://images.pexels.com/photos/9/o.jpeg",
                "portrait": "https://images.pexels.com/photos/9/p.jpeg",
            },
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.copy_with(host=request.headers["host"])))
        if request.url.path == "/videos/search":
            assert request.headers["Authorization"] == "key"
            return httpx.Response(200, json={"videos": videos})
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"photos": photos})
        if broken_preview is not None and f"/{broken_preview}/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=_jpeg())

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_search_keeps_only_results_that_show_the_subject(tmp_path):
    seen: list[str] = []
    stock = PexelsStock("key", client=_client(seen))
    found = stock.search(
        "octopus opening jar", "video", 3, 1, tmp_path / "thumbs", set(), subject="octopus", avoid=["dish", "grilled"]
    )
    assert [c.id for c in found] == ["pexels-v2", "pexels-v4"]
    first = found[0]
    assert first.kind == "video" and first.url == "https://videos.pexels.com/2.mp4" and first.height == 1920
    assert first.license == "Pexels License" and first.author == "Ana"
    with Image.open(first.thumb) as im:
        assert im.width == 320
    assert not any("jellyfish" in u or "/1/" in u for u in seen if "images.pexels.com" in u)


def test_search_without_subject_and_photos(tmp_path):
    stock = PexelsStock("key", client=_client([]))
    assert len(stock.search("octopus", "video", 2, 1, tmp_path, set())) == 2
    photos = stock.search("octopus", "image", 3, 1, tmp_path, set(), subject="octopus")
    assert [p.id for p in photos] == ["pexels-p9"] and photos[0].url.endswith("h=1920&w=1080")


def test_a_broken_preview_skips_the_candidate_instead_of_failing(tmp_path):
    stock = PexelsStock("key", client=_client([], broken_preview=2))
    found = stock.search("octopus", "video", 3, 1, tmp_path, set(), subject="octopus")
    assert [c.id for c in found] == ["pexels-v3", "pexels-v4"]


def test_excluded_ids_are_skipped_and_fetch_downloads_once(tmp_path):
    seen: list[str] = []
    stock = PexelsStock("key", client=_client(seen))
    found = stock.search("octopus", "video", 1, 1, tmp_path, {"pexels-v2"}, subject="octopus")
    assert found[0].id == "pexels-v3"
    path = stock.fetch(found[0], tmp_path / "media")
    assert path.read_bytes()[:2] == b"\xff\xd8" and path.name == "pexels-v3.mp4"
    n = len(seen)
    stock.fetch(found[0], tmp_path / "media")
    assert len(seen) == n


@pytest.mark.parametrize("preview", [True, False])
def test_director_download_pins_addresses_and_checks_redirects(tmp_path, monkeypatch, preview):
    from video_studio.director.media import _thumb

    checked, sent = [], []

    def addresses(host, port):
        checked.append(host)
        if host == "unapproved.example":
            raise ProviderError("destination refused", retryable=False)
        return ["93.184.215.14"]

    def respond(request):
        sent.append((request.url.host, request.headers["host"]))
        if len(sent) == 1:
            return httpx.Response(302, headers={"Location": "https://unapproved.example/media"})
        return httpx.Response(200, content=_jpeg())

    monkeypatch.setattr(netguard, "public_addresses", addresses)
    url = "https://stock.example/clip"
    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        if preview:
            assert _thumb(client, url, tmp_path / "preview.jpg", (1080, 1920)) is None
        else:
            candidate = Candidate(id="clip", source="pexels", kind="video", thumb="preview.jpg", url=url)
            with pytest.raises(ProviderError, match="refused"):
                PexelsStock("fixture", client=client).fetch(candidate, tmp_path)
    assert sent == [("93.184.215.14", "stock.example")]
    assert checked == ["stock.example", "unapproved.example"]
    assert not list(tmp_path.iterdir())


def test_search_backs_off_on_429_and_caches_pages(tmp_path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429)
            return httpx.Response(200, json={"photos": []})
        return httpx.Response(200, content=_jpeg())

    slept: list[float] = []
    stock = PexelsStock(
        "key", client=httpx.Client(transport=httpx.MockTransport(handler)), cache_dir=tmp_path / "c", sleep=slept.append
    )
    assert stock.search("octopus", "image", 2, 1, tmp_path, set()) == []
    assert calls["n"] == 2 and 3.0 in slept
    stock.search("octopus", "image", 2, 1, tmp_path, set())
    assert calls["n"] == 2  # second identical search comes from the cache


def test_ranking_prefers_descriptions_that_match_the_shot(tmp_path):
    from video_studio.director.media import overlap

    assert overlap("octopus opening a glass jar in an aquarium", "octopus opening jar puzzle") == 3
    stock = PexelsStock("key", client=_client([]))
    found = stock.search("octopus", "video", 2, 1, tmp_path, set(), subject="octopus", rank="octopus swimming aquarium")
    assert [c.id for c in found] == ["pexels-v4", "pexels-v2"]


def test_identical_concurrent_searches_make_one_request(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    seen: list[str] = []
    stock = PexelsStock("key", client=_client(seen), sleep=lambda _s: None)
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda _: stock.search("octopus", "video", 1, 1, tmp_path, set(), subject="octopus"), range(4)))
    assert sum("/videos/search" in u for u in seen) == 1


def test_a_persistent_429_pauses_all_searches(tmp_path):
    import pytest

    from video_studio.providers.base import ProviderError

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429)

    stock = PexelsStock("key", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _s: None)
    with pytest.raises(ProviderError, match="429") as exc:
        stock.search("octopus", "image", 2, 1, tmp_path, set())
    assert exc.value.retryable and calls["n"] == 2
    with pytest.raises(ProviderError, match="throttled"):
        stock.search("squid", "image", 2, 1, tmp_path, set())
    assert calls["n"] == 2  # no request while paused


def test_landscape_previews_are_cropped_and_sharp_files_chosen(tmp_path):
    from video_studio.director.media import save_thumb

    buf = io.BytesIO()
    Image.new("RGB", (1920, 1080), (1, 2, 3)).save(buf, format="JPEG")
    with Image.open(save_thumb(buf.getvalue(), tmp_path / "t.jpg")) as im:
        assert im.width == 320 and abs(im.height / im.width - 16 / 9) < 0.02
    files = [
        {"file_type": "video/mp4", "width": 1920, "height": 1080, "link": "https://v/hd.mp4"},
        {"file_type": "video/mp4", "width": 3840, "height": 2160, "link": "https://v/uhd.mp4"},
        {"file_type": "video/mp4", "width": 2560, "height": 1440, "link": "https://v/qhd.mp4"},
    ]
    assert PexelsStock._video_file({"video_files": files})["link"] == "https://v/uhd.mp4"
    assert PexelsStock._video_file({"video_files": files[:1]})["link"] == "https://v/hd.mp4"
    assert PexelsStock._video_file({"video_files": files}, (1920, 1080))["link"] == "https://v/hd.mp4"


def test_pexels_photo_preview_and_download_follow_landscape_canvas(tmp_path):
    stock = PexelsStock("key", client=_client([]))
    photos = stock.search("octopus", "image", 1, 1, tmp_path, set(), canvas=(1920, 1080))
    assert photos[0].url.endswith("h=1080&w=1920")
    with Image.open(photos[0].thumb) as im:
        assert im.size == (320, 180)


def test_fal_refusal_marks_ai_images_unavailable(tmp_path):
    import pytest

    from video_studio.director.media import FalImages
    from video_studio.providers.base import ProviderError

    class Locked:
        def run(self, model, payload):
            raise ProviderError("fal POST failed with HTTP 403: Exhausted balance", retryable=False)

    fal = FalImages(Locked(), status_file=tmp_path / "fal-status.json")
    assert fal.available()
    with pytest.raises(ProviderError):
        fal.generate("an octopus", 2, tmp_path, "s1")
    assert not fal.available()


def test_one_clip_fetched_by_two_shots_at_once_downloads_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    seen: list[str] = []
    stock = PexelsStock("key", client=_client(seen), sleep=lambda _s: None)
    cand = stock.search("octopus", "video", 1, 1, tmp_path, set(), subject="octopus")[0]
    with ThreadPoolExecutor(4) as ex:
        paths = list(ex.map(lambda _: stock.fetch(cand, tmp_path / "media"), range(4)))
    assert len(set(paths)) == 1 and paths[0].exists()
    assert sum(u.endswith(".mp4") for u in seen) == 1


@pytest.mark.parametrize("canvas, ratio", [((1080, 1920), "9:16"), ((1920, 1080), "16:9")])
def test_openrouter_images_follow_canvas_and_report_cost(tmp_path, canvas, ratio):
    import base64

    from video_studio.director.media import OpenRouterImages

    buf = io.BytesIO()
    size = tuple(d * 2 // 3 for d in canvas)
    Image.new("RGB", size, (5, 60, 90)).save(buf, format="PNG")
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        sent.append(_json.loads(request.content))
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        return httpx.Response(
            200, json={"choices": [{"message": {"images": [{"image_url": {"url": url}}]}}], "usage": {"cost": 0.0333}}
        )

    src = OpenRouterImages("key", "google/x-image", client=httpx.Client(transport=httpx.MockTransport(handler)))
    found, cost = src.generate("an octopus arm on coral", 1, tmp_path, "s1-p1", canvas=canvas)
    assert cost == 0.0333 and len(found) == 1 and found[0].kind == "image"
    assert (found[0].width, found[0].height) == size
    assert sent[0]["image_config"] == {"aspect_ratio": ratio} and sent[0]["modalities"] == ["image", "text"]
    assert Path(found[0].path).exists() and Path(found[0].thumb).exists()


@pytest.mark.parametrize(
    ("case", "expected_calls", "passed"),
    [
        ("valid", 1, True),
        ("low", 1, False),
        ("text", 1, False),
        ("missing_score", 1, False),
        ("duplicate_score", 1, False),
        ("wrong_index", 1, False),
        ("cap", 0, False),
        ("cap_race", 1, False),
        ("missing_asset", 0, False),
        ("wrong_source", 0, False),
    ],
)
def test_bound_doodle_requires_exact_vision_review(monkeypatch, case, expected_calls, passed):
    from types import SimpleNamespace

    from tests import director_fixtures as fx
    from video_studio.director import media
    from video_studio.director.llm import CapReached
    from video_studio.director.models import AssetSet, Candidate, CandidateScore, ShotList, VisionVerdict

    shots = ShotList.model_validate(next(r["reply"] for r in fx.scripted() if r["step"] == "shots"))
    shot = shots.shots[0]
    shots = shots.model_copy(update={"shots": [shot]})
    ctx = SimpleNamespace(
        deps=SimpleNamespace(fallback_media=SimpleNamespace(name="doodle")),
        director=SimpleNamespace(can_afford=lambda role: case != "cap"),
        check_cancelled=lambda stage: None,
        artifacts={"shots": shots},
    )
    candidate = Candidate(
        id="local",
        source="procedural" if case == "wrong_source" else media.DOODLE_SOURCE,
        kind="image",
        thumb="thumb.jpg",
        path="scene.png",
        license="generated",
    )
    score = CandidateScore(
        index=1 if case == "wrong_index" else 0,
        relevance=4 if case == "low" else 8,
        quality=8,
        style=8,
        text_in_image=case == "text",
    )
    calls = []

    def judge(*args):
        calls.append(args)
        if case == "cap_race":
            raise CapReached("fixture cap")
        scores = [] if case == "missing_score" else [score, score] if case == "duplicate_score" else [score]
        return VisionVerdict(candidates=scores, better_query="must not substitute")

    monkeypatch.setattr(media, "judge_candidates", judge)
    monkeypatch.setattr(media, "candidates_for", lambda *a, **kw: pytest.fail("must not replace a bound scene"))
    judged = media._judge_shot(ctx, shot, "line", shots.style, [] if case == "missing_asset" else [candidate])
    gate = media.gate_vision(ctx, AssetSet(choices=media._assign([judged])))
    assert gate.passed is passed
    assert not gate.degraded
    assert gate.final is (not passed)
    assert len(calls) == expected_calls
    assert judged.attempts == 1


def test_bound_doodle_gate_rejects_borrowed_or_incomplete_choices():
    from types import SimpleNamespace

    from tests import director_fixtures as fx
    from video_studio.director import media
    from video_studio.director.models import AssetSet, Candidate, CandidateScore, ShotChoice, ShotList

    shots = ShotList.model_validate(next(r["reply"] for r in fx.scripted() if r["step"] == "shots"))
    ctx = SimpleNamespace(
        deps=SimpleNamespace(fallback_media=SimpleNamespace(name="doodle")),
        artifacts={"shots": shots},
    )
    score = CandidateScore(index=0, relevance=8, quality=8, style=8)
    candidate = Candidate(id="local", source=media.DOODLE_SOURCE, kind="image", thumb="t", license="generated")
    choices = [
        ShotChoice(shot=s.id, attempts=1, candidate=candidate, score=score.total, scores=[score]) for s in shots.shots
    ]
    assert media.gate_vision(ctx, AssetSet(choices=choices)).passed
    incomplete = media.gate_vision(ctx, AssetSet(choices=choices[:-1]))
    assert not incomplete.passed and incomplete.final
    choices[1] = choices[1].model_copy(update={"reason": "borrowed from s1"})
    borrowed = media.gate_vision(ctx, AssetSet(choices=choices))
    assert not borrowed.passed and borrowed.final
    ctx.artifacts["shots"] = shots.model_copy(update={"shots": []})
    empty = media.gate_vision(ctx, AssetSet(choices=[]))
    assert not empty.passed and empty.final
