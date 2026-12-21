import asyncio

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from video_studio.backpressure import InflightLimitMiddleware
from video_studio.config import Settings


def _scope(path: str = "/v1/jobs") -> dict:
    return {"type": "http", "path": path}


async def _no_receive() -> dict:
    return {"type": "http.request"}


class _Inner:
    """Holds every request open until released, to stand in for slow routes."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls = 0

    async def __call__(self, _scope, _receive, send) -> None:
        self.calls += 1
        await self.release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def _send_to(sent: list[dict]):
    async def send(message: dict) -> None:
        sent.append(message)

    return send


def test_requests_past_the_limit_get_503_with_retry_after_and_never_reach_the_app() -> None:
    async def run() -> None:
        inner = _Inner()
        mw = InflightLimitMiddleware(inner, limit=2)
        held: list[dict] = []
        tasks = [asyncio.create_task(mw(_scope(), _no_receive, await _send_to(held))) for _ in range(2)]
        await asyncio.sleep(0)
        refused: list[dict] = []
        await mw(_scope(), _no_receive, await _send_to(refused))

        assert inner.calls == 2
        assert refused[0]["status"] == 503
        assert dict(refused[0]["headers"])[b"retry-after"] == b"1"
        assert b"server busy" in refused[1]["body"]

        inner.release.set()
        await asyncio.gather(*tasks)
        assert [m["status"] for m in held if "status" in m] == [200, 200]

    asyncio.run(run())


def test_a_slot_comes_back_when_the_request_ends_even_on_an_error() -> None:
    async def boom(_scope, _receive, _send) -> None:
        raise RuntimeError("route failed")

    async def run() -> None:
        mw = InflightLimitMiddleware(boom, limit=1)
        with pytest.raises(RuntimeError):
            await mw(_scope(), _no_receive, await _send_to([]))
        assert mw.inflight == 0

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/health", "/v1/media/signed-token"])
def test_exempt_paths_pass_when_the_server_is_full(path: str) -> None:
    async def run() -> None:
        inner = _Inner()
        inner.release.set()
        mw = InflightLimitMiddleware(inner, limit=1, exempt=("/health", "/v1/media/"))
        mw.inflight = 1
        sent: list[dict] = []
        await mw(_scope(path), _no_receive, await _send_to(sent))
        assert sent[0]["status"] == 200

    asyncio.run(run())


def test_limit_zero_turns_it_off() -> None:
    async def run() -> None:
        inner = _Inner()
        inner.release.set()
        mw = InflightLimitMiddleware(inner, limit=0)
        mw.inflight = 1000
        sent: list[dict] = []
        await mw(_scope(), _no_receive, await _send_to(sent))
        assert sent[0]["status"] == 200

    asyncio.run(run())


def test_settings_refuse_a_limit_the_pool_cannot_serve() -> None:
    with pytest.raises(ValidationError, match="VS_API_MAX_INFLIGHT"):
        Settings(_env_file=None, db_pool_size=5, db_max_overflow=5, api_max_inflight=11)


def test_default_limit_fits_the_default_pool() -> None:
    s = Settings(_env_file=None)
    assert 0 < s.api_max_inflight <= s.db_pool_size + s.db_max_overflow


def test_engine_uses_the_pool_settings(monkeypatch) -> None:
    from video_studio import db
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_DB_POOL_SIZE", "7")
    monkeypatch.setenv("VS_DB_MAX_OVERFLOW", "60")
    monkeypatch.setenv("VS_DB_POOL_TIMEOUT_S", "3")
    get_settings.cache_clear()
    db.get_engine.cache_clear()
    try:
        pool = db.get_engine().pool
        assert (pool.size(), pool._max_overflow, pool._timeout) == (7, 60, 3.0)
    finally:
        db.get_engine().dispose()
        monkeypatch.undo()
        get_settings.cache_clear()
        db.get_engine.cache_clear()


def test_app_is_wired_with_the_limit() -> None:
    from video_studio.api import app

    assert any(m.cls is InflightLimitMiddleware for m in app.user_middleware)


def test_pool_timeout_answers_503_not_500(client, monkeypatch) -> None:
    from video_studio.api import app, get_session

    def exhausted():
        raise PoolTimeoutError("QueuePool limit reached")
        yield

    app.dependency_overrides[get_session] = exhausted
    try:
        r = client.get("/v1/jobs", headers={"Authorization": "Bearer nope"})
    finally:
        del app.dependency_overrides[get_session]
    assert r.status_code == 503
    assert r.headers["retry-after"] == "1"


def test_health_needs_no_worker_thread(client) -> None:
    from video_studio.api import health

    assert asyncio.iscoroutinefunction(health)
    assert client.get("/health").status_code == 200
