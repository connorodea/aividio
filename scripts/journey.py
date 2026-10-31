"""A-to-Z user journey against a live Video Studio deployment, with every HTTP call logged.

    uv run python scripts/journey.py --url https://studio.medicalrxlab.com --admin-cmd "<prefix>" --log journey.jsonl

The journey walks one new customer through the whole product: account, templates, a job from creation to
verified MP4/SRT, caption edit, square and landscape exports, a batch, an A/B experiment through to a
recommendation and an "auto" job that uses it, analytics, cancellation, error paths, the CLI, and every
remaining route. Each step asserts on real outputs (ffprobe streams and sizes, SRT text, status codes).
Every request is appended to --log as JSON (method, path with media tokens masked, status, latency, request id);
API keys and tokens are never written. Exits 1 if any step fails.
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

POLL_S = 4
TERMINAL = {"succeeded", "failed", "cancelled"}


class Journey:
    def __init__(self, url: str, log_path: Path, timeout_s: int) -> None:
        self.url = url.rstrip("/")
        self.log = log_path.open("a")
        self.timeout_s = timeout_s
        self.http = httpx.Client(base_url=self.url, timeout=60, headers={"User-Agent": "vs-journey/1"})
        self.key = ""
        self.step = ""
        self.results: list[tuple[str, bool, str, float]] = []

    # -- HTTP with logging -------------------------------------------------------------------------
    def call(
        self,
        method: str,
        path: str,
        *,
        key: str | None = None,
        expect: int | tuple[int, ...] = (200, 201, 202),
        **kw: Any,
    ) -> httpx.Response:
        headers = dict(kw.pop("headers", {}) or {})
        token = self.key if key is None else key
        if token:
            headers["Authorization"] = f"Bearer {token}"
        start = time.perf_counter()
        response = self.http.request(method, path, headers=headers, **kw)
        ms = round((time.perf_counter() - start) * 1000, 1)
        shown = path.split("/v1/media/")[0] + "/v1/media/<token>" if "/v1/media/" in path else path.split("?token=")[0]
        self.log.write(
            json.dumps(
                {
                    "ts": time.time(),
                    "step": self.step,
                    "method": method,
                    "path": shown,
                    "status": response.status_code,
                    "ms": ms,
                    "request_id": response.headers.get("x-request-id"),
                }
            )
            + "\n"
        )
        self.log.flush()
        expected = (expect,) if isinstance(expect, int) else expect
        if response.status_code not in expected:
            raise AssertionError(
                f"{method} {shown} -> {response.status_code} (expected {expected}): {response.text[:200]}"
            )
        return response

    def get(self, path: str, **kw: Any) -> Any:
        return self.call("GET", path, **kw).json()

    def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.call("POST", path, json=body, **kw).json()

    # -- helpers -----------------------------------------------------------------------------------
    def wait(self, job_id: str) -> dict:
        deadline = time.monotonic() + self.timeout_s
        last_progress = -1.0
        seen: list[str] = []
        while time.monotonic() < deadline:
            job = self.get(f"/v1/jobs/{job_id}")
            if not seen or seen[-1] != job["status"]:
                seen.append(job["status"])
            progress = float(job.get("progress") or 0)
            assert progress + 1e-9 >= last_progress, f"progress went backwards {last_progress} -> {progress}"
            last_progress = progress
            if job["status"] in TERMINAL:
                job["_statuses"] = seen
                return job
            time.sleep(POLL_S)
        raise AssertionError(f"job {job_id} not finished within {self.timeout_s}s (statuses {seen})")

    def files(self, job_id: str) -> dict[str, str]:
        return self.get(f"/v1/jobs/{job_id}/files")["files"]

    def download(self, url: str, dest: Path) -> Path:
        path = url.removeprefix(self.url)
        dest.write_bytes(self.call("GET", path, key="").content)
        return dest

    @staticmethod
    def probe(path: Path) -> dict:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,width,height:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        data = json.loads(out)
        video = next(s for s in data["streams"] if s["codec_type"] == "video")
        audio = [s for s in data["streams"] if s["codec_type"] == "audio"]
        return {
            "w": video["width"],
            "h": video["height"],
            "audio": bool(audio),
            "duration": float(data["format"]["duration"]),
        }

    def run(self, name: str, fn: Callable[[], str]) -> bool:
        self.step = name
        start = time.monotonic()
        try:
            detail = fn()
            ok = True
        except Exception as exc:  # each step reports its own failure and the journey continues where it can
            detail, ok = f"{type(exc).__name__}: {exc}", False
        took = time.monotonic() - start
        self.results.append((name, ok, detail, took))
        print(f"[{'PASS' if ok else 'FAIL'}] {name} ({took:.0f}s) {detail}", flush=True)
        return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--admin-cmd", required=True, help="prefix; '<cmd> NAME --plan P' prints {tenant_id, api_key}")
    parser.add_argument("--log", type=Path, default=Path("journey.jsonl"))
    parser.add_argument("--timeout-s", type=int, default=1200)
    args = parser.parse_args()

    j = Journey(args.url, args.log, args.timeout_s)
    work = Path(tempfile.mkdtemp(prefix="vs-journey-"))
    state: dict[str, Any] = {}

    def account() -> str:
        name = f"journey_{uuid.uuid4().hex[:10]}"
        out = subprocess.run(
            [*shlex.split(args.admin_cmd), name, "--plan", "business"], capture_output=True, text=True, check=True
        ).stdout
        creds = json.loads(out[out.index("{") :])
        j.key, state["tenant"] = creds["api_key"], creds["tenant_id"]
        other = subprocess.run(
            [*shlex.split(args.admin_cmd), name + "_other", "--plan", "free"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        state["other_key"] = json.loads(other[other.index("{") :])["api_key"]
        return f"tenant {state['tenant'][:8]} (business) + a second tenant for isolation checks"

    def health() -> str:
        assert j.call("GET", "/health", key="").json()["status"] == "ok"
        ready = j.call("GET", "/ready", key="").json()
        assert ready == {"status": "ok", "database": "ok", "redis": "ok"}, ready
        j.call("GET", "/metrics", key="", expect=(401, 403, 404, 503))
        return "/health ok, /ready db+redis ok, /metrics not public"

    def auth_errors() -> str:
        j.call("GET", "/v1/jobs", key="", expect=401)
        j.call("GET", "/v1/jobs", key="vs_" + "x" * 40, expect=401)
        j.call("GET", f"/v1/jobs/{uuid.uuid4()}", expect=404)
        j.call("POST", "/v1/jobs", json={"topic": "ab"}, expect=422)
        j.call("POST", "/v1/jobs", json={"topic": "valid topic", "template": "nope"}, expect=422)
        j.call("GET", "/v1/media/not-a-token", key="", expect=403)
        return "401 no/bad key, 404 unknown job, 422 bad topic/template, 403 forged media token"

    def templates() -> str:
        names = [t["id"] for t in j.get("/v1/templates")]
        assert {"bold", "minimal", "karaoke", "calm"} <= set(names), names
        state["templates"] = names
        return f"{len(names)} templates: {', '.join(names)}"

    def create_job() -> str:
        key = f"journey-{uuid.uuid4().hex}"
        topic = "What is a peptide? A short beginner science explainer about amino acid chains"
        job = j.post("/v1/jobs", {"topic": topic, "template": "auto"}, headers={"Idempotency-Key": key})
        again = j.post("/v1/jobs", {"topic": topic, "template": "auto"}, headers={"Idempotency-Key": key})
        assert again["id"] == job["id"], "idempotent replay created a second job"
        j.call(
            "POST", "/v1/jobs", json={"topic": topic, "template": "calm"}, headers={"Idempotency-Key": key}, expect=409
        )
        state["job"] = job["id"]
        return f"job {job['id'][:8]} template={job['template']} (auto resolved); replay same id; conflict 409"

    def render_and_verify() -> str:
        job = j.wait(state["job"])
        assert job["status"] == "succeeded", f"{job['status']}: {job.get('error')}"
        files = j.files(state["job"])
        assert {"output.mp4", "captions.srt", "timeline.json"} <= set(files), files
        mp4 = j.download(files["output.mp4"], work / "main.mp4")
        srt = j.download(files["captions.srt"], work / "main.srt").read_text()
        p = j.probe(mp4)
        assert (p["w"], p["h"]) == (1080, 1920) and p["audio"] and 5 < p["duration"] <= 181, p
        assert mp4.read_bytes()[4:8] == b"ftyp" and "-->" in srt
        state["srt"] = srt
        return (
            f"statuses {'>'.join(job['_statuses'])}; {p['w']}x{p['h']} {p['duration']:.1f}s audio; "
            f"{srt.count('-->')} captions"
        )

    def list_and_isolation() -> str:
        jobs = j.get("/v1/jobs?limit=5")
        assert any(x["id"] == state["job"] for x in jobs)
        for method, path in (
            ("GET", f"/v1/jobs/{state['job']}"),
            ("GET", f"/v1/jobs/{state['job']}/files"),
            ("POST", f"/v1/jobs/{state['job']}/cancel"),
        ):
            j.call(method, path, key=state["other_key"], expect=404)
        j.call("GET", "/v1/jobs?limit=0", expect=422)
        return "job listed; other tenant gets 404 on read/files/cancel; limit=0 -> 422"

    def edit_captions() -> str:
        child = j.post(f"/v1/jobs/{state['job']}/edits", {"captions": [{"index": 0, "text": "Edited by the journey"}]})
        j.call("POST", f"/v1/jobs/{state['job']}/edits", json={"captions": [{"index": 999, "text": "x"}]}, expect=422)
        state["edit"] = child["id"]
        return f"edit child {child['id'][:8]} queued; index 999 -> 422"

    def exports() -> str:
        state["square"] = j.post(f"/v1/jobs/{state['job']}/exports", {"preset": "square"})["id"]
        state["landscape"] = j.post(f"/v1/jobs/{state['job']}/exports", {"preset": "landscape"})["id"]
        j.call("POST", f"/v1/jobs/{state['job']}/exports", json={"preset": "circle"}, expect=422)
        return "square + landscape exports queued; unknown format -> 422"

    def batch() -> str:
        b = j.post(
            "/v1/batches",
            {"name": "journey batch", "topics": ["peptides in one minute", "amino acids explained simply"]},
        )
        state["batch"] = b["id"]
        return f"batch {b['id'][:8]} with {len(b.get('jobs', []))} jobs"

    def experiment() -> str:
        exp = j.post("/v1/experiments", {"topic": "Why peptide chains fold", "templates": ["bold", "calm"]})
        for variant, views in (("A", 120), ("B", 260)):
            j.post(
                f"/v1/experiments/{exp['id']}/observations",
                {"variant": variant, "impressions": 1000, "views": views, "watch_seconds": 900.0, "likes": 9},
            )
        j.call(
            "POST",
            f"/v1/experiments/{exp['id']}/observations",
            json={"variant": "A", "impressions": 1, "views": 5, "watch_seconds": 1.0, "likes": 0},
            expect=422,
        )
        result = j.get(f"/v1/experiments/{exp['id']}")["results"]
        assert result["winner"] == "B", result
        state["experiment"] = exp
        return f"experiment {exp['id'][:8]}: winner B (calm), p={result['p']:.4g}; views>impressions -> 422"

    def recommendation() -> str:
        rec = j.get("/v1/recommendations")
        assert rec["template"] == "calm" and rec["confidence"] != "none", rec
        auto = j.post("/v1/jobs", {"topic": "Peptides versus proteins in plain words", "template": "auto"})
        assert auto["template"] == "calm", auto
        j.call("POST", f"/v1/jobs/{auto['id']}/cancel")
        return f"recommends calm ({rec['confidence']}); new auto job resolved to calm (then cancelled)"

    def finish_children() -> str:
        out = []
        edit = j.wait(state["edit"])
        assert edit["status"] == "succeeded", edit.get("error")
        srt = j.download(j.files(state["edit"])["captions.srt"], work / "edit.srt").read_text()
        assert "Edited by the journey" in srt
        out.append("edit srt has new text")
        for fmt, size in (("square", (1080, 1080)), ("landscape", (1920, 1080))):
            job = j.wait(state[fmt])
            assert job["status"] == "succeeded", job.get("error")
            p = j.probe(j.download(j.files(state[fmt])["output.mp4"], work / f"{fmt}.mp4"))
            assert (p["w"], p["h"]) == size and p["audio"], p
            out.append(f"{fmt} {p['w']}x{p['h']}")
        b = j.get(f"/v1/batches/{state['batch']}")
        for job in b["jobs"]:
            assert j.wait(job["id"])["status"] == "succeeded"
        out.append(f"batch {len(b['jobs'])}/{len(b['jobs'])} succeeded")
        for variant in state["experiment"]["variants"]:
            assert j.wait(variant["job_id"])["status"] == "succeeded"
        out.append("experiment variants rendered")
        return "; ".join(out)

    def cancel_and_analytics() -> str:
        job = j.post("/v1/jobs", {"topic": "A job the journey cancels immediately"})
        j.call("POST", f"/v1/jobs/{job['id']}/cancel")
        # Cancelling is asynchronous once a worker holds the job: wait for the terminal state.
        assert j.wait(job["id"])["status"] == "cancelled"
        j.call("POST", f"/v1/jobs/{job['id']}/cancel", expect=409)
        j.call("GET", f"/v1/jobs/{job['id']}/files", expect=409)
        stats = j.get("/v1/analytics?days=7")
        assert stats["jobs_total"] >= 8 and stats["by_status"].get("succeeded", 0) >= 7, stats
        j.call("GET", "/v1/analytics?days=0", expect=422)
        return f"cancel ok, re-cancel 409; analytics jobs_total={stats['jobs_total']} by_status={stats['by_status']}"

    def purge_after_download() -> str:
        j.call("POST", f"/v1/jobs/{state['job']}/purge", json={}, expect=422)
        job = j.post(f"/v1/jobs/{state['job']}/purge", {"confirm_downloaded": True})
        assert job["purged_at"], job
        j.call("GET", f"/v1/jobs/{state['job']}/files", expect=410)
        j.call("POST", f"/v1/jobs/{state['job']}/exports", json={"preset": "square"}, expect=410)
        j.call(
            "POST",
            f"/v1/jobs/{state['edit']}/purge",
            json={"confirm_downloaded": True},
            key=state["other_key"],
            expect=404,
        )
        return "purge needs confirmation (422), then files and exports 410; another tenant cannot purge (404)"

    def billing_routes() -> str:
        checkout = j.call("POST", "/v1/billing/checkout", json={"plan": "pro"}, expect=(200, 400, 503))
        j.call(
            "POST",
            "/v1/billing/webhook",
            key="",
            content=b"{}",
            headers={"Stripe-Signature": "t=1,v1=bad"},
            expect=(400, 401, 503),
        )
        j.call("POST", "/v1/billing/portal", expect=(409, 503))
        return f"checkout -> {checkout.status_code}, portal and forged webhook rejected (Stripe not configured yet)"

    def cli() -> str:
        env = {**os.environ, "VS_API_URL": j.url, "VS_API_KEY": j.key}
        ran = []
        for cmd in (
            ["jobs"],
            ["show", state["job"], "--out", str(work / "cli")],
            ["stats"],
            ["recommend"],
            ["templates"],
        ):
            proc = subprocess.run(
                ["uv", "run", "-q", "video-studio", *cmd], env=env, capture_output=True, text=True, timeout=300
            )
            assert proc.returncode == 0, f"{cmd[0]}: {proc.stderr[-300:]}"
            ran.append(cmd[0])
        assert any((work / "cli").rglob("*.mp4")), "CLI show did not download the video"
        return "CLI " + ", ".join(ran) + " exit 0; show downloaded the MP4"

    steps = [
        account,
        health,
        auth_errors,
        templates,
        create_job,
        render_and_verify,
        list_and_isolation,
        edit_captions,
        exports,
        batch,
        experiment,
        recommendation,
        finish_children,
        cancel_and_analytics,
        billing_routes,
        cli,
        purge_after_download,
    ]
    for step in steps:
        ok = j.run(step.__name__, step)
        if not ok and step in (account, create_job):
            break  # nothing after these can run without them

    passed = sum(ok for _, ok, _, _ in j.results)
    calls = sum(1 for _ in args.log.open())
    print(f"\n{passed}/{len(j.results)} steps passed; {calls} calls logged to {args.log}")
    return 0 if passed == len(steps) else 1


if __name__ == "__main__":
    sys.exit(main())
