"""Tests for multi-episode series arc DAG, lore consistency, handoff bridges, and playlist optimizer."""

from __future__ import annotations

import ast
import contextlib
import sqlite3
from pathlib import Path

import pytest

from video_studio.series_playlist_planner import (
    CanonicalEntityRecord,
    EpisodeSpec,
    SeriesMembershipConflictError,
    SeriesNotFoundError,
    SeriesPlannerValidationError,
    SeriesPlaylistStore,
    TransitionObservation,
    audit_series_lore_consistency,
    build_episode_handoff_bridges,
    compute_expected_session_watch_minutes,
    optimize_playlist_entry_order,
    validate_and_order_series_arc,
    verify_series_plan_receipt,
)


def test_validate_and_order_series_arc_kahn_tiebreak_cycle_witness_and_official_exclusivity() -> None:
    episodes = [
        EpisodeSpec(
            episode_id="ep_finale",
            video_id="ytVid000004",
            title="Orbital Reentry",
            synopsis="The crew executes atmospheric braking above the Pacific recovery zone.",
            prerequisite_episode_ids=("ep_mid_a", "ep_mid_b"),
            priority=50,
            expected_watch_minutes=8.5,
        ),
        EpisodeSpec(
            episode_id="ep_mid_b",
            video_id="ytVid000003",
            title="Telemetry Blackout",
            synopsis="Solar storm interference severs relay telemetry across ground stations.",
            prerequisite_episode_ids=("ep_pilot",),
            priority=20,
            expected_watch_minutes=7.0,
        ),
        EpisodeSpec(
            episode_id="ep_mid_a",
            video_id="ytVid000002",
            title="Docking Alignment",
            synopsis="Thruster calibration locks the transfer module onto the forward port.",
            prerequisite_episode_ids=("ep_pilot",),
            priority=10,
            expected_watch_minutes=6.5,
        ),
        EpisodeSpec(
            episode_id="ep_pilot",
            video_id="ytVid000001",
            title="Launch Window",
            synopsis="Countdown sequence clears booster ignition from Pad 39A.",
            prerequisite_episode_ids=(),
            priority=100,
            expected_watch_minutes=6.0,
        ),
    ]

    arc = validate_and_order_series_arc(
        series_id="series_apollo_next",
        playlist_title="Orbital Corridor",
        format_kind="longform",
        episodes=episodes,
        is_official_series_playlist=True,
    )
    assert [ep.episode_id for ep in arc.ordered_episodes] == [
        "ep_pilot",
        "ep_mid_a",
        "ep_mid_b",
        "ep_finale",
    ]
    assert [ep.part_label for ep in arc.ordered_episodes] == [
        "Part 1/4",
        "Part 2/4",
        "Part 3/4",
        "Part 4/4",
    ]

    # Cycle detection returns 422 with exact minimal cycle witness path (ep_b -> ep_c -> ep_b)
    cyclic_episodes = [
        EpisodeSpec(
            episode_id="ep_a",
            video_id="ytVidcyc001",
            title="Intro",
            synopsis="Opening setup.",
            prerequisite_episode_ids=(),
        ),
        EpisodeSpec(
            episode_id="ep_b",
            video_id="ytVidcyc002",
            title="Middle One",
            synopsis="Depends on C while also feeding D.",
            prerequisite_episode_ids=("ep_a", "ep_c"),
        ),
        EpisodeSpec(
            episode_id="ep_c",
            video_id="ytVidcyc003",
            title="Middle Two",
            synopsis="Depends directly on B, forming a 2-node minimal cycle.",
            prerequisite_episode_ids=("ep_b",),
        ),
        EpisodeSpec(
            episode_id="ep_d",
            video_id="ytVidcyc004",
            title="Longer Detour",
            synopsis="Longer 3-node loop ep_b -> ep_d -> ep_c -> ep_b.",
            prerequisite_episode_ids=("ep_b",),
        ),
    ]
    with pytest.raises(SeriesPlannerValidationError) as cyc_exc:
        validate_and_order_series_arc(
            series_id="series_cyclic",
            playlist_title="Broken Loop",
            format_kind="shorts",
            episodes=cyclic_episodes,
        )
    assert cyc_exc.value.status_code == 422
    assert cyc_exc.value.cycle_witness == ("ep_b", "ep_c", "ep_b")

    # Dangling prerequisite -> 422
    with pytest.raises(SeriesPlannerValidationError) as dang_exc:
        validate_and_order_series_arc(
            series_id="series_dangling",
            playlist_title="Missing Prereq",
            format_kind="shorts",
            episodes=[
                EpisodeSpec(
                    episode_id="ep_only",
                    video_id="ytViddng001",
                    title="Orphan",
                    synopsis="References non-existent prerequisite.",
                    prerequisite_episode_ids=("ep_ghost",),
                )
            ],
        )
    assert dang_exc.value.status_code == 422

    # Official Series Playlist exclusivity: video already in another official series -> 409
    with pytest.raises(SeriesMembershipConflictError) as dup_exc:
        validate_and_order_series_arc(
            series_id="series_second_official",
            playlist_title="Duplicate Official Claim",
            format_kind="longform",
            episodes=episodes,
            is_official_series_playlist=True,
            existing_official_video_registry={"ytVid000002": "series_apollo_next"},
        )
    assert dup_exc.value.status_code == 409


def test_audit_series_lore_consistency_contradictions_spoilers_and_3gram_repetition() -> None:
    ledger = [
        CanonicalEntityRecord(
            entity_id="ent_station",
            canonical_name="Helios Station",
            aliases=("Helios Outpost",),
            established_in_episode="ep_01",
            immutable_facts={"commissioned_year": 2034, "altitude_km": 420},
        ),
        CanonicalEntityRecord(
            entity_id="ent_cipher",
            canonical_name="Project Meridian",
            aliases=("Meridian Protocol",),
            established_in_episode="ep_03",
            spoiler_strict=True,
            immutable_facts={"director": "Dr. Vance"},
        ),
    ]

    clean_eps = [
        EpisodeSpec(
            episode_id="ep_01",
            video_id="ytLore00001",
            title="Orbit Insertion",
            synopsis="Helios Station begins modular assembly in low Earth orbit.",
            script_text="Engineers docked the core hull of Helios Station at 420 km altitude.",
            claimed_facts={"ent_station": {"commissioned_year": 2034, "altitude_km": 420}},
        ),
        EpisodeSpec(
            episode_id="ep_02",
            video_id="ytLore00002",
            title="Solar Array Unfurl",
            synopsis="Starboard photovoltaic wings bring full bus power online.",
            script_text="Thermal radiators stabilized coolant loops across all habitat rings.",
            prerequisite_episode_ids=("ep_01",),
            claimed_facts={"ent_station": {"altitude_km": 420}},
        ),
        EpisodeSpec(
            episode_id="ep_03",
            video_id="ytLore00003",
            title="Deep Archive",
            synopsis="Encrypted logs reveal Project Meridian under Dr. Vance.",
            script_text="Sublevel vaults unlocked the Meridian Protocol telemetry beacons.",
            prerequisite_episode_ids=("ep_02",),
            claimed_facts={"ent_cipher": {"director": "Dr. Vance"}},
        ),
    ]
    arc = validate_and_order_series_arc(
        series_id="series_helios",
        playlist_title="Helios Chronicles",
        format_kind="shorts",
        episodes=clean_eps,
    )
    clean_report = audit_series_lore_consistency(arc=arc, episodes=clean_eps, lore_ledger=ledger)
    assert clean_report.passed is True
    assert clean_report.status == "PASS"
    assert clean_report.findings == ()

    # Introduce: (a) premature spoiler mention in ep_01, (b) contradictory year 2041 in ep_02,
    # and (c) verbatim 3-gram repetition (> 0.45 Jaccard) between ep_02 and ep_03.
    repeated_passage = "solar array telemetry stabilized across every orbital bulkhead during eclipse window alpha"
    flawed_eps = [
        EpisodeSpec(
            episode_id="ep_01",
            video_id="ytLore00001",
            title="Orbit Insertion",
            synopsis="Helios Station launches alongside secret Project Meridian blueprints.",
            script_text="Crews aboard Helios Outpost already whispered about Meridian Protocol.",
            claimed_facts={"ent_station": {"commissioned_year": 2034}},
        ),
        EpisodeSpec(
            episode_id="ep_02",
            video_id="ytLore00002",
            title="Solar Array Unfurl",
            synopsis=repeated_passage,
            script_text=repeated_passage,
            prerequisite_episode_ids=("ep_01",),
            claimed_facts={"ent_station": {"commissioned_year": 2041}},
        ),
        EpisodeSpec(
            episode_id="ep_03",
            video_id="ytLore00003",
            title="Deep Archive",
            synopsis=repeated_passage,
            script_text=repeated_passage + " under Dr. Vance",
            prerequisite_episode_ids=("ep_02",),
            claimed_facts={"ent_cipher": {"director": "Dr. Vance"}},
        ),
    ]
    flawed_arc = validate_and_order_series_arc(
        series_id="series_helios_bad",
        playlist_title="Helios Flawed",
        format_kind="shorts",
        episodes=flawed_eps,
    )
    flawed_report = audit_series_lore_consistency(
        arc=flawed_arc,
        episodes=flawed_eps,
        lore_ledger=ledger,
    )
    assert flawed_report.passed is False
    assert flawed_report.status == "BLOCK"
    kinds = {f.kind for f in flawed_report.findings}
    assert "fact_contradiction" in kinds
    assert "premature_entity_reference" in kinds
    assert "premise_repetition" in kinds
    assert flawed_report.max_consecutive_jaccard_3gram > 0.45


def test_handoff_bridges_word_and_time_budgets_and_markov_session_watch_optimizer() -> None:
    episodes = [
        EpisodeSpec(
            episode_id="ep_root",
            video_id="ytOpt000001",
            title="The Reactor Crack",
            synopsis="Welcome back guys! Sensor seven spikes inside containment.",
            key_takeaway="Welcome back! Sensor seven spiked inside containment",
            next_tease="coolant valves jam shut at midnight",
            prerequisite_episode_ids=(),
            priority=10,
            expected_watch_minutes=4.0,
        ),
        EpisodeSpec(
            episode_id="ep_branch_low",
            video_id="ytOpt000002",
            title="Paperwork Audit",
            synopsis=" archival ledger review of old maintenance manifests.",
            key_takeaway="maintenance manifests hid three skipped inspections",
            next_tease="chief auditor uncovers altered signatures",
            prerequisite_episode_ids=("ep_root",),
            priority=10,
            expected_watch_minutes=3.0,
        ),
        EpisodeSpec(
            episode_id="ep_branch_high",
            video_id="ytOpt000003",
            title="Containment Vent",
            synopsis="Emergency turbine bypass prevents core pressure rupture.",
            key_takeaway="emergency turbine bypass held core pressure steady",
            next_tease="backup battery bus drops below ten percent",
            prerequisite_episode_ids=("ep_root",),
            priority=20,
            expected_watch_minutes=9.0,
        ),
    ]

    arc = validate_and_order_series_arc(
        series_id="series_reactor",
        playlist_title="Reactor Night",
        format_kind="shorts",
        episodes=episodes,
    )
    bridges = build_episode_handoff_bridges(arc=arc, episodes=episodes)
    assert len(bridges) == 3

    # Part 1 has no recap hook, and has a tight cliffhanger CTA pointing to Part 2
    assert bridges[0].part_number == 1
    assert bridges[0].recap_hook_text is None
    assert bridges[0].cliffhanger_outro_cta is not None
    assert len(bridges[0].cliffhanger_outro_cta.split()) <= 18
    assert "Part 2" in bridges[0].cliffhanger_outro_cta

    # Part 2 & Part 3 have tight recap hooks (<= 12 words, <= 3.0s, zero "welcome back" fluff)
    for bridge in bridges[1:]:
        assert bridge.recap_hook_text is not None
        assert len(bridge.recap_hook_text.split()) <= 12
        assert bridge.estimated_recap_duration_s <= 3.0
        assert "welcome back" not in bridge.recap_hook_text.lower()

    assert bridges[1].cliffhanger_outro_cta is not None
    assert len(bridges[1].cliffhanger_outro_cta.split()) <= 18
    assert "Part 3" in bridges[1].cliffhanger_outro_cta
    assert bridges[2].cliffhanger_outro_cta is None

    # Now optimize playlist entry order using Beta-smoothed session continuation transitions:
    # Default Kahn priority put ep_branch_low before ep_branch_high, which kills session continuation.
    # Historical data shows ep_root -> ep_branch_high retains 92% of viewers and ep_branch_high -> ep_branch_low
    # retains 85%, whereas ep_root -> ep_branch_low retains only 15%!
    transitions = [
        TransitionObservation(
            from_episode_id="ep_root",
            to_episode_id="ep_branch_high",
            starts=100,
            continuations=92,
        ),
        TransitionObservation(
            from_episode_id="ep_branch_high",
            to_episode_id="ep_branch_low",
            starts=100,
            continuations=85,
        ),
        TransitionObservation(
            from_episode_id="ep_root",
            to_episode_id="ep_branch_low",
            starts=100,
            continuations=15,
        ),
        TransitionObservation(
            from_episode_id="ep_branch_low",
            to_episode_id="ep_branch_high",
            starts=100,
            continuations=20,
        ),
    ]
    naive_watch = compute_expected_session_watch_minutes(
        ordered_episode_ids=("ep_root", "ep_branch_low", "ep_branch_high"),
        episodes=episodes,
        transitions=transitions,
    )
    opt_result = optimize_playlist_entry_order(
        episodes=episodes,
        transitions=transitions,
        alpha_prior=2.0,
        beta_prior=2.0,
    )
    assert opt_result.ordered_episode_ids == ("ep_root", "ep_branch_high", "ep_branch_low")
    assert opt_result.expected_session_watch_minutes > naive_watch + 5.0


def test_series_playlist_store_sqlite_wal_hmac_receipt_exclusivity_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "series_planner.sqlite3"
    hmac_key = b"series-playlist-hmac-signing-key-32bytes!"
    store = SeriesPlaylistStore(db_path=db_file, signing_key=hmac_key, key_id="series-v1")

    assert "signing-key" not in repr(store)
    assert "signing-key" not in str(store)
    assert "[REDACTED]" in repr(store)

    pragmas = store.pragmas_snapshot()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    episodes = [
        EpisodeSpec(
            episode_id="ep_1",
            video_id="ytSer000001",
            title="Cold Open",
            synopsis="Subsea cable sever triggers Atlantic reroute.",
            expected_watch_minutes=5.0,
        ),
        EpisodeSpec(
            episode_id="ep_2",
            video_id="ytSer000002",
            title="Repair Ship",
            synopsis="Grapnel recovery raises repeater housing from 3800 meters.",
            prerequisite_episode_ids=("ep_1",),
            expected_watch_minutes=6.5,
        ),
    ]
    ledger = [
        CanonicalEntityRecord(
            entity_id="ent_depth",
            canonical_name="Atlantic Repeater",
            established_in_episode="ep_1",
            immutable_facts={"depth_m": 3800},
        )
    ]

    receipt, replayed = store.save_series_plan(
        tenant_id="tenant_ocean",
        series_id="series_cable_01",
        playlist_title="Deep Cable",
        format_kind="longform",
        episodes=episodes,
        lore_ledger=ledger,
        transitions=(),
        is_official_series_playlist=True,
        idempotency_key="idem_ser_001",
        created_at_unix=1_780_100_000,
    )
    assert replayed is False
    assert verify_series_plan_receipt(receipt, signing_key=hmac_key) is True

    # Idempotent replay returns identical receipt with replayed=True
    replay_rcpt, replay_flag = store.save_series_plan(
        tenant_id="tenant_ocean",
        series_id="series_cable_01",
        playlist_title="Deep Cable",
        format_kind="longform",
        episodes=episodes,
        lore_ledger=ledger,
        transitions=(),
        is_official_series_playlist=True,
        idempotency_key="idem_ser_001",
        created_at_unix=1_780_100_999,
    )
    assert replay_flag is True
    assert replay_rcpt == receipt

    # Duplicate video_id across a SECOND official series playlist in same tenant -> 409
    with pytest.raises(SeriesMembershipConflictError) as excl_exc:
        store.save_series_plan(
            tenant_id="tenant_ocean",
            series_id="series_cable_02",
            playlist_title="Competing Official Series",
            format_kind="longform",
            episodes=[
                EpisodeSpec(
                    episode_id="ep_dup",
                    video_id="ytSer000002",
                    title="Reused Video",
                    synopsis="Tries to claim ytSer000002 into second official series.",
                )
            ],
            lore_ledger=(),
            transitions=(),
            is_official_series_playlist=True,
            idempotency_key="idem_ser_002",
        )
    assert excl_exc.value.status_code == 409

    # Cross-tenant isolation -> 404
    with pytest.raises(SeriesNotFoundError) as nf_exc:
        store.get_series_plan(tenant_id="tenant_other", series_id="series_cable_01")
    assert nf_exc.value.status_code == 404

    loaded_bundle = store.get_series_plan(tenant_id="tenant_ocean", series_id="series_cable_01")
    assert loaded_bundle.receipt == receipt
    assert [e.video_id for e in loaded_bundle.arc.ordered_episodes] == ["ytSer000001", "ytSer000002"]

    # Direct receipt tamper -> 422
    tampered = receipt.model_copy(
        update={"expected_session_watch_minutes": receipt.expected_session_watch_minutes + 10.0}
    )
    with pytest.raises(SeriesPlannerValidationError) as tamp_exc:
        verify_series_plan_receipt(tampered, signing_key=hmac_key)
    assert tamp_exc.value.status_code == 422

    # SQLite row tamper -> 422 on get_series_plan
    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "UPDATE series_arc_plans SET expected_session_watch_minutes = 999.0 WHERE series_id = ?",
            ("series_cable_01",),
        )
        conn.commit()
    with pytest.raises(SeriesPlannerValidationError) as db_tamp_exc:
        store.get_series_plan(tenant_id="tenant_ocean", series_id="series_cable_01")
    assert db_tamp_exc.value.status_code == 422

    # Symlink DB path guard -> 422
    sym_db = tmp_path / "sym_series.sqlite3"
    sym_db.symlink_to(db_file)
    with pytest.raises(SeriesPlannerValidationError) as sym_exc:
        SeriesPlaylistStore(db_path=sym_db, signing_key=hmac_key)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    module_path = repo_root / "src" / "video_studio" / "series_playlist_planner.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    banned_roots = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        for mod_name in imported:
            top = mod_name.split(".")[0]
            assert top not in banned_roots, f"Banned import {mod_name}"
            assert "anim" not in mod_name.split("."), f"Forbidden anim import {mod_name}"
            assert mod_name != "video_studio.db", "Forbidden ORM import"
