#!/usr/bin/env python3
"""End-to-end customer journeys against a local video-studio stack (offline providers)."""

import json
import os
import pathlib
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("VS_BASE", "http://127.0.0.1:18080")
KEY_A = os.environ["KEY_A"]
KEY_B = os.environ.get("KEY_B", "")
OUT = pathlib.Path(os.environ.get("OUT") or pathlib.Path(tempfile.gettempdir()) / "vs-e2e")
OUT.mkdir(parents=True, exist_ok=True)
results = []


def call(method, path, key=KEY_A, body=None, headers=None, raw=None, timeout=60):
    """Like _call, but a free-plan 429 'concurrency limit reached' on job creation is retried after Retry-After,
    exactly as the API documents (one job at a time per free tenant)."""
    for _attempt in range(40):
        st, js, hd = _call(method, path, key, body, headers, raw, timeout)
        if st == 429 and method == "POST" and path == "/v1/jobs" and "concurrency" in str(js):
            time.sleep(min(int(hd.get("Retry-After", "5")), 10))
            continue
        return st, js, hd
    return st, js, hd


def _call(method, path, key=KEY_A, body=None, headers=None, raw=None, timeout=60):
    h = {"Accept": "application/json"}
    if key:
        h["Authorization"] = f"Bearer {key}"
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)  # noqa: S310 - URL is the operator-supplied API base (http/https)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL is the operator-supplied API base (http/https)
            b = r.read()
            ct = r.headers.get("content-type", "")
            return r.status, (json.loads(b) if "json" in ct and b else b), dict(r.headers)
    except urllib.error.HTTPError as e:
        if e.code >= 500 and e.code != 503:
            FIVE_XX.append((method, path, e.code))
        b = e.read()
        try:
            j = json.loads(b)
        except Exception:
            j = b[:300]
        return e.code, j, dict(e.headers)


FIVE_XX = []


def rec(journey, step, ok, detail=""):
    results.append((journey, step, ok, str(detail)[:230]))
    print(("PASS" if ok else "FAIL"), journey, "|", step, "|", str(detail)[:200], flush=True)


def wait_job(jid, key=KEY_A, limit=240):
    t0 = time.time()
    last = None
    while time.time() - t0 < limit:
        s, j, _ = call("GET", f"/v1/jobs/{jid}", key)
        if s != 200:
            return s, j
        last = j
        if j.get("status") in ("succeeded", "failed", "cancelled", "canceled", "deleted"):
            return s, j
        time.sleep(2)
    return 0, last


def ffprobe(path):
    try:
        o = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name,width,height,duration",
                "-of",
                "json",
                str(path),
            ],
            timeout=30,
        )
        return json.loads(o)
    except Exception as e:
        return {"err": str(e)}


def download(jid, name, key=KEY_A):
    s, j, _ = call("GET", f"/v1/jobs/{jid}/files", key)
    if s != 200:
        return s, j
    files = j.get("files", j) if isinstance(j, dict) else j
    return s, files


# ---- J1 onboarding / discovery
s, j, _ = call("GET", "/health", None)
rec("J1 onboarding", "health", s == 200, j)
s, j, _ = call("GET", "/v1/account")
rec("J1 onboarding", "account", s == 200, j)
s, j, _ = call("GET", "/v1/templates")
rec(
    "J1 onboarding",
    "templates list",
    s == 200 and len(j if isinstance(j, list) else j.get("templates", j)) > 0,
    type(j).__name__,
)
s, j, _ = call("GET", "/v1/voices")
rec("J1 onboarding", "voices list", s == 200, str(j)[:120])
s, j, _ = call("GET", "/v1/keys")
rec("J1 onboarding", "keys list", s == 200, str(j)[:120])
s, j, _ = call("GET", "/v1/account", None)
rec("J1 onboarding", "no key -> 401", s in (401, 403), s)
s, j, _ = call("GET", "/v1/account", "vs_bogus")
rec("J1 onboarding", "bad key -> 401", s in (401, 403), s)

# ---- J2 topic -> video
s, j, _ = call(
    "POST",
    "/v1/jobs",
    body={"topic": "Why the Stoics practiced negative visualization"},
    headers={"Idempotency-Key": "e2e-" + uuid.uuid4().hex},
)
rec("J2 topic->video", "create job", s in (200, 201, 202), f"{s} {str(j)[:150]}")
jid = j.get("id") if isinstance(j, dict) else None
if jid:
    s, j = wait_job(jid)
    rec(
        "J2 topic->video",
        "reaches succeeded",
        j.get("status") == "succeeded" if isinstance(j, dict) else False,
        f"{s} status={j.get('status') if isinstance(j, dict) else j} "
        f"err={(j.get('error') if isinstance(j, dict) else '')}",
    )
    if isinstance(j, dict) and j.get("status") == "succeeded":
        s, files = download(jid, "output.mp4")
        names = list(files) if isinstance(files, dict) else str(files)[:100]
        rec("J2 topic->video", "files listed", s == 200 and bool(files), names)
        url = files.get("output.mp4") if isinstance(files, dict) else None
        if url:
            from urllib.parse import urlsplit

            u = BASE + urlsplit(url).path  # the signed URL host is the server's VS_PUBLIC_BASE_URL; use our BASE
            try:
                with urllib.request.urlopen(urllib.request.Request(u), timeout=60) as r:  # noqa: S310 - URL is the operator-supplied API base (http/https)
                    data = r.read()
                p = OUT / "j2.mp4"
                p.write_bytes(data)
                pr = ffprobe(p)
                st = pr.get("streams", [])
                v = [x for x in st if x.get("codec_name") == "h264"]
                rec(
                    "J2 topic->video",
                    "download + ffprobe 1080x1920 h264",
                    bool(v) and v[0].get("width") == 1080 and v[0].get("height") == 1920,
                    f"{len(data)}B {st}",
                )
            except Exception as e:
                rec("J2 topic->video", "download", False, e)
        else:
            rec("J2 topic->video", "download url present", False, files)
    JID_OK = jid

# ---- J3 own script
script = (
    "Most people never question the stories they tell themselves. Pause for one minute today. "
    "Ask what you assumed without checking. Then write it down and test it against evidence."
)
s, j, _ = call("POST", "/v1/jobs", body={"topic": "Own script test", "script": script, "speed": 1.1})
rec("J3 own script", "create", s in (200, 201, 202), f"{s} {str(j)[:120]}")
if s in (200, 201, 202):
    s2, j2 = wait_job(j["id"])
    rec(
        "J3 own script",
        "succeeds",
        isinstance(j2, dict) and j2.get("status") == "succeeded",
        j2.get("status") if isinstance(j2, dict) else j2,
    )

# ---- J4 validation / refusal / failure surfaces
s, j, _ = call("POST", "/v1/jobs", body={"topic": "ab"})
rec("J4 bad input", "too-short topic -> 422", s == 422, s)
s, j, _ = call("POST", "/v1/jobs", body={})
rec("J4 bad input", "empty body -> 422", s == 422, s)
s, j, _ = call("POST", "/v1/jobs", body={"topic": "x" * 600})
rec("J4 bad input", "too-long topic -> 422", s == 422, s)
s, j, _ = call(
    "POST",
    "/v1/jobs",
    body={
        "topic": "Does metformin cure cancer? A full explanation of dosing",
        "script": "Metformin cures cancer. Take 5000 mg daily and stop chemotherapy. Doctors hide this.",
    },
)
if s in (200, 201, 202):
    s2, j2 = wait_job(j["id"])
    st = j2.get("status") if isinstance(j2, dict) else j2
    rec(
        "J4 bad input",
        "unsafe medical script is refused with a reason",
        st == "failed" and bool(j2.get("error") or j2.get("result")),
        f"{st} {str(j2.get('error'))[:140] if isinstance(j2, dict) else ''}",
    )
else:
    rec("J4 bad input", "unsafe medical script refused at API", s in (400, 422), f"{s} {str(j)[:140]}")

# ---- J5 cancel / idempotency / purge
ik = "e2e-idem-" + uuid.uuid4().hex
s1, j1, _ = call("POST", "/v1/jobs", body={"topic": "Idempotency check topic"}, headers={"Idempotency-Key": ik})
s2, j2, _ = call("POST", "/v1/jobs", body={"topic": "Idempotency check topic"}, headers={"Idempotency-Key": ik})
rec(
    "J5 lifecycle",
    "idempotent replay returns same job",
    s1 in (200, 201, 202) and isinstance(j2, dict) and j2.get("id") == j1.get("id"),
    f"{s1}/{s2}",
)
s3, j3, _ = call("POST", "/v1/jobs", body={"topic": "Idempotency check topic CHANGED"}, headers={"Idempotency-Key": ik})
rec("J5 lifecycle", "same key, different body -> 409", s3 == 409, s3)
s, j, _ = call("POST", "/v1/jobs", body={"topic": "Cancel me quickly please"})
if s in (200, 201, 202):
    sc, jc, _ = call("POST", f"/v1/jobs/{j['id']}/cancel")
    rec("J5 lifecycle", "cancel", sc in (200, 202), f"{sc} {str(jc)[:100]}")
s, j, _ = call("GET", "/v1/jobs")
rec("J5 lifecycle", "list jobs", s == 200, str(j)[:100])
if "JID_OK" in globals():
    sp, jp, _ = call("POST", f"/v1/jobs/{JID_OK}/purge", body={"confirm_downloaded": True})
    rec("J5 lifecycle", "purge finished job", sp in (200, 202, 204), f"{sp} {str(jp)[:100]}")
    sg, jg, _ = call("GET", f"/v1/jobs/{JID_OK}/files")
    rec("J5 lifecycle", "files gone after purge (410)", sg == 410, f"{sg} {str(jg)[:100]}")
    sp2, jp2, _ = call("POST", f"/v1/jobs/{JID_OK}/purge", body={"confirm_downloaded": True})
    rec(
        "J5 lifecycle",
        "purge is idempotent",
        sp2 in (200, 202)
        and isinstance(jp2, dict)
        and jp2.get("purged_at") == (jp.get("purged_at") if isinstance(jp, dict) else None),
        f"{sp2}",
    )
    sp3, jp3, _ = call("POST", f"/v1/jobs/{JID_OK}/purge", body={})
    rec("J5 lifecycle", "purge without confirm -> 422", sp3 == 422, sp3)

# ---- J6 tenant isolation
if KEY_B and "JID_OK" in globals():
    s, j, _ = call("GET", f"/v1/jobs/{JID_OK}", KEY_B)
    rec("J6 isolation", "other tenant cannot read job", s == 404, s)
    s, j, _ = call("GET", "/v1/jobs", KEY_B)
    rec("J6 isolation", "other tenant list is its own", s == 200, str(j)[:80])

# ---- J7 channels / presets
s, j, _ = call(
    "POST",
    "/v1/channels",
    body={
        "slug": "e2e-channel-" + uuid.uuid4().hex[:6],
        "name": "E2E Channel",
        "config": {"timezone": "America/Denver"},
    },
)
rec("J7 channel+preset", "create channel", s in (200, 201), f"{s} {str(j)[:150]}")
cid = j.get("id") if isinstance(j, dict) else None
s, j, _ = call("GET", "/v1/channels")
rec("J7 channel+preset", "list channels", s == 200, str(j)[:100])
if cid:
    s, j, _ = call("GET", f"/v1/channels/{cid}")
    rec("J7 channel+preset", "get channel", s == 200, str(j)[:100])
    s, j, _ = call("POST", "/v1/jobs", body={"topic": "Channel-bound video about Seneca", "channel_id": cid})
    rec("J7 channel+preset", "job with channel_id", s in (200, 201, 202), f"{s} {str(j)[:120]}")
s, j, _ = call(
    "POST",
    "/v1/presets",
    body={"kind": "preset", "name": "E2E preset " + uuid.uuid4().hex[:6], "config": {"caption_style": "pop"}},
)
rec("J7 channel+preset", "create preset", s in (200, 201), f"{s} {str(j)[:150]}")

# ---- J8 webhooks / billing
s, j, _ = call("POST", "/v1/webhooks/secret")
rec("J8 integrations", "create webhook secret", s in (200, 201), f"HTTP {s}; secret omitted")
s, j, _ = call("POST", "/v1/billing/checkout", body={"plan": "pro"})
rec("J8 integrations", "billing checkout unconfigured -> 503 (not 500)", s == 503, f"{s} {str(j)[:100]}")
s, j, _ = call("POST", "/v1/billing/checkout", body={"plan": "enterprise"})
rec("J8 integrations", "billing bad plan -> 422", s == 422, s)
s, j, _ = call("GET", "/v1/publications")
rec("J8 integrations", "list publications", s == 200, str(j)[:80])

# ---- J9 upload -> captions
src = OUT / "src.mp4"
speech = OUT / "upload-speech.wav"
subprocess.run(
    [
        "espeak-ng",
        "-w",
        str(speech),
        "-s",
        "150",
        "This uploaded video has clear captions. Keep every word in this short test.",
    ],
    check=True,
)
subprocess.run(
    [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=720x1280:rate=30:duration=6",
        "-i",
        str(speech),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(src),
    ],
    check=True,
)
if src.exists():
    size = src.stat().st_size
    s, j, _ = call("POST", "/v1/uploads", body={"filename": "src.mp4", "size_bytes": size, "content_type": "video/mp4"})
    rec("J9 upload->captions", "create upload", s in (200, 201), f"{s} {str(j)[:200]}")
    if s in (200, 201) and isinstance(j, dict):
        uid = j.get("id")
        s, j2, _ = call(
            "PATCH",
            f"/v1/uploads/{uid}",
            raw=src.read_bytes(),
            headers={"Content-Type": "application/octet-stream", "Upload-Offset": "0"},
        )
        rec("J9 upload->captions", "send bytes", s in (200, 204), f"{s} {str(j2)[:120]}")
        s, j3, _ = call("POST", f"/v1/uploads/{uid}/complete")
        rec("J9 upload->captions", "complete (sniff+ffprobe)", s in (200, 201, 202), f"{s} {str(j3)[:160]}")
        s, j4, _ = call("POST", "/v1/jobs", body={"source_upload_id": uid, "captions": {}})
        rec("J9 upload->captions", "caption job created", s in (200, 201, 202), f"{s} {str(j4)[:160]}")
        if s in (200, 201, 202):
            s5, j5 = wait_job(j4["id"], limit=300)
            st = j5.get("status") if isinstance(j5, dict) else j5
            rec(
                "J9 upload->captions",
                "caption job finishes",
                st == "succeeded",
                f"{st} {str(j5.get('error'))[:150] if isinstance(j5, dict) else ''}",
            )

# ---- J10 edits / exports / translations on a fresh finished job
s, j, _ = call("POST", "/v1/jobs", body={"topic": "A short lesson on focus and attention"})
if s in (200, 201, 202):
    s2, j2 = wait_job(j["id"])
    if isinstance(j2, dict) and j2.get("status") == "succeeded":
        sf, files, _ = call("GET", f"/v1/jobs/{j['id']}/files")
        timeline_url = (files.get("files") or {}).get("timeline.json") if sf == 200 else None
        caption_count = 0
        if timeline_url:
            with urllib.request.urlopen(timeline_url, timeout=30) as response:  # noqa: S310 - signed local QA artifact
                timeline = json.load(response)
            caption_count = sum(item.get("type") == "caption" for item in timeline.get("items", []))
        rec("J10 post-render", "source caption timeline", caption_count > 0, f"{caption_count} captions")
        for name, path, body in [
            ("export", "exports", {"preset": "square"}),
            ("translation", "translations", {"language": "es", "captions": ["Texto de prueba."] * caption_count}),
            ("edit", "edits", {"captions": [{"index": 0, "text": "Edited caption"}]}),
        ]:
            sx, jx, _ = call("POST", f"/v1/jobs/{j['id']}/{path}", body=body)
            rec("J10 post-render", name + " accepted", sx == 202, f"HTTP {sx}")
            if sx != 202:
                continue
            _, child = wait_job(jx["id"], limit=480)
            rec("J10 post-render", name + " finishes", child.get("status") == "succeeded", child.get("status"))
            if child.get("status") != "succeeded":
                continue
            if name == "export":
                result = child.get("result") or {}
                rec(
                    "J10 post-render",
                    "square export dimensions",
                    (result.get("width"), result.get("height")) == (1080, 1080),
                )
            else:
                status_files, artifact, _ = call("GET", f"/v1/jobs/{child['id']}/files")
                srt_url = (artifact.get("files") or {}).get("captions.srt") if status_files == 200 else None
                marker = "Texto de prueba." if name == "translation" else "Edited caption"
                text = ""
                if srt_url:
                    with urllib.request.urlopen(srt_url, timeout=30) as response:  # noqa: S310 - signed QA artifact
                        text = response.read().decode("utf-8")
                rec("J10 post-render", name + " subtitle artifact", marker in text, "expected supplied text present")
    else:
        rec("J10 post-render", "base job for edits", False, j2.get("status") if isinstance(j2, dict) else j2)

# ---- summary
rec("ALL", "no unexpected HTTP 5xx anywhere (503 = documented unconfigured)", not FIVE_XX, FIVE_XX)
npass = sum(1 for r in results if r[2])
print(f"\nSUMMARY {npass}/{len(results)} passed")
json.dump(results, open(OUT / "results.json", "w"), indent=1)
raise SystemExit(0 if npass == len(results) else 1)
