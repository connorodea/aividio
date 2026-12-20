"""Concurrent admission and replay for batches of private composition sources."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from uuid import UUID

import pytest
from sqlalchemy import func, select

from video_studio import worker
from video_studio.db import Job, StudioProject, session_scope
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

POST = "/v1/descript/jobs/import/project_media"


def batch(*urls):
    names = [f"source-{i}.mp4" for i in range(len(urls))]
    return {
        "add_media": {name: {"url": url} for name, url in zip(names, urls, strict=True)},
        "add_compositions": [{"clips": [{"media": names[0]}]}],
    }


def test_each_source_origin_resolves_once_and_replay_skips_dns(client, make_tenant, monkeypatch):
    _, auth = make_tenant()
    sent, lookups = [], []
    monkeypatch.setattr(worker, "enqueue", sent.append)

    def resolve(host, port):
        lookups.append((host, port))
        return ["93.184.216.34"]

    monkeypatch.setattr(netguard, "public_addresses", resolve)
    headers = {**auth, "Idempotency-Key": "origins"}
    body = batch("https://EXAMPLE.test:443/a", "https://example.test/b?x=1", "https://example.test:8443/c")
    body["callback_url"] = "https://callback.test/done?value=private-test"
    created = client.post(POST, headers=headers, json=body)
    assert created.status_code == 201
    assert lookups == [("example.test", 443), ("example.test", 8443), ("callback.test", 443)]
    lookups.clear()
    assert client.post(POST, headers=headers, json=body).json() == created.json()
    changed = {**body, "callback_url": "https://callback.test/other"}
    assert client.post(POST, headers=headers, json=changed).status_code == 409
    assert lookups == [] and sent == [UUID(created.json()["job_id"])]


@pytest.mark.parametrize(
    "invalid", ["https://user@example.test/b", "http://example.test/b", "https://example.test:99999/b"]
)
def test_invalid_url_in_repeated_origin_fails_before_dns(client, make_tenant, monkeypatch, invalid):
    _, auth = make_tenant()
    monkeypatch.setattr(netguard, "public_addresses", lambda *_: pytest.fail("unexpected source lookup"))
    monkeypatch.setattr(worker, "enqueue", lambda *_: pytest.fail("unexpected submission"))
    assert client.post(POST, headers=auth, json=batch("https://example.test/a", invalid)).status_code == 400


@pytest.mark.parametrize("case", ["independent", "same-key", "same-key-dns-failure", "different-callback"])
def test_admission_while_another_request_is_resolving(client, make_tenant, monkeypatch, case):
    tenant, auth = make_tenant()
    started, release = Event(), Event()
    lock = Lock()
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)

    def resolve(host, port):
        if host == "example.test":
            with lock:
                first = not started.is_set()
                started.set()
            if first:
                assert release.wait(10)
                if case == "same-key-dns-failure":
                    raise ProviderError("Fixture DNS unavailable", retryable=True)
        return ["93.184.216.34"]

    monkeypatch.setattr(netguard, "public_addresses", resolve)
    first_key = {**auth, "Idempotency-Key": "first"}
    second_key = {**auth, "Idempotency-Key": "second"} if case == "independent" else first_key
    body = batch("https://example.test/a")
    other = {**body, "callback_url": "https://callback.test/other"} if case == "different-callback" else body

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, POST, headers=first_key, json=body)
        try:
            assert started.wait(5)
            second = pool.submit(client.post, POST, headers=second_key, json=other).result(timeout=5)
            assert second.status_code == 201
        finally:
            release.set()
        first = first.result(timeout=5)
    if case == "different-callback":
        assert first.status_code == 409
    else:
        assert first.status_code == 201
        assert (first.json() == second.json()) == (case != "independent")
    expected = 2 if case == "independent" else 1
    assert len(set(sent)) == len(sent) == expected
    with session_scope() as db:
        for model in (Job, StudioProject):
            assert db.scalar(select(func.count()).select_from(model).where(model.tenant_id == UUID(tenant))) == expected
