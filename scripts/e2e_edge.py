#!/usr/bin/env python3
"""End-to-end edge-case suite for a live Video Studio stack (public HTTP API only).

Runs the numbered scenarios sequentially against --url, creating throwaway tenants
through --admin-cmd; never deletes data; polls every 2 s; prints a PASS/FAIL table
and exits 1 when any scenario fails.
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

HAPPY_TOPIC = "Three ways octopuses escape predators"
UNICODE_TOPIC = "Café ☕ — why 日本 trains are on time 🚄 مرحبا"
TERMINAL = ("succeeded", "failed", "cancelled")
POLL_S = 2.0


class Fail(Exception):
    """A scenario expectation that did not hold; the message becomes the report detail."""


def need(condition: bool, message: str) -> None:
    if not condition:
        raise Fail(message)


@dataclass
class Tenant:
    name: str
    tenant_id: str
    api_key: str

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}


@dataclass
class Happy:
    tenant: Tenant
    job_id: str
    links: dict[str, str]


def parse_admin_json(out: str) -> dict:
    candidates = [out]
    start, end = out.find("{"), out.rfind("}")
    if start >= 0 and end > start:
        candidates.append(out[start : end + 1])
    candidates += [line.strip() for line in reversed(out.splitlines())]
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and {"tenant_id", "api_key"} <= data.keys():
            return data
    raise RuntimeError(f"admin command printed no tenant credentials: {out.strip()[:200]!r}")


class Stack:
    """HTTP access to the live stack plus tenant creation through the admin command."""

    def __init__(self, base_url: str, admin_cmd: str, timeout_s: float):
        self.base = base_url.rstrip("/")
        self.admin_cmd = admin_cmd
        self.timeout_s = timeout_s
        self.client = httpx.Client(timeout=60.0)
        self.created: dict[str, int] = {}  # tenant name -> accepted jobs, for the analytics scenario
        self.happy: Happy | None = None

    def close(self) -> None:
        self.client.close()

    def tenant(self, label: str, plan: str | None = None) -> Tenant:
        name = f"e2e_edge_{label}_{uuid.uuid4().hex[:10]}"
        cmd = [*shlex.split(self.admin_cmd), name, *(["--plan", plan] if plan else [])]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise RuntimeError(
                f"admin command failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:200]}"
            )
        creds = parse_admin_json(proc.stdout)
        return Tenant(name, str(creds["tenant_id"]), str(creds["api_key"]))

    def get(self, tenant: Tenant, path: str) -> httpx.Response:
        # GETs are idempotent: retry transport errors (a keep-alive connection can go stale while containers
        # restart in the chaos scenarios) instead of failing the scenario on a client-side hiccup.
        for attempt in range(4):
            try:
                return self.client.get(self.base + path, headers=tenant.auth, timeout=15.0)
            except httpx.TransportError:
                if attempt == 3:
                    raise
                time.sleep(1 + attempt)
        raise AssertionError("unreachable")

    def post(
        self,
        tenant: Tenant,
        path: str,
        body=None,
        idem: str | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
    ) -> httpx.Response:
        headers = dict(tenant.auth)
        if idem is not None:
            headers["Idempotency-Key"] = idem
        if content_type is not None:
            headers["Content-Type"] = content_type
        if content is not None:
            response = self.client.post(self.base + path, headers=headers, content=content)
        elif body is None:
            response = self.client.post(self.base + path, headers=headers)
        else:
            response = self.client.post(self.base + path, headers=headers, json=body)
        if response.status_code == 202:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and "id" in payload:
                self.created[tenant.name] = self.created.get(tenant.name, 0) + 1
        return response

    def head(self, url: str, want: int = 16) -> tuple[int, bytes]:
        with self.client.stream("GET", url) as response:
            if response.status_code != 200:
                return response.status_code, b""
            buf = b""
            for chunk in response.iter_bytes():
                buf += chunk
                if len(buf) >= want:
                    break
            return response.status_code, buf[:want]

    def poll(self, tenant: Tenant, job_id: str) -> dict:
        """Fetch a job every 2 s until it reaches a terminal status or --timeout-s elapses."""
        deadline = time.monotonic() + self.timeout_s
        job: dict = {}
        while time.monotonic() < deadline:
            response = self.get(tenant, f"/v1/jobs/{job_id}")
            if response.status_code == 429:
                try:
                    pause = float(response.headers["Retry-After"])
                except (KeyError, ValueError):
                    pause = POLL_S
                time.sleep(max(POLL_S, pause))
                continue
            need(response.status_code == 200, f"GET /v1/jobs/{job_id} -> {response.status_code}")
            job = response.json()
            if job.get("status") in TERMINAL:
                break
            time.sleep(POLL_S)
        return job

    def try_cancel(self, tenant: Tenant, job_id: str) -> None:
        try:
            self.post(tenant, f"/v1/jobs/{job_id}/cancel")
        except httpx.HTTPError:
            pass


def pick(links: dict[str, str], *needles: str) -> str | None:
    for name in links:
        if any(needle in name.lower() for needle in needles):
            return name
    return None


def create(st: Stack, tenant: Tenant, topic: str, idem: str | None = None) -> str:
    response = st.post(tenant, "/v1/jobs", {"topic": topic, "template": "bold"}, idem=idem)
    need(response.status_code == 202, f"create {topic[:50]!r} -> {response.status_code}: {response.text[:120]}")
    return response.json()["id"]


def scenario_happy(st: Stack):
    tenant = st.tenant("happy", plan="business")
    job_id = create(st, tenant, HAPPY_TOPIC)
    started = time.monotonic()
    job = st.poll(tenant, job_id)
    need(
        job.get("status") == "succeeded",
        f"job ended {job.get('status')}: {job.get('error') or job.get('detail') or 'poll timed out'}",
    )
    response = st.get(tenant, f"/v1/jobs/{job_id}/files")
    need(response.status_code == 200, f"GET files -> {response.status_code}")
    links = (response.json() or {}).get("files") or {}
    need(links, "no download links in the files response")
    heads: dict[str, bytes] = {}
    for name, url in links.items():
        status, first = st.head(url)
        need(status == 200, f"download link {name} -> {status}")
        heads[name] = first
    mp4, srt = pick(links, "mp4", "video"), pick(links, "srt", "caption")
    need(mp4, f"no mp4 artifact among {sorted(links)}")
    need(srt, f"no srt artifact among {sorted(links)}")
    need(heads[mp4][4:8] == b"ftyp", f"{mp4} does not start with an ISO-BMFF ftyp box: {heads[mp4]!r}")
    srt_body = st.client.get(links[srt])
    need(srt_body.status_code == 200 and srt_body.content.strip(), f"{srt} is empty or -> {srt_body.status_code}")
    st.happy = Happy(tenant, job_id, links)
    return (
        "1 happy path",
        True,
        f"job {job_id[:8]} succeeded in {time.monotonic() - started:.0f}s; "
        f"{len(links)} links OK; ftyp box OK; srt {len(srt_body.content)} B",
    )


def scenario_unicode(st: Stack):
    tenant = st.happy.tenant if st.happy else st.tenant("unicode", plan="business")
    job_id = create(st, tenant, UNICODE_TOPIC)
    job = st.poll(tenant, job_id)
    need(
        job.get("status") == "succeeded",
        f"job ended {job.get('status')}: {job.get('error') or job.get('detail') or 'poll timed out'}",
    )
    need(job.get("topic") == UNICODE_TOPIC, f"topic echoed as {job.get('topic')!r}")
    return "2 unicode+emoji+RTL topic", True, f"job {job_id[:8]} succeeded with the topic echoed verbatim"


def scenario_topic_edges(st: Stack):
    tenant = st.tenant("length")
    topic500 = ("e2e edge maximum length topic. " * 25)[:500]
    job_id = create(st, tenant, topic500)
    cases = [
        ("501-char topic", {"topic": topic500 + "x", "template": "bold"}),
        ("whitespace-only topic", {"topic": "   \t \n  ", "template": "bold"}),
        ("missing body", None),
    ]
    for label, body in cases:
        response = st.post(tenant, "/v1/jobs", body)
        need(response.status_code == 422, f"{label} -> {response.status_code}")
    response = st.post(tenant, "/v1/jobs", content=b'{"topic": "unterminated', content_type="application/json")
    need(response.status_code == 422, f"non-JSON body -> {response.status_code}")
    st.try_cancel(tenant, job_id)
    return (
        "3 topic length/shape edges",
        True,
        "500 chars accepted; 501 chars, whitespace-only, missing body and non-JSON body all 422",
    )


def scenario_idempotency(st: Stack):
    tenant = st.tenant("idem")
    key = "e2e-idem-" + uuid.uuid4().hex
    topic = "Idempotency probe topic for the e2e edge suite"
    job_id = create(st, tenant, topic, idem=key)
    replay = st.post(tenant, "/v1/jobs", {"topic": topic, "template": "bold"}, idem=key)
    need(
        replay.status_code == 202 and replay.json().get("id") == job_id,
        f"replay with the same key -> {replay.status_code}: {replay.text[:120]}",
    )
    conflict = st.post(tenant, "/v1/jobs", {"topic": topic + " (different)", "template": "bold"}, idem=key)
    need(conflict.status_code == 409, f"same key with a different topic -> {conflict.status_code}")
    st.try_cancel(tenant, job_id)
    return "4 idempotency", True, f"replay returned the same job {job_id[:8]}; conflicting reuse -> 409"


def scenario_cancel(st: Stack):
    tenant = st.tenant("cancel", plan="business")
    job_ids = [create(st, tenant, f"Cancel-path probe topic {i + 1} of three") for i in range(3)]
    target = job_ids[-1]
    cancel = st.post(tenant, f"/v1/jobs/{target}/cancel")
    need(cancel.status_code == 200, f"cancel while queued/running -> {cancel.status_code}: {cancel.text[:120]}")
    job = st.poll(tenant, target)
    status = job.get("status")
    need(
        status in ("cancelled", "succeeded"),
        f"job ended {status}: {job.get('error') or job.get('detail') or 'poll timed out'}",
    )
    again = st.post(tenant, f"/v1/jobs/{target}/cancel")
    need(again.status_code == 409, f"second cancel -> {again.status_code}")
    files = st.get(tenant, f"/v1/jobs/{target}/files")
    if status == "cancelled":
        need(files.status_code == 409, f"files on a cancelled job -> {files.status_code}")
    for other in job_ids[:2]:
        st.try_cancel(tenant, other)
    detail = f"job {target[:8]} ended {status}; second cancel -> 409; files -> {files.status_code}"
    if status != "cancelled":
        detail += " (job finished before the cancellation landed)"
    return "5 cancel queued/running job", True, detail


def scenario_free_concurrency(st: Stack):
    tenant = st.tenant("freeconc", plan="free")
    first = create(st, tenant, "Free plan concurrency probe topic one")
    second = st.post(tenant, "/v1/jobs", {"topic": "Free plan concurrency probe topic two", "template": "bold"})
    need(second.status_code == 429, f"second job while the first is active -> {second.status_code}")
    retry = second.headers.get("Retry-After")
    need(
        retry is not None and str(retry).strip().isdigit() and int(retry) >= 1,
        f"429 without a usable Retry-After header: {retry!r}",
    )
    st.try_cancel(tenant, first)
    return "6 free-plan concurrency", True, f"second create -> 429 with Retry-After {retry}s"


def scenario_cross_tenant(st: Stack):
    a, b = st.tenant("iso_a"), st.tenant("iso_b")
    job_a = create(st, a, "Cross-tenant isolation probe topic A")
    job_b = create(st, b, "Cross-tenant isolation probe topic B")
    probes = [
        ("GET", f"/v1/jobs/{job_a}", None),
        ("POST", f"/v1/jobs/{job_a}/cancel", None),
        ("GET", f"/v1/jobs/{job_a}/files", None),
        ("POST", f"/v1/jobs/{job_a}/edits", {"captions": [{"index": 0, "text": "sneak"}]}),
        ("POST", f"/v1/jobs/{job_a}/exports", {"preset": "square"}),
    ]
    for method, path, body in probes:
        response = st.post(b, path, body) if method == "POST" else st.get(b, path)
        need(response.status_code == 404, f"foreign tenant {method} {path} -> {response.status_code}")
    listing = st.get(b, "/v1/jobs?limit=100")
    need(listing.status_code == 200, f"list jobs -> {listing.status_code}")
    ids = [job.get("id") for job in listing.json()]
    need(job_a not in ids, "tenant A's job leaked into tenant B's list")
    need(job_b in ids, "tenant B's own job is missing from its list")
    st.try_cancel(a, job_a)
    st.try_cancel(b, job_b)
    return "7 cross-tenant isolation", True, "job, cancel, files, edits and exports all 404 for the foreign tenant"


def scenario_bad_tokens(st: Stack):
    no_auth = st.client.get(st.base + "/v1/jobs")
    need(no_auth.status_code == 401, f"request without Authorization -> {no_auth.status_code}")
    bad_key = st.client.get(st.base + "/v1/jobs", headers={"Authorization": "Bearer e2e-rotten-key"})
    need(bad_key.status_code == 401, f"unknown API key -> {bad_key.status_code}")
    token, source = "e2e-bogus-token", "fabricated"
    if st.happy and st.happy.links:
        url = next(iter(st.happy.links.values()))
        tail = url.split("/v1/media/", 1)[-1].split("?", 1)[0]
        if "/v1/media/" in url and tail:
            token, source = tail[:-1] + ("Y" if tail[-1] == "X" else "X"), "tampered"
    media = st.client.get(f"{st.base}/v1/media/{token}")
    need(media.status_code == 403, f"bad media token ({source}) -> {media.status_code}")
    tenant = st.happy.tenant if st.happy else st.tenant("probe")
    missing = st.get(tenant, f"/v1/jobs/{uuid.uuid4()}")
    need(missing.status_code == 404, f"random job id -> {missing.status_code}")
    return "8 invalid/garbage tokens", True, "401 without auth, 401 bad key, 403 bad media token, 404 random job"


def scenario_caption_edit(st: Stack):
    need(st.happy is not None, "needs a finished job from the happy path (scenario 1)")
    tenant, parent = st.happy.tenant, st.happy.job_id
    marker = "E2EMARK9"
    edit = st.post(tenant, f"/v1/jobs/{parent}/edits", {"captions": [{"index": 0, "text": marker}]})
    need(edit.status_code == 202, f"edit a finished job -> {edit.status_code}: {edit.text[:120]}")
    child = edit.json()
    need(child.get("source_job_id") == parent, f"child source_job_id is {child.get('source_job_id')!r}")
    job = st.poll(tenant, child["id"])
    need(
        job.get("status") == "succeeded",
        f"edit child ended {job.get('status')}: {job.get('error') or job.get('detail') or 'poll timed out'}",
    )
    files = st.get(tenant, f"/v1/jobs/{child['id']}/files")
    need(files.status_code == 200, f"child files -> {files.status_code}")
    links = (files.json() or {}).get("files") or {}
    srt = pick(links, "srt", "caption")
    need(srt, f"no srt artifact among {sorted(links)}")
    srt_body = st.client.get(links[srt])
    need(srt_body.status_code == 200 and marker in srt_body.text, f"edited text missing from {srt}")
    bad = st.post(tenant, f"/v1/jobs/{parent}/edits", {"captions": [{"index": 999, "text": "bogus"}]})
    need(bad.status_code == 422, f"edit with index 999 -> {bad.status_code}")
    return (
        "9 caption edit",
        True,
        f"child {child['id'][:8]} succeeded; {srt} carries the edited text; index 999 -> 422",
    )


def scenario_exports(st: Stack):
    need(st.happy is not None, "needs a finished job from the happy path (scenario 1)")
    tenant, parent = st.happy.tenant, st.happy.job_id
    notes = []
    for preset, width, height in (("square", 1080, 1080), ("landscape", 1920, 1080)):
        export = st.post(tenant, f"/v1/jobs/{parent}/exports", {"preset": preset})
        need(export.status_code == 202, f"{preset} export -> {export.status_code}: {export.text[:120]}")
        job = st.poll(tenant, export.json()["id"])
        need(
            job.get("status") == "succeeded",
            f"{preset} export ended {job.get('status')}: {job.get('error') or job.get('detail') or 'poll timed out'}",
        )
        result = job.get("result") or {}
        need(
            result.get("width") == width and result.get("height") == height,
            f"{preset} result is {result.get('width')}x{result.get('height')}, wanted {width}x{height} "
            f"(result keys: {sorted(result)})",
        )
        notes.append(f"{preset} {width}x{height}")
    return "10 exports", True, "; ".join(notes)


def scenario_batch(st: Stack):
    tenant = st.tenant("batch", plan="pro")
    topics = ["Octopus camouflage tricks", "Anglerfish glowing lure", "Mantis shrimp punch power"]
    response = st.post(tenant, "/v1/batches", {"name": "e2e-edge-batch", "topics": topics, "template": "bold"})
    need(response.status_code == 202, f"batch create -> {response.status_code}: {response.text[:120]}")
    batch = response.json()
    jobs = batch.get("jobs") or []
    need(len(jobs) == 3, f"batch created {len(jobs)} jobs, wanted 3")
    for job in jobs:
        final = st.poll(tenant, job["id"])
        need(
            final.get("status") == "succeeded",
            f"batch job {job['id'][:8]} ended {final.get('status')}: {final.get('error') or 'poll timed out'}",
        )
    fetched = st.get(tenant, f"/v1/batches/{batch['id']}")
    need(fetched.status_code == 200, f"GET batch -> {fetched.status_code}")
    counts = (fetched.json() or {}).get("counts") or {}
    need(counts.get("succeeded") == 3 and sum(counts.values()) == 3, f"inconsistent batch counts {counts}")
    other = st.happy.tenant if st.happy else st.tenant("other")
    foreign = st.get(other, f"/v1/batches/{batch['id']}")
    need(foreign.status_code == 404, f"batch fetch by a foreign tenant -> {foreign.status_code}")
    return "11 batch of 3", True, f"all 3 jobs succeeded; counts {counts}; foreign tenant -> 404"


def scenario_rate_limit(st: Stack):
    tenant = st.tenant("ratelimit", plan="free")
    retry = None
    # Sequential HTTP reads can replenish the 4/s bucket faster than they drain it on a slow host.
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _index: st.get(tenant, "/v1/jobs?limit=1"), range(260)))
    for response in responses:
        need(response.status_code in (200, 429), f"read burst got {response.status_code}")
        if response.status_code == 429 and retry is None:
            retry = response.headers.get("Retry-After")
    need(retry is not None and retry.strip(), f"260 rapid reads produced no 429 with Retry-After (saw {retry!r})")
    started = time.monotonic()
    recovered = False
    while time.monotonic() - started < 3.0:
        if st.get(tenant, "/v1/jobs?limit=1").status_code == 200:
            recovered = True
            break
        time.sleep(0.25)
    need(recovered, f"reads did not recover within 3 s of the burst (Retry-After {retry}s)")
    return (
        "12 rate limit",
        True,
        f"burst hit 429s with Retry-After {retry}s; reads recovered in {time.monotonic() - started:.2f}s",
    )


def scenario_analytics(st: Stack):
    need(st.happy is not None, "needs the happy-path tenant (scenario 1)")
    tenant = st.happy.tenant
    created = st.created.get(tenant.name, 0)
    response = st.get(tenant, "/v1/analytics")
    need(response.status_code == 200, f"GET analytics -> {response.status_code}")
    data = response.json()
    total = data.get("jobs_total")
    need(
        isinstance(total, (int, float)) and total >= created,
        f"jobs_total is {total!r}, expected >= {created} (analytics keys: {sorted(data)})",
    )
    return "13 analytics", True, f"jobs_total {total} >= {created} jobs created on this tenant"


SCENARIOS = [
    (scenario_happy, "1 happy path"),
    (scenario_unicode, "2 unicode+emoji+RTL topic"),
    (scenario_topic_edges, "3 topic length/shape edges"),
    (scenario_idempotency, "4 idempotency"),
    (scenario_cancel, "5 cancel queued/running job"),
    (scenario_free_concurrency, "6 free-plan concurrency"),
    (scenario_cross_tenant, "7 cross-tenant isolation"),
    (scenario_bad_tokens, "8 invalid/garbage tokens"),
    (scenario_caption_edit, "9 caption edit"),
    (scenario_exports, "10 exports"),
    (scenario_batch, "11 batch of 3"),
    (scenario_rate_limit, "12 rate limit"),
    (scenario_analytics, "13 analytics"),
]


def _compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], check=True, capture_output=True, timeout=300)


def scenario_worker_crash(st: Stack):
    """Kill the worker with SIGKILL mid-render; the reaper must re-queue the job and it must still succeed."""
    tenant = st.tenant("crash", plan="business")
    job_id = create(st, tenant, "Why a crashed worker must not lose the job")
    deadline = time.monotonic() + 120
    while st.get(tenant, f"/v1/jobs/{job_id}").json().get("stage") != "render":
        need(time.monotonic() < deadline, "job never reached the render stage")
        time.sleep(1)
    _compose("kill", "-s", "SIGKILL", "worker")
    time.sleep(2)
    _compose("up", "-d", "worker")
    saved, st.timeout_s = st.timeout_s, max(st.timeout_s, 420)
    try:
        job = st.poll(tenant, job_id)
    finally:
        st.timeout_s = saved
    need(job.get("status") == "succeeded", f"after crash the job ended {job.get('status')}: {job.get('error')}")
    need(job.get("attempts", 0) >= 2, f"expected a second attempt, got attempts={job.get('attempts')}")
    return ("14 worker crash mid-render", True, f"job {job_id[:8]} recovered on attempt {job['attempts']}")


def scenario_redis_down(st: Stack):
    """Redis down: reads keep working (rate limiter fails open), creates fail fast with 503, /ready says so."""
    tenant = st.tenant("redis-down", plan="business")
    _compose("stop", "redis")
    try:
        read = st.get(tenant, "/v1/jobs?limit=1")
        made = st.post(tenant, "/v1/jobs", {"topic": "created while redis is down"})
        ready = st.client.get(f"{st.base}/ready")
    finally:
        _compose("start", "redis")
    need(read.status_code == 200, f"read with redis down -> {read.status_code}")
    need(made.status_code == 503, f"create with redis down -> {made.status_code}")
    need(ready.status_code == 503 and ready.json().get("redis", "").startswith("down"), f"/ready -> {ready.text[:80]}")
    return ("15 redis down", True, "reads 200, create 503 'job queue unavailable', /ready 503 redis down")


def scenario_postgres_down(st: Stack):
    """Postgres down: authenticated calls return 503 JSON with Retry-After, never a bare 500; recovery is automatic."""
    tenant = st.tenant("pg-down", plan="business")
    _compose("stop", "postgres")
    try:
        r = st.get(tenant, "/v1/jobs?limit=1")
        ready = st.client.get(f"{st.base}/ready")
    finally:
        _compose("start", "postgres")
    need(
        r.status_code == 503 and r.json().get("detail") == "database unavailable" and r.headers.get("retry-after"),
        f"with postgres down -> {r.status_code} {r.text[:80]}",
    )
    db_down = ready.status_code == 503 and ready.json().get("database", "").startswith("down")
    need(db_down, f"/ready -> {ready.text[:80]}")
    deadline = time.monotonic() + 60
    while st.get(tenant, "/v1/jobs?limit=1").status_code != 200:
        need(time.monotonic() < deadline, "API did not recover within 60 s after postgres came back")
        time.sleep(2)
    return ("16 postgres down", True, "503 'database unavailable' + Retry-After; /ready 503; recovered without restart")


CHAOS = [
    (scenario_worker_crash, "14 worker crash mid-render"),
    (scenario_redis_down, "15 redis down"),
    (scenario_postgres_down, "16 postgres down"),
]


def report(results: list[tuple[str, bool, str, float]]) -> None:
    width = max(len(name) for name, _, _, _ in results)
    print(f"\n{'scenario':<{width}}  result    seconds  detail")
    for name, ok, detail, seconds in results:
        if len(detail) > 200:
            detail = detail[:197] + "..."
        print(f"{name:<{width}}  {'PASS' if ok else 'FAIL':<6}  {seconds:>6.1f}s  {detail}")
    failed = sum(1 for _, ok, _, _ in results if not ok)
    print(f"\n{len(results) - failed} passed, {failed} failed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080", help="base URL of the live stack")
    parser.add_argument(
        "--admin-cmd",
        default="docker compose exec -T api video-studio create-tenant",
        help="shell prefix; '<cmd> NAME [--plan P]' must print {tenant_id, api_key} JSON",
    )
    parser.add_argument("--timeout-s", type=float, default=240.0, help="per-job polling timeout in seconds")
    parser.add_argument(
        "--chaos",
        action="store_true",
        help="also stop/kill containers (worker crash, redis down, postgres down); local stacks only",
    )
    args = parser.parse_args(argv)
    scenarios = SCENARIOS + (CHAOS if args.chaos else [])
    stack = Stack(args.url, args.admin_cmd, args.timeout_s)
    results: list[tuple[str, bool, str, float]] = []
    try:
        for function, label in scenarios:
            started = time.monotonic()
            try:
                name, ok, detail = function(stack)
            except Fail as exc:
                name, ok, detail = label, False, str(exc)
            except Exception as exc:  # one broken scenario must not sink the whole report
                name, ok, detail = label, False, f"unhandled {type(exc).__name__}: {str(exc)[:160]}"
            results.append((name, ok, detail, time.monotonic() - started))
            print(f"[{len(results):>2}/{len(scenarios)}] {name}: {'PASS' if ok else 'FAIL'}", flush=True)
    finally:
        stack.close()
    report(results)
    return 1 if any(not ok for _, ok, _, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
