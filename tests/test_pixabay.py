"""PixabayMediaProvider (adapted from MoneyPrinterTurbo) backed by httpx.MockTransport, plus pipeline wiring."""

import httpx
import pytest

from video_studio.config import Settings
from video_studio.providers import pixabay as pixabay_mod
from video_studio.providers.base import ProviderError
from video_studio.providers.pixabay import PixabayMediaProvider

KEY = "pixabay-secret-key"


def rendition(w: int, h: int, url: str) -> dict:
    return {"url": url, "width": w, "height": h, "size": 1}


def hit(video_id: int, videos: dict, *, duration=12, user="Jane", page=None) -> dict:
    return {
        "id": video_id,
        "duration": duration,
        "user": user,
        "pageURL": page or f"https://pixabay.com/videos/clip-{video_id}/",
        "videos": videos,
    }


def run(handler, query="ocean", index=0, tmp_path=None, width=1080, height=1920):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return PixabayMediaProvider(KEY, client=client).fetch(query, index, tmp_path, width, height)


def test_prefers_portrait_covering_rendition_and_records_provenance(tmp_path):
    landscape = hit(1, {"large": rendition(3840, 2160, "https://cdn.pixabay.com/1-large.mp4")})
    portrait = hit(
        2,
        {
            "large": rendition(2160, 3840, "https://cdn.pixabay.com/2-large.mp4"),
            "medium": rendition(1080, 1920, "https://cdn.pixabay.com/2-medium.mp4"),
            "small": rendition(720, 1280, "https://cdn.pixabay.com/2-small.mp4"),
        },
    )
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "pixabay.com":
            return httpx.Response(200, json={"hits": [landscape, portrait]})
        return httpx.Response(200, content=b"v" * 32)

    result = run(handler, "  ocean   waves ", tmp_path=tmp_path)
    assert result.path == tmp_path / "pixabay_2.mp4" and result.path.read_bytes() == b"v" * 32
    assert seen[1].url.path == "/2-medium.mp4"  # smallest that covers 1080x1920
    assert seen[1].url.host == "93.184.215.14"
    assert seen[1].headers["host"] == seen[1].extensions["sni_hostname"] == "cdn.pixabay.com"
    params = seen[0].url.params
    assert params["q"] == "ocean waves" and params["key"] == KEY and params["safesearch"] == "true"
    p = result.provenance
    assert (p.source, p.license, p.author) == ("pixabay", "Pixabay Content License", "Jane")
    assert p.url == "https://pixabay.com/videos/clip-2/"


def test_landscape_only_falls_back_to_largest_and_index_rotates(tmp_path):
    hits = [
        hit(5, {"large": rendition(1920, 1080, "https://cdn.pixabay.com/5.mp4")}),
        hit(6, {"large": rendition(3840, 2160, "https://cdn.pixabay.com/6.mp4")}),
    ]

    def handler(request):
        if request.url.host == "pixabay.com":
            return httpx.Response(200, json={"hits": hits})
        return httpx.Response(200, content=str(request.url).encode())

    assert run(handler, index=0, tmp_path=tmp_path).path.name == "pixabay_6.mp4"
    assert run(handler, index=1, tmp_path=tmp_path).path.name == "pixabay_5.mp4"


def test_malformed_hits_are_skipped_and_empty_is_not_retryable(tmp_path):
    junk = [
        "nope",
        {"id": "x", "duration": 3, "videos": {}},
        hit(9, {"large": {"url": "", "width": 1, "height": 1}}),
        hit(10, {"large": rendition(100, 100, "https://cdn.pixabay.com/a.mp4")}, duration=True),
    ]

    def handler(request):
        return httpx.Response(200, json={"hits": junk})

    with pytest.raises(ProviderError) as exc:
        run(handler, tmp_path=tmp_path)
    assert str(exc.value) == "no results" and exc.value.retryable is False


@pytest.mark.parametrize(("status", "retryable"), [(429, True), (503, True), (400, False), (403, False)])
def test_http_errors(tmp_path, status, retryable):
    with pytest.raises(ProviderError) as exc:
        run(lambda r: httpx.Response(status), tmp_path=tmp_path)
    assert exc.value.retryable is retryable


def test_transport_error_redacts_key(tmp_path):
    def handler(request):
        raise httpx.ConnectError(f"boom {request.url}")

    with pytest.raises(ProviderError) as exc:
        run(handler, tmp_path=tmp_path)
    assert KEY not in str(exc.value) and "***" in str(exc.value) and exc.value.retryable


def test_non_json_and_unsupported_payloads_are_retryable(tmp_path):
    for response in (httpx.Response(200, content=b"<html>"), httpx.Response(200, json={"total": 0})):
        with pytest.raises(ProviderError) as exc:
            run(lambda r, resp=response: resp, tmp_path=tmp_path)
        assert exc.value.retryable


def test_refuses_non_https_download(tmp_path):
    h = hit(3, {"large": rendition(1080, 1920, "http://cdn.pixabay.com/3.mp4")})
    with pytest.raises(ProviderError, match="non-https"):
        run(lambda r: httpx.Response(200, json={"hits": [h]}), tmp_path=tmp_path)


def test_oversized_download_is_cut_and_part_file_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(pixabay_mod, "MAX_DOWNLOAD_BYTES", 10)
    h = hit(4, {"large": rendition(1080, 1920, "https://cdn.pixabay.com/4.mp4")})

    def handler(request):
        if request.url.host == "pixabay.com":
            return httpx.Response(200, json={"hits": [h]})
        return httpx.Response(200, content=b"x" * 50)

    with pytest.raises(ProviderError, match="exceeds"):
        run(handler, tmp_path=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_build_providers_wiring(monkeypatch):
    from video_studio.pipeline import build_providers

    with pytest.raises(ProviderError, match="VS_PIXABAY_API_KEY"):
        build_providers(Settings(media_provider="pixabay", pixabay_api_key=""))
    alone = build_providers(Settings(media_provider="pixabay", pixabay_api_key="k", pexels_api_key=""))
    assert alone.media.name == "pixabay"
    both = build_providers(Settings(media_provider="pixabay", pixabay_api_key="k", pexels_api_key="p"))
    assert both.media.name == "pixabay+pexels"
