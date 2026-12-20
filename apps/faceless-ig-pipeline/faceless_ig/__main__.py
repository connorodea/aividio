"""Command line interface for the worker, previews and operational checks."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from wsgiref.simple_server import make_server

from .affiliate import import_commissions
from .config import load_config
from .creative import render_card
from .engine import check_publisher_identity, collect_insights, generation_readiness, publisher_for, tick
from .operations import backup, reconcile, retry_blocked, set_paused, status
from .store import Store, worker_lock


def demo(output: Path, all_templates: bool = False) -> dict:
    from .creative_plan import TEMPLATE_IDS
    root = Path(__file__).resolve().parent.parent
    posts = json.loads((root / "examples" / "demo_posts.json").read_text())
    output.mkdir(parents=True, exist_ok=True)
    files = []
    for template in (TEMPLATE_IDS if all_templates else ("photo-headline",)):
        for index, post in enumerate(posts, 1):
            name = f"operator-daily-{index:02d}" + (f"-{template}" if all_templates else "")
            result = render_card(post["headline"], post["highlight"], post["brand"],
                                 post["category"], output / f"{name}.jpg",
                                 source_label=post["source_label"], template_id=template)
            (output / f"{name}.txt").write_text(post["caption"], encoding="utf-8")
            (output / f"{name}.json").write_text(json.dumps({"post": post, "layout": result},
                                                          indent=2, ensure_ascii=False), encoding="utf-8")
            files.append(str(output / f"{name}.jpg"))
    return {"demo_only": True, "published": False, "files": files}


def _saved_account_binding(config: dict, page_id: str) -> dict | None:
    """Read an existing binding without creating, migrating or binding state."""
    database = Path(config["data_dir"]) / "state.sqlite3"
    if not database.exists():
        return None
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        # Pre-binding databases may not have runtime_state yet. Diagnostics must
        # not migrate those databases simply to determine that no binding exists.
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_state'"
        ).fetchone()
        if not exists:
            return None
        row = connection.execute("SELECT value FROM runtime_state WHERE name=?",
                                 ("account_binding:" + page_id,)).fetchone()
        if row is None:
            return None
        binding = json.loads(row[0])
        if (not isinstance(binding, dict) or not isinstance(binding.get("id"), str)
                or not binding["id"]):
            raise ValueError("Stored account binding is invalid")
        return binding
    finally:
        connection.close()


def doctor(config: dict, live: bool = False) -> dict:
    checks = []

    def check(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    check("llm_api_key", os.getenv(config["llm"].get("api_key_env", "OPENAI_API_KEY")),
          "Set the configured LLM API key environment variable")
    check("llm_model", config["llm"].get("model"), "Choose a model available to your API account")
    images = config.get("images", {})
    photo_ready = (images.get("provider") == "editorial_graphic" or
                   bool(os.getenv(images.get("api_key_env", "PEXELS_API_KEY"))))
    check("image_provider", photo_ready, "Pexels key is required for photographic posts")
    check("public_media_origin", bool(config["public_base_url"]),
          "Public HTTPS URL must serve /media/<post-id>.jpg for Meta to fetch")
    check("graph_version", config.get("graph_api_version") or os.getenv("META_GRAPH_API_VERSION"),
          "Set a currently supported Meta Graph API version, such as vNN.0")
    for page in config["pages"]:
        if not page.get("enabled", True):
            continue
        account = page.get("instagram", {})
        account_id = account.get("account_id") or os.getenv(account.get("account_id_env", "IG_ACCOUNT_ID"))
        token = os.getenv(account.get("token_env", "IG_ACCESS_TOKEN"))
        check(f"{page['id']}:account", bool(account_id and token and account.get("expected_username")),
              "Set the account ID, token environment variable and expected_username")
        if live and account_id and token:
            try:
                publisher = publisher_for(config, page)
                identity = check_publisher_identity(page, publisher)
                binding = _saved_account_binding(config, page["id"])
                if binding and binding["id"] != identity["id"]:
                    check(f"{page['id']}:account_binding", False,
                          "This page is bound to a different Instagram account; use a new page ID")
                    continue
                check(f"{page['id']}:identity", True,
                      f"Connected Instagram username: {identity['username']}")
                quota = publisher.quota()
                check(f"{page['id']}:quota", quota.get("remaining", 0) > 0,
                      f"Remaining API publishing quota: {quota.get('remaining')}")
            except Exception as exc:
                check(f"{page['id']}:live_access", False, type(exc).__name__)
    return {"configured_for_generation": not generation_readiness(config),
            "configuration_checks_pass": all(c["ok"] for c in checks),
            "ready_for_live": live and all(c["ok"] for c in checks),
            "publishing_enabled": config.get("publishing_enabled", False),
            "live_checks_requested": live,
            "remaining_live_verification": "Run probe-media POST_ID to verify public JPEG bytes; separately authorize a test publication and paid-partnership label",
            "checks": checks}


def report(config: dict) -> dict:
    from .analytics import build_report
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    try:
        result = build_report(store, funnel_tracking_enabled=config.get("funnel_tracking", {}).get("enabled", True))
        events = [dict(r) for r in store.db.execute(
            "SELECT at,post_id,kind,detail FROM events ORDER BY id DESC LIMIT 20")]
        result["recent_events"] = events
        result["operations"] = status(config)
        return result
    finally:
        store.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Autonomous faceless Instagram editorial engine")
    parser.add_argument("--config", type=Path, default=Path(os.getenv("FGI_CONFIG", "config.json")))
    commands = parser.add_subparsers(dest="command", required=True)
    demo_parser = commands.add_parser("demo", help="Render three original offline examples, without publishing")
    demo_parser.add_argument("--output", type=Path, default=Path("examples/rendered"))
    demo_parser.add_argument("--all-templates", action="store_true", help="Render each example in all three layouts")
    doc_parser = commands.add_parser("doctor", help="Check setup; --live performs read-only Meta checks")
    doc_parser.add_argument("--live", action="store_true")
    probe_parser = commands.add_parser("probe-media", help="Read-only public HTTPS check for an existing saved JPEG")
    probe_parser.add_argument("post_id", help="Selected 16-character saved post ID")
    run_parser = commands.add_parser("run", help="Run persistent generation and publication loop")
    run_parser.add_argument("--once", action="store_true")
    commands.add_parser("queue", help="Show post IDs, states and slots")
    report_parser = commands.add_parser("report", help="Show observed metrics and imported commissions")
    report_parser.add_argument("--output", type=Path, help="Optional .json or .csv export")
    commands.add_parser("sync-insights", help="Read Instagram insights for eligible published posts")
    status_parser = commands.add_parser("status", help="Show worker heartbeat, pauses, budgets and retry state")
    status_parser.add_argument("--healthcheck", action="store_true")
    for operation in ("pause", "resume"):
        sub = commands.add_parser(operation, help=f"{operation.title()} all pages or one page")
        sub.add_argument("--page", help="Configured page ID; omitted means global scope")
    backup_parser = commands.add_parser("backup", help="Consistent state/media backup; stop the worker first")
    backup_parser.add_argument("--output", required=True, type=Path)
    inspect_parser = commands.add_parser("inspect-backup", help="Validate a backup archive without installing it or needing config")
    inspect_parser.add_argument("archive", type=Path)
    restore_parser = commands.add_parser("restore-backup", help="Restore verified state into a new/empty directory, globally paused")
    restore_parser.add_argument("archive", type=Path)
    restore_parser.add_argument("--destination", required=True, type=Path)
    commands.add_parser("repair-exports", help="Repair caption/JSON files from queue records without generation or publication")
    reconcile_parser = commands.add_parser("reconcile", help="Verify and bind an existing remote media ID; never republishes")
    reconcile_parser.add_argument("post_id")
    reconcile_parser.add_argument("--media-id", required=True)
    retry_parser = commands.add_parser("retry-blocked", help="Recheck a definitive rejection while its publishing window is open")
    retry_parser.add_argument("post_id")
    commission_parser = commands.add_parser("import-commissions", help="Import real commission CSV records")
    commission_parser.add_argument("file", type=Path)
    serve_parser = commands.add_parser("serve-dev", help="Local-only bio and media preview")
    serve_parser.add_argument("--port", type=int, default=8181)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "demo":
            result = demo(args.output, args.all_templates)
        elif args.command in {"inspect-backup", "restore-backup"}:
            from .backup_restore import inspect_backup, restore_backup
            result = (inspect_backup(args.archive) if args.command == "inspect-backup"
                      else restore_backup(args.archive, args.destination))
        else:
            config = load_config(args.config)
            if args.command == "doctor":
                result = doctor(config, args.live)
            elif args.command == "probe-media":
                from .media_probe import probe_public_media
                result = probe_public_media(config, args.post_id)
            elif args.command == "queue":
                store = Store(Path(config["data_dir"]) / "state.sqlite3")
                try:
                    result = [{k: row[k] for k in ("id", "page_id", "slot", "status", "offer_id", "media_id")}
                              for row in store.rows()]
                finally:
                    store.close()
            elif args.command == "report":
                result = report(config)
                if args.output:
                    from .analytics import export_report
                    export_report(result, args.output)
            elif args.command == "status":
                result = status(config)
                if args.healthcheck:
                    print(json.dumps({"worker_alive": result["worker_alive"]}))
                    return 0 if result["worker_alive"] else 1
            elif args.command in {"pause", "resume"}:
                result = set_paused(config, args.command == "pause", args.page)
            elif args.command == "backup":
                result = backup(config, args.output)
            elif args.command == "repair-exports":
                from .exports import repair_exports
                result = repair_exports(config)
            elif args.command == "sync-insights":
                result = collect_insights(config, force=True)
            elif args.command == "reconcile":
                result = reconcile(config, args.post_id, args.media_id)
            elif args.command == "retry-blocked":
                result = retry_blocked(config, args.post_id)
            elif args.command == "import-commissions":
                store = Store(Path(config["data_dir"]) / "state.sqlite3")
                try:
                    result = {"rows_imported": import_commissions(store, args.file)}
                finally:
                    store.close()
            elif args.command == "serve-dev":
                from .web import create_app
                with make_server("127.0.0.1", args.port, create_app(config)) as server:
                    print(f"Local preview: http://127.0.0.1:{args.port}", flush=True)
                    server.serve_forever()
                return 0
            else:
                stop = threading.Event()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(sig, lambda *_: stop.set())
                locked_data_dir = config["data_dir"]
                with worker_lock(Path(locked_data_dir)):
                    while True:
                        # Reload public configuration; secrets remain supplied by the process.
                        config = load_config(args.config)
                        if config["data_dir"] != locked_data_dir:
                            raise ValueError("data_dir changed while running; restart the worker to acquire the new lock")
                        result = tick(config)
                        print(json.dumps(result, ensure_ascii=False), flush=True)
                        if args.once:
                            return 1 if result["errors"] else 0
                        if stop.wait(config.get("tick_seconds", 60)):
                            return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        return 130
    except (FileNotFoundError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Operation failed: {type(exc).__name__}. Check the redacted audit log.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
