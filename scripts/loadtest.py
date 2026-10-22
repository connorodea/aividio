#!/usr/bin/env python3
"""Load generator for the Video Studio API (stdlib + httpx only).

Simulates one user per API key: each user requests GET /v1/jobs?limit=20 and polls
its own jobs at --read-rps and, unless --create-every-s is 0, periodically POSTs
jobs with deterministic topic names. Media is never downloaded. Prints per-endpoint
latency percentiles and job outcomes; exit code is 1 when any 5xx response occurred
or the p95 of read requests exceeds --max-p95-ms.
"""

import argparse
import asyncio
import math
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field

import httpx

TIMEOUT_S = 10.0
LIST_ENDPOINT = "GET /v1/jobs"
JOB_ENDPOINT = "GET /v1/jobs/{id}"
CREATE_ENDPOINT = "POST /v1/jobs"
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


def percentile(samples: list[float], pct: int) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * pct / 100
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return 1.0


@dataclass
class EndpointStats:
    requests: int = 0
    errors: int = 0
    throttled: int = 0
    latencies: list[float] = field(default_factory=list)
    statuses: Counter[int] = field(default_factory=Counter)


class Recorder:
    """Latency and response-status tallies keyed by route template, never raw job ids."""

    def __init__(self) -> None:
        self.endpoints: dict[str, EndpointStats] = {}

    def record(self, endpoint: str, status_code: int, latency_ms: float) -> None:
        stats = self.endpoints.get(endpoint)
        if stats is None:
            stats = self.endpoints[endpoint] = EndpointStats()
        stats.requests += 1
        stats.latencies.append(latency_ms)
        stats.statuses[status_code] += 1
        if status_code == 429:
            stats.throttled += 1  # throttling is expected under load, not an error
        elif status_code == 0 or 400 <= status_code < 600:
            stats.errors += 1


def merge(recorders: list[Recorder]) -> Recorder:
    total = Recorder()
    for source in recorders:
        for name, stats in source.endpoints.items():
            target = total.endpoints.setdefault(name, EndpointStats())
            target.requests += stats.requests
            target.errors += stats.errors
            target.throttled += stats.throttled
            target.latencies.extend(stats.latencies)
            target.statuses.update(stats.statuses)
    return total


class SimUser:
    """One simulated user per API key; all mutable state lives on the instance."""

    def __init__(self, index: int, key: str, total_users: int) -> None:
        self.index = index
        self.total_users = total_users
        self.headers = {"Authorization": f"Bearer {key}"}
        self.recorder = Recorder()
        self.pending: deque[str] = deque()
        self.outcomes: Counter[str] = Counter()

    async def request(self, client: httpx.AsyncClient, endpoint: str, method: str, path: str,
                      *, params: dict[str, str | int] | None = None,
                      json_body: dict[str, str] | None = None) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            response = await client.request(method, path, params=params, json=json_body, headers=self.headers)
            status_code = response.status_code
        except httpx.RequestError:
            status_code = 0  # no HTTP response: transport/timeout error
            response = None
        self.recorder.record(endpoint, status_code, (time.perf_counter() - started) * 1000.0)
        return response

    async def load(self, client: httpx.AsyncClient, args: argparse.Namespace,
                   start: float, stop_at: float) -> None:
        interval = 1.0 / args.read_rps
        read_at = start + interval * self.index / self.total_users
        tasks = [asyncio.create_task(self._read_phase(client, stop_at, read_at, interval))]
        if args.create_every_s > 0:
            create_at = start + args.create_every_s * self.index / self.total_users
            tasks.append(asyncio.create_task(self._create_phase(client, args, stop_at, create_at)))
        await asyncio.gather(*tasks)

    async def _read_phase(self, client: httpx.AsyncClient, stop_at: float,
                          next_at: float, interval: float) -> None:
        tick = 0
        while True:
            now = time.monotonic()
            if now < next_at:
                await asyncio.sleep(next_at - now)
                now = time.monotonic()
            if now >= stop_at:
                return
            # Alternate listing with polling one of this user's own jobs.
            if tick % 2 == 0 or not self.pending:
                response = await self.request(client, LIST_ENDPOINT, "GET", "/v1/jobs", params={"limit": 20})
            else:
                response = await self._poll(client)
            tick += 1
            now = time.monotonic()
            if response is not None and response.status_code == 429:
                next_at = now + retry_after(response)
            else:
                next_at = max(next_at + interval, now)  # behind schedule: resume, do not burst

    async def _create_phase(self, client: httpx.AsyncClient, args: argparse.Namespace,
                            stop_at: float, next_at: float) -> None:
        seq = 0
        while True:
            now = time.monotonic()
            if now < next_at:
                await asyncio.sleep(next_at - now)
                now = time.monotonic()
            if now >= stop_at:
                return
            topic = f"{args.topic_prefix}-{self.index}-{seq}"
            seq += 1
            response = await self.request(client, CREATE_ENDPOINT, "POST", "/v1/jobs",
                                          json_body={"topic": topic})
            now = time.monotonic()
            if response is not None and response.status_code == 429:
                next_at = now + retry_after(response)
                continue
            if response is not None and 200 <= response.status_code < 300:
                try:
                    job_id = str(response.json()["id"])
                except (KeyError, ValueError):
                    job_id = ""
                if job_id:
                    self.pending.append(job_id)
                    self.outcomes["created"] += 1
            next_at = max(next_at + args.create_every_s, now)

    async def _poll(self, client: httpx.AsyncClient) -> httpx.Response | None:
        job_id = self.pending[0]
        self.pending.rotate(-1)
        response = await self.request(client, JOB_ENDPOINT, "GET", f"/v1/jobs/{job_id}")
        if response is not None and response.status_code == 200:
            self._absorb(job_id, response)
        return response

    def _absorb(self, job_id: str, response: httpx.Response) -> None:
        try:
            status = str(response.json()["status"]).lower()
        except (KeyError, ValueError):
            return
        if status not in TERMINAL_STATUSES:
            return
        if status == "succeeded":
            self.outcomes["succeeded"] += 1
        elif status == "failed":
            self.outcomes["failed"] += 1
        else:
            self.outcomes["cancelled"] += 1
        try:
            self.pending.remove(job_id)
        except ValueError:
            pass

    async def reconcile(self, client: httpx.AsyncClient) -> None:
        """One final status check per job never observed terminal during the run."""
        for job_id in list(self.pending):
            response = await self.request(client, JOB_ENDPOINT, "GET", f"/v1/jobs/{job_id}")
            if response is not None and response.status_code == 429:
                await asyncio.sleep(retry_after(response))
                response = await self.request(client, JOB_ENDPOINT, "GET", f"/v1/jobs/{job_id}")
            if response is not None and response.status_code == 200:
                self._absorb(job_id, response)
        self.outcomes["still_running"] = len(self.pending)


def load_keys(path: str) -> list[str]:
    keys: list[str] = []
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            key = line.strip()
            if key and not key.startswith("#"):
                keys.append(key)
    return keys


async def run(args: argparse.Namespace, keys: list[str]) -> tuple[Recorder, Counter, float]:
    users = [SimUser(index, key, len(keys)) for index, key in enumerate(keys)]
    limits = httpx.Limits(max_connections=max(64, 8 * len(keys)),
                          max_keepalive_connections=max(32, 4 * len(keys)))
    start = time.monotonic()
    stop_at = start + args.duration_s
    async with httpx.AsyncClient(base_url=args.url, timeout=httpx.Timeout(TIMEOUT_S),
                                 limits=limits) as client:
        await asyncio.gather(*(user.load(client, args, start, stop_at) for user in users))
        wall_s = time.monotonic() - start
        await asyncio.gather(*(user.reconcile(client) for user in users))
    outcomes: Counter[str] = Counter()
    for user in users:
        outcomes.update(user.outcomes)
    return merge([user.recorder for user in users]), outcomes, wall_s


def print_report(recorder: Recorder, outcomes: Counter, wall_s: float) -> None:
    header = f"{'endpoint':<18} {'requests':>9} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8} {'err%':>7} {'429':>5}"
    print(header)
    print("-" * len(header))
    for name, stats in sorted(recorder.endpoints.items()):
        error_pct = 100.0 * stats.errors / stats.requests if stats.requests else 0.0
        print(f"{name:<18} {stats.requests:>9} {percentile(stats.latencies, 50):>8.1f} "
              f"{percentile(stats.latencies, 95):>8.1f} {percentile(stats.latencies, 99):>8.1f} "
              f"{error_pct:>7.2f} {stats.throttled:>5}")
    print()
    line = (f"job outcomes: created={outcomes['created']} succeeded={outcomes['succeeded']} "
            f"failed={outcomes['failed']} still_running={outcomes['still_running']}")
    if outcomes["cancelled"]:
        line += f" cancelled={outcomes['cancelled']}"
    print(line)
    print(f"wall time: {wall_s:.2f}s")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load-test the Video Studio API with one simulated user per API key; "
                    "never downloads media.")
    parser.add_argument("--url", required=True, help="base URL of the API, e.g. http://localhost:8000")
    parser.add_argument("--keys", required=True, help="file with one API key per line; one user per key")
    parser.add_argument("--duration-s", type=float, default=60.0, help="wall-clock seconds to run (default 60)")
    parser.add_argument("--read-rps", type=float, default=1.0,
                        help="read requests per second per user: job list and own-job polls (default 1)")
    parser.add_argument("--create-every-s", type=float, default=0.0,
                        help="seconds between job creations per user; 0 disables creation (default 0)")
    parser.add_argument("--topic-prefix", default="loadtest", help="prefix for deterministic topic names")
    parser.add_argument("--max-p95-ms", type=float, default=500.0,
                        help="exit 1 when the p95 of read requests exceeds this many ms (default 500)")
    args = parser.parse_args(argv)
    if args.duration_s <= 0:
        parser.error("--duration-s must be positive")
    if args.read_rps <= 0:
        parser.error("--read-rps must be positive")
    if args.create_every_s < 0:
        parser.error("--create-every-s must be zero or positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        keys = load_keys(args.keys)
    except OSError as exc:
        print(f"cannot read keys file: {exc}", file=sys.stderr)
        return 2
    if not keys:
        print(f"no API keys found in {args.keys}", file=sys.stderr)
        return 2
    print(f"simulating {len(keys)} users against {args.url} for {args.duration_s:.0f}s", file=sys.stderr)
    try:
        recorder, outcomes, wall_s = asyncio.run(run(args, keys))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    print_report(recorder, outcomes, wall_s)
    read_p95 = percentile([ms for name, stats in recorder.endpoints.items()
                           if name.startswith("GET ") for ms in stats.latencies], 95)
    server_errors = sum(count for stats in recorder.endpoints.values()
                        for code, count in stats.statuses.items() if 500 <= code < 600)
    reasons = []
    if server_errors:
        reasons.append(f"{server_errors} 5xx responses")
    if read_p95 > args.max_p95_ms:
        reasons.append(f"read p95 {read_p95:.1f}ms exceeds --max-p95-ms {args.max_p95_ms:.1f}ms")
    if reasons:
        print("FAIL: " + "; ".join(reasons))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
