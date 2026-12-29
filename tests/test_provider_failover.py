"""Tests for provider circuit breakers, multi-provider failover wrappers, and microdollar spend guards."""

from __future__ import annotations

import ast
import sys
import wave
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from video_studio.provider_failover import (
    CircuitBreakerPolicy,
    FailoverMediaProvider,
    FailoverScriptProvider,
    FailoverTTSProvider,
    ProviderCandidate,
    ProviderCircuitBreaker,
    ProviderCircuitOpenError,
    ProviderFailoverError,
    ProviderHealthNotFoundError,
    ProviderHealthStore,
    SpendGuardPolicy,
    TenantSpendCapExceededError,
    TenantSpendGuard,
    classify_provider_failure,
)
from video_studio.providers.base import (
    MediaProvider,
    MediaResult,
    ProviderError,
    Script,
    ScriptProvider,
    TTSProvider,
)
from video_studio.timeline import Provenance

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_status_error(
    status_code: int,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.provider.example/v1/generate")
    resp = httpx.Response(status_code, headers=headers or {}, request=req)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)


def _write_valid_pcm_wav(path: Path, *, samples: int = 800) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x10\x00" * samples)


def test_circuit_breaker_closed_open_half_open_lifecycle_and_rate_trip() -> None:
    now = 1000.0

    def clock() -> float:
        return now

    policy = CircuitBreakerPolicy(
        window_seconds=60.0,
        failure_threshold=3,
        min_samples=10,
        failure_rate_threshold=0.5,
        recovery_timeout_seconds=30.0,
        half_open_max_calls=1,
        half_open_success_threshold=2,
    )
    breaker = ProviderCircuitBreaker("openai-primary", policy=policy, clock_fn=clock)
    assert breaker.state == "closed"

    # 3 consecutive trip-eligible failures -> open
    for _ in range(3):
        breaker.before_call()
        breaker.record_failure(trips_circuit=True)
    assert breaker.state == "open"

    # While open, rejects immediately in O(1) with 0 provider invocations
    primary_invocations = 0
    now = 1012.0
    with pytest.raises(ProviderCircuitOpenError) as open_exc:
        breaker.before_call()
        primary_invocations += 1  # pragma: no cover
    assert primary_invocations == 0
    assert open_exc.value.status_code == 503
    assert open_exc.value.retry_after_seconds == pytest.approx(18.0)

    # Advance past recovery_timeout_seconds -> half_open
    now = 1030.5
    assert breaker.state == "half_open"
    breaker.before_call()

    # Second concurrent half_open probe while first is in flight is rejected
    with pytest.raises(ProviderCircuitOpenError):
        breaker.before_call()

    # Failed half_open probe immediately re-opens the circuit
    breaker.record_failure(trips_circuit=True)
    assert breaker.state == "open"

    # Advance again -> half_open -> 2 consecutive successes -> closed
    now = 1065.0
    assert breaker.state == "half_open"
    breaker.before_call()
    breaker.record_success()
    assert breaker.state == "half_open"

    breaker.before_call()
    breaker.record_success()
    assert breaker.state == "closed"

    # Rate-based trip test: min_samples=4, failure_rate_threshold=0.5, failure_threshold=10
    rate_breaker = ProviderCircuitBreaker(
        "tts-rate",
        policy=CircuitBreakerPolicy(
            window_seconds=60.0,
            failure_threshold=10,
            min_samples=4,
            failure_rate_threshold=0.5,
            recovery_timeout_seconds=20.0,
        ),
        clock_fn=clock,
    )
    for ok in (True, False, True, False):
        rate_breaker.before_call()
        if ok:
            rate_breaker.record_success()
        else:
            rate_breaker.record_failure(trips_circuit=True)
    assert rate_breaker.state == "open"


def test_retry_after_parsing_instant_401_402_failover_and_400_fast_fail() -> None:
    # 1. Numeric Retry-After seconds
    cls_sec = classify_provider_failure(
        _http_status_error(429, headers={"Retry-After": "4.5"}),
        now_epoch=2000.0,
        max_backoff_seconds=10.0,
    )
    assert cls_sec.retryable is True
    assert cls_sec.trips_circuit is True
    assert cls_sec.failover_eligible is True
    assert cls_sec.retry_after_seconds == pytest.approx(4.5)

    # 2. RFC 7231 HTTP-date Retry-After clamped cleanly
    base_dt = datetime(2026, 11, 11, 15, 0, 0, tzinfo=UTC)
    target_dt = datetime(2026, 11, 11, 15, 0, 7, tzinfo=UTC)
    cls_date = classify_provider_failure(
        _http_status_error(429, headers={"Retry-After": format_datetime(target_dt, usegmt=True)}),
        now_epoch=base_dt.timestamp(),
        max_backoff_seconds=30.0,
    )
    assert cls_date.retryable is True
    assert cls_date.retry_after_seconds == pytest.approx(7.0)

    # 3. 401/402 -> zero retries on primary, instant failover to secondary
    calls: list[str] = []

    class QuotaExhaustedScript:
        name = "paid-llm-primary"

        def generate(self, topic: str, style: str | None = None) -> Script:
            calls.append("primary")
            raise _http_status_error(402)

    class BackupScript:
        name = "backup-llm-secondary"

        def generate(self, topic: str, style: str | None = None) -> Script:
            calls.append("secondary")
            return Script(title=f"Backup: {topic}", sentences=["Scene one.", "Scene two."])

    sleeps: list[float] = []
    chain_402 = FailoverScriptProvider(
        [
            ProviderCandidate(QuotaExhaustedScript(), estimated_cost_micros=5_000, max_retries=3),
            ProviderCandidate(BackupScript(), estimated_cost_micros=2_000, max_retries=1),
        ],
        sleep_fn=lambda d: sleeps.append(d),
    )
    script_out = chain_402.generate("solar power")
    assert script_out.title == "Backup: solar power"
    assert calls == ["primary", "secondary"]  # zero retries wasted on 402!
    assert sleeps == []
    assert chain_402.last_receipt is not None
    assert chain_402.last_receipt.selected_provider == "backup-llm-secondary"

    # 4. 400 / ProviderError(retryable=False) -> non-poisoning fast-fail (circuit stays closed, secondary NOT called)
    bad_calls: list[str] = []
    primary_breaker = ProviderCircuitBreaker(
        "strict-primary",
        policy=CircuitBreakerPolicy(failure_threshold=1),
    )

    class ClientErrorScript:
        name = "strict-primary"

        def generate(self, topic: str, style: str | None = None) -> Script:
            bad_calls.append("primary")
            raise ProviderError("invalid style parameter", retryable=False)

    class UnusedSecondaryScript:
        name = "unused-secondary"

        def generate(self, topic: str, style: str | None = None) -> Script:
            bad_calls.append("secondary")
            return Script(title="Unused", sentences=["Unused."])

    chain_400 = FailoverScriptProvider(
        [
            ProviderCandidate(ClientErrorScript(), max_retries=2, circuit_breaker=primary_breaker),
            ProviderCandidate(UnusedSecondaryScript(), max_retries=1),
        ],
        sleep_fn=lambda _d: None,
    )
    with pytest.raises(ProviderError):
        chain_400.generate("bad request")
    assert bad_calls == ["primary"]
    assert primary_breaker.state == "closed"


def test_protocol_conformance_and_partial_artifact_cleanup_for_tts_and_media(tmp_path: Path) -> None:
    # 1. FailoverTTSProvider: failing primary writes corrupted partial WAV + .tmp -> cleaned before secondary writes PCM
    class CorruptingPrimaryTTS:
        name = "eleven-primary"

        def synthesize(self, text: str, out_path: Path) -> Path:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"CORRUPT_HALF_MP3_HEADER")
            out_path.with_suffix(out_path.suffix + ".tmp").write_bytes(b"LEFTOVER_TMP")
            raise _http_status_error(503)

    class CleanSecondaryTTS:
        name = "deepgram-secondary"

        def synthesize(self, text: str, out_path: Path) -> Path:
            # Must observe a clean path with no leftover corrupt partial file from primary!
            assert not out_path.exists()
            assert not out_path.with_suffix(out_path.suffix + ".tmp").exists()
            _write_valid_pcm_wav(out_path)
            return out_path

    tts_wrapper: TTSProvider = FailoverTTSProvider(
        [
            ProviderCandidate(CorruptingPrimaryTTS(), estimated_cost_micros=4_000, max_retries=1),
            ProviderCandidate(CleanSecondaryTTS(), estimated_cost_micros=1_500, max_retries=1),
        ],
        sleep_fn=lambda _d: None,
    )
    wav_path = tmp_path / "narration" / "line_0.wav"
    returned_wav = tts_wrapper.synthesize("Hello world", wav_path)
    assert returned_wav == wav_path
    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == 800

    # 2. FailoverMediaProvider: pre-existing scene_0.png survives while partial scene_1.part is cleaned!
    out_dir = tmp_path / "scenes"
    out_dir.mkdir(parents=True, exist_ok=True)
    existing_scene_0 = out_dir / "scene_0.png"
    existing_scene_0.write_bytes(b"\x89PNG\r\n\x1a\nSCENE_ZERO_INTACT")

    class PartialFailingMedia:
        name = "pexels-primary"

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            (out_dir / f"scene_{index}.partial").write_bytes(b"TRUNCATED_DOWNLOAD")
            raise httpx.ReadTimeout("stream timed out")

    class ProceduralFallbackMedia:
        name = "procedural-fallback"

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
            assert (out_dir / "scene_0.png").read_bytes() == b"\x89PNG\r\n\x1a\nSCENE_ZERO_INTACT"
            assert not (out_dir / f"scene_{index}.partial").exists()
            dest = out_dir / f"scene_{index}.png"
            dest.write_bytes(b"\x89PNG\r\n\x1a\nPROCEDURAL_FRAME")
            return MediaResult(
                path=dest,
                kind="image",
                provenance=Provenance(source="procedural", license="generated"),
            )

    media_wrapper: MediaProvider = FailoverMediaProvider(
        [
            ProviderCandidate(PartialFailingMedia(), estimated_cost_micros=3_000, max_retries=1),
            ProviderCandidate(ProceduralFallbackMedia(), estimated_cost_micros=0, max_retries=0),
        ],
        sleep_fn=lambda _d: None,
    )
    media_res = media_wrapper.fetch("mountain sunrise", 1, out_dir, 1080, 1920)
    assert media_res.path == out_dir / "scene_1.png"
    assert existing_scene_0.read_bytes() == b"\x89PNG\r\n\x1a\nSCENE_ZERO_INTACT"
    assert not (out_dir / "scene_1.partial").exists()
    assert isinstance(media_wrapper, FailoverMediaProvider)
    assert media_wrapper.last_receipt is not None
    assert media_wrapper.last_receipt.degraded_to_fallback is True
    assert media_wrapper.last_receipt.charged_cost_micros == 0

    # Verify ScriptProvider protocol structural satisfaction
    script_wrapper: ScriptProvider = FailoverScriptProvider(
        [
            ProviderCandidate(
                type(
                    "DetScript",
                    (),
                    {
                        "name": "deterministic",
                        "generate": lambda self, topic, style=None: Script(title=topic, sentences=["One."]),
                    },
                )(),
                estimated_cost_micros=0,
            )
        ]
    )
    assert script_wrapper.generate("test").title == "test"


def test_integer_microdollar_spend_guard_cap_enforcement_and_free_fallback() -> None:
    now = 5000.0
    guard_degrade = TenantSpendGuard(
        policy=SpendGuardPolicy(
            hourly_limit_micros=10_000,
            daily_limit_micros=50_000,
            allow_free_fallback_on_cap=True,
        ),
        clock_fn=lambda: now,
    )

    with pytest.raises(ProviderFailoverError) as neg_err:
        guard_degrade.check_can_spend("tenant-1", -1)
    assert neg_err.value.status_code == 422

    paid_calls = 0
    free_calls = 0

    class PaidScript:
        name = "paid-writer"

        def generate(self, topic: str, style: str | None = None) -> Script:
            nonlocal paid_calls
            paid_calls += 1
            if topic == "fail-me":
                raise _http_status_error(503)
            return Script(title=f"Paid:{topic}", sentences=["Paid sentence."])

    class FreeScript:
        name = "deterministic-free"

        def generate(self, topic: str, style: str | None = None) -> Script:
            nonlocal free_calls
            free_calls += 1
            return Script(title=f"Free:{topic}", sentences=["Free sentence."])

    wrapper = FailoverScriptProvider(
        [
            ProviderCandidate(PaidScript(), estimated_cost_micros=6_000, max_retries=0),
            ProviderCandidate(FreeScript(), estimated_cost_micros=0, max_retries=0),
        ],
        spend_guard=guard_degrade,
        tenant_id="tenant-1",
        sleep_fn=lambda _d: None,
    )

    # Failing paid call must NOT charge tenant spend
    res_failover = wrapper.generate("fail-me")
    assert res_failover.title == "Free:fail-me"
    assert guard_degrade.rolling_spend_micros("tenant-1", window="1h") == 0

    # First succeeding paid call charges 6_000 micros (<= 10_000 hourly cap)
    res_paid = wrapper.generate("ok-1")
    assert res_paid.title == "Paid:ok-1"
    assert guard_degrade.rolling_spend_micros("tenant-1", window="1h") == 6_000

    # Next call (6_000 + 6_000 = 12_000 > 10_000) skips PaidScript and degrades seamlessly to 0-cost FreeScript!
    paid_before = paid_calls
    res_capped = wrapper.generate("ok-2")
    assert res_capped.title == "Free:ok-2"
    assert paid_calls == paid_before
    assert free_calls == 2
    assert wrapper.last_receipt is not None
    assert wrapper.last_receipt.degraded_to_fallback is True
    assert wrapper.last_receipt.charged_cost_micros == 0

    # Strict mode (allow_free_fallback_on_cap=False) raises 429 TenantSpendCapExceededError
    strict_guard = TenantSpendGuard(
        policy=SpendGuardPolicy(
            hourly_limit_micros=5_000,
            daily_limit_micros=20_000,
            allow_free_fallback_on_cap=False,
        ),
        clock_fn=lambda: now,
    )
    strict_wrapper = FailoverScriptProvider(
        [
            ProviderCandidate(PaidScript(), estimated_cost_micros=6_000, max_retries=0),
            ProviderCandidate(FreeScript(), estimated_cost_micros=0, max_retries=0),
        ],
        spend_guard=strict_guard,
        tenant_id="tenant-strict",
    )
    with pytest.raises(TenantSpendCapExceededError) as cap_exc:
        strict_wrapper.generate("blocked")
    assert cap_exc.value.status_code == 429


def test_provider_health_store_persistence_reload_scope_isolation_and_ast_guards(tmp_path: Path) -> None:
    db_path = tmp_path / "provider_health.sqlite3"
    now = 9000.0
    store1 = ProviderHealthStore(db_path)

    breaker1 = ProviderCircuitBreaker(
        "anthropic-writer",
        policy=CircuitBreakerPolicy(failure_threshold=2, recovery_timeout_seconds=45.0),
        clock_fn=lambda: now,
        store=store1,
        scope_id="scope-a",
    )
    breaker1.before_call()
    breaker1.record_failure(trips_circuit=True)
    breaker1.before_call()
    breaker1.record_failure(trips_circuit=True)
    assert breaker1.state == "open"

    guard1 = TenantSpendGuard(
        policy=SpendGuardPolicy(hourly_limit_micros=20_000, daily_limit_micros=100_000),
        clock_fn=lambda: now,
        store=store1,
        scope_id="scope-a",
    )
    guard1.record_spend("tenant-42", 8_500, provider_name="anthropic-writer", capability="script")

    wrapper = FailoverScriptProvider(
        [
            ProviderCandidate(
                type(
                    "LocalScript",
                    (),
                    {
                        "name": "local-script",
                        "generate": lambda self, topic, style=None: Script(title=topic, sentences=["S1."]),
                    },
                )(),
                estimated_cost_micros=0,
            )
        ],
        store=store1,
        scope_id="scope-a",
        tenant_id="tenant-42",
    )
    wrapper.generate("persisted-call")
    assert wrapper.last_receipt is not None
    call_id = wrapper.last_receipt.call_id

    # Reload from fresh store & instances -> open circuit and spend ledger restored!
    store2 = ProviderHealthStore(db_path)
    breaker_reloaded = ProviderCircuitBreaker(
        "anthropic-writer",
        policy=CircuitBreakerPolicy(failure_threshold=2, recovery_timeout_seconds=45.0),
        clock_fn=lambda: now + 5.0,
        store=store2,
        scope_id="scope-a",
    )
    assert breaker_reloaded.state == "open"

    guard_reloaded = TenantSpendGuard(
        policy=SpendGuardPolicy(hourly_limit_micros=20_000, daily_limit_micros=100_000),
        clock_fn=lambda: now + 5.0,
        store=store2,
        scope_id="scope-a",
    )
    assert guard_reloaded.rolling_spend_micros("tenant-42", window="1h") == 8_500

    # Strict 404 cross-scope isolation
    assert store2.get_circuit("anthropic-writer", scope_id="scope-a").state == "open"
    assert store2.get_call_receipt(call_id, scope_id="scope-a").call_id == call_id

    with pytest.raises(ProviderHealthNotFoundError) as err_c:
        store2.get_circuit("anthropic-writer", scope_id="scope-b")
    assert err_c.value.status_code == 404

    with pytest.raises(ProviderHealthNotFoundError) as err_reset:
        store2.reset_circuit("anthropic-writer", scope_id="scope-b")
    assert err_reset.value.status_code == 404

    with pytest.raises(ProviderHealthNotFoundError) as err_r:
        store2.get_call_receipt(call_id, scope_id="scope-b")
    assert err_r.value.status_code == 404

    with pytest.raises(ProviderHealthNotFoundError):
        store2.delete_call_receipt(call_id, scope_id="scope-b")

    # AST import & token hygiene guard
    module_path = REPO_ROOT / "src" / "video_studio" / "provider_failover.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed_third_party = {"pydantic", "httpx"}
    banned_roots = {"cv2", "opencv", "scenedetect", "yaml", "sqlalchemy"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
                assert root in sys.stdlib_module_names or root in allowed_third_party
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            if root == "video_studio":
                assert node.module == "video_studio.providers.base"
            elif root not in allowed_third_party:
                assert root in sys.stdlib_module_names, f"disallowed import: {node.module}"

    env_prefix = "".join(("V", "S", "_"))
    assert env_prefix not in source
    assert env_prefix not in Path(__file__).read_text(encoding="utf-8")
