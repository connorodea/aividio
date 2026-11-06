from lanes_mcp.config import load_config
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
