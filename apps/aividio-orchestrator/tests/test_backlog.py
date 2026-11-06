import json
from datetime import date

from lanes_mcp.backlog import TodoistLabels, approval_for, parse_approval_marker
from tests.fakes import FakeRunner

BACKLOG = """\
# Backlog

## T3 already shipped
- legacy item
- [approved 2026-11-01]

## T4 faceless-scout [approved 2026-11-05]
- YouTube discovery

### notes
- keep the marker inside the item

## T5 unapproved follow-up
- needs Connor
"""


def test_parse_approval_marker():
    assert parse_approval_marker("do it [approved 2026-11-05] now") == date(2026, 11, 5)
    assert parse_approval_marker("APPROVED (2026-11-05)") is None
    assert parse_approval_marker("no marker here") is None


def test_item_marker_is_scoped_to_its_section():
    assert approval_for("lanes/ff-parity/BACKLOG.md#T4", BACKLOG) == date(2026, 11, 5)
    assert approval_for("lanes/ff-parity/BACKLOG.md#T5", BACKLOG) is None


def test_marker_on_the_heading_counts():
    assert approval_for("x.md#T4", BACKLOG) == date(2026, 11, 5)


def test_marker_in_nested_content_counts():
    text = "## T4 x [approved 2026-11-02]\n### notes\n- more\n## T5\n"
    assert approval_for("x.md#T4", text, labels=None) == date(2026, 11, 2)


def test_heading_anchor_is_case_insensitive():
    assert approval_for("x.md#t4", BACKLOG) == date(2026, 11, 5)


def test_todoist_label_approved_uses_today():
    today = date(2026, 11, 6)
    assert approval_for("todoist:6hwcF9", None, labels=["inbox", "approved"], today=today) == today
    assert approval_for("todoist:6hwcF9", None, labels=["inbox"], today=today) is None


def test_missing_anchor_or_text_is_unapproved():
    assert approval_for("x.md#nope", BACKLOG) is None
    assert approval_for("x.md#T4", None) is None
    assert approval_for("connor", None) is None


def _td(stdout: str = "", code: int = 0) -> FakeRunner:
    return FakeRunner().on("task view", code=code, stdout=stdout)


def test_todoist_labels_reads_the_task_through_the_runner():
    r = _td(json.dumps({"id": "6hwcF9", "labels": ["approved", "orchestrator"]}))
    assert TodoistLabels(r).labels("6hwcF9") == ["approved", "orchestrator"]
    assert r.calls == [["td", "task", "view", "id:6hwcF9", "--json"]]


def test_todoist_labels_uses_the_configured_binary():
    r = _td(json.dumps({"id": "6hwcF9", "labels": []}))
    TodoistLabels(r, "/usr/local/bin/td").labels("6hwcF9")
    assert r.calls[0][0] == "/usr/local/bin/td"


def test_todoist_labels_none_on_reader_error():
    assert TodoistLabels(_td(code=1)).labels("6hwcF9") is None
    assert TodoistLabels(_td("not json")).labels("6hwcF9") is None
    assert TodoistLabels(_td(json.dumps(["approved"]))).labels("6hwcF9") is None
    assert TodoistLabels(_td(json.dumps({"id": "6hwcF9", "labels": "approved"}))).labels("6hwcF9") is None


def test_todoist_labels_none_when_the_reply_is_for_another_task():
    r = _td(json.dumps({"id": "other", "labels": ["approved"]}))
    assert TodoistLabels(r).labels("6hwcF9") is None


def test_todoist_labels_refuses_odd_ids_without_running():
    r = _td(json.dumps({"id": "x", "labels": ["approved"]}))
    for bad in ["", "6hwc F9", "--json", "id:6hwc", "a;b", "x" * 65]:
        assert TodoistLabels(r).labels(bad) is None
    assert r.calls == []
