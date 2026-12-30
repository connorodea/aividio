import json
from datetime import date

import pytest

from lanes_mcp.guards import check_litigation
from lanes_mcp.lane_gen import (
    GenerationError,
    discover_lane_dirs,
    generate,
    main,
    parse_run_sh,
    slugify,
)
from lanes_mcp.schemas import load_lane


def entry(lane_id, *, kind="process", status="active", what=None, **kw):
    base = {
        "id": lane_id,
        "kind": kind,
        "what": what or f"{lane_id} lane",
        "pid": 4242,
        "result_path": None,
        "check": None,
        "done_when": None,
        "relaunch": None,
        "status": status,
        "added_at": "2026-11-05T09:30:00Z",
    }
    base.update(kw)
    return base


def write_lane_dir(root, name, run_sh, prompt="# A running lane\n\nDo the work.\n"):
    d = root / name
    d.mkdir(parents=True)
    (d / "run.sh").write_text(run_sh.replace("{dir}", str(d)))
    if prompt is not None:
        (d / "PROMPT.md").write_text(prompt)
    return d


def write_bg(path, entries):
    path.write_text(json.dumps({"version": 1, "background": entries}))
    return path


def test_generates_mac_claude_lane(tmp_path):
    lane_dir = write_lane_dir(
        tmp_path / "repos",
        "faceless-scout",
        "#!/bin/bash\ncd {dir}\nexport FOO=1\nnohup claude -p PROMPT.md --model opus > lane.log 2>&1 &\n",
    )
    bg = write_bg(
        tmp_path / "bg.json",
        [entry("faceless-scout", what="YouTube discovery", result_path=str(lane_dir / "RESULT.yaml"))],
    )
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    p = out / "faceless-scout" / "lane.yaml"
    assert rep.ok
    assert rep.written == [p]
    lane = load_lane(p)
    assert lane.id == "faceless-scout"
    assert lane.runtime == "mac"
    assert lane.prompt_file == "PROMPT.md"
    assert lane.command is None
    assert lane.workdir == str(lane_dir)
    assert lane.goal == "YouTube discovery"
    assert lane.approved is None  # bg added_at is an agent timestamp, not Connor's approval
    assert lane.model == "opus"
    assert lane.source == "context-checkpoint bg:faceless-scout"
    check_litigation(lane.id, lane.goal, lane.source, lane.workdir, lane.command, lane.prompt_file)


def test_generates_modal_lane_from_fanout_run_sh(tmp_path):
    lane_dir = write_lane_dir(
        tmp_path / "repos",
        "deepseek-pool",
        "#!/bin/bash\ncd {dir}\nMODAL_PROFILE=connorodea fanout run manifest.jsonl\n",
        prompt=None,
    )
    bg = write_bg(
        tmp_path / "bg.json",
        [entry("deepseek-pool", what="DeepSeek fanout pool", relaunch=f"cd {lane_dir} && ./run.sh")],
    )
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert rep.ok
    lane = load_lane(out / "deepseek-pool" / "lane.yaml")
    assert lane.runtime == "modal"
    assert lane.command == "fanout run manifest.jsonl"
    assert lane.prompt_file is None
    assert lane.host is None
    assert lane.workdir == str(lane_dir)


def test_generates_vps_lane_from_ssh_run_sh(tmp_path):
    lane_dir = write_lane_dir(
        tmp_path / "repos",
        "video-studio-job",
        "#!/bin/bash\nssh hermes-1 'cd /srv/lanes/video && bash run.sh'\n",
        prompt=None,
    )
    bg = write_bg(tmp_path / "bg.json", [entry("video-studio-job", what="video render lane")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert rep.ok
    lane = load_lane(out / "video-studio-job" / "lane.yaml")
    assert lane.runtime == "vps"
    assert lane.host == "hermes-1"
    assert lane.command == "cd /srv/lanes/video && bash run.sh"
    assert lane.workdir == "/srv/lanes/video"


def test_guard_refuses_litigation_term_and_writes_nothing(tmp_path):
    forbidden = "quick" + "lotz"
    lane_dir = write_lane_dir(
        tmp_path / "repos",
        "bad-lane",
        "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n",
        prompt=f"Do the work for {forbidden}\n",
    )
    bg = write_bg(tmp_path / "bg.json", [entry("bad-lane", what="work on it")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert not rep.ok
    assert rep.written == []
    assert rep.refused and "litigation" in rep.refused[0][1]
    assert not (out / "bad-lane" / "lane.yaml").exists()


def test_missing_lane_dir_is_an_error_not_a_write(tmp_path):
    bg = write_bg(tmp_path / "bg.json", [entry("orphan-lane", what="orphan")])
    out = tmp_path / "lanes"

    rep = generate([bg], [], out_root=out)

    assert rep.errors and "no lane directory" in rep.errors[0][1]
    assert rep.written == []
    assert not (out / "orphan-lane").exists()


def test_skips_active_entry_that_is_not_a_process(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "real-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(
        tmp_path / "bg.json",
        [
            entry("real-lane", result_path=str(lane_dir / "RESULT.yaml")),
            entry("watch", kind="monitor"),
            entry("old-lane", status="done"),
        ],
    )
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert rep.ok
    assert [p.parent.name for p in rep.written] == ["real-lane"]


def test_existing_lane_is_not_overwritten_without_force(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "keep-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("keep-lane")])
    out = tmp_path / "lanes"
    dest = out / "keep-lane" / "lane.yaml"
    dest.parent.mkdir(parents=True)
    dest.write_text("sentinel: true\n")

    rep = generate([bg], [lane_dir], out_root=out)
    assert rep.skipped and rep.written == []
    assert dest.read_text() == "sentinel: true\n"

    rep = generate([bg], [lane_dir], out_root=out, force=True)
    assert rep.ok and rep.written == [dest]
    assert load_lane(dest).id == "keep-lane"


def test_dry_run_validates_but_writes_nothing(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "dry-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("dry-lane")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out, dry_run=True)

    assert rep.ok
    assert rep.written == []
    assert [p.parent.name for p in rep.planned] == ["dry-lane"]
    assert not (out / "dry-lane" / "lane.yaml").exists()


def test_approved_override_and_slugified_id(tmp_path):
    lane_dir = write_lane_dir(
        tmp_path / "repos", "faceless-scout", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n"
    )
    bg = write_bg(tmp_path / "bg.json", [entry("Faceless_Scout", what="slugged")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out, approved=date(2026, 11, 6))

    assert rep.ok
    lane = load_lane(out / "faceless-scout" / "lane.yaml")
    assert lane.id == "faceless-scout"
    assert lane.approved == date(2026, 11, 6)


def test_slugify_rules():
    assert slugify("Faceless_Scout!!") == "faceless-scout"
    assert slugify(" -- ") == ""
    assert len(slugify("x" * 100)) == 63


def test_discover_finds_direct_and_nested_lane_dirs(tmp_path):
    direct = write_lane_dir(tmp_path / "scan", "direct-lane", "#!/bin/bash\nsleep 1\n")
    nested = write_lane_dir(tmp_path / "scan" / "group", "nested-lane", "#!/bin/bash\nsleep 1\n")

    got = discover_lane_dirs([tmp_path / "scan"])

    assert got == [direct, nested]


def test_build_rejects_id_that_slugs_to_nothing(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "x-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("!!!", lane_dir=str(lane_dir))])

    rep = generate([bg], [lane_dir], out_root=tmp_path / "lanes")

    assert rep.errors and "valid lane id" in rep.errors[0][1]


def test_parse_run_sh_ignores_shebang_exports_and_redirections(tmp_path):
    lane_dir = write_lane_dir(
        tmp_path / "repos",
        "parse-lane",
        "#!/usr/bin/env bash\nset -euo pipefail\ncd {dir}\nexport A=1\n"
        "nohup claude -p PROMPT.md --model sonnet >> lane.log 2>&1 &\n",
    )

    info = parse_run_sh((lane_dir / "run.sh").read_text(), lane_dir)

    assert info.runtime == "mac"
    assert info.workdir == str(lane_dir)
    assert info.prompt_file == "PROMPT.md"
    assert info.model == "sonnet"
    assert info.command is None


def test_main_returns_zero_on_success_and_one_on_refusal(tmp_path, capsys):
    lane_dir = write_lane_dir(tmp_path / "repos", "cli-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("cli-lane")])
    out = tmp_path / "lanes"

    rc = main(["--bg", str(bg), "--lane-dir", str(lane_dir), "--out", str(out)])
    assert rc == 0
    assert (out / "cli-lane" / "lane.yaml").exists()

    bg2 = write_bg(
        tmp_path / "bg2.json",
        [entry("cli-bad", what="bad " + "quick" + "lotz", lane_dir=str(lane_dir))],
    )
    rc = main(["--bg", str(bg2), "--lane-dir", str(lane_dir), "--out", str(tmp_path / "lanes2")])
    assert rc == 1
    assert "refused" in capsys.readouterr().err.lower()


def test_no_bg_file_is_reported(tmp_path):
    rep = generate([tmp_path / "missing.json"], [], out_root=tmp_path / "lanes")

    assert rep.errors and "not found" in rep.errors[0][1]


@pytest.mark.parametrize("bad", ["", "   "])
def test_no_command_in_run_sh_is_an_error(tmp_path, bad):
    lane_dir = tmp_path / "repos" / "empty-lane"
    lane_dir.mkdir(parents=True)
    (lane_dir / "run.sh").write_text(bad)
    bg = write_bg(tmp_path / "bg.json", [entry("empty-lane")])

    rep = generate([bg], [lane_dir], out_root=tmp_path / "lanes")

    assert rep.errors and isinstance(rep.errors[0][1], str)
    assert GenerationError("x").args == ("x",)


def test_unrelated_entry_is_not_matched_to_the_only_lane_dir(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "real-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("other-job", what="something else")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert rep.written == []
    assert rep.errors and "no lane directory" in rep.errors[0][1]


def test_approved_comes_only_from_the_override(tmp_path):
    lane_dir = write_lane_dir(tmp_path / "repos", "real-lane", "#!/bin/bash\ncd {dir}\nclaude -p PROMPT.md\n")
    bg = write_bg(tmp_path / "bg.json", [entry("real-lane", added_at="2026-11-01T00:00:00Z")])
    out = tmp_path / "lanes"

    rep = generate([bg], [lane_dir], out_root=out)

    assert rep.ok
    assert load_lane(out / "real-lane" / "lane.yaml").approved is None
