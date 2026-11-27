from pathlib import Path

from lanes_mcp.config import Config, load_config
from lanes_mcp.guards import DEFAULT_DEPLOY_PATTERNS


def test_load_config_defaults(tmp_path):
    p = tmp_path / "orchestrator.yaml"
    p.write_text(f"lanes_root: {tmp_path}/lanes\nstate_db: {tmp_path}/state.db\n")
    c = load_config(p)
    assert c.pause_file == tmp_path / "lanes" / "PAUSE"
    assert c.deploy_patterns == DEFAULT_DEPLOY_PATTERNS
    assert c.ssh_targets == {"local": "local"}
    assert c.systemd_scope == "user"
    assert c.kanban_board is None


def test_phase2_defaults(tmp_path):
    c = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "s.db")
    assert c.mode == "shadow"
    assert c.notify_target is None
    assert c.tick_log == tmp_path / "lanes" / "ticks.log"


def test_mode_live_and_notify(tmp_path):
    c = Config(lanes_root=tmp_path, state_db=tmp_path / "s.db", mode="live", notify_target="telegram")
    assert (c.mode, c.notify_target) == ("live", "telegram")
    assert isinstance(c.tick_log, Path)
