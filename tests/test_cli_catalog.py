"""Tests for `video-studio commands` CLI catalog, Markdown reference generation, staleness check,
`llms.py` CLI catalog section, and MCP `cli_catalog` resource."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest import mock

import pytest

from video_studio import cli, cli_catalog, cli_output, llms

REPO_ROOT = Path(__file__).resolve().parents[1]
VALID_ARG_TYPES = {"string", "integer", "number", "boolean", "path"}


def _collect_expected_paths(parser: argparse.ArgumentParser) -> set[str]:
    paths: set[str] = set()

    def walk(p: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            if prefix:
                paths.add(" ".join(prefix))
            return
        if prefix and p.get_default("func") is not None and not any(s.required for s in subs):
            paths.add(" ".join(prefix))
        seen: set[int] = set()
        for s in subs:
            for choice, subp in s.choices.items():
                if id(subp) in seen:
                    continue
                seen.add(id(subp))
                walk(subp, (*prefix, choice))

    walk(parser, ())
    return paths


def test_commands_json_emits_valid_single_document(capsys):
    rc = cli.main(["commands", "--json"])
    assert rc == cli_output.EXIT_OK
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "\x1b[" not in captured.out
    data = json.loads(captured.out)
    assert data["cli"] == "video-studio"
    assert isinstance(data["version"], str) and data["version"]
    assert data["command_count"] == len(data["commands"])
    assert data["command_count"] > 50
    assert isinstance(data["global_flags"], list) and data["global_flags"]
    assert isinstance(data["exit_codes"], list) and data["exit_codes"]
    assert isinstance(data["groups"], list) and data["groups"]


def test_commands_catalog_covers_every_parser_leaf_and_runnable_group():
    parser = cli.build_parser()
    catalog = cli_catalog.build_catalog(parser)
    expected = _collect_expected_paths(parser)
    actual_list = [c["path"] for c in catalog["commands"]]
    assert actual_list == sorted(actual_list), "commands must be deterministically sorted by path"
    assert len(actual_list) == len(set(actual_list)), "duplicate command paths in catalog"
    assert set(actual_list) == expected
    assert "commands" in expected
    assert {"jobs", "styles", "record"} <= expected


def test_commands_catalog_argument_schema_and_edge_cases():
    catalog = cli_catalog.build_catalog()
    by_path = {c["path"]: c for c in catalog["commands"]}

    for cmd in catalog["commands"]:
        assert isinstance(cmd["path"], str) and cmd["path"]
        assert cmd["tokens"] == cmd["path"].split()
        assert cmd["group"] == cmd["tokens"][0]
        assert isinstance(cmd["aliases"], list)
        assert isinstance(cmd["summary"], str)
        assert isinstance(cmd["example"], str) and cmd["example"].startswith("video-studio ")
        for arg in cmd["arguments"]:
            assert isinstance(arg["name"], str) and arg["name"]
            assert isinstance(arg["flags"], list)
            assert isinstance(arg["positional"], bool)
            assert arg["type"] in VALID_ARG_TYPES, f"unexpected type {arg['type']!r} on {cmd['path']} {arg['name']}"
            assert isinstance(arg["required"], bool)
            assert arg["choices"] is None or isinstance(arg["choices"], list)
            assert isinstance(arg["help"], str)

    # Path default is serialized cleanly
    chart_args = {a["name"]: a for a in by_path["chart"]["arguments"]}
    assert chart_args["--out"]["type"] == "path"
    assert chart_args["--out"]["default"] == "chart.mp4"

    # range() choices are serialized cleanly as a JSON list
    comm_run = {a["name"]: a for a in by_path["commissioning run"]["arguments"]}
    assert comm_run["--count"]["type"] == "integer"
    assert comm_run["--count"]["choices"] == [1, 2, 3, 4, 5]

    # Custom int validator maps to integer
    jobs_list = {a["name"]: a for a in by_path["jobs list"]["arguments"]}
    assert jobs_list["--limit"]["type"] == "integer"
    assert jobs_list["--limit"]["default"] == 20

    # Aliases are captured on canonical command without creating duplicate command entries
    assert "voicebox status" in by_path["voicebox show"]["aliases"]
    assert "voicebox status" not in by_path

    # Command-specific --url overrides (login, publish-adapter import project) are preserved
    login_args = {a["name"]: a for a in by_path["login"]["arguments"]}
    assert "--url" in login_args
    adapter_import_args = {a["name"]: a for a in by_path["publish-adapter import project"]["arguments"]}
    assert "--url" in adapter_import_args

    # Suppressed inherited global flags are not duplicated onto every subcommand
    templates_flags = {a["name"] for a in by_path["templates"]["arguments"]}
    assert "--no-input" not in templates_flags
    assert "--api-key" not in templates_flags

    # Whole catalog round-trips through strict JSON without custom encoders
    roundtrip = json.loads(json.dumps(catalog))
    assert roundtrip["command_count"] == catalog["command_count"]


def test_commands_catalog_global_flags_and_exit_codes():
    catalog = cli_catalog.build_catalog()
    flag_names = {f["name"] for f in catalog["global_flags"]}
    assert {
        "--version",
        "--no-color",
        "--json",
        "--no-input",
        "--url",
        "--api-key",
        "--idempotency-key",
        "--timeout",
        "--quiet",
    } <= flag_names

    expected_codes = [
        {"code": code, "name": name, "description": desc} for code, name, desc in cli_output.EXIT_CODES_TABLE
    ]
    assert catalog["exit_codes"] == expected_codes


def test_commands_group_filter_and_unknown_group_error(capsys):
    rc = cli.main(["commands", "--group", "studio", "--json"])
    assert rc == cli_output.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["commands"]
    assert all(c["group"] == "studio" for c in data["commands"])
    assert [g["name"] for g in data["groups"]] == ["studio"]

    rc_err = cli.main(["commands", "--group", "definitely-not-a-group", "--json"])
    assert rc_err == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == "not_found"
    assert err["status"] == 404


def test_commands_human_and_quiet_modes(capsys):
    rc_quiet = cli.main(["commands", "--quiet"])
    assert rc_quiet == cli_output.EXIT_OK
    lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert "make" in lines
    assert "commands" in lines
    assert "studio projects list" in lines

    rc_human = cli.main(["commands", "--group", "commands"])
    assert rc_human == cli_output.EXIT_OK
    out = capsys.readouterr().out
    assert "commands" in out


def test_commands_markdown_stdout_and_json_mode(capsys):
    rc = cli.main(["commands", "--markdown"])
    assert rc == cli_output.EXIT_OK
    md = capsys.readouterr().out
    assert md.startswith("<!-- Generated by `video-studio commands --markdown`. Do not edit by hand. -->")
    assert "# Video Studio CLI Reference" in md
    assert "## Global Flags" in md
    assert "## Exit Codes" in md
    assert "## Command Groups" in md
    assert "### `video-studio commands`" in md
    assert "### `video-studio make`" in md

    rc_json = cli.main(["commands", "--markdown", "--json"])
    assert rc_json == cli_output.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "markdown"
    assert payload["markdown"] == md
    assert payload["command_count"] > 50


def test_commands_markdown_write_and_check_roundtrip(tmp_path, capsys):
    target = tmp_path / "CLI_REFERENCE.md"

    # Missing file fails --check
    assert cli.main(["commands", "--markdown", "--check", "--out", str(target), "--json"]) == cli_output.EXIT_ERROR
    err_cap = capsys.readouterr()
    assert err_cap.out == ""
    assert json.loads(err_cap.err)["error"]["code"] == "stale_reference"

    # Write file
    assert cli.main(["commands", "--markdown", "--out", str(target), "--json"]) == cli_output.EXIT_OK
    write_payload = json.loads(capsys.readouterr().out)
    assert write_payload["path"] == str(target)
    assert write_payload["bytes"] == len(target.read_bytes())

    # Fresh file passes --check
    assert cli.main(["commands", "--markdown", "--check", "--out", str(target), "--json"]) == cli_output.EXIT_OK
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["up_to_date"] is True

    # Mutated file fails --check
    target.write_text(target.read_text(encoding="utf-8") + "\nstale line\n", encoding="utf-8")
    assert cli.main(["commands", "--markdown", "--check", "--out", str(target)]) == cli_output.EXIT_ERROR
    assert "stale" in capsys.readouterr().err.lower()


def test_commands_json_out_writes_file(tmp_path, capsys):
    target = tmp_path / "catalog.json"
    rc = cli.main(["commands", "--json", "--out", str(target)])
    assert rc == cli_output.EXIT_OK
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["path"] == str(target)
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["cli"] == "video-studio"
    assert written["command_count"] == receipt["command_count"]


def test_docs_cli_reference_is_up_to_date():
    """Fail if docs/CLI_REFERENCE.md drifts from the live CLI argparse tree."""
    ref_path = REPO_ROOT / "docs" / "CLI_REFERENCE.md"
    assert ref_path.is_file(), (
        "docs/CLI_REFERENCE.md is missing; generate it with `video-studio commands --markdown --write`"
    )
    expected = cli_catalog.render_markdown()
    actual = ref_path.read_text(encoding="utf-8")
    assert actual == expected, (
        "docs/CLI_REFERENCE.md is stale relative to `video_studio.cli.build_parser()`. "
        "Regenerate it with: video-studio commands --markdown --write"
    )


def test_llms_txt_includes_cli_catalog_and_has_no_stray_braces():
    llms._cli_catalog_section.cache_clear()
    text = llms.render("https://api.example.com/")
    assert "## CLI" in text
    assert "video-studio commands --json" in text
    assert "docs/CLI_REFERENCE.md" in text
    for group in ("studio", "agent", "publish-adapter", "presets", "commands", "make"):
        assert f"`video-studio {group}`" in text
    # Matches the invariant asserted by tests/test_webhooks.py::test_llms_txt_is_public_and_names_every_tool_and_route
    stripped = text.replace('{"topic": "How tides work"}', "").replace("{id}", "")
    assert "{" not in stripped


def test_mcp_exposes_cli_catalog_resource():
    pytest.importorskip("mcp")
    import anyio
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    async def go():
        server = build_server(mock.Mock)
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            resources = (await session.list_resources()).resources
            res = next((r for r in resources if r.name == "cli_catalog"), None)
            assert res is not None, f"cli_catalog resource missing from {[r.name for r in resources]}"
            result = await session.read_resource(res.uri)
            return result.contents[0].text

    raw = anyio.run(go)
    parsed = json.loads(raw)
    assert parsed["cli"] == "video-studio"
    assert parsed["command_count"] == cli_catalog.build_catalog()["command_count"]
    assert any(c["path"] == "commands" for c in parsed["commands"])
