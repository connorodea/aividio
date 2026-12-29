"""Tests for structured container log shipping, Grafana v39 dashboards, and Alertmanager drills."""

from __future__ import annotations

import ast
import gzip
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio.log_shipping import (
    LogCursorNotFoundError,
    LogShippingError,
    LogShippingStore,
    LokiHttpSink,
    S3LogArchiveSink,
    build_production_dashboards,
    extract_rules_yml_metrics,
    parse_and_scrub_jsonl_chunk,
    replay_dead_letters,
    run_alertmanager_drill,
    scrub_log_record,
    ship_log_file,
    validate_grafana_dashboard,
    verify_alert_drill_receipt,
)
from video_studio.objectstore import S3ObjectStore

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_YML = REPO_ROOT / "deploy" / "server" / "monitoring" / "rules.yml"


class FakeS3BotoClient:
    """In-memory boto3 S3 client double exercising S3ObjectStore.put_file and exists."""

    def __init__(self, *, hide_exists: bool = False) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, Any]]] = {}
        self.hide_exists = hide_exists

    def upload_file(
        self,
        filename: str,
        bucket: str,
        key: str,
        ExtraArgs: dict[str, Any] | None = None,  # noqa: N803
    ) -> None:
        self.objects[(bucket, key)] = (Path(filename).read_bytes(), dict(ExtraArgs or {}))

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if self.hide_exists or (Bucket, Key) not in self.objects:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        payload, meta = self.objects[(Bucket, Key)]
        return {"ContentLength": len(payload), "Metadata": meta}


def test_docker_json_configure_logging_malformed_and_secret_scrubbing() -> None:
    api_secret = "vs_" + "live_9f8e7d6c5b4a3210fedcba"
    bearer_tok = "eyJhbGciOiJIUzI1NiJ9.supersecretpayload.sig123"
    dsn_raw = "postgresql://studio_admin:Sup3rS3cretPw!@db.internal:5432/videostudio"
    redis_raw = "redis://:R3disPassw0rd99@redis.internal:6379/0"
    media_url = (
        "https://studio.example.com/v1/media/signed_media_tok_998877"
        "?token=q_tok_123&X-Amz-Signature=deadbeefcafe&safe=ok"
    )

    docker_structured = json.dumps(
        {
            "log": json.dumps(
                {
                    "ts": "2026-11-11T12:00:00Z",
                    "level": "INFO",
                    "logger": "video_studio.api",
                    "message": f"auth Bearer {bearer_tok} key={api_secret} dsn={dsn_raw} url={media_url}",
                    "headers": {
                        "Authorization": f"Bearer {bearer_tok}",
                        "Cookie": "session_id=xyz987",
                        "Set-Cookie": "sid=abc123; HttpOnly",
                        "X-Request-ID": "req-42",
                    },
                    "nested": {
                        "password": "plain-password",
                        "api_key": api_secret,
                        "refresh_token": "rt_secret_555",
                        "dsn": redis_raw,
                    },
                }
            )
            + "\n",
            "stream": "stdout",
            "time": "2026-11-11T12:00:00.123456789Z",
        }
    )
    docker_plain = json.dumps(
        {
            "log": f"worker connected to {redis_raw} with Token raw_tok_777\n",
            "stream": "stderr",
            "time": "2026-11-11T12:00:01.000000000Z",
        }
    )
    direct_jsonl = json.dumps(
        {
            "ts": "2026-11-11T12:00:02Z",
            "level": "WARNING",
            "logger": "video_studio.worker",
            "message": "callback https://api.example.com/hook?api_key=my_key_1&sig=hmac999&mode=fast",
            "secret": "top-secret-value",
        }
    )
    malformed_line = f"PANIC raw crash dump key={api_secret} postgres://u:leakpass@host/db"

    raw_chunk = ("\n".join([docker_structured, docker_plain, direct_jsonl, malformed_line]) + "\n").encode("utf-8")
    parsed = parse_and_scrub_jsonl_chunk(raw_chunk, service="api")

    assert parsed.consumed_bytes == len(raw_chunk)
    assert parsed.remainder_bytes == b""
    assert len(parsed.records) == 4
    assert parsed.last_line_sha256 is not None

    serialized = parsed.scrubbed_jsonl.decode("utf-8")
    for leaked in (
        api_secret,
        bearer_tok,
        "Sup3rS3cretPw!",
        "R3disPassw0rd99",
        "signed_media_tok_998877",
        "q_tok_123",
        "deadbeefcafe",
        "xyz987",
        "abc123",
        "plain-password",
        "rt_secret_555",
        "raw_tok_777",
        "my_key_1",
        "hmac999",
        "top-secret-value",
        "leakpass",
    ):
        assert leaked not in serialized

    rec0 = parsed.records[0]
    assert rec0["logger"] == "video_studio.api"
    assert rec0["stream"] == "stdout"
    assert rec0["service"] == "api"
    headers0 = rec0["headers"]
    assert isinstance(headers0, dict)
    assert headers0["Authorization"] == "[REDACTED]"
    assert headers0["Cookie"] == "[REDACTED]"
    assert headers0["Set-Cookie"] == "[REDACTED]"
    assert headers0["X-Request-ID"] == "req-42"
    assert "/v1/media/[REDACTED]" in str(rec0["message"])
    assert "safe=ok" in str(rec0["message"])

    rec3 = parsed.records[3]
    assert rec3["malformed"] is True
    assert "[REDACTED]" in str(rec3["message"])

    caller_dict = {"token": "keep_caller_untouched"}
    scrubbed_copy = scrub_log_record(caller_dict)
    assert caller_dict["token"] == "keep_caller_untouched"
    assert isinstance(scrubbed_copy, dict)
    assert scrubbed_copy["token"] == "[REDACTED]"


def test_rotation_inode_drain_partial_trailing_line_and_symlink_guard(tmp_path: Path) -> None:
    store = LogShippingStore(tmp_path / "shipper.sqlite3")
    boto_client = FakeS3BotoClient()
    s3_store = S3ObjectStore(bucket="ff-logs", client=boto_client)  # type: ignore[arg-type]
    fixed_now = datetime(2026, 11, 11, 14, 30, 0, tzinfo=UTC)
    s3_sink = S3LogArchiveSink(s3_store, clock=lambda: fixed_now)

    log_path = tmp_path / "container.log"
    line1 = json.dumps({"log": "line-1\n", "stream": "stdout", "time": "2026-11-11T14:00:01Z"}) + "\n"
    line2 = json.dumps({"log": "line-2\n", "stream": "stdout", "time": "2026-11-11T14:00:02Z"}) + "\n"
    partial_line3_head = '{"log":"line-3-after-partial-'

    log_path.write_text(line1 + line2 + partial_line3_head, encoding="utf-8")

    res1 = ship_log_file(log_path, service="worker", store=store, s3_sink=s3_sink, scope_id="tenant-a")
    assert res1.total_shipped_lines == 2
    assert res1.held_back_bytes == len(partial_line3_head.encode("utf-8"))
    assert res1.cursor is not None
    expected_offset_after_first = len((line1 + line2).encode("utf-8"))
    assert res1.cursor.byte_offset == expected_offset_after_first
    first_inode = res1.cursor.inode

    # Complete line 3 AND append line 4 right before Docker rotates container.log -> container.log.1
    partial_line3_tail = 'complete\\n","stream":"stdout","time":"2026-11-11T14:00:03Z"}\n'
    line4_before_rotate = (
        json.dumps({"log": "line-4-rotated-tail\n", "stream": "stdout", "time": "2026-11-11T14:00:04Z"}) + "\n"
    )
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(partial_line3_tail + line4_before_rotate)

    rotated_path = tmp_path / "container.log.1"
    log_path.rename(rotated_path)

    # Docker creates a brand-new container.log (new inode) with line 5 + incomplete line 6
    line5_new_inode = (
        json.dumps({"log": "line-5-new-file\n", "stream": "stdout", "time": "2026-11-11T14:00:05Z"}) + "\n"
    )
    partial_line6 = '{"log":"line-6-incomplete'
    log_path.write_text(line5_new_inode + partial_line6, encoding="utf-8")
    assert log_path.stat().st_ino != first_inode

    res2 = ship_log_file(log_path, service="worker", store=store, s3_sink=s3_sink, scope_id="tenant-a")
    assert res2.rotated_drained_lines == 2
    assert res2.active_shipped_lines == 1
    assert res2.total_shipped_lines == 3
    assert res2.held_back_bytes == len(partial_line6.encode("utf-8"))
    assert res2.cursor is not None
    assert res2.cursor.inode == log_path.stat().st_ino
    assert res2.cursor.byte_offset == len(line5_new_inode.encode("utf-8"))

    # Verify all 5 complete lines arrived in S3 in exact order with zero loss
    all_messages: list[str] = []
    for (_bucket, key), (gz_payload, extra) in sorted(boto_client.objects.items()):
        assert key.startswith("logs/worker/2026/11/11/")
        assert key.endswith(".jsonl.gz")
        assert extra["ContentType"] == "application/gzip"
        decompressed = gzip.decompress(gz_payload).decode("utf-8")
        for row in decompressed.strip().splitlines():
            all_messages.append(json.loads(row)["message"])

    assert all_messages == [
        "line-1",
        "line-2",
        "line-3-after-partial-complete",
        "line-4-rotated-tail",
        "line-5-new-file",
    ]

    # Symlinked log file must be rejected with 422 LogShippingError
    symlink_log = tmp_path / "symlink.log"
    symlink_log.symlink_to(log_path)
    with pytest.raises(LogShippingError) as exc_info:
        ship_log_file(symlink_log, service="worker", store=store, s3_sink=s3_sink, scope_id="tenant-a")
    assert exc_info.value.status_code == 422


def test_s3_archive_sink_verifies_exists_before_committing_cursor(tmp_path: Path) -> None:
    store = LogShippingStore(tmp_path / "s3_verify.sqlite3")
    broken_boto = FakeS3BotoClient(hide_exists=True)
    broken_s3_store = S3ObjectStore(bucket="ff-logs", client=broken_boto)  # type: ignore[arg-type]
    broken_sink = S3LogArchiveSink(broken_s3_store)

    log_path = tmp_path / "api.log"
    log_path.write_text('{"message":"secret vs_abcdefghijklmnopqrstuvwxyz1234"}\n', encoding="utf-8")

    with pytest.raises(LogShippingError) as exc_info:
        ship_log_file(log_path, service="api", store=store, s3_sink=broken_sink, scope_id="prod")
    assert exc_info.value.status_code == 502
    assert store.find_cursor(scope_id="prod", service="api", file_path=str(log_path)) is None


def test_loki_ssrf_guard_dlq_capture_and_replay_recovery(tmp_path: Path) -> None:
    for bad_url in (
        "http://1.1.1.1/loki/api/v1/push",
        "https://127.0.0.1/loki/api/v1/push",
        "https://169.254.169.254/loki/api/v1/push",
        "https://user:pass@1.1.1.1/loki/api/v1/push",
    ):
        with pytest.raises(LogShippingError) as exc_info:
            LokiHttpSink(bad_url)
        assert exc_info.value.status_code == 422

    store = LogShippingStore(tmp_path / "loki.sqlite3")
    log_path = tmp_path / "api-container.log"
    log_path.write_text(
        '{"ts":"2026-11-11T15:00:00Z","level":"ERROR","message":"Bearer secret_tok_999 failed"}\n'
        '{"ts":"2026-11-11T15:00:01Z","level":"INFO","message":"retry scheduled"}\n',
        encoding="utf-8",
    )

    received_payloads: list[dict[str, Any]] = []
    should_fail = True

    def loki_handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(503, text="ingester unavailable")
        body = json.loads(request.content.decode("utf-8"))
        received_payloads.append(body)
        return httpx.Response(204)

    transport = httpx.MockTransport(loki_handler)
    loki_sink = LokiHttpSink(
        "https://1.1.1.1/loki/api/v1/push",
        bearer_token="loki-ingest-token",
        tenant_id="org-main",
        transport=transport,
    )

    # First attempt hits 503 -> captured in DLQ, cursor NOT advanced
    failed_res = ship_log_file(log_path, service="api", store=store, loki_sink=loki_sink, scope_id="prod")
    assert failed_res.total_shipped_lines == 0
    assert len(failed_res.dead_letter_batch_ids) == 1
    assert store.find_cursor(scope_id="prod", service="api", file_path=str(log_path)) is None

    pending = store.list_dead_letters(scope_id="prod", status="pending")
    assert len(pending) == 1
    assert "secret_tok_999" not in pending[0].records_json

    # Recover Loki -> replay dead letters succeeds with 204
    should_fail = False
    replay_res = replay_dead_letters(store, loki_sink=loki_sink, scope_id="prod")
    assert replay_res.attempted_batches == 1
    assert replay_res.replayed_batches == 1
    assert replay_res.remaining_pending_batches == 0
    assert replay_res.replayed_lines == 2
    assert len(received_payloads) == 1
    values = received_payloads[0]["streams"][0]["values"]
    assert len(values) == 2
    assert "secret_tok_999" not in values[0][1]
    assert "[REDACTED]" in values[0][1]

    # Subsequent tail advances cursor cleanly once Loki returns 204
    ok_res = ship_log_file(log_path, service="api", store=store, loki_sink=loki_sink, scope_id="prod")
    assert ok_res.total_shipped_lines == 2
    assert ok_res.cursor is not None
    assert ok_res.cursor.byte_offset == log_path.stat().st_size


def test_grafana_v39_dashboards_cover_all_rules_yml_and_reject_bad_layouts(tmp_path: Path) -> None:
    rules_metrics = extract_rules_yml_metrics(RULES_YML)
    expected_rules_metrics = {
        "node_filesystem_avail_bytes",
        "node_filesystem_size_bytes",
        "node_memory_MemAvailable_bytes",
        "node_memory_MemTotal_bytes",
        "node_cpu_seconds_total",
        "vs_container_running",
        "vs_container_healthy",
        "vs_container_restart_count",
        "node_textfile_mtime_seconds",
        "probe_success",
        "probe_ssl_earliest_cert_expiry",
        "up",
        "vs_backup_last_success_timestamp_seconds",
        "vs_reboot_required",
    }
    assert rules_metrics == expected_rules_metrics

    dashboards = build_production_dashboards()
    assert set(dashboards.keys()) == {"api-golden-signals", "worker-and-queue", "host-and-storage"}
    for uid, dash in dashboards.items():
        assert dash["uid"] == uid
        assert dash["schemaVersion"] == 39

    report = validate_grafana_dashboard(dashboards, rules_yml_path=RULES_YML)
    assert report.valid is True, report.errors
    assert report.missing_rules_metrics == []
    for obs_metric in (
        "http_requests_total",
        "http_request_duration_seconds_bucket",
        "jobs_finished_total",
        "render_duration_seconds_bucket",
        "worker_loop_last_run_timestamp_seconds",
    ):
        assert obs_metric in report.referenced_metrics

    # Negative check 1: 2D panel bounding-box overlap detection
    overlapping = json.loads(json.dumps(dashboards["api-golden-signals"]))
    overlapping["panels"][1]["gridPos"] = {"x": 6, "y": 4, "w": 12, "h": 8}
    overlap_report = validate_grafana_dashboard(overlapping)
    assert overlap_report.valid is False
    assert any("overlap" in err.lower() for err in overlap_report.errors)

    # Negative check 2: unbalanced PromQL delimiter detection
    bad_promql = json.loads(json.dumps(dashboards["worker-and-queue"]))
    bad_promql["panels"][0]["targets"][0]["expr"] = "sum by (status) (rate(jobs_finished_total[5m])"
    promql_report = validate_grafana_dashboard(bad_promql)
    assert promql_report.valid is False
    assert any("delimiter" in err.lower() or "unbalanced" in err.lower() for err in promql_report.errors)

    # Negative check 3: missing rules.yml metric coverage detection
    partial_collection = {"api-golden-signals": dashboards["api-golden-signals"]}
    missing_report = validate_grafana_dashboard(partial_collection, rules_yml_path=RULES_YML)
    assert missing_report.valid is False
    assert "vs_backup_last_success_timestamp_seconds" in missing_report.missing_rules_metrics

    with pytest.raises(LogShippingError) as exc_info:
        validate_grafana_dashboard(partial_collection, rules_yml_path=RULES_YML, raise_on_error=True)
    assert exc_info.value.status_code == 422


def test_alertmanager_drill_store_scope_isolation_and_ast_guards(tmp_path: Path) -> None:
    for blocked in (
        "http://1.1.1.1/api/v2/alerts",
        "https://127.0.0.1:9093",
        "https://169.254.169.254",
    ):
        with pytest.raises(LogShippingError) as exc_info:
            run_alertmanager_drill(blocked, signing_secret="drill-hmac-key")
        assert exc_info.value.status_code == 422

    post_calls: list[list[dict[str, Any]]] = []
    active_alerts: dict[str, dict[str, Any]] = {}

    def alertmanager_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v2/alerts":
            payload = json.loads(request.content.decode("utf-8"))
            post_calls.append(payload)
            for item in payload:
                drill_id = item["labels"]["drill_id"]
                if "endsAt" in item:
                    active_alerts.pop(drill_id, None)
                else:
                    active_alerts[drill_id] = item
            return httpx.Response(200, json={"status": "success"})
        if request.method == "GET" and request.url.path == "/api/v2/alerts":
            return httpx.Response(
                200,
                json=[
                    {
                        "labels": alert["labels"],
                        "receivers": [{"name": "ops-webhook"}],
                        "status": {"state": "active"},
                    }
                    for alert in active_alerts.values()
                ],
            )
        return httpx.Response(404)

    store = LogShippingStore(tmp_path / "drills.sqlite3")
    signing_key = "prod-drill-signing-material-2026"
    receipt = run_alertmanager_drill(
        "https://1.1.1.1",
        signing_secret=signing_key,
        store=store,
        scope_id="scope-alpha",
        alert_name="SyntheticOnCallDrill",
        receiver="ops-webhook",
        transport=httpx.MockTransport(alertmanager_handler),
    )
    assert receipt.active_verified is True
    assert receipt.fired_status_code == 200
    assert receipt.resolved_status_code == 200
    assert len(post_calls) == 2
    assert "endsAt" not in post_calls[0][0]
    assert "endsAt" in post_calls[1][0]
    assert active_alerts == {}
    assert verify_alert_drill_receipt(receipt, signing_secret=signing_key) is True
    assert verify_alert_drill_receipt(receipt, signing_secret="wrong-key") is False

    tampered = receipt.model_copy(update={"active_verified": False})
    assert verify_alert_drill_receipt(tampered, signing_secret=signing_key) is False

    # Strict 404 cross-scope isolation across cursors, receipts, DLQ, and drills
    loaded = store.get_alert_drill(receipt.drill_id, scope_id="scope-alpha")
    assert loaded.drill_id == receipt.drill_id
    with pytest.raises(LogCursorNotFoundError) as not_found_drill:
        store.get_alert_drill(receipt.drill_id, scope_id="scope-beta")
    assert not_found_drill.value.status_code == 404

    cursor = store.upsert_cursor(
        scope_id="scope-alpha",
        service="api",
        file_path="/var/log/containers/api.log",
        dev=1,
        inode=999,
        byte_offset=512,
        last_line_sha256="a" * 64,
    )
    assert store.get_cursor(cursor.cursor_id, scope_id="scope-alpha").byte_offset == 512
    with pytest.raises(LogCursorNotFoundError) as not_found_cursor:
        store.get_cursor(cursor.cursor_id, scope_id="scope-beta")
    assert not_found_cursor.value.status_code == 404
    with pytest.raises(LogCursorNotFoundError):
        store.delete_cursor(cursor.cursor_id, scope_id="scope-beta")
    with pytest.raises(LogCursorNotFoundError):
        store.get_cursor("missing-cursor-id", scope_id="scope-alpha")

    # AST & token hygiene guard on src/video_studio/log_shipping.py and tests/test_log_shipping.py
    module_path = REPO_ROOT / "src" / "video_studio" / "log_shipping.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned_roots = {"cv2", "opencv", "scenedetect", "yaml"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
                assert alias.name != "video_studio.db"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            assert node.module != "video_studio.db"

    env_prefix = "".join(("V", "S", "_"))
    assert env_prefix not in source
    assert env_prefix not in Path(__file__).read_text(encoding="utf-8")
