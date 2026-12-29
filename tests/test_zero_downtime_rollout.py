"""Tests for zero-downtime blue/green rollout, expand/contract migration gate, and Nginx switching."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from video_studio.zero_downtime_rollout import (
    BlueGreenTopology,
    CanarySample,
    RolloutAuditStore,
    RolloutNotFoundError,
    RolloutPolicy,
    SlotEndpoints,
    WorkerSlotStatus,
    ZeroDowntimeRolloutError,
    atomic_switch_nginx_slot,
    audit_migration_expand_contract,
    execute_blue_green_rollout,
    exercise_rollback_drill,
    render_blue_green_nginx_config,
    validate_nginx_slot_config,
    verify_rollout_drill_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NGINX_TEMPLATE = REPO_ROOT / "deploy" / "server" / "nginx-video-studio.conf"
MIGRATIONS_DIR = REPO_ROOT / "migrations" / "versions"


def _make_slot_transport(
    *,
    ready_status: int = 200,
    health_status: int = 200,
    login_status: int = 200,
    root_status: int = 307,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(health_status, json={"ok": health_status == 200})
        if request.url.path == "/ready":
            return httpx.Response(ready_status, json={"ready": ready_status == 200})
        if request.url.path == "/login":
            return httpx.Response(login_status, text="<html>login</html>")
        if request.url.path == "/":
            headers = {"Location": "/login"} if root_status == 307 else {}
            return httpx.Response(root_status, headers=headers)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_happy_path_blue_to_green_cutover_worker_drain_and_real_migrations(tmp_path: Path) -> None:
    # Verify all 34 real Alembic migrations on origin/main pass expand-safe backward compatibility
    mig_files = sorted(MIGRATIONS_DIR.glob("*.py"))
    assert len(mig_files) == 34
    mig_report = audit_migration_expand_contract(MIGRATIONS_DIR)
    assert mig_report.checked_count == 34
    assert mig_report.compatible_with_previous_release is True, mig_report.violations
    assert mig_report.violations == []

    # Topology validation: loopback-only, non-privileged ports, zero collisions
    topology = BlueGreenTopology()
    assert topology.blue.api_port == 8080
    assert topology.blue.web_port == 3100
    assert topology.green.api_port == 8081
    assert topology.green.web_port == 3101

    with pytest.raises(ZeroDowntimeRolloutError) as bad_host:
        SlotEndpoints(slot="blue", api_host="0.0.0.0", api_port=8080, web_host="127.0.0.1", web_port=3100)  # noqa: S104
    assert bad_host.value.status_code == 422

    with pytest.raises(ZeroDowntimeRolloutError) as bad_port:
        SlotEndpoints(slot="blue", api_host="127.0.0.1", api_port=80, web_host="127.0.0.1", web_port=3100)
    assert bad_port.value.status_code == 422

    with pytest.raises(ZeroDowntimeRolloutError) as port_collision:
        BlueGreenTopology(
            blue=SlotEndpoints(slot="blue", api_port=8080, web_port=3100),
            green=SlotEndpoints(slot="green", api_port=8080, web_port=3101),
        )
    assert port_collision.value.status_code == 422

    # Seed live Nginx config on blue, then promote green while draining 3 -> 1 -> 0 in-flight jobs on blue
    nginx_conf = tmp_path / "video-studio.conf"
    initial_blue = render_blue_green_nginx_config(
        NGINX_TEMPLATE,
        active_slot="blue",
        domain="studio.example.com www.studio.example.com",
        topology=topology,
    )
    atomic_switch_nginx_slot(
        nginx_conf,
        rendered_config=initial_blue,
        expected_slot="blue",
        topology=topology,
    )

    in_flight_sequence = iter([3, 1, 0])
    retired_slots: list[str] = []
    reloads: list[Path] = []
    now_s = 1000.0

    def fake_clock() -> float:
        return now_s

    def fake_sleep(seconds: float) -> None:
        nonlocal now_s
        now_s += seconds

    store = RolloutAuditStore(tmp_path / "rollout.sqlite3")
    record = execute_blue_green_rollout(
        release_tag="v0.6.1",
        previous_slot="blue",
        candidate_slot="green",
        domain="studio.example.com www.studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=nginx_conf,
        topology=topology,
        policy=RolloutPolicy(drain_timeout_seconds=30.0, drain_poll_interval_seconds=1.0),
        migrations=MIGRATIONS_DIR,
        transport=_make_slot_transport(),
        candidate_worker_probe=lambda: WorkerSlotStatus(running=True, restart_count=0),
        canary_probe=lambda: CanarySample(
            total_requests=120,
            status_5xx=0,
            p95_seconds=0.22,
            candidate_worker_restarts=0,
        ),
        retiring_in_flight_jobs_fn=lambda: next(in_flight_sequence, 0),
        stop_retiring_slot_hook=lambda slot: retired_slots.append(slot),
        reload_hook=lambda path: (reloads.append(path), True)[1],
        clock_fn=fake_clock,
        sleep_fn=fake_sleep,
        store=store,
        scope_id="prod",
    )

    assert record.outcome == "promoted"
    assert record.final_active_slot == "green"
    assert record.zero_downtime_preserved is True
    assert record.nginx_switched is True
    assert record.initial_in_flight_jobs == 3
    assert record.final_in_flight_jobs == 0
    assert record.drained_jobs_completed == 3
    assert record.drain_timed_out is False
    assert record.retiring_slot_stopped is True
    assert retired_slots == ["blue"]
    assert len(reloads) == 1

    val = validate_nginx_slot_config(
        nginx_conf.read_text(encoding="utf-8"),
        expected_slot="green",
        topology=topology,
    )
    assert val.valid is True, val.errors
    assert val.api_upstream_server == "127.0.0.1:8081"
    assert val.web_upstream_server == "127.0.0.1:3101"


def test_pre_cutover_abort_on_unready_candidate_or_destructive_migration(tmp_path: Path) -> None:
    topology = BlueGreenTopology()
    nginx_conf = tmp_path / "video-studio.conf"
    blue_text = render_blue_green_nginx_config(
        NGINX_TEMPLATE,
        active_slot="blue",
        domain="studio.example.com",
        topology=topology,
    )
    nginx_conf.write_text(blue_text, encoding="utf-8")
    reload_calls: list[Path] = []

    # 1. Candidate /ready returns 503 -> abort pre-cutover, Nginx untouched
    unready_rec = execute_blue_green_rollout(
        release_tag="v0.6.2-bad-ready",
        previous_slot="blue",
        candidate_slot="green",
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=nginx_conf,
        topology=topology,
        transport=_make_slot_transport(ready_status=503),
        reload_hook=lambda p: (reload_calls.append(p), True)[1],
    )
    assert unready_rec.outcome == "aborted_pre_cutover"
    assert unready_rec.final_active_slot == "blue"
    assert unready_rec.nginx_switched is False
    assert reload_calls == []
    assert nginx_conf.read_text(encoding="utf-8") == blue_text

    # 2. Candidate web / returns 500 instead of 307 -> abort pre-cutover, Nginx untouched
    bad_root_rec = execute_blue_green_rollout(
        release_tag="v0.6.2-bad-web-root",
        previous_slot="blue",
        candidate_slot="green",
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=nginx_conf,
        topology=topology,
        transport=_make_slot_transport(root_status=500),
        reload_hook=lambda p: (reload_calls.append(p), True)[1],
    )
    assert bad_root_rec.outcome == "aborted_pre_cutover"
    assert bad_root_rec.nginx_switched is False
    assert reload_calls == []

    # 3. Destructive drop_column & unguarded NOT NULL add_column migrations -> abort pre-cutover
    destructive_migration = (
        'revision = "0099_drop_legacy"\n'
        "def upgrade() -> None:\n"
        '    op.drop_column("jobs", "detail")\n'
        '    op.add_column("jobs", sa.Column("strict_col", sa.String(32), nullable=False))\n'
        "def downgrade() -> None:\n"
        "    pass\n"
    )
    audit_bad = audit_migration_expand_contract(destructive_migration)
    assert audit_bad.compatible_with_previous_release is False
    assert len(audit_bad.violations) == 2

    mig_abort_rec = execute_blue_green_rollout(
        release_tag="v0.6.2-bad-mig",
        previous_slot="blue",
        candidate_slot="green",
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=nginx_conf,
        topology=topology,
        migrations=destructive_migration,
        transport=_make_slot_transport(),
        reload_hook=lambda p: (reload_calls.append(p), True)[1],
    )
    assert mig_abort_rec.outcome == "aborted_pre_cutover"
    assert mig_abort_rec.nginx_switched is False
    assert reload_calls == []
    assert nginx_conf.read_text(encoding="utf-8") == blue_text

    # 4. Explicit contract-phase declaration with CONTRACT_MIN_RELEASE passes expand/contract gate
    contract_migration = (
        'revision = "0100_contract_cleanup"\n'
        'EXPAND_CONTRACT_PHASE = "contract"\n'
        'CONTRACT_MIN_RELEASE = "0.6.1"\n'
        "def upgrade() -> None:\n"
        '    op.drop_column("jobs", "detail")\n'
    )
    audit_contract = audit_migration_expand_contract(contract_migration)
    assert audit_contract.compatible_with_previous_release is True
    assert audit_contract.phase == "contract"
    assert audit_contract.contract_override_applied is True


def test_canary_breaches_trigger_auto_rollback_and_drill_hmac_receipt(tmp_path: Path) -> None:
    topology = BlueGreenTopology()
    nginx_conf = tmp_path / "video-studio.conf"
    blue_text = render_blue_green_nginx_config(
        NGINX_TEMPLATE,
        active_slot="blue",
        domain="studio.example.com",
        topology=topology,
    )
    nginx_conf.write_text(blue_text, encoding="utf-8")

    stopped_slots: list[str] = []
    reload_count = 0

    def count_reload(_path: Path) -> bool:
        nonlocal reload_count
        reload_count += 1
        return True

    # Canary p95 breach triggers automatic rollback to warm blue without stopping blue
    p95_rollback = execute_blue_green_rollout(
        release_tag="v0.6.3-slow",
        previous_slot="blue",
        candidate_slot="green",
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=nginx_conf,
        topology=topology,
        policy=RolloutPolicy(max_canary_p95_seconds=1.0),
        transport=_make_slot_transport(),
        canary_probe=CanarySample(
            total_requests=50,
            status_5xx=0,
            p95_seconds=2.4,
            candidate_worker_restarts=0,
        ),
        stop_retiring_slot_hook=lambda s: stopped_slots.append(s),
        reload_hook=count_reload,
    )
    assert p95_rollback.outcome == "rolled_back"
    assert p95_rollback.final_active_slot == "blue"
    assert p95_rollback.zero_downtime_preserved is True
    assert stopped_slots == []
    assert reload_count == 2  # 1 cutover to green + 1 cutback to warm blue
    assert validate_nginx_slot_config(nginx_conf.read_text(), expected_slot="blue", topology=topology).valid

    # End-to-end rollback drill receipt + HMAC verification & tamper rejection
    store = RolloutAuditStore(tmp_path / "drill.sqlite3")
    signing_key = "rollout-drill-signing-material-2026"
    drill_conf = tmp_path / "drill-nginx.conf"
    receipt = exercise_rollback_drill(
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=drill_conf,
        signing_secret=signing_key,
        store=store,
        scope_id="prod",
    )
    assert receipt.initial_slot == "blue"
    assert receipt.attempted_slot == "green"
    assert receipt.restored_slot == "blue"
    assert receipt.zero_downtime_preserved is True
    assert receipt.blue_worker_intact is True
    assert receipt.active_api_upstream == "127.0.0.1:8080"
    assert receipt.active_web_upstream == "127.0.0.1:3100"
    assert verify_rollout_drill_receipt(receipt, signing_secret=signing_key) is True
    assert verify_rollout_drill_receipt(receipt, signing_secret="wrong-secret") is False

    tampered = receipt.model_copy(update={"zero_downtime_preserved": False})
    assert verify_rollout_drill_receipt(tampered, signing_secret=signing_key) is False


def test_nginx_atomic_switch_rollback_security_invariants_and_symlink_guard(tmp_path: Path) -> None:
    topology = BlueGreenTopology()

    # 1. Domain directive injection attempts must fail with 422
    for injected_domain in (
        "",
        "studio.example.com; return 200",
        "studio.example.com\nallow all;",
        "studio.example.com { }",
        "studio.example.com # comment",
    ):
        with pytest.raises(ZeroDowntimeRolloutError) as dom_err:
            render_blue_green_nginx_config(
                NGINX_TEMPLATE,
                active_slot="blue",
                domain=injected_domain,
                topology=topology,
            )
        assert dom_err.value.status_code == 422

    valid_blue = render_blue_green_nginx_config(
        NGINX_TEMPLATE,
        active_slot="blue",
        domain="studio.example.com",
        topology=topology,
    )
    valid_green = render_blue_green_nginx_config(
        NGINX_TEMPLATE,
        active_slot="green",
        domain="studio.example.com",
        topology=topology,
    )

    # 2. Security invariant catches ($proxy_add_x_forwarded_for, missing 520m, /metrics ACL, snippet)
    xff_spoofable = valid_blue.replace("$remote_addr;", "$proxy_add_x_forwarded_for;", 1)
    assert validate_nginx_slot_config(xff_spoofable, expected_slot="blue", topology=topology).valid is False

    missing_520m = valid_blue.replace("client_max_body_size 520m;", "client_max_body_size 50m;", 1)
    assert validate_nginx_slot_config(missing_520m, expected_slot="blue", topology=topology).valid is False

    open_metrics = valid_blue.replace("deny all;", "", 1)
    assert validate_nginx_slot_config(open_metrics, expected_slot="blue", topology=topology).valid is False

    missing_sec_snippet = valid_blue.replace("include snippets/vs-security.conf;", "", 1)
    assert validate_nginx_slot_config(missing_sec_snippet, expected_slot="blue", topology=topology).valid is False

    # 3. config_test_hook failure leaves prior file completely untouched
    conf_path = tmp_path / "nginx.conf"
    conf_path.write_text(valid_blue, encoding="utf-8")

    with pytest.raises(ZeroDowntimeRolloutError) as test_hook_err:
        atomic_switch_nginx_slot(
            conf_path,
            rendered_config=valid_green,
            expected_slot="green",
            topology=topology,
            config_test_hook=lambda _tmp: False,
        )
    assert test_hook_err.value.status_code == 422
    assert conf_path.read_text(encoding="utf-8") == valid_blue

    # 4. reload_hook failure atomically restores exact prior config bytes
    reload_attempts = 0

    def fail_first_reload(_path: Path) -> bool:
        nonlocal reload_attempts
        reload_attempts += 1
        if reload_attempts == 1:
            raise RuntimeError("systemctl reload nginx failed")
        return True

    with pytest.raises(ZeroDowntimeRolloutError) as reload_err:
        atomic_switch_nginx_slot(
            conf_path,
            rendered_config=valid_green,
            expected_slot="green",
            topology=topology,
            reload_hook=fail_first_reload,
        )
    assert reload_err.value.status_code == 502
    assert reload_attempts == 2
    assert conf_path.read_text(encoding="utf-8") == valid_blue

    # 5. Symlinked config path or symlinked parent directory rejected with 422
    sym_conf = tmp_path / "symlink-nginx.conf"
    sym_conf.symlink_to(conf_path)
    with pytest.raises(ZeroDowntimeRolloutError) as sym_err:
        atomic_switch_nginx_slot(
            sym_conf,
            rendered_config=valid_green,
            expected_slot="green",
            topology=topology,
        )
    assert sym_err.value.status_code == 422

    real_dir = tmp_path / "real-sites"
    real_dir.mkdir()
    sym_dir = tmp_path / "symlink-sites"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(ZeroDowntimeRolloutError) as sym_dir_err:
        atomic_switch_nginx_slot(
            sym_dir / "video-studio.conf",
            rendered_config=valid_green,
            expected_slot="green",
            topology=topology,
        )
    assert sym_dir_err.value.status_code == 422


def test_rollout_audit_store_scope_isolation_and_ast_guards(tmp_path: Path) -> None:
    store = RolloutAuditStore(tmp_path / "audit.sqlite3")
    drill_conf = tmp_path / "drill.conf"
    receipt = exercise_rollback_drill(
        domain="studio.example.com",
        nginx_template=NGINX_TEMPLATE,
        nginx_config_path=drill_conf,
        signing_secret="audit-hmac-secret",
        store=store,
        scope_id="scope-one",
    )

    assert store.get_drill_receipt(receipt.drill_id, scope_id="scope-one").drill_id == receipt.drill_id
    assert store.get_rollout(receipt.rollout_id, scope_id="scope-one").rollout_id == receipt.rollout_id

    with pytest.raises(RolloutNotFoundError) as err_drill:
        store.get_drill_receipt(receipt.drill_id, scope_id="scope-two")
    assert err_drill.value.status_code == 404

    with pytest.raises(RolloutNotFoundError) as err_rollout:
        store.get_rollout(receipt.rollout_id, scope_id="scope-two")
    assert err_rollout.value.status_code == 404

    with pytest.raises(RolloutNotFoundError):
        store.delete_rollout(receipt.rollout_id, scope_id="scope-two")

    with pytest.raises(RolloutNotFoundError):
        store.get_rollout("nonexistent-rollout", scope_id="scope-one")

    # AST & token hygiene guard: stdlib + pydantic + httpx ONLY, zero uppercase env-prefix tokens
    module_path = REPO_ROOT / "src" / "video_studio" / "zero_downtime_rollout.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed_third_party = {"pydantic", "httpx"}
    banned_roots = {"cv2", "opencv", "scenedetect", "yaml", "sqlalchemy", "video_studio"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            if root not in allowed_third_party:
                # Must be Python stdlib module
                import sys

                assert root in sys.stdlib_module_names, f"disallowed import root: {root}"

    env_prefix = "".join(("V", "S", "_"))
    assert env_prefix not in source
    assert env_prefix not in Path(__file__).read_text(encoding="utf-8")
