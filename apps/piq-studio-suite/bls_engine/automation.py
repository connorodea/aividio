"""
Automation, Webhook Server, Idea Queue Scheduler, Resend Daily 9:00 AM Email Audit, & Todoist Sync (`automation.py`)

Provides:
1. `ScheduleQueue`: Persistent JSON queue (`~/.piq_cache/bls_automation/schedule_queue.json`) for queuing episode ideas across original series (`bush_mechanics`, `tucker_box_odyssey`, `council_wars`).
2. `WebhookServer`: HTTP server (`POST /webhook/idea`, `POST /webhook/run-next`, `GET /status`) so external triggers/automation (Zapier, n8n, Shortcuts, curl) can enqueue ideas and trigger autonomous builds.
3. `ResendAuditor`: Daily 9:00 AM pipeline audit emailer (`cpodea5@gmail.com`) via `/opt/homebrew/bin/resend` (with dry-run outbox fallback until `resend login` is completed).
4. `TodoistPlanner`: Syncs the 6-phase pipeline roadmap directly into Todoist via `/opt/homebrew/bin/todoist` once signed in.
"""
from __future__ import annotations

from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Dict, List, Optional

from .mspaint_canvas import MSPaintSceneRenderer
from .packaging_director import BLSPackagingDirector
from .story_writer import BLSScriptGenerator
from .video_assembler import BLSVideoAssembler

AUTOMATION_DIR = Path.home() / ".piq_cache" / "bls_automation"
QUEUE_PATH = AUTOMATION_DIR / "schedule_queue.json"
HISTORY_PATH = AUTOMATION_DIR / "production_history.json"
TODOIST_PLAN_PATH = AUTOMATION_DIR / "todoist_plan.json"
AUDIT_OUTBOX_DIR = AUTOMATION_DIR / "email_audits"
DEFAULT_AUDIT_EMAIL = "cpodea5@gmail.com"

DISTINCT_PIPELINE_PLAN: List[Dict[str, str]] = [
    {
        "phase": "Phase 1",
        "task": "[FF-Pipeline] Lock Structured JSON Blueprint (pipeline_blueprint.json) with 1px MS Paint spline physics, 6-viseme lip-sync, and 0-copyright-replica guardrails",
        "priority": "1",
    },
    {
        "phase": "Phase 2",
        "task": "[FF-Pipeline] Build Original Multi-Series Character Rigs (Barnaby the Red Bunyip, Kipper the Frill-Neck Lizard, Rusty the Shed Mechanic, Damo the Shire Ranger)",
        "priority": "1",
    },
    {
        "phase": "Phase 3",
        "task": "[FF-Pipeline] Install inline `ff` shebang CLI (/opt/homebrew/bin/ff) for one-line terminal execution (produce, queue, webhook, audit-email, todoist-sync)",
        "priority": "2",
    },
    {
        "phase": "Phase 4",
        "task": "[FF-Pipeline] Configure Webhook & Idea Queue Server (ff webhook --port 8787) to accept new series/episode prompts and trigger autonomous scheduled renders",
        "priority": "2",
    },
    {
        "phase": "Phase 5",
        "task": "[FF-Pipeline] Schedule Daily 9:00 AM Resend CLI Progress Audit to cpodea5@gmail.com (0 9 * * *)",
        "priority": "2",
    },
    {
        "phase": "Phase 6",
        "task": "[FF-Pipeline] Sync Pipeline Roadmap to Todoist account via todoist CLI once authenticated",
        "priority": "3",
    },
]


class ScheduleQueue:
    @classmethod
    def _load(cls) -> List[Dict]:
        AUTOMATION_DIR.mkdir(parents=True, exist_ok=True)
        if not QUEUE_PATH.exists():
            return []
        try:
            return json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return []

    @classmethod
    def _save(cls, items: List[Dict]) -> None:
        AUTOMATION_DIR.mkdir(parents=True, exist_ok=True)
        QUEUE_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")

    @classmethod
    def enqueue(cls, title: str, series_id: str = "tucker_box_odyssey", scheduled_for: Optional[str] = None) -> Dict:
        items = cls._load()
        entry = {
            "id": f"idea_{len(items) + 1:03d}_{int(datetime.now().timestamp())}",
            "title": title.strip(),
            "series_id": series_id.strip() or "tucker_box_odyssey",
            "status": "queued",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "scheduled_for": scheduled_for or "next_slot",
        }
        items.append(entry)
        cls._save(items)
        return entry

    @classmethod
    def list_queue(cls) -> List[Dict]:
        return cls._load()

    @classmethod
    def pop_next_queued(cls, offline: bool = False) -> Dict:
        from .cli import get_build_root, get_release_root

        items = cls._load()
        for item in items:
            if item.get("status") == "queued":
                item["status"] = "running"
                item["started_at"] = datetime.now().isoformat(timespec="seconds")
                cls._save(items)
                try:
                    MSPaintSceneRenderer.audit_against_reference()
                    script = BLSScriptGenerator.generate_episode(
                        item["title"],
                        series_id=item.get("series_id", "tucker_box_odyssey"),
                    )
                    build_dir = get_build_root(script.episode_slug)
                    render_info = BLSVideoAssembler.render_episode(script=script, build_dir=build_dir, offline=offline)
                    bundle_info = BLSPackagingDirector.bundle_release(
                        script=script,
                        build_dir=build_dir,
                        master_mp4=Path(render_info["master_mp4"]),
                        srt_path=Path(render_info["srt_path"]),
                        release_root=get_release_root(),
                    )
                    item["status"] = "completed"
                    item["completed_at"] = datetime.now().isoformat(timespec="seconds")
                    item["master_mp4"] = bundle_info["master_mp4"]
                    item["release_dir"] = bundle_info["release_dir"]
                    cls._save(items)
                    cls._append_history(item)
                    return item
                except Exception as e:
                    item["status"] = "failed"
                    item["error"] = str(e)
                    cls._save(items)
                    raise
        return {"status": "empty", "message": "No queued episode ideas found."}

    @classmethod
    def _append_history(cls, record: Dict) -> None:
        AUTOMATION_DIR.mkdir(parents=True, exist_ok=True)
        hist = []
        if HISTORY_PATH.exists():
            try:
                hist = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            except Exception:
                hist = []
        hist.append(record)
        HISTORY_PATH.write_text(json.dumps(hist, indent=2), encoding="utf-8")


class ResendAuditor:
    @staticmethod
    def _build_resend_env() -> Dict[str, str]:
        run_env = os.environ.copy()
        candidates = [
            Path.home() / ".env",
            Path(__file__).resolve().parent.parent / ".env",
            Path(__file__).resolve().parent / ".env",
        ]
        for env_file in candidates:
            try:
                if not env_file.exists():
                    continue
                for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[len("export "):].strip()
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in run_env:
                        run_env[k] = v
            except OSError:
                continue
        return run_env

    @classmethod
    def _resolve_sender(cls, resend_bin: str, run_env: Dict[str, str], from_email: Optional[str] = None) -> str:
        if from_email:
            return from_email
        if run_env.get("RESEND_FROM_EMAIL"):
            return run_env["RESEND_FROM_EMAIL"]
        if Path(resend_bin).exists() and run_env.get("RESEND_API_KEY"):
            try:
                dom_proc = subprocess.run(
                    [resend_bin, "domains", "list", "--json"],
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=10,
                )
                if dom_proc.returncode == 0 and dom_proc.stdout.strip():
                    parsed = json.loads(dom_proc.stdout.strip())
                    domains = parsed if isinstance(parsed, list) else parsed.get("data", [])
                    for d in domains:
                        if isinstance(d, dict) and d.get("status") == "verified" and d.get("name"):
                            return f"FF Pipeline Audit <audit@{d['name']}>"
            except Exception:
                pass
        return "onboarding@resend.dev"

    @classmethod
    def build_audit_report(cls) -> Dict:
        queue = ScheduleQueue.list_queue()
        queued_cnt = sum(1 for x in queue if x.get("status") == "queued")
        completed_cnt = sum(1 for x in queue if x.get("status") == "completed")
        failed_cnt = sum(1 for x in queue if x.get("status") == "failed")
        ref_audit = MSPaintSceneRenderer.audit_against_reference()

        build_root = Path.home() / ".piq_cache" / "bls_build_assets"
        rendered_episodes = sorted([p.name for p in build_root.glob("*") if (p / f"{p.name}_master.mp4").exists()]) if build_root.exists() else []

        return {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "recipient": DEFAULT_AUDIT_EMAIL,
            "engine": "bls_engine (ff CLI v2.0 - Original Cast & Multi-Series)",
            "queue_summary": {
                "queued": queued_cnt,
                "completed": completed_cnt,
                "failed": failed_cnt,
                "total_items": len(queue),
            },
            "queue_items": queue,
            "rendered_episodes": rendered_episodes,
            "forensic_style_audit": ref_audit,
        }

    @classmethod
    def send_daily_audit(cls, to_email: str = DEFAULT_AUDIT_EMAIL, from_email: Optional[str] = None) -> Dict:
        report = cls.build_audit_report()
        AUDIT_OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        html_path = AUDIT_OUTBOX_DIR / f"audit_{stamp}.html"
        json_path = AUDIT_OUTBOX_DIR / f"audit_{stamp}.json"
        json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        q = report["queue_summary"]
        fa = report["forensic_style_audit"]
        completed_titles = [f"{x.get('title')} ({x.get('series_id')})" for x in report["queue_items"] if x.get("status") == "completed"]
        queued_titles = [f"{x.get('title')} ({x.get('series_id')}, scheduled={x.get('scheduled_for')})" for x in report["queue_items"] if x.get("status") == "queued"]
        html_body = (
            f"<h2>FF MS-Paint Autonomous Pipeline — Daily 9:00 AM Audit</h2>"
            f"<p><b>Timestamp:</b> {report['timestamp']}</p>"
            f"<ul>"
            f"<li><b>Queued Ideas:</b> {q['queued']} | <b>Completed:</b> {q['completed']} | <b>Failed:</b> {q['failed']}</li>"
            f"<li><b>Completed Queue Episodes:</b> {', '.join(completed_titles) or 'None'}</li>"
            f"<li><b>Queued Webhook Ideas:</b> {', '.join(queued_titles) or 'None'}</li>"
            f"<li><b>Rendered Masters on Disk:</b> {', '.join(report['rendered_episodes']) or 'None'}</li>"
            f"<li><b>Forensic Style Gate:</b> 1px Pencil Ratio = {fa['clarence_cu']['1px_pencil_pct_strokes']}%, "
            f"Flat Bucket Fill = {fa['clarence_cu']['flat_bucket_pct']}%, Background Drift = {fa['background_drift_pixels']}px</li>"
            f"</ul>"
        )
        html_path.write_text(html_body, encoding="utf-8")

        resend_bin = shutil.which("resend") or "/opt/homebrew/bin/resend"
        run_env = cls._build_resend_env()
        sender = cls._resolve_sender(resend_bin=resend_bin, run_env=run_env, from_email=from_email)
        subject = f"[FF Pipeline Audit] {datetime.now().strftime('%Y-%m-%d')} — {len(report['rendered_episodes'])} Masters, {q['queued']} Queued"

        if Path(resend_bin).exists():
            cmd = [
                resend_bin, "emails", "send",
                "--from", sender,
                "--to", to_email,
                "--subject", subject,
                "--html-file", str(html_path),
                "--quiet",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, env=run_env)
            if proc.returncode == 0:
                resp_text = proc.stdout.strip()
                resp_obj: object = resp_text
                try:
                    resp_obj = json.loads(resp_text)
                except Exception:
                    pass
                receipt = {
                    "status": "sent",
                    "from": sender,
                    "to": to_email,
                    "audit_json": str(json_path),
                    "audit_html": str(html_path),
                    "response": resp_obj,
                }
                (AUDIT_OUTBOX_DIR / "latest_delivery_receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
                return receipt
            fallback_receipt = {
                "status": "staged_locally_pending_resend_auth",
                "from": sender,
                "to": to_email,
                "audit_json": str(json_path),
                "audit_html": str(html_path),
                "resend_note": proc.stderr.strip() or proc.stdout.strip(),
            }
            (AUDIT_OUTBOX_DIR / "latest_delivery_receipt.json").write_text(json.dumps(fallback_receipt, indent=2), encoding="utf-8")
            return fallback_receipt
        return {"status": "staged_locally", "to": to_email, "audit_json": str(json_path), "audit_html": str(html_path)}


class TodoistPlanner:
    @classmethod
    def save_local_plan(cls) -> Path:
        AUTOMATION_DIR.mkdir(parents=True, exist_ok=True)
        TODOIST_PLAN_PATH.write_text(json.dumps(DISTINCT_PIPELINE_PLAN, indent=2), encoding="utf-8")
        return TODOIST_PLAN_PATH

    @classmethod
    def sync_to_todoist(cls) -> Dict:
        plan_path = cls.save_local_plan()
        td_bin = shutil.which("td") or "/opt/homebrew/bin/td"
        cfg_file = Path.home() / ".config" / "todoist-cli" / "config.json"
        if not cfg_file.exists():
            return {
                "status": "ready_for_auth",
                "plan_path": str(plan_path),
                "tasks_prepared": len(DISTINCT_PIPELINE_PLAN),
                "auth_hint": "Run `td auth token <TOKEN>` then `ff todoist-sync`.",
            }
        # Reuse existing dedicated project (across all pages) or create it, using explicit id:<proj_id>
        proj_name = "FF MS-Paint Animation Pipeline"
        proj_id: Optional[str] = None
        list_res = subprocess.run([td_bin, "--no-spinner", "project", "list", "--all", "--json"], capture_output=True, text=True)
        if list_res.returncode == 0:
            try:
                projects = json.loads(list_res.stdout).get("results", [])
                for proj in projects:
                    if proj.get("name") == proj_name:
                        proj_id = proj.get("id")
                        break
            except Exception:
                pass
        if not proj_id:
            p_res = subprocess.run([td_bin, "--no-spinner", "project", "create", "--name", proj_name, "--json"], capture_output=True, text=True)
            if p_res.returncode == 0:
                try:
                    proj_id = json.loads(p_res.stdout).get("id")
                except Exception:
                    pass

        existing_by_content: Dict[str, Dict] = {}
        if proj_id:
            t_list = subprocess.run([td_bin, "--no-spinner", "task", "list", "--project", f"id:{proj_id}", "--all", "--json"], capture_output=True, text=True)
            if t_list.returncode == 0:
                try:
                    for t_obj in json.loads(t_list.stdout).get("results", []):
                        if t_obj.get("content"):
                            existing_by_content[t_obj["content"]] = t_obj
                except Exception:
                    pass

        added = []
        errors = []
        for idx, item in enumerate(DISTINCT_PIPELINE_PLAN):
            if item["task"] in existing_by_content:
                ex = existing_by_content[item["task"]]
                added.append({"id": ex.get("id"), "content": item["task"], "url": ex.get("url")})
                continue
            p_flag = f"p{item['priority']}"
            cmd = [
                td_bin, "--no-spinner", "task", "add",
                item["task"],
                "--priority", p_flag,
                "--description", f"{item['phase']} — Automated via `/Users/nate/ff todoist-sync`",
                "--order", str(idx),
                "--json",
            ]
            if proj_id:
                cmd.extend(["--project", f"id:{proj_id}"])
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0:
                try:
                    task_obj = json.loads(proc.stdout.strip())
                    added.append({"id": task_obj.get("id"), "content": item["task"], "url": task_obj.get("url")})
                except Exception:
                    added.append({"content": item["task"]})
            else:
                errors.append((proc.stderr or proc.stdout).strip())
        status = "synced" if added else "queued_for_retry_after_todoist_maintenance"
        receipt = {
            "status": status,
            "account": "connor@upscaledinc.com",
            "project": proj_name,
            "project_id": proj_id,
            "tasks_added": len(added),
            "tasks": added,
            "api_note": errors[0] if errors else None,
            "plan_path": str(plan_path),
        }
        (AUTOMATION_DIR / "todoist_sync_receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        return receipt


class _WebhookHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: Dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/status") or self.path == "/":
            self._send_json(200, {"status": "ok", "queue": ScheduleQueue.list_queue()})
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(body) if body else {}
        except Exception:
            data = {}

        if self.path.startswith("/webhook/idea"):
            title = data.get("title") or data.get("topic") or "The Haunted Chiko Roll"
            series_id = data.get("series_id", "tucker_box_odyssey")
            scheduled_for = data.get("scheduled_for")
            entry = ScheduleQueue.enqueue(title=title, series_id=series_id, scheduled_for=scheduled_for)
            if data.get("auto_run", False):
                res = ScheduleQueue.pop_next_queued(offline=bool(data.get("offline", False)))
                self._send_json(200, {"status": "completed", "result": res})
            else:
                self._send_json(201, {"status": "queued", "entry": entry})
        elif self.path.startswith("/webhook/run-next"):
            res = ScheduleQueue.pop_next_queued(offline=bool(data.get("offline", False)))
            self._send_json(200, res)
        else:
            self._send_json(404, {"error": "unknown_endpoint"})

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def serve_webhook(host: str = "127.0.0.1", port: int = 8787) -> None:
    srv = HTTPServer((host, port), _WebhookHandler)
    print(json.dumps({"status": "listening", "url": f"http://{host}:{port}", "endpoints": ["GET /status", "POST /webhook/idea", "POST /webhook/run-next"]}), flush=True)
    srv.serve_forever()
