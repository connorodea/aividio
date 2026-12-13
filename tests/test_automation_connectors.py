"""Tests for Zapier, Make, and n8n automation connectors (task 09-003)."""

from __future__ import annotations

import copy
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import automation_connectors as ac
from video_studio import templates, voices, webhooks
from video_studio.providers import netguard

PUBLIC_IP = "93.184.216.34"
BASE_URL = "https://studio.example.com"


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Deterministic DNS resolver mapping every host to a public IPv4 address."""
    seen: list[tuple[str, int]] = []

    def fake_resolve(host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
        seen.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (PUBLIC_IP, port))]

    monkeypatch.setattr(netguard, "_resolve", fake_resolve)
    return seen


# ---------------------------------------------------------------------------
# 1. Webhook signature verification (1:1 round-trip with webhooks.sign)
# ---------------------------------------------------------------------------


def test_verify_webhook_signature_round_trip_with_webhooks_sign() -> None:
    signing_key = webhooks.SECRET_PREFIX + ("a" * 24)
    body = b'{"id":"deliv-1","event":"job.succeeded","job":{"id":"job-1"}}'
    ts = 1_760_000_000
    header = webhooks.sign(signing_key, ts, body)

    verified_ts = ac.verify_webhook_signature(signing_key, header, body, now_ts=ts + 45, tolerance_s=300)
    assert verified_ts == ts

    # Also accepts string body matching UTF-8 bytes
    assert ac.verify_webhook_signature(signing_key, header, body.decode("utf-8"), now_ts=ts) == ts


def test_verify_webhook_signature_rejects_tampered_body_wrong_secret_and_malformed() -> None:
    signing_key = webhooks.SECRET_PREFIX + ("b" * 24)
    other_key = webhooks.SECRET_PREFIX + ("c" * 24)
    body = b'{"id":"deliv-2","event":"job.succeeded"}'
    ts = 1_760_000_100
    header = webhooks.sign(signing_key, ts, body)

    # Tampered body -> 401
    with pytest.raises(ac.WebhookSignatureError) as exc_tampered:
        ac.verify_webhook_signature(signing_key, header, b'{"id":"deliv-2","event":"job.failed"}', now_ts=ts)
    assert exc_tampered.value.status_code == 401
    assert signing_key not in str(exc_tampered.value)

    # Wrong secret -> 401
    with pytest.raises(ac.WebhookSignatureError) as exc_secret:
        ac.verify_webhook_signature(other_key, header, body, now_ts=ts)
    assert exc_secret.value.status_code == 401
    assert other_key not in str(exc_secret.value)

    # Expired replay timestamp -> 401
    with pytest.raises(ac.WebhookSignatureError) as exc_expired:
        ac.verify_webhook_signature(signing_key, header, body, now_ts=ts + 301, tolerance_s=300)
    assert exc_expired.value.status_code == 401

    # Future replay timestamp outside window -> 401
    with pytest.raises(ac.WebhookSignatureError) as exc_future:
        ac.verify_webhook_signature(signing_key, header, body, now_ts=ts - 301, tolerance_s=300)
    assert exc_future.value.status_code == 401

    # Missing / malformed headers -> 401
    for bad_header in (
        None,
        "",
        "v1=deadbeef",
        "t=notanint,v1=deadbeef",
        f"t={ts}",
        f"t={ts},v1=not-hex!",
        "garbage_without_equals",
    ):
        with pytest.raises(ac.WebhookSignatureError) as exc_bad:
            ac.verify_webhook_signature(signing_key, bad_header, body, now_ts=ts)
        assert exc_bad.value.status_code == 401


# ---------------------------------------------------------------------------
# 2. Descriptor builders & structural validator (n8n, Make, Zapier)
# ---------------------------------------------------------------------------


def test_connector_descriptors_generate_valid_schemas_with_template_and_voice_parity() -> None:
    n8n_pkg = ac.build_n8n_node_package(BASE_URL)
    make_app = ac.build_make_custom_app(BASE_URL)
    zapier_app = ac.build_zapier_app_definition(BASE_URL)

    report = ac.validate_connector_descriptors(
        n8n_pkg=n8n_pkg,
        make_app=make_app,
        zapier_app=zapier_app,
    )
    assert report["valid"] is True
    assert set(report["template_ids"]) == set(templates.TEMPLATES.keys())
    expected_voices = sorted({t.voice for t in templates.TEMPLATES.values() if t.voice})
    assert report["voice_ids"] == expected_voices
    assert set(report["events"]) == {"job.succeeded", "job.failed", "job.canceled"}

    # Verify n8n package details
    pkg_json = n8n_pkg["package.json"]
    assert pkg_json["n8n"]["n8nNodesApiVersion"] == 1
    assert pkg_json["n8n"]["credentials"]
    assert len(pkg_json["n8n"]["nodes"]) >= 2
    creds = n8n_pkg["videoStudioApi.credentials.json"]
    assert "Bearer" in creds["authenticate"]["properties"]["headers"]["Authorization"]
    assert creds["test"]["request"]["url"] == "/v1/jobs"
    action_node = n8n_pkg["VideoStudio.node.json"]
    assert set(action_node["operations"]) == {"job:create", "job:get", "job:listFiles"}
    trigger_node = n8n_pkg["VideoStudioTrigger.node.json"]
    assert trigger_node["webhookMethods"]["default"]["delete"]["url"].endswith(
        "/v1/webhooks/subscriptions/{{$webhookData.subscriptionId}}"
    )
    trigger_events = next(p for p in trigger_node["properties"] if p["name"] == "events")
    assert {opt["value"] for opt in trigger_events["options"]} == {
        "job.succeeded",
        "job.failed",
        "job.canceled",
    }

    # Verify Make custom app details
    assert make_app["base"]["headers"]["Authorization"] == "Bearer {{connection.apiKey}}"
    assert {"listTemplates", "listVoices"} <= set(make_app["rpcs"].keys())
    assert {"createJob", "getJob"} <= set(make_app["modules"].keys())
    assert "attach" in make_app["webhooks"]["jobFinished"]
    assert "detach" in make_app["webhooks"]["jobFinished"]
    assert make_app["webhooks"]["jobFinished"]["detach"]["url"].endswith(
        "/v1/webhooks/subscriptions/{{webhook.externalHookId}}"
    )

    # Verify Zapier Platform app details (hook + performSubscribe/Unsubscribe/List fallback + creates.create_job)
    assert zapier_app["version"] and zapier_app["platformVersion"]
    assert zapier_app["authentication"]["test"]["url"] == f"{BASE_URL}/v1/jobs"
    assert zapier_app["authentication"]["connectionLabel"]
    create_job = zapier_app["creates"]["create_job"]
    input_keys = {f["key"] for f in create_job["operation"]["inputFields"]}
    assert {"topic", "template", "voice", "idempotency_key"} <= input_keys
    assert set(create_job["operation"]["inputFields"][1]["choices"].keys()) == set(templates.TEMPLATES.keys())
    hook = zapier_app["triggers"]["job_finished"]["operation"]
    assert hook["type"] == "hook"
    assert hook["performSubscribe"]["method"] == "POST"
    assert hook["performUnsubscribe"]["method"] == "DELETE"
    assert hook["performUnsubscribe"]["url"].endswith("/v1/webhooks/subscriptions/{{bundle.subscribeData.id}}")
    assert hook["performList"]["method"] == "GET"
    assert "/v1/jobs" in hook["performList"]["url"]
    assert hook["sample"] and hook["outputFields"]


def test_connector_descriptors_support_custom_voices_and_reject_invalid_schemas() -> None:
    extra_voice = voices.parse_voice_id("bf_emma")
    assert extra_voice is not None
    n8n_pkg = ac.build_n8n_node_package(BASE_URL, voices_list=[extra_voice, "af_sky"])
    make_app = ac.build_make_custom_app(BASE_URL, voices_list=[extra_voice, "af_sky"])
    zapier_app = ac.build_zapier_app_definition(BASE_URL, voices_list=[extra_voice, "af_sky"])

    report = ac.validate_connector_descriptors(
        n8n_pkg=n8n_pkg,
        make_app=make_app,
        zapier_app=zapier_app,
        voices_list=[extra_voice, "af_sky"],
    )
    assert report["voice_ids"] == ["af_sky", "bf_emma"]

    # Missing Zapier performList polling fallback -> 422
    broken_zapier = copy.deepcopy(zapier_app)
    del broken_zapier["triggers"]["job_finished"]["operation"]["performList"]
    with pytest.raises(ac.AutomationConnectorError) as exc_zap:
        ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=make_app,
            zapier_app=broken_zapier,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_zap.value.status_code == 422

    # Missing template parity in n8n -> 422
    broken_n8n = copy.deepcopy(n8n_pkg)
    tpl_prop = next(p for p in broken_n8n["VideoStudio.node.json"]["properties"] if p["name"] == "template")
    tpl_prop["options"] = tpl_prop["options"][:-1]
    with pytest.raises(ac.AutomationConnectorError) as exc_n8n:
        ac.validate_connector_descriptors(
            n8n_pkg=broken_n8n,
            make_app=make_app,
            zapier_app=zapier_app,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_n8n.value.status_code == 422

    # Missing Make detach REST hook -> 422
    broken_make = copy.deepcopy(make_app)
    del broken_make["webhooks"]["jobFinished"]["detach"]
    with pytest.raises(ac.AutomationConnectorError) as exc_make:
        ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=broken_make,
            zapier_app=zapier_app,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_make.value.status_code == 422

    # Unescaped single-brace subscription ID placeholders in n8n / Make / Zapier unsubscribe URLs -> 422
    single_brace_n8n = copy.deepcopy(n8n_pkg)
    single_brace_n8n["VideoStudioTrigger.node.json"]["webhookMethods"]["default"]["delete"]["url"] = (
        f"{BASE_URL}/v1/webhooks/subscriptions/{{$webhookData.subscriptionId}}"
    )
    with pytest.raises(ac.AutomationConnectorError) as exc_n8n_brace:
        ac.validate_connector_descriptors(
            n8n_pkg=single_brace_n8n,
            make_app=make_app,
            zapier_app=zapier_app,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_n8n_brace.value.status_code == 422

    single_brace_make = copy.deepcopy(make_app)
    single_brace_make["webhooks"]["jobFinished"]["detach"]["url"] = (
        f"{BASE_URL}/v1/webhooks/subscriptions/{{webhook.externalHookId}}"
    )
    with pytest.raises(ac.AutomationConnectorError) as exc_make_brace:
        ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=single_brace_make,
            zapier_app=zapier_app,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_make_brace.value.status_code == 422

    single_brace_zapier = copy.deepcopy(zapier_app)
    single_brace_zapier["triggers"]["job_finished"]["operation"]["performUnsubscribe"]["url"] = (
        f"{BASE_URL}/v1/webhooks/subscriptions/{{bundle.subscribeData.id}}"
    )
    with pytest.raises(ac.AutomationConnectorError) as exc_zap_brace:
        ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=make_app,
            zapier_app=single_brace_zapier,
            voices_list=[extra_voice, "af_sky"],
        )
    assert exc_zap_brace.value.status_code == 422

    # Non-HTTPS base_url rejected at build time -> 422
    for bad_base in ("http://studio.example.com", "https://user:pass@studio.example.com"):
        with pytest.raises(ac.ConnectorTargetError) as exc_base:
            ac.build_zapier_app_definition(bad_base)
        assert exc_base.value.status_code == 422


# ---------------------------------------------------------------------------
# 3. End-to-end round-trip across n8n, Make, and Zapier runtimes + dedupe
# ---------------------------------------------------------------------------


def test_end_to_end_n8n_make_zapier_runtimes_dispatch_signature_and_dedupe(
    tmp_path: Path,
    public_dns: list[tuple[str, int]],
) -> None:
    store = ac.AutomationSubscriptionStore(tmp_path / "connectors.sqlite3")
    tenant_id = "tenant-alpha"
    secret = store.rotate_signing_secret(tenant_id)
    assert secret.startswith(webhooks.SECRET_PREFIX)
    assert store.get_signing_secret(tenant_id) == secret

    # Fake Video Studio public API transport
    api_requests: list[httpx.Request] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        assert request.headers["authorization"] == "Bearer vs_live_test_token_123456"
        path = request.url.path
        if request.method == "POST" and path == "/v1/jobs":
            payload = json.loads(request.content)
            return httpx.Response(
                202,
                json={
                    "id": "job-e2e-001",
                    "status": "queued",
                    "topic": payload["topic"],
                    "template": payload.get("template", "bold"),
                    "voice": payload.get("voice"),
                },
            )
        if request.method == "GET" and path == "/v1/jobs/job-e2e-001":
            return httpx.Response(
                200,
                json={"id": "job-e2e-001", "status": "succeeded", "duration_ms": 14500},
            )
        if request.method == "GET" and path == "/v1/jobs/job-e2e-001/files":
            return httpx.Response(
                200,
                json={"files": [{"name": "final.mp4", "url": f"{BASE_URL}/v1/jobs/job-e2e-001/files/final.mp4"}]},
            )
        if request.method == "GET" and path == "/v1/jobs":
            return httpx.Response(
                200,
                json=[{"id": "job-e2e-001", "status": "succeeded", "topic": "How tides work"}],
            )
        if request.method == "GET" and path == "/v1/templates":
            return httpx.Response(200, json=templates.catalog())
        if request.method == "GET" and path == "/v1/voices":
            return httpx.Response(
                200,
                json=[v.to_dict() for v in ac.canonical_voices()],
            )
        return httpx.Response(404, json={"detail": "not found"})

    api_transport = httpx.MockTransport(api_handler)

    n8n = ac.N8nConnectorRuntime(
        tenant_id,
        base_url=BASE_URL,
        api_key="vs_live_test_token_123456",
        store=store,
        transport=api_transport,
    )
    make = ac.MakeConnectorRuntime(
        tenant_id,
        base_url=BASE_URL,
        api_key="vs_live_test_token_123456",
        store=store,
        transport=api_transport,
    )
    zapier = ac.ZapierConnectorRuntime(
        tenant_id,
        base_url=BASE_URL,
        api_key="vs_live_test_token_123456",
        store=store,
        transport=api_transport,
    )

    # 3a. Action & RPC calls across all three runtimes
    n8n_job = n8n.create_job(
        topic="Ocean currents",
        template="cinematic",
        voice="am_michael",
        idempotency_key="idem-n8n-1",
    )
    assert n8n_job["id"] == "job-e2e-001"
    assert api_requests[-1].headers["idempotency-key"] == "idem-n8n-1"
    assert n8n.get_job("job-e2e-001")["status"] == "succeeded"
    assert n8n.list_job_files("job-e2e-001")["files"][0]["name"] == "final.mp4"

    make_templates = make.rpc_list_templates()
    assert {item["value"] for item in make_templates} == set(templates.TEMPLATES.keys())
    make_voices = make.rpc_list_voices()
    assert len(make_voices) == len(ac.canonical_voices())
    make_job = make.execute_create_job(topic="Solar flares", template="bold", idempotency_key="idem-make-1")
    assert make_job["id"] == "job-e2e-001"
    assert api_requests[-1].headers["idempotency-key"] == "idem-make-1"
    assert make.execute_get_job("job-e2e-001")["duration_ms"] == 14500

    zap_job = zapier.create_job(
        topic="Tectonic plates",
        template="minimal",
        voice="af_sky",
        idempotency_key="idem-zap-1",
    )
    assert zap_job["id"] == "job-e2e-001"
    assert api_requests[-1].headers["idempotency-key"] == "idem-zap-1"
    polled = zapier.perform_list(status="succeeded", limit=10)
    assert polled[0]["id"] == "job-e2e-001"

    # 3b. Subscribe all three connectors via REST Hooks
    sub_n8n = n8n.subscribe_webhook(
        target_url="https://hooks.n8n.example.com/webhook/vs?hook_token=tok_n8n_secret",
        events=["job.succeeded", "job.failed"],
    )
    sub_make = make.attach_webhook(
        target_url="https://hook.us1.make.com/abcdefgh?secret_token=tok_make_secret",
        events=["job.succeeded"],
    )
    sub_zap = zapier.perform_subscribe(
        target_url="https://hooks.zapier.com/hooks/catch/999/xyz?zap_token=tok_zap_secret",
        events=["job.succeeded", "job.canceled"],
    )
    assert len(store.list_subscriptions(tenant_id)) == 3

    # 3c. Outbound dispatch from AutomationSubscriptionStore with DNS-rebinding IP pinning
    captured_by_host: dict[str, list[httpx.Request]] = {}

    def webhook_receiver(request: httpx.Request) -> httpx.Response:
        # Must connect directly to the netguard-checked public IP, preserving Host + SNI!
        assert request.url.host == PUBLIC_IP
        orig_host = request.headers["host"]
        assert request.extensions["sni_hostname"] == orig_host
        captured_by_host.setdefault(orig_host, []).append(request)
        return httpx.Response(200, json={"ok": True})

    now_ts = 1_760_005_000
    dispatched = store.dispatch_job_event(
        tenant_id,
        event="job.succeeded",
        job_payload={
            "id": "job-e2e-001",
            "status": "succeeded",
            "topic": "Ocean currents",
            "template": "cinematic",
            "duration_ms": 14500,
        },
        delivery_id="deliv-shared-001",
        now_ts=now_ts,
        transport=httpx.MockTransport(webhook_receiver),
    )
    assert len(dispatched) == 3
    assert all(d["status"] == "delivered" and d["status_code"] == 200 for d in dispatched)

    # Query tokens must NEVER appear in stored delivery logs
    deliveries_log = store.list_deliveries(tenant_id)
    serialized_log = json.dumps(deliveries_log)
    for leaked in ("tok_n8n_secret", "tok_make_secret", "tok_zap_secret", secret):
        assert leaked not in serialized_log

    # 3d. Ingest signed webhooks into each runtime & prove at-least-once retry deduplication
    n8n_req = captured_by_host["hooks.n8n.example.com"][0]
    n8n_items_first = n8n.handle_webhook(
        n8n_req.content,
        dict(n8n_req.headers),
        allowed_events=["job.succeeded"],
        now_ts=now_ts + 5,
    )
    assert len(n8n_items_first) == 1
    assert n8n_items_first[0]["json"]["job"]["id"] == "job-e2e-001"
    # Duplicate retry with identical X-VS-Delivery -> zero duplicate triggers!
    assert (
        n8n.handle_webhook(
            n8n_req.content,
            dict(n8n_req.headers),
            allowed_events=["job.succeeded"],
            now_ts=now_ts + 6,
        )
        == []
    )

    make_req = captured_by_host["hook.us1.make.com"][0]
    make_first = make.handle_instant_webhook(
        make_req.content,
        dict(make_req.headers),
        allowed_events=["job.succeeded"],
        now_ts=now_ts + 5,
    )
    assert make_first is not None and make_first["job"]["id"] == "job-e2e-001"
    assert (
        make.handle_instant_webhook(
            make_req.content,
            dict(make_req.headers),
            allowed_events=["job.succeeded"],
            now_ts=now_ts + 6,
        )
        is None
    )

    zap_req = captured_by_host["hooks.zapier.com"][0]
    zap_first = zapier.perform_hook(
        zap_req.content,
        dict(zap_req.headers),
        allowed_events=["job.succeeded"],
        now_ts=now_ts + 5,
    )
    assert len(zap_first) == 1 and zap_first[0]["job"]["id"] == "job-e2e-001"
    assert (
        zapier.perform_hook(
            zap_req.content,
            dict(zap_req.headers),
            allowed_events=["job.succeeded"],
            now_ts=now_ts + 6,
        )
        == []
    )

    # Filtered-out event returns empty without raising
    filtered_body = json.dumps({"id": "deliv-canceled-9", "event": "job.cancelled", "job": {"id": "job-9"}}).encode()
    filtered_headers = {
        "X-VS-Delivery": "deliv-canceled-9",
        "X-VS-Event": "job.cancelled",
        "X-VS-Signature": webhooks.sign(secret, now_ts, filtered_body),
    }
    assert n8n.handle_webhook(filtered_body, filtered_headers, allowed_events=["job.succeeded"], now_ts=now_ts) == []
    # Matching canonical "job.canceled" accepts "job.cancelled" seamlessly
    matched_cancel = zapier.perform_hook(
        filtered_body,
        filtered_headers,
        allowed_events=["job.canceled"],
        now_ts=now_ts,
    )
    assert len(matched_cancel) == 1 and matched_cancel[0]["event"] == "job.canceled"

    # Unsubscribe cleans up active subscriptions
    n8n.unsubscribe_webhook(sub_n8n["id"])
    make.detach_webhook(sub_make["id"])
    zapier.perform_unsubscribe(sub_zap["id"])
    assert store.list_subscriptions(tenant_id) == []


# ---------------------------------------------------------------------------
# 4. SSRF, DNS rebinding, redirect refusal & secret scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://hooks.zapier.com/hooks/catch/1/2",
        "ftp://hooks.zapier.com/hooks/catch/1/2",
        "https://admin:supersecret@hooks.zapier.com/hooks/catch/1/2",
        "https://",
        "not-a-valid-url",
    ],
)
def test_subscription_rejects_bad_url_shapes_without_leaking_credentials(
    tmp_path: Path,
    public_dns: list[tuple[str, int]],
    bad_url: str,
) -> None:
    store = ac.AutomationSubscriptionStore(tmp_path / "ssrf_shape.sqlite3")
    with pytest.raises(ac.ConnectorTargetError) as exc_info:
        store.subscribe("tenant-sec", connector="zapier", target_url=bad_url, events=["job.succeeded"])
    assert exc_info.value.status_code == 422
    assert "supersecret" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("family", "blocked_ip"),
    [
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET, "10.0.0.8"),
        (socket.AF_INET, "169.254.169.254"),
        (socket.AF_INET6, "::1"),
        (socket.AF_INET6, "64:ff9b::7f00:1"),  # NAT64 loopback 127.0.0.1
    ],
)
def test_ssrf_blocks_private_loopback_metadata_and_nat64_on_subscribe_and_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    family: socket.AddressFamily,
    blocked_ip: str,
) -> None:
    def private_resolve(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
        sockaddr = (blocked_ip, port, 0, 0) if family == socket.AF_INET6 else (blocked_ip, port)
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]

    monkeypatch.setattr(netguard, "_resolve", private_resolve)
    store = ac.AutomationSubscriptionStore(tmp_path / "ssrf_ip.sqlite3")

    with pytest.raises(ac.ConnectorTargetError) as exc_sub:
        store.subscribe(
            "tenant-sec",
            connector="n8n",
            target_url="https://internal.example.com/hook",
            events=["job.succeeded"],
        )
    assert exc_sub.value.status_code == 422
    assert blocked_ip not in str(exc_sub.value)

    runtime = ac.N8nConnectorRuntime(
        "tenant-sec",
        base_url=BASE_URL,
        api_key="vs_secret_key_for_ssrf_test",
        store=store,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
    )
    with pytest.raises(ac.ConnectorTargetError) as exc_rt:
        runtime.create_job(topic="Blocked SSRF call")
    assert exc_rt.value.status_code == 422
    assert blocked_ip not in str(exc_rt.value)
    assert "vs_secret_key_for_ssrf_test" not in str(exc_rt.value)


def test_redirects_refused_and_secrets_scrubbed_on_delivery_and_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    public_dns: list[tuple[str, int]],
) -> None:
    store = ac.AutomationSubscriptionStore(tmp_path / "redirect.sqlite3")
    secret = store.rotate_signing_secret("tenant-redir")
    sub = store.subscribe(
        "tenant-redir",
        connector="make",
        target_url="https://hook.us1.make.com/redir?api_key=secret_query_tok",
        events=["job.succeeded"],
    )

    # 1. 302 redirect during webhook delivery is NOT followed
    calls: list[httpx.Request] = []

    def redirect_receiver(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    outcomes = store.dispatch_job_event(
        "tenant-redir",
        event="job.succeeded",
        job_payload={"id": "job-r1", "status": "succeeded"},
        now_ts=1_760_010_000,
        transport=httpx.MockTransport(redirect_receiver),
    )
    assert len(calls) == 1
    assert outcomes[0]["status"] == "failed"
    assert outcomes[0]["error"] == "redirect not followed"

    # 2. Transport exception carrying raw secrets is scrubbed before persistence
    probe_sk = "sk-" + ("x" * 16)
    probe_gh = "ghp_" + ("y" * 16)
    probe_rt_key = "vs_" + ("z" * 16)

    def leaking_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with Authorization: Bearer {probe_sk} and {secret} and {probe_gh}")

    outcomes_err = store.dispatch_job_event(
        "tenant-redir",
        event="job.succeeded",
        job_payload={"id": "job-r2", "status": "succeeded"},
        now_ts=1_760_010_010,
        transport=httpx.MockTransport(leaking_transport),
    )
    assert outcomes_err[0]["status"] == "failed"
    logs_blob = json.dumps(store.list_deliveries("tenant-redir", subscription_id=sub["id"]))
    for forbidden in (probe_sk, secret, probe_gh, "secret_query_tok"):
        assert forbidden not in logs_blob

    # 3. Runtime API client refuses 302 redirects and scrubs error payloads
    zap = ac.ZapierConnectorRuntime(
        "tenant-redir",
        base_url=BASE_URL,
        api_key=probe_rt_key,
        store=store,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        ),
    )
    with pytest.raises(ac.ConnectorTargetError) as exc_redir:
        zap.create_job(topic="No redirects")
    assert exc_redir.value.status_code == 422
    assert probe_rt_key not in str(exc_redir.value)

    zap_err = ac.ZapierConnectorRuntime(
        "tenant-redir",
        base_url=BASE_URL,
        api_key=probe_rt_key,
        store=store,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                502,
                text=f"upstream failed: Bearer {probe_rt_key} {secret} {probe_sk}",
            )
        ),
    )
    with pytest.raises(ac.AutomationConnectorError) as exc_502:
        zap_err.create_job(topic="Upstream error scrubbing")
    msg = str(exc_502.value)
    assert probe_rt_key not in msg
    assert secret not in msg
    assert probe_sk not in msg

    # 4. DNS rebinding between subscribe (public) and dispatch (private 10.0.0.9) is blocked at send time
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda _h, p, **_k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.9", p))],
    )
    rebind_calls: list[httpx.Request] = []
    outcomes_rebind = store.dispatch_job_event(
        "tenant-redir",
        event="job.succeeded",
        job_payload={"id": "job-r3", "status": "succeeded"},
        now_ts=1_760_010_020,
        transport=httpx.MockTransport(lambda req: rebind_calls.append(req) or httpx.Response(200)),
    )
    assert rebind_calls == []
    assert outcomes_rebind[0]["status"] == "failed"
    assert outcomes_rebind[0]["error"] == "host is not public"
    assert "10.0.0.9" not in json.dumps(outcomes_rebind)


# ---------------------------------------------------------------------------
# 5. Strict 404 tenant isolation & input validation
# ---------------------------------------------------------------------------


def test_strict_404_tenant_isolation_across_secrets_subscriptions_deliveries_and_replays(
    tmp_path: Path,
    public_dns: list[tuple[str, int]],
) -> None:
    store = ac.AutomationSubscriptionStore(tmp_path / "isolation.sqlite3")
    secret_a = store.rotate_signing_secret("tenant-a")
    store.rotate_signing_secret("tenant-b")

    sub_a = store.subscribe(
        "tenant-a",
        connector="zapier",
        target_url="https://hooks.zapier.com/hooks/catch/111/tenant-a-private",
        events=["job.succeeded"],
    )
    store.dispatch_job_event(
        "tenant-a",
        event="job.succeeded",
        job_payload={"id": "job-a1", "status": "succeeded"},
        delivery_id="deliv-tenant-a-1",
        now_ts=1_760_020_000,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert store.claim_inbound_delivery(
        "tenant-a",
        connector="zapier",
        delivery_id="deliv-tenant-a-1",
        event="job.succeeded",
    )

    # Unknown tenant secret lookup -> 404 (never 403)
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_sec:
        store.get_signing_secret("tenant-unknown")
    assert exc_sec.value.status_code == 404

    # Cross-tenant subscription lookup -> 404 and never leaks tenant-a URL
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_get:
        store.get_subscription("tenant-b", sub_a["id"])
    assert exc_get.value.status_code == 404
    assert "tenant-a-private" not in str(exc_get.value)

    # Cross-tenant delivery-log lookup -> 404
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_deliv:
        store.list_deliveries("tenant-b", subscription_id=sub_a["id"])
    assert exc_deliv.value.status_code == 404
    assert store.list_deliveries("tenant-b") == []

    # Cross-tenant replay / processed-delivery lookup -> 404
    assert (
        store.get_processed_delivery(
            "tenant-a",
            connector="zapier",
            delivery_id="deliv-tenant-a-1",
        )["delivery_id"]
        == "deliv-tenant-a-1"
    )
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_rep:
        store.get_processed_delivery("tenant-b", connector="zapier", delivery_id="deliv-tenant-a-1")
    assert exc_rep.value.status_code == 404

    # Cross-tenant unsubscribe -> 404 and leaves tenant-a subscription intact
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_unsub:
        store.unsubscribe("tenant-b", sub_a["id"])
    assert exc_unsub.value.status_code == 404
    assert store.get_subscription("tenant-a", sub_a["id"])["id"] == sub_a["id"]
    assert secret_a == store.get_signing_secret("tenant-a")

    # Unknown subscription unsubscribe -> 404
    with pytest.raises(ac.AutomationConnectorNotFoundError) as exc_missing:
        store.unsubscribe("tenant-a", "sub-does-not-exist")
    assert exc_missing.value.status_code == 404

    # Invalid tenant_id inputs -> 422
    for bad_tenant in ("", "   ", "../etc/passwd", "tenant/a", "tenant\\a", "tenant\x00a", "tenant\na"):
        with pytest.raises(ac.AutomationConnectorError) as exc_tid:
            store.list_subscriptions(bad_tenant)
        assert exc_tid.value.status_code == 422

    # Invalid connector / events -> 422
    with pytest.raises(ac.AutomationConnectorError) as exc_conn:
        store.subscribe(
            "tenant-a",
            connector="ifttt",
            target_url="https://hooks.example.com/a",
            events=["job.succeeded"],
        )
    assert exc_conn.value.status_code == 422

    for bad_events in ([], ["job.unknown"]):
        with pytest.raises(ac.AutomationConnectorError) as exc_ev:
            store.subscribe("tenant-a", connector="zapier", target_url="https://hooks.example.com/a", events=bad_events)
        assert exc_ev.value.status_code == 422


def test_wal_persistence_secret_rotation_header_mismatch_and_ipv6_pinning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ipv6_public = "2606:2800:220:1:248:1893:25c8:1946"
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda _h, p, **_k: [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ipv6_public, p, 0, 0))],
    )

    db_file = tmp_path / "wal_persist.sqlite3"
    store1 = ac.AutomationSubscriptionStore(db_file)
    old_secret = store1.rotate_signing_secret("tenant-v6")
    sub = store1.subscribe(
        "tenant-v6",
        connector="n8n",
        target_url="https://v6.hooks.example.com:8443/in",
        events=["job.failed"],
    )

    # Rotate secret: subsequent dispatches sign with new secret, old secret fails verification
    new_secret = store1.rotate_signing_secret("tenant-v6")
    assert new_secret != old_secret

    seen_reqs: list[httpx.Request] = []

    def v6_receiver(req: httpx.Request) -> httpx.Response:
        seen_reqs.append(req)
        assert req.url.host == ipv6_public
        assert req.url.port == 8443
        assert req.headers["host"] == "v6.hooks.example.com:8443"
        assert req.extensions["sni_hostname"] == "v6.hooks.example.com"
        return httpx.Response(204)

    ts = 1_760_050_000
    outcomes = store1.dispatch_job_event(
        "tenant-v6",
        event="job.failed",
        job_payload={"id": "job-v6-1", "status": "failed", "error": "tts timeout"},
        delivery_id="deliv-v6-001",
        now_ts=ts,
        transport=httpx.MockTransport(v6_receiver),
    )
    assert len(outcomes) == 1 and outcomes[0]["status"] == "delivered"

    # Old secret must reject signature -> 401
    with pytest.raises(ac.WebhookSignatureError):
        ac.verify_webhook_signature(
            old_secret,
            seen_reqs[0].headers["x-vs-signature"],
            seen_reqs[0].content,
            now_ts=ts,
        )

    # Reopen SQLite WAL store in a fresh instance and confirm subscription + dedupe persist
    store2 = ac.AutomationSubscriptionStore(db_file)
    assert store2.get_subscription("tenant-v6", sub["id"])["id"] == sub["id"]

    n8n_rt = ac.N8nConnectorRuntime(
        "tenant-v6",
        base_url=BASE_URL,
        api_key="vs_v6_test_api_key_0001",
        store=store2,
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={"id": "job-v6-1", "status": "failed", "files": []},
            )
        ),
    )
    assert n8n_rt.execute_operation("job:get", {"jobId": "job-v6-1"})["id"] == "job-v6-1"
    assert n8n_rt.execute_operation("job:listFiles", {"jobId": "job-v6-1"})["files"] == []
    with pytest.raises(ac.AutomationConnectorError) as exc_op:
        n8n_rt.execute_operation("job:delete", {"jobId": "job-v6-1"})
    assert exc_op.value.status_code == 422

    # Header-vs-body delivery ID mismatch -> 401
    tampered_headers = dict(seen_reqs[0].headers)
    tampered_headers["x-vs-delivery"] = "deliv-other-999"
    with pytest.raises(ac.WebhookSignatureError) as exc_mismatch:
        n8n_rt.handle_webhook(seen_reqs[0].content, tampered_headers, now_ts=ts)
    assert exc_mismatch.value.status_code == 401

    # Valid ingest in store2, then reopen store3 and confirm dedupe survives restart
    items = n8n_rt.handle_webhook(seen_reqs[0].content, dict(seen_reqs[0].headers), now_ts=ts)
    assert len(items) == 1
    store3 = ac.AutomationSubscriptionStore(db_file)
    n8n_rt_restarted = ac.N8nConnectorRuntime(
        "tenant-v6",
        base_url=BASE_URL,
        api_key="vs_v6_test_api_key_0001",
        store=store3,
    )
    assert n8n_rt_restarted.handle_webhook(seen_reqs[0].content, dict(seen_reqs[0].headers), now_ts=ts) == []


def test_unresolvable_dns_refused_on_subscribe_dispatch_and_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda _h, p, **_k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (PUBLIC_IP, p))],
    )
    store = ac.AutomationSubscriptionStore(tmp_path / "dns_fail.sqlite3")
    store.rotate_signing_secret("tenant-dns")
    store.subscribe(
        "tenant-dns",
        connector="zapier",
        target_url="https://hooks.zapier.com/hooks/catch/77/ok",
        events=["job.succeeded"],
    )

    def fail_resolve(*_args: Any, **_kwargs: Any) -> Any:
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(netguard, "_resolve", fail_resolve)

    with pytest.raises(ac.ConnectorTargetError) as exc_sub:
        store.subscribe(
            "tenant-dns",
            connector="make",
            target_url="https://dead.example.invalid/hook",
            events=["job.succeeded"],
        )
    assert exc_sub.value.status_code == 422

    outcomes = store.dispatch_job_event(
        "tenant-dns",
        event="job.succeeded",
        job_payload={"id": "job-dns-1", "status": "succeeded"},
        now_ts=1_760_060_000,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert outcomes[0]["status"] == "failed"
    assert outcomes[0]["error"] == "host cannot be resolved"

    rt = ac.MakeConnectorRuntime(
        "tenant-dns",
        base_url=BASE_URL,
        api_key="vs_dns_test_key_1234",
        store=store,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[])),
    )
    with pytest.raises(ac.ConnectorTargetError) as exc_rt:
        rt.rpc_list_templates()
    assert exc_rt.value.status_code == 422
