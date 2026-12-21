import pytest
from pydantic import ValidationError

from lanes_mcp.schemas import load_lane, parse_result

LANE = """\
schema: aividio.lane/v1
id: smoke-sleep
goal: prove the vps adapter
source: connor
approved: 2026-11-06
runtime: vps
host: local
workdir: /tmp/smoke-sleep
command: sleep 30
"""


def test_load_lane_defaults(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE)
    lane = load_lane(p)
    assert lane.id == "smoke-sleep"
    assert lane.max_retries == 2
    assert lane.done_when.result_status_in == ["LIVE", "STOP"]
    assert lane.result_file == "RESULT.yaml"


def test_lane_rejects_unknown_field(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE + "surprise: 1\n")
    with pytest.raises(ValidationError):
        load_lane(p)


def test_lane_rejects_bad_id(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE.replace("id: smoke-sleep", "id: Bad_ID"))
    with pytest.raises(ValidationError):
        load_lane(p)


def test_vps_lane_needs_host_and_command(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE.replace("host: local\n", ""))
    with pytest.raises(ValidationError, match="host"):
        load_lane(p)


def test_parse_result_ok():
    r = parse_result("schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: done\n")
    assert r.status == "LIVE"
    assert r.needs_connor == []


def test_parse_result_rejects_missing_summary():
    with pytest.raises(ValidationError):
        parse_result("schema: aividio.lane_result/v1\nstatus: LIVE\n")


def test_parse_result_rejects_non_mapping():
    with pytest.raises(ValueError, match="mapping"):
        parse_result("- just\n- a list\n")


def test_result_ignores_unknown_keys():
    r = parse_result(
        "schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: ok\ntest_count: 51\nsmoke: skipped\n"
    )
    assert r.status == "LIVE"
    assert not hasattr(r, "test_count")
