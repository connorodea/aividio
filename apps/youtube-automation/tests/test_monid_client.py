from __future__ import annotations

import datetime as dt
import json

import pytest

import monid_client as mc


def envelope(**over) -> dict:
    base = {
        "runId": "01HXYZ", "provider": "tikhub", "endpoint": "/api/v1/x",
        "status": "COMPLETED", "resultCount": 3,
        "cost": {"value": 0.0015, "currency": "USD"},
        "output": {"videos": [{"video_id": "a"}]},
    }
    base.update(over)
    return base


def ok_runner(env=None):
    """A runner that returns one successful envelope and records its argv."""
    calls = []

    def run(argv, timeout):
        calls.append((argv, timeout))
        return 0, json.dumps(env or envelope()), ""

    run.calls = calls
    return run


class TestIsDisabled:
    @pytest.mark.parametrize("value", ["1", "true", "yes", "TRUE", "anything"])
    def test_truthy_values_disable(self, value):
        assert mc.is_disabled({"MONID_DISABLED": value}) is True

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "  "])
    def test_falsy_values_do_not_disable(self, value):
        assert mc.is_disabled({"MONID_DISABLED": value}) is False

    def test_unset_does_not_disable(self):
        assert mc.is_disabled({}) is False


class TestBinary:
    def test_default(self):
        assert mc.binary({}) == "monid"

    def test_override(self):
        assert mc.binary({"MONID_BIN": "/opt/monid"}) == "/opt/monid"

    def test_blank_override_falls_back(self):
        assert mc.binary({"MONID_BIN": "  "}) == "monid"


class TestBuildArgv:
    def test_query_maps_to_query_flag(self):
        argv = mc.build_argv("tikhub", "/e", query={"a": 1}, env={})
        assert argv[:6] == ["monid", "run", "-p", "tikhub", "-e", "/e"]
        assert argv[argv.index("--query") + 1] == '{"a": 1}'

    def test_body_maps_to_dash_i(self):
        argv = mc.build_argv("apify", "/e", body={"startUrls": []}, env={})
        assert argv[argv.index("-i") + 1] == '{"startUrls": []}'

    def test_path_maps_to_path_flag(self):
        argv = mc.build_argv("p", "/e", path={"id": "7"}, env={})
        assert argv[argv.index("--path") + 1] == '{"id": "7"}'

    def test_wait_is_always_explicit_and_json_requested(self):
        argv = mc.build_argv("p", "/e", wait_s=45, env={})
        assert argv[argv.index("-w") + 1] == "45"
        assert argv[-1] == "-j"

    def test_omitted_inputs_add_no_flags(self):
        argv = mc.build_argv("p", "/e", env={})
        assert "--query" not in argv and "-i" not in argv and "--path" not in argv

    def test_json_is_key_sorted_so_cache_keys_are_stable(self):
        a = mc.build_argv("p", "/e", query={"b": 1, "a": 2}, env={})
        b = mc.build_argv("p", "/e", query={"a": 2, "b": 1}, env={})
        assert a == b


class TestParseResult:
    def test_happy_path_returns_envelope(self):
        assert mc.parse_result(0, json.dumps(envelope()), "")["output"] == {
            "videos": [{"video_id": "a"}]}

    def test_nonzero_exit_raises_with_stderr_detail(self):
        with pytest.raises(mc.MonidError, match="no key configured"):
            mc.parse_result(1, "", "error: no key configured")

    def test_nonzero_exit_without_output_still_raises(self):
        with pytest.raises(mc.MonidError, match="exited 2"):
            mc.parse_result(2, "", "")

    def test_non_json_raises(self):
        with pytest.raises(mc.MonidError, match="non-JSON"):
            mc.parse_result(0, "not json at all", "")

    def test_json_scalar_raises(self):
        with pytest.raises(mc.MonidError, match="expected an object"):
            mc.parse_result(0, "42", "")

    def test_incomplete_status_raises(self):
        with pytest.raises(mc.MonidError, match="RUNNING"):
            mc.parse_result(0, json.dumps(envelope(status="RUNNING")), "")

    def test_missing_output_raises(self):
        env = envelope()
        del env["output"]
        with pytest.raises(mc.MonidError, match="no output"):
            mc.parse_result(0, json.dumps(env), "")


class TestResultCost:
    def test_reads_value(self):
        assert mc.result_cost(envelope()) == pytest.approx(0.0015)

    def test_missing_cost_is_zero(self):
        assert mc.result_cost({}) == 0.0

    def test_malformed_cost_is_zero(self):
        assert mc.result_cost({"cost": {"value": "free"}}) == 0.0

    def test_non_dict_cost_is_zero(self):
        assert mc.result_cost({"cost": 5}) == 0.0


class TestCacheKey:
    def test_stable_across_dict_ordering(self):
        assert mc.cache_key("p", "/e", {"a": 1, "b": 2}) == \
               mc.cache_key("p", "/e", {"b": 2, "a": 1})

    def test_differs_by_endpoint(self):
        assert mc.cache_key("p", "/a", {}) != mc.cache_key("p", "/b", {})

    def test_differs_by_params(self):
        assert mc.cache_key("p", "/e", {"a": 1}) != mc.cache_key("p", "/e", {"a": 2})


class TestCache:
    def test_round_trip(self, tmp_path):
        now = dt.datetime(2026, 9, 22, 12, 0)
        mc.cache_write(tmp_path, "k", {"v": 1}, now)
        assert mc.cache_read(tmp_path, "k", 3600, now) == {"v": 1}

    def test_miss_when_absent(self, tmp_path):
        assert mc.cache_read(tmp_path, "nope", 3600, dt.datetime.now()) is None

    def test_expired_entry_is_a_miss(self, tmp_path):
        now = dt.datetime(2026, 9, 22, 12, 0)
        mc.cache_write(tmp_path, "k", {"v": 1}, now)
        assert mc.cache_read(tmp_path, "k", 60, now + dt.timedelta(hours=2)) is None

    def test_zero_ttl_disables_reads(self, tmp_path):
        now = dt.datetime.now()
        mc.cache_write(tmp_path, "k", {"v": 1}, now)
        assert mc.cache_read(tmp_path, "k", 0, now) is None

    def test_corrupt_entry_is_a_miss_not_an_error(self, tmp_path):
        (tmp_path / "k.json").write_text("{ broken")
        assert mc.cache_read(tmp_path, "k", 3600, dt.datetime.now()) is None

    def test_entry_missing_timestamp_is_a_miss(self, tmp_path):
        (tmp_path / "k.json").write_text(json.dumps({"output": 1}))
        assert mc.cache_read(tmp_path, "k", 3600, dt.datetime.now()) is None

    def test_unserializable_write_is_swallowed(self, tmp_path):
        mc.cache_write(tmp_path, "k", {1, 2, 3}, dt.datetime.now())
        assert mc.cache_read(tmp_path, "k", 3600, dt.datetime.now()) is None


class TestSpendLedger:
    def test_appends_a_row_per_run(self, tmp_path):
        ledger = tmp_path / "state" / "monid_spend.jsonl"
        now = dt.datetime(2026, 9, 22, 12, 0)
        mc.record_spend(ledger, envelope(), now)
        mc.record_spend(ledger, envelope(runId="02"), now)
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        assert [r["run_id"] for r in rows] == ["01HXYZ", "02"]
        assert rows[0]["cost_usd"] == pytest.approx(0.0015)
        assert rows[0]["endpoint"] == "/api/v1/x"

    def test_total_spend_sums_rows(self, tmp_path):
        ledger = tmp_path / "s.jsonl"
        now = dt.datetime.now()
        for _ in range(4):
            mc.record_spend(ledger, envelope(), now)
        assert mc.total_spend(ledger) == pytest.approx(0.006)

    def test_total_spend_of_missing_ledger_is_zero(self, tmp_path):
        assert mc.total_spend(tmp_path / "absent.jsonl") == 0.0

    def test_total_spend_skips_corrupt_lines(self, tmp_path):
        ledger = tmp_path / "s.jsonl"
        ledger.write_text('{"cost_usd": 0.5}\nnot json\n{"cost_usd": "x"}\n[1]\n')
        assert mc.total_spend(ledger) == pytest.approx(0.5)


class TestCall:
    def test_disabled_raises_before_running_anything(self):
        def explode(argv, timeout):  # pragma: no cover - must never be reached
            raise AssertionError("runner should not be called when disabled")

        with pytest.raises(mc.MonidError, match="disabled"):
            mc.call("p", "/e", runner=explode, env={"MONID_DISABLED": "1"})

    def test_returns_output_and_passes_argv(self):
        runner = ok_runner()
        out = mc.call("tikhub", "/e", query={"a": 1}, runner=runner, env={})
        assert out == {"videos": [{"video_id": "a"}]}
        argv, timeout = runner.calls[0]
        assert "--query" in argv and timeout == mc.DEFAULT_WAIT_S + 30

    def test_subprocess_timeout_exceeds_server_wait(self):
        runner = ok_runner()
        mc.call("p", "/e", wait_s=10, runner=runner, env={})
        assert runner.calls[0][1] == 40

    def test_records_spend_when_a_ledger_is_given(self, tmp_path):
        ledger = tmp_path / "spend.jsonl"
        mc.call("p", "/e", ledger_path=ledger, runner=ok_runner(), env={})
        assert mc.total_spend(ledger) == pytest.approx(0.0015)

    def test_second_call_is_served_from_cache_without_spending(self, tmp_path):
        runner = ok_runner()
        ledger = tmp_path / "spend.jsonl"
        kw = dict(cache_dir=tmp_path / "cache", ledger_path=ledger, runner=runner, env={})
        first = mc.call("p", "/e", query={"a": 1}, **kw)
        second = mc.call("p", "/e", query={"a": 1}, **kw)
        assert first == second
        assert len(runner.calls) == 1
        assert mc.total_spend(ledger) == pytest.approx(0.0015)

    def test_different_params_are_a_cache_miss(self, tmp_path):
        runner = ok_runner()
        kw = dict(cache_dir=tmp_path / "cache", runner=runner, env={})
        mc.call("p", "/e", query={"a": 1}, **kw)
        mc.call("p", "/e", query={"a": 2}, **kw)
        assert len(runner.calls) == 2

    def test_failure_propagates_as_monid_error(self):
        def failing(argv, timeout):
            return 1, "", "error: boom"

        with pytest.raises(mc.MonidError, match="boom"):
            mc.call("p", "/e", runner=failing, env={})

    def test_failed_call_writes_no_cache_and_no_spend(self, tmp_path):
        ledger = tmp_path / "spend.jsonl"
        cache = tmp_path / "cache"

        def failing(argv, timeout):
            return 1, "", "error: boom"

        with pytest.raises(mc.MonidError):
            mc.call("p", "/e", cache_dir=cache, ledger_path=ledger, runner=failing, env={})
        assert mc.total_spend(ledger) == 0.0
        assert not list(cache.glob("*.json")) if cache.exists() else True


class TestResultCostFallback:
    """cost can be null on a genuinely billed run — observed live on /v1/trend."""

    def test_falls_back_to_price_times_billed_units(self):
        env = envelope(cost=None, billedUnits=1,
                       price={"type": "PER_CALL",
                              "amount": {"value": 0.055, "currency": "USD"}})
        assert mc.result_cost(env) == pytest.approx(0.055)

    def test_multiplies_by_billed_units(self):
        env = envelope(cost=None, billedUnits=4,
                       price={"amount": {"value": 0.0075}})
        assert mc.result_cost(env) == pytest.approx(0.03)

    def test_explicit_cost_still_wins(self):
        env = envelope(cost={"value": 0.001}, billedUnits=1,
                       price={"amount": {"value": 99.0}})
        assert mc.result_cost(env) == pytest.approx(0.001)

    def test_no_price_either_is_zero(self):
        assert mc.result_cost(envelope(cost=None, price=None)) == 0.0
        assert mc.result_cost(envelope(cost=None, price={"type": "PER_CALL"})) == 0.0

    def test_malformed_price_is_zero(self):
        assert mc.result_cost(envelope(cost=None, billedUnits="many",
                                       price={"amount": {"value": 1.0}})) == 0.0

    def test_ledger_records_the_reconstructed_cost(self, tmp_path):
        ledger = tmp_path / "s.jsonl"
        env = envelope(cost=None, billedUnits=1, price={"amount": {"value": 0.055}})
        mc.record_spend(ledger, env, dt.datetime.now())
        assert mc.total_spend(ledger) == pytest.approx(0.055)


class TestProviderErrorDetection:
    """COMPLETED describes Monid's run, not the provider's answer."""

    # Verbatim envelope from a live run: Monid said COMPLETED, OpenAI said 401.
    LIVE_401 = {
        "status": "COMPLETED",
        "providerResponse": {
            "httpStatus": 401,
            "error": {"error": {"message": "Incorrect API key provided: %dKp9***",
                                "type": "invalid_request_error",
                                "code": "invalid_api_key"}},
        },
        "cost": {"value": 0, "currency": "USD"},
        "resultCount": 0,
        "output": None,
    }

    def test_a_completed_run_with_a_provider_401_is_an_error(self):
        with pytest.raises(mc.MonidError, match="HTTP 401"):
            mc.parse_result(0, json.dumps(self.LIVE_401), "")

    def test_the_providers_own_message_reaches_the_caller(self):
        with pytest.raises(mc.MonidError, match="Incorrect API key"):
            mc.parse_result(0, json.dumps(self.LIVE_401), "")

    @pytest.mark.parametrize("code", [400, 403, 429, 500, 503])
    def test_every_error_class_is_caught(self, code):
        env = envelope(providerResponse={"httpStatus": code})
        assert mc.provider_error(env).startswith(f"provider returned HTTP {code}")

    @pytest.mark.parametrize("code", [200, 201, 204, 302])
    def test_success_and_redirect_codes_pass(self, code):
        assert mc.provider_error(envelope(providerResponse={"httpStatus": code})) is None

    def test_absent_or_malformed_provider_response_is_not_an_error(self):
        assert mc.provider_error({}) is None
        assert mc.provider_error({"providerResponse": "oops"}) is None
        assert mc.provider_error({"providerResponse": {"httpStatus": "many"}}) is None

    def test_an_error_body_without_a_message_still_reports_the_code(self):
        got = mc.provider_error(envelope(providerResponse={"httpStatus": 500,
                                                           "error": {"detail": "x"}}))
        assert "HTTP 500" in got

    def test_a_null_output_is_a_failure_not_an_empty_result(self):
        # This is what reached callers before: output None read as "no data".
        with pytest.raises(mc.MonidError, match="no output"):
            mc.parse_result(0, json.dumps(envelope(output=None)), "")

    def test_an_empty_list_output_is_still_a_valid_result(self):
        # A genuinely empty result must stay distinguishable from a failure.
        assert mc.parse_result(0, json.dumps(envelope(output=[])), "")["output"] == []

    def test_a_provider_failure_writes_no_cache_and_no_spend(self, tmp_path):
        ledger, cache = tmp_path / "s.jsonl", tmp_path / "cache"

        def failing(argv, timeout):
            return 0, json.dumps(self.LIVE_401), ""

        with pytest.raises(mc.MonidError):
            mc.call("openai", "/v1/image/gpt-image-2", cache_dir=cache,
                    ledger_path=ledger, runner=failing, env={})
        assert mc.total_spend(ledger) == 0.0

    def test_a_healthy_run_is_unaffected(self):
        env = envelope(providerResponse={"httpStatus": 200})
        assert mc.parse_result(0, json.dumps(env), "")["output"] is not None


class TestFindMessage:
    def test_finds_a_nested_message(self):
        assert mc._find_message({"error": {"error": {"message": "deep"}}}) == "deep"

    def test_finds_a_top_level_message(self):
        assert mc._find_message({"message": "shallow"}) == "shallow"

    def test_returns_none_when_absent(self):
        assert mc._find_message({"code": 1}) is None
        assert mc._find_message("not a dict") is None

    def test_ignores_blank_messages(self):
        assert mc._find_message({"message": "   "}) is None

    def test_bounded_recursion(self):
        deep = {"a": {"b": {"c": {"d": {"e": {"message": "too deep"}}}}}}
        assert mc._find_message(deep) is None
