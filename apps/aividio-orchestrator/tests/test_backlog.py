from datetime import date

from lanes_mcp.backlog import approval_for, parse_approval_marker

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
