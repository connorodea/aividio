"""Tests for PexelsMediaProvider backed by httpx.MockTransport."""

import httpx
import pytest

from video_studio.providers.base import ProviderError
from video_studio.providers.pexels import PexelsMediaProvider

SEARCH_HOST = "api.pexels.com"


def make_video(video_id: int, files: list[dict], *, name: str = "Ada Lovelace") -> dict:
    return {
        "id": video_id,
        "url": f"https://www.pexels.com/video/{video_id}/",
        "user": {"name": name},
        "video_files": files,
    }


def make_file(height: int, link: str, *, width: int = 720, file_type: str = "video/mp4") -> dict:
    return {
        "id": height,
        "quality": "hd",
        "file_type": file_type,
        "width": width,
        "height": height,
        "link": link,
    }


def test_picks_closest_height_mp4(tmp_path):
    bodies = {
        "https://cdn.test/2160.mp4": b"2" * 64,
        "https://cdn.test/1080.mp4": b"1" * 64,
        "https://cdn.test/720.mp4": b"s" * 64,
        "https://cdn.test/480.mov": b"m" * 64,
    }
    video = make_video(
        7,
        [
            make_file(2160, "https://cdn.test/2160.mp4", width=1440),
            make_file(720, "https://cdn.test/720.mp4", width=480),
            make_file(480, "https://cdn.test/480.mov", width=360, file_type="video/quicktime"),
            make_file(1080, "https://cdn.test/1080.mp4"),
        ],
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == SEARCH_HOST:
            return httpx.Response(200, json={"videos": [video]})
        return httpx.Response(200, content=bodies[str(request.url)])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        result = provider.fetch("ocean waves", 0, tmp_path, 720, 1000)

    assert result.path == tmp_path / "pexels_7.mp4"
    assert result.kind == "video"
    assert result.path.read_bytes() == b"1" * 64

    search = seen[0]
    assert search.url.host == SEARCH_HOST
    assert search.url.path == "/videos/search"
    assert search.url.params["query"] == "ocean waves"
    assert search.url.params["orientation"] == "portrait"
    assert search.url.params["size"] == "medium"
    assert search.url.params["per_page"] == "15"
    assert search.headers["Authorization"] == "test-key"

    downloads = [request for request in seen if request.url.host != SEARCH_HOST]
    assert [str(request.url) for request in downloads] == ["https://cdn.test/1080.mp4"]
    assert "Authorization" not in downloads[0].headers

    assert result.provenance.source == "pexels"
    assert result.provenance.license == "Pexels License"
    assert result.provenance.url == "https://www.pexels.com/video/7/"
    assert result.provenance.author == "Ada Lovelace"


def test_deterministic_choice_by_index(tmp_path):
    videos = [
        make_video(30, [make_file(1080, "https://cdn.test/30.mp4")]),
        make_video(10, [make_file(1080, "https://cdn.test/10.mp4")]),
        make_video(20, [make_file(1080, "https://cdn.test/20.mp4")]),
    ]
    bodies = {f"https://cdn.test/{video['id']}.mp4": bytes([video["id"]]) * 8 for video in videos}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == SEARCH_HOST:
            return httpx.Response(200, json={"videos": videos})
        return httpx.Response(200, content=bodies[str(request.url)])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        first = provider.fetch("waves", 0, tmp_path, 720, 1080)
        wrapped = provider.fetch("waves", 3, tmp_path, 720, 1080)
        second = provider.fetch("waves", 4, tmp_path, 720, 1080)

    assert first.path.name == "pexels_10.mp4"
    assert wrapped.path.name == "pexels_10.mp4"
    assert second.path.name == "pexels_20.mp4"
    assert second.path.read_bytes() == bytes([20]) * 8


def test_no_results_is_not_retryable(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"videos": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        with pytest.raises(ProviderError, match="no results") as excinfo:
            provider.fetch("empty topic", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is False


def test_rate_limit_is_retryable(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limit exceeded"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        with pytest.raises(ProviderError, match="429") as excinfo:
            provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is True


def test_download_is_fully_written_and_no_part_remains(tmp_path):
    body = bytes(range(256)) * 4096
    video = make_video(5, [make_file(1080, "https://cdn.test/5.mp4")])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == SEARCH_HOST:
            return httpx.Response(200, json={"videos": [video]})
        return httpx.Response(200, content=body)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        result = provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert result.path == tmp_path / "pexels_5.mp4"
    assert result.path.read_bytes() == body
    assert result.path.stat().st_size == len(body)
    assert [entry.name for entry in sorted(tmp_path.iterdir())] == ["pexels_5.mp4"]


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_is_not_retryable(tmp_path, status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("wrong-key", client=client)
        with pytest.raises(ProviderError, match=str(status)) as excinfo:
            provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is False


@pytest.mark.parametrize("status", [500, 503])
def test_server_error_is_retryable(tmp_path, status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        with pytest.raises(ProviderError, match=str(status)) as excinfo:
            provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is True


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_transport_error_is_retryable_and_hides_key(tmp_path, error):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("connection failed")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("super-secret-key", client=client)
        with pytest.raises(ProviderError) as excinfo:
            provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is True
    assert "super-secret-key" not in str(excinfo.value)


def test_rejects_downloads_over_200mb(tmp_path):
    video = make_video(9, [make_file(1080, "https://cdn.test/huge.mp4")])

    def endless_body():
        while True:
            yield b"\x00" * 65536

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == SEARCH_HOST:
            return httpx.Response(200, json={"videos": [video]})
        return httpx.Response(
            200,
            headers={"Content-Length": str(250 * 1024 * 1024)},
            content=endless_body(),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        with pytest.raises(ProviderError, match="exceeds") as excinfo:
            provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert excinfo.value.retryable is False
    assert list(tmp_path.iterdir()) == []


def test_skips_oversized_candidate_and_uses_next_video(tmp_path):
    videos = [
        make_video(9, [make_file(1080, "https://cdn.test/huge.mp4")]),
        make_video(12, [make_file(1080, "https://cdn.test/good.mp4")]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == SEARCH_HOST:
            return httpx.Response(200, json={"videos": videos})
        if str(request.url) == "https://cdn.test/huge.mp4":
            return httpx.Response(200, headers={"Content-Length": str(250 * 1024 * 1024)}, content=b"x")
        return httpx.Response(200, content=b"good-mp4-bytes")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("test-key", client=client)
        result = provider.fetch("waves", 0, tmp_path, 720, 1080)

    assert result.path == tmp_path / "pexels_12.mp4"
    assert result.path.read_bytes() == b"good-mp4-bytes"
