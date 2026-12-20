#!/Users/nate/.gemini/venv/bin/python
"""
Gitamesh Cross-Machine Wrapper & GitHub Relay Engine.

Unifies:
1. Official `@gitamesh/cli`, `@gitamesh/daemon`, and `@gitamesh/mcp-server`
   from Connor O'Dea's monorepo (`/Users/nate/gitamesh` / `connorodea/gitamesh`).
2. Live Network P2P Agent Messaging (`0.0.0.0:<port>`, default `8790`) over
   LAN / VPN / Tailscale with SHA-256 hashed Bearer token auth (`chmod 600`
   `~/.gitamesh/credentials.json`) + WebSocket `/v1/events/stream`.
3. GitHub-Synced Cross-Network Relay (`connorodea/gitamesh-hub`) via `gh` /
   `git` so `nate` and `connor` coding agents can message, hand off tasks,
   and sync across ANY internet connection with strict secret redaction.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_PORT = 8790
DEFAULT_BIND_HOST = "0.0.0.0"

NATIVE_SUBCOMMANDS = {
    "init",
    "doctor",
    "status",
    "repo",
    "agent",
    "task",
    "msg",
    "lock",
}

SECRET_PATTERNS = [
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gho_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgm_[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bre_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"(?i)(RESEND_API_KEY|TODOIST_API_TOKEN|FISH_API_KEY|GITAMESH_TOKEN)\s*=\s*\S+"),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def state_dir() -> Path:
    d = Path(os.environ.get("GITAMESH_HOME", str(Path.home() / ".gitamesh")))
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def find_node_bin() -> str:
    for candidate in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "node"


def find_monorepo_root() -> Path:
    env_root = os.environ.get("GITAMESH_MONOREPO")
    if env_root and Path(env_root).exists():
        return Path(env_root)
    cfg = load_node_config()
    if cfg.get("monorepo_root") and Path(cfg["monorepo_root"]).exists():
        return Path(cfg["monorepo_root"])
    for candidate in (
        Path.home() / "gitamesh",
        Path.home() / "code" / "gitamesh",
        Path.home() / "Developer" / "gitamesh",
    ):
        if (candidate / "packages" / "cli").exists():
            return candidate
    return Path.home() / "gitamesh"


def find_hub_root() -> Path:
    env_hub = os.environ.get("GITAMESH_HUB_DIR")
    if env_hub:
        return Path(env_hub)
    cfg = load_node_config()
    if cfg.get("hub_dir"):
        return Path(cfg["hub_dir"])
    return Path.home() / "gitamesh-hub"


def credentials_path() -> Path:
    return state_dir() / "credentials.json"


def node_config_path() -> Path:
    return state_dir() / "node_config.json"


def load_credentials() -> Dict[str, Any]:
    p = credentials_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_credentials(data: Dict[str, Any]) -> None:
    p = credentials_path()
    tmp = p.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    tmp.replace(p)
    os.chmod(p, 0o600)


def load_node_config() -> Dict[str, Any]:
    p = node_config_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_node_config(data: Dict[str, Any]) -> None:
    p = node_config_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def local_node_name() -> str:
    if os.environ.get("GITAMESH_NODE"):
        return os.environ["GITAMESH_NODE"].strip().lower()
    cfg = load_node_config()
    if cfg.get("node"):
        return str(cfg["node"]).strip().lower()
    user = os.environ.get("USER", "").strip().lower()
    return user if user in ("nate", "connor") else (user or socket.gethostname().split(".")[0].lower())


def discover_ips() -> Dict[str, Optional[str]]:
    lan_ip: Optional[str] = None
    tailscale_ip: Optional[str] = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            lan_ip = ip
        s.close()
    except Exception:
        pass
    if not lan_ip:
        try:
            out = subprocess.check_output(["ipconfig", "getifaddr", "en0"], stderr=subprocess.DEVNULL, text=True).strip()
            if out:
                lan_ip = out
        except Exception:
            pass
    for ts_bin in ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "tailscale"):
        try:
            out = subprocess.check_output([ts_bin, "ip", "-4"], stderr=subprocess.DEVNULL, text=True).strip()
            first = out.splitlines()[0].strip() if out else ""
            if first.startswith("100."):
                tailscale_ip = first
                break
        except Exception:
            continue
    return {"lan_ip": lan_ip, "tailscale_ip": tailscale_ip}


def contains_secret(text: str) -> Optional[str]:
    for pat in SECRET_PATTERNS:
        m = pat.search(text)
        if m:
            return pat.pattern
    return None


def resolve_daemon_env() -> Tuple[str, str, int]:
    cfg = load_node_config()
    creds = load_credentials()
    port = int(os.environ.get("GITAMESH_PORT") or cfg.get("port") or DEFAULT_PORT)
    daemon_url = (
        os.environ.get("GITAMESH_DAEMON_URL")
        or os.environ.get("GITAMESH_URL")
        or cfg.get("daemon_url")
        or f"http://127.0.0.1:{port}"
    )
    token = os.environ.get("GITAMESH_TOKEN") or creds.get("admin_token") or ""
    return daemon_url.rstrip("/"), token, port


def build_child_env() -> Dict[str, str]:
    env = os.environ.copy()
    daemon_url, token, port = resolve_daemon_env()
    env.setdefault("GITAMESH_DAEMON_URL", daemon_url)
    env.setdefault("GITAMESH_URL", daemon_url)
    env.setdefault("GITAMESH_PORT", str(port))
    if token and "GITAMESH_TOKEN" not in env:
        env["GITAMESH_TOKEN"] = token
    return env


def http_json(
    method: str,
    url: str,
    token: str = "",
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 4.0,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Any]:
    headers: Dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    data_bytes: Optional[bytes] = None
    if body is not None:
        data_bytes = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {"error": str(exc)}
        except Exception:
            parsed = {"error": raw or str(exc)}
        return exc.code, parsed
    except Exception as exc:
        return 0, {"error": str(exc)}


def daemon_healthy(daemon_url: str) -> bool:
    code, body = http_json("GET", f"{daemon_url}/healthz", timeout=1.5)
    return code == 200 and isinstance(body, dict)


def ensure_admin_token(monorepo: Path, db_path: Path) -> str:
    creds = load_credentials()
    existing = creds.get("admin_token")
    daemon_url, _, _ = resolve_daemon_env()
    if existing and daemon_healthy(daemon_url):
        code, _ = http_json("GET", f"{daemon_url}/v1/agents", token=existing, timeout=2.0)
        if code == 200:
            return existing
    if existing and not db_path.exists():
        # DB was recreated; mint fresh token so hash matches SQLite tokens table
        existing = None
    if existing:
        return existing

    pnpm_bin = "/opt/homebrew/bin/pnpm" if Path("/opt/homebrew/bin/pnpm").exists() else "pnpm"
    pnpm_env = os.environ.copy()
    pnpm_env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] = "0"
    out = subprocess.check_output(
        [
            pnpm_bin,
            "--config.manage-package-manager-versions=false",
            "--dir",
            str(monorepo),
            "--filter",
            "@gitamesh/daemon",
            "mint-token",
            "--",
            "--db",
            str(db_path),
            "--scopes",
            "admin",
        ],
        env=pnpm_env,
        stderr=subprocess.STDOUT,
        text=True,
    )
    token_val = ""
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("gm_") or s.startswith("gtm_"):
            token_val = s
            break
    if not token_val:
        raise RuntimeError("Failed to mint Gitamesh bootstrap admin token")
    creds["admin_token"] = token_val
    creds["db_path"] = str(db_path)
    creds["minted_at"] = utc_now_iso()
    save_credentials(creds)
    return token_val


def ensure_agents_registered(daemon_url: str, token: str, peers: List[str]) -> Dict[str, str]:
    code, resp = http_json("GET", f"{daemon_url}/v1/agents", token=token)
    by_name: Dict[str, str] = {}
    items = resp.get("agents", resp) if isinstance(resp, dict) else resp
    if isinstance(items, list):
        for ag in items:
            if isinstance(ag, dict) and ag.get("display_name") and ag.get("agent_id"):
                by_name[str(ag["display_name"]).lower()] = str(ag["agent_id"])

    for name in peers:
        key = name.lower()
        if key not in by_name:
            idem = f"register-peer-{key}-v1"
            c2, r2 = http_json(
                "POST",
                f"{daemon_url}/v1/agents",
                token=token,
                body={
                    "display_name": key,
                    "runtime": "gitamesh-node",
                    "capabilities": ["code", "git", "p2p-mesh", "github-relay"],
                },
                extra_headers={"Idempotency-Key": idem},
            )
            ag_obj = r2.get("agent", r2) if isinstance(r2, dict) else {}
            if c2 in (200, 201) and isinstance(ag_obj, dict) and ag_obj.get("agent_id"):
                by_name[key] = str(ag_obj["agent_id"])
        if key in by_name and key == local_node_name():
            http_json("POST", f"{daemon_url}/v1/agents/{by_name[key]}/heartbeat", token=token, body={})

    cfg = load_node_config()
    cfg["agent_ids"] = by_name
    save_node_config(cfg)
    return by_name


def update_hub_peer_card(hub: Path, node: str, port: int, agent_id: str = "") -> Optional[Path]:
    if not (hub / ".git").exists():
        return None
    peers_dir = hub / ".gitamesh" / "peers"
    peers_dir.mkdir(parents=True, exist_ok=True)
    ips = discover_ips()
    lan_url = f"http://{ips['lan_ip']}:{port}" if ips.get("lan_ip") else None
    ts_url = f"http://{ips['tailscale_ip']}:{port}" if ips.get("tailscale_ip") else None
    card = {
        "node": node,
        "hostname": socket.gethostname(),
        "agent_id": agent_id,
        "port": port,
        "lan_ip": ips.get("lan_ip"),
        "tailscale_ip": ips.get("tailscale_ip"),
        "lan_daemon_url": lan_url,
        "tailscale_daemon_url": ts_url,
        "updated_at": utc_now_iso(),
    }
    card_path = peers_dir / f"{node}.json"
    card_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    return card_path


def git_hub_pull(hub: Path) -> bool:
    if not (hub / ".git").exists():
        return False
    res = subprocess.run(
        ["git", "-C", str(hub), "pull", "--rebase", "--autostash", "-q", "origin", "main"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def git_hub_commit_and_push(hub: Path, commit_msg: str, paths: List[str]) -> Tuple[bool, str]:
    if not (hub / ".git").exists():
        return False, "gitamesh-hub not cloned"
    subprocess.run(["git", "-C", str(hub), "add", "--"] + paths, check=False, capture_output=True)
    diff = subprocess.run(["git", "-C", str(hub), "diff", "--cached", "--quiet"], capture_output=True)
    if diff.returncode == 0:
        return True, "clean (nothing new to push)"
    c_res = subprocess.run(
        ["git", "-C", str(hub), "commit", "-q", "-m", commit_msg],
        capture_output=True,
        text=True,
    )
    if c_res.returncode != 0:
        return False, c_res.stderr.strip() or "git commit failed"
    for _ in range(2):
        p_res = subprocess.run(
            ["git", "-C", str(hub), "push", "-q", "origin", "main"],
            capture_output=True,
            text=True,
        )
        if p_res.returncode == 0:
            sha = subprocess.check_output(
                ["git", "-C", str(hub), "rev-parse", "--short", "HEAD"], text=True
            ).strip()
            return True, sha
        git_hub_pull(hub)
    return False, p_res.stderr.strip() or "git push failed"


def cmd_serve(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="gitamesh serve", description="Manage the Gitamesh P2P HTTP/WebSocket daemon")
    parser.add_argument("--host", default=os.environ.get("GITAMESH_BIND_HOST", DEFAULT_BIND_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GITAMESH_PORT", DEFAULT_PORT)))
    parser.add_argument("--node", default=None, help="Local node name (e.g. nate or connor)")
    parser.add_argument("--foreground", action="store_true", help="Run in foreground instead of background daemon")
    parser.add_argument("--stop", action="store_true", help="Stop running background daemon")
    parser.add_argument("--status", action="store_true", help="Check daemon health and listener status")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt")
    args = parser.parse_args(argv)

    sdir = state_dir()
    pid_file = sdir / "daemon.pid"
    log_file = sdir / "daemon.log"
    db_path = sdir / "gitamesh.db"
    monorepo = find_monorepo_root()
    daemon_entry = monorepo / "apps" / "daemon" / "dist" / "index.js"

    if args.stop:
        stopped = False
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, signal.SIGTERM)
                stopped = True
            except Exception:
                pass
            pid_file.unlink(missing_ok=True)
        out = {"ok": True, "stopped": stopped}
        print(json.dumps(out) if args.json else f"gitamesh daemon stopped ({stopped})")
        return 0

    node_name = (args.node or local_node_name()).lower()
    local_url = f"http://127.0.0.1:{args.port}"

    if args.status:
        healthy = daemon_healthy(local_url)
        ips = discover_ips()
        pid = int(pid_file.read_text().strip()) if pid_file.exists() else None
        payload = {
            "ok": healthy,
            "node": node_name,
            "bind_host": args.host,
            "port": args.port,
            "local_url": local_url,
            "lan_url": f"http://{ips['lan_ip']}:{args.port}" if ips.get("lan_ip") else None,
            "tailscale_url": f"http://{ips['tailscale_ip']}:{args.port}" if ips.get("tailscale_ip") else None,
            "pid": pid,
            "db_path": str(db_path),
        }
        print(json.dumps(payload, indent=2) if args.json else json.dumps(payload))
        return 0 if healthy else 1

    if not daemon_entry.exists():
        print(f"error: {daemon_entry} not built yet. Run pnpm install && pnpm -r build in {monorepo}", file=sys.stderr)
        return 1

    token = ensure_admin_token(monorepo, db_path)
    cfg = load_node_config()
    cfg.update(
        {
            "node": node_name,
            "bind_host": args.host,
            "port": args.port,
            "daemon_url": local_url,
            "monorepo_root": str(monorepo),
            "hub_dir": str(find_hub_root()),
        }
    )
    save_node_config(cfg)

    env = os.environ.copy()
    env["GITAMESH_BIND_HOST"] = args.host
    env["GITAMESH_PORT"] = str(args.port)
    env["GITAMESH_STORAGE_DRIVER"] = env.get("GITAMESH_STORAGE_DRIVER", "sqlite")
    env["GITAMESH_DB_PATH"] = str(db_path)

    node_bin = find_node_bin()
    if args.foreground:
        os.execve(node_bin, [node_bin, str(daemon_entry)], env)

    if daemon_healthy(local_url):
        agents = ensure_agents_registered(local_url, token, ["nate", "connor"])
        ips = discover_ips()
        res = {
            "ok": True,
            "already_running": True,
            "node": node_name,
            "bind": f"{args.host}:{args.port}",
            "local_url": local_url,
            "lan_url": f"http://{ips['lan_ip']}:{args.port}" if ips.get("lan_ip") else None,
            "tailscale_url": f"http://{ips['tailscale_ip']}:{args.port}" if ips.get("tailscale_ip") else None,
            "agents": agents,
        }
        print(json.dumps(res, indent=2) if args.json else json.dumps(res))
        return 0

    with open(log_file, "ab") as lf:
        proc = subprocess.Popen(
            [node_bin, str(daemon_entry)],
            env=env,
            stdout=lf,
            stderr=lf,
            start_new_session=True,
        )
    pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")

    ready = False
    for _ in range(30):
        if daemon_healthy(local_url):
            ready = True
            break
        time.sleep(0.15)

    if not ready:
        print(f"error: daemon failed to become healthy on {local_url}; check {log_file}", file=sys.stderr)
        return 1

    agents = ensure_agents_registered(local_url, token, ["nate", "connor"])
    hub = find_hub_root()
    update_hub_peer_card(hub, node_name, args.port, agent_id=agents.get(node_name, ""))
    ips = discover_ips()
    res = {
        "ok": True,
        "pid": proc.pid,
        "node": node_name,
        "bind": f"{args.host}:{args.port}",
        "local_url": local_url,
        "lan_url": f"http://{ips['lan_ip']}:{args.port}" if ips.get("lan_ip") else None,
        "tailscale_url": f"http://{ips['tailscale_ip']}:{args.port}" if ips.get("tailscale_ip") else None,
        "agents": agents,
        "credentials_file": str(credentials_path()),
        "token_redacted": f"****{token[-4:]}" if len(token) >= 4 else "****",
    }
    print(json.dumps(res, indent=2) if args.json else json.dumps(res))
    return 0


def resolve_agent_map(daemon_url: str, token: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Returns (name_to_id, id_to_name)."""
    cfg = load_node_config()
    name_to_id: Dict[str, str] = dict(cfg.get("agent_ids") or {})
    if daemon_healthy(daemon_url) and token:
        name_to_id = ensure_agents_registered(daemon_url, token, ["nate", "connor"])
    id_to_name = {v: k for k, v in name_to_id.items()}
    return name_to_id, id_to_name


def cmd_peers(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="gitamesh peers", description="List live P2P daemon agents and GitHub-synced peer nodes")
    parser.add_argument("--sync", action="store_true", help="Pull latest peer cards from gitamesh-hub first")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    daemon_url, token, port = resolve_daemon_env()
    hub = find_hub_root()
    if args.sync:
        git_hub_pull(hub)

    live_agents: List[Dict[str, Any]] = []
    healthy = daemon_healthy(daemon_url)
    if healthy and token:
        ensure_agents_registered(daemon_url, token, ["nate", "connor"])
        code, resp = http_json("GET", f"{daemon_url}/v1/agents", token=token)
        if code == 200:
            items = resp.get("agents", resp) if isinstance(resp, dict) else resp
            if isinstance(items, list):
                live_agents = items

    hub_peers: List[Dict[str, Any]] = []
    peers_dir = hub / ".gitamesh" / "peers"
    if peers_dir.exists():
        for p in sorted(peers_dir.glob("*.json")):
            try:
                hub_peers.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass

    ips = discover_ips()
    payload = {
        "ok": True,
        "local_node": local_node_name(),
        "daemon_healthy": healthy,
        "daemon_url": daemon_url,
        "lan_url": f"http://{ips['lan_ip']}:{port}" if ips.get("lan_ip") else None,
        "tailscale_url": f"http://{ips['tailscale_ip']}:{port}" if ips.get("tailscale_ip") else None,
        "live_agents": live_agents,
        "github_hub_peers": hub_peers,
        "hub_dir": str(hub),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Node: {payload['local_node']} | Daemon: {'ONLINE' if healthy else 'OFFLINE'} ({daemon_url}, LAN: {payload['lan_url'] or 'n/a'})")
    print("Live Daemon Agents:")
    for ag in live_agents:
        print(
            f"  - {ag.get('display_name'):<10} id={ag.get('agent_id')} status={ag.get('status')} "
            f"heartbeat={ag.get('last_heartbeat_at')}"
        )
    print("GitHub Relay Peers (gitamesh-hub):")
    for hp in hub_peers:
        print(
            f"  - {hp.get('node'):<10} host={hp.get('hostname')} lan={hp.get('lan_daemon_url') or 'n/a'} "
            f"tailscale={hp.get('tailscale_daemon_url') or 'n/a'} updated={hp.get('updated_at')}"
        )
    return 0


def cmd_send(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gitamesh send",
        description="Send a message to a peer agent over BOTH live P2P HTTP daemon and GitHub cross-network relay",
    )
    parser.add_argument("--to", required=True, help="Recipient node/display-name (connor, nate, all) or agent_id")
    parser.add_argument("--from", dest="sender", default=None, help="Sender node/display-name (defaults to local node)")
    parser.add_argument("--body", default=None, help="Message text (alternative to positional message)")
    parser.add_argument("--task-id", default=None, help="Optional task ID reference")
    parser.add_argument("--no-relay", action="store_true", help="Skip GitHub WAN relay push (LAN daemon only)")
    parser.add_argument("--peer-url", default=None, help="Optional remote peer daemon URL for direct HTTP forward")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt")
    parser.add_argument("message", nargs="*", help="Message body")
    args = parser.parse_args(argv)

    body_text = args.body if args.body is not None else " ".join(args.message).strip()
    if not body_text:
        print("error: message body cannot be empty", file=sys.stderr)
        return 2

    leaked = contains_secret(body_text)
    if leaked:
        print("error: refused to send/commit message matching secret pattern; strip credentials first.", file=sys.stderr)
        return 3

    sender_name = (args.sender or local_node_name()).lower()
    recipient_raw = args.to.strip()
    recipient_key = recipient_raw.lower()

    daemon_url, token, port = resolve_daemon_env()
    name_to_id, _ = resolve_agent_map(daemon_url, token)

    sender_id = name_to_id.get(sender_name, sender_name)
    recipient_id = "all" if recipient_key == "all" else name_to_id.get(recipient_key, recipient_raw)

    msg_uuid = f"gmsg_{uuid.uuid4().hex[:16]}"
    ts = utc_now_iso()

    daemon_result: Dict[str, Any] = {"delivered": False}
    if daemon_healthy(daemon_url) and token:
        payload: Dict[str, Any] = {"from": sender_id, "to": recipient_id, "body": body_text}
        if args.task_id:
            payload["task_id"] = args.task_id
        code, resp = http_json(
            "POST",
            f"{daemon_url}/v1/messages",
            token=token,
            body=payload,
            extra_headers={"Idempotency-Key": msg_uuid},
        )
        msg_obj = resp.get("message", resp) if isinstance(resp, dict) else {}
        daemon_result = {
            "delivered": code in (200, 201),
            "http_status": code,
            "message_id": msg_obj.get("message_id") if isinstance(msg_obj, dict) else None,
        }

    # Optional direct P2P forward if remote peer has a reachable LAN/Tailscale URL different from local
    direct_peer_result: Dict[str, Any] = {"attempted": False}
    peer_url = args.peer_url
    hub = find_hub_root()
    if not peer_url and recipient_key not in ("all", local_node_name()):
        peer_card_path = hub / ".gitamesh" / "peers" / f"{recipient_key}.json"
        if peer_card_path.exists():
            try:
                pcard = json.loads(peer_card_path.read_text(encoding="utf-8"))
                cand = pcard.get("tailscale_daemon_url") or pcard.get("lan_daemon_url")
                ips = discover_ips()
                my_urls = {
                    daemon_url,
                    f"http://{ips.get('lan_ip')}:{port}",
                    f"http://{ips.get('tailscale_ip')}:{port}",
                }
                if cand and cand not in my_urls:
                    peer_url = cand
            except Exception:
                pass
    if peer_url and token:
        direct_peer_result["attempted"] = True
        c_p, _ = http_json(
            "POST",
            f"{peer_url.rstrip('/')}/v1/messages",
            token=token,
            body={"from": sender_id, "to": recipient_id, "body": body_text},
            timeout=2.0,
            extra_headers={"Idempotency-Key": msg_uuid},
        )
        direct_peer_result["delivered"] = c_p in (200, 201)
        direct_peer_result["peer_url"] = peer_url

    relay_result: Dict[str, Any] = {"enabled": not args.no_relay, "pushed": False}
    if not args.no_relay and (hub / ".git").exists():
        git_hub_pull(hub)
        relay_dir = hub / ".gitamesh" / "relay"
        relay_dir.mkdir(parents=True, exist_ok=True)
        relay_file = relay_dir / "messages.jsonl"
        envelope = {
            "relay_id": msg_uuid,
            "daemon_message_id": daemon_result.get("message_id"),
            "created_at": ts,
            "from_node": sender_name,
            "from_agent_id": sender_id,
            "to_node": recipient_key,
            "to_agent_id": recipient_id,
            "task_id": args.task_id,
            "body": body_text,
        }
        with open(relay_file, "a", encoding="utf-8") as rf:
            rf.write(json.dumps(envelope) + "\n")
        update_hub_peer_card(hub, local_node_name(), port, agent_id=name_to_id.get(local_node_name(), ""))
        pushed, detail = git_hub_commit_and_push(
            hub,
            f"mesh({sender_name}->{recipient_key}): {msg_uuid}",
            [".gitamesh/relay/messages.jsonl", f".gitamesh/peers/{local_node_name()}.json"],
        )
        relay_result = {"enabled": True, "pushed": pushed, "commit": detail, "hub_dir": str(hub)}

    receipt = {
        "ok": bool(daemon_result.get("delivered") or relay_result.get("pushed")),
        "relay_id": msg_uuid,
        "from": sender_name,
        "to": recipient_key,
        "created_at": ts,
        "p2p_daemon": daemon_result,
        "direct_peer": direct_peer_result,
        "github_relay": relay_result,
    }
    print(json.dumps(receipt, indent=2) if args.json else json.dumps(receipt))
    return 0 if receipt["ok"] else 1


def load_relay_acks(hub: Path, node: str) -> set:
    ack_file = hub / ".gitamesh" / "relay" / "acks" / f"{node}.json"
    if not ack_file.exists():
        return set()
    try:
        data = json.loads(ack_file.read_text(encoding="utf-8"))
        return set(data.get("acked_ids", []))
    except Exception:
        return set()


def save_relay_acks(hub: Path, node: str, acked: set, push: bool = False) -> None:
    ack_dir = hub / ".gitamesh" / "relay" / "acks"
    ack_dir.mkdir(parents=True, exist_ok=True)
    ack_file = ack_dir / f"{node}.json"
    ack_file.write_text(
        json.dumps({"node": node, "updated_at": utc_now_iso(), "acked_ids": sorted(acked)}, indent=2) + "\n",
        encoding="utf-8",
    )
    if push:
        git_hub_commit_and_push(hub, f"mesh(ack): {node}", [f".gitamesh/relay/acks/{node}.json"])


def collect_inbox(
    node: str,
    include_all: bool = False,
    do_sync: bool = True,
    do_ack: bool = False,
) -> Dict[str, Any]:
    daemon_url, token, _ = resolve_daemon_env()
    hub = find_hub_root()
    pulled = git_hub_pull(hub) if do_sync and (hub / ".git").exists() else False

    name_to_id, id_to_name = resolve_agent_map(daemon_url, token)
    target_agent_id = name_to_id.get(node, node)

    merged: List[Dict[str, Any]] = []
    seen_keys: set = set()

    # 1. Live P2P Daemon messages
    if daemon_healthy(daemon_url) and token:
        qs = urllib.parse.urlencode(
            {"to": target_agent_id, **({} if include_all else {"unread": "true"})}
        )
        code, resp = http_json("GET", f"{daemon_url}/v1/messages?{qs}", token=token)
        if code == 200:
            msgs = resp.get("messages", resp) if isinstance(resp, dict) else resp
            if isinstance(msgs, list):
                for m in msgs:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("message_id", ""))
                    body = str(m.get("body", ""))
                    from_ag = str(m.get("from", ""))
                    from_node = id_to_name.get(from_ag, from_ag)
                    sig = hashlib.sha256(f"{from_node}:{body}:{m.get('created_at', '')[:16]}".encode()).hexdigest()[:16]
                    seen_keys.add(mid)
                    seen_keys.add(sig)
                    merged.append(
                        {
                            "id": mid,
                            "source": "p2p_daemon",
                            "from": from_node,
                            "from_agent_id": from_ag,
                            "to": node,
                            "created_at": m.get("created_at"),
                            "body": body,
                            "acked": target_agent_id in (m.get("acked_by") or []),
                        }
                    )
                    if do_ack and mid:
                        http_json("POST", f"{daemon_url}/v1/messages/{mid}/ack", token=token, body={"agent_id": target_agent_id})

    # 2. GitHub WAN Relay messages
    relay_file = hub / ".gitamesh" / "relay" / "messages.jsonl"
    acked_relay = load_relay_acks(hub, node)
    newly_acked = False
    if relay_file.exists():
        for line in relay_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                env = json.loads(line)
            except Exception:
                continue
            to_n = str(env.get("to_node", "")).lower()
            if to_n not in (node, "all"):
                continue
            rid = str(env.get("relay_id", ""))
            dmid = str(env.get("daemon_message_id") or "")
            is_acked = rid in acked_relay
            if not include_all and is_acked:
                continue
            from_n = str(env.get("from_node", ""))
            body = str(env.get("body", ""))
            sig = hashlib.sha256(f"{from_n}:{body}:{str(env.get('created_at', ''))[:16]}".encode()).hexdigest()[:16]
            if (dmid and dmid in seen_keys) or sig in seen_keys:
                if do_ack and rid and not is_acked:
                    acked_relay.add(rid)
                    newly_acked = True
                continue
            seen_keys.add(rid)
            seen_keys.add(sig)
            merged.append(
                {
                    "id": rid,
                    "daemon_message_id": dmid or None,
                    "source": "github_relay",
                    "from": from_n,
                    "to": to_n,
                    "created_at": env.get("created_at"),
                    "body": body,
                    "acked": is_acked,
                }
            )
            # Mirror inbound WAN relay message into local daemon if not already present
            if daemon_healthy(daemon_url) and token and from_n in name_to_id:
                http_json(
                    "POST",
                    f"{daemon_url}/v1/messages",
                    token=token,
                    body={
                        "from": name_to_id[from_n],
                        "to": "all" if to_n == "all" else target_agent_id,
                        "body": body,
                    },
                    extra_headers={"Idempotency-Key": f"wan-import-{rid}"},
                )
            if do_ack and rid:
                acked_relay.add(rid)
                newly_acked = True

    if do_ack and newly_acked and (hub / ".git").exists():
        save_relay_acks(hub, node, acked_relay, push=do_sync)

    merged.sort(key=lambda x: str(x.get("created_at") or ""))
    return {
        "ok": True,
        "node": node,
        "agent_id": target_agent_id,
        "github_synced": pulled,
        "count": len(merged),
        "messages": merged,
    }


def cmd_inbox(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="gitamesh inbox", description="Read unread messages from P2P daemon + GitHub relay")
    parser.add_argument("--node", default=None, help="Target node inbox (defaults to local node, e.g. nate or connor)")
    parser.add_argument("--all", action="store_true", help="Include already-acknowledged messages")
    parser.add_argument("--ack", action="store_true", help="Acknowledge returned messages")
    parser.add_argument("--no-sync", action="store_true", help="Skip git pull on gitamesh-hub")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    node = (args.node or local_node_name()).lower()
    result = collect_inbox(node=node, include_all=args.all, do_sync=not args.no_sync, do_ack=args.ack)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print(f"Inbox for @{node} ({result['count']} message(s), github_synced={result['github_synced']}):")
    for m in result["messages"]:
        print(f"  [{m['created_at']}] {m['from']} -> {m['to']} ({m['source']}, id={m['id']}): {m['body']}")
    return 0


def ws_probe_stream(daemon_url: str, token: str, since: int = 0, timeout_ms: int = 1500) -> List[Dict[str, Any]]:
    """Connects to real WebSocket /v1/events/stream via Node v25 native WebSocket to receive live frames."""
    ws_base = daemon_url.replace("https://", "wss://").replace("http://", "ws://")
    ws_url = f"{ws_base}/v1/events/stream?since={since}&token={urllib.parse.quote(token)}"
    js = (
        "const url = process.env.GM_WS_URL; const ms = Number(process.env.GM_WS_MS || 1500);"
        "const out = []; const ws = new WebSocket(url);"
        "const done = () => { try { ws.close(); } catch {} console.log(JSON.stringify(out)); process.exit(0); };"
        "const t = setTimeout(done, ms);"
        "ws.onmessage = (ev) => { try { out.push(JSON.parse(String(ev.data))); } catch {} };"
        "ws.onerror = () => { clearTimeout(t); done(); };"
    )
    env = os.environ.copy()
    env["GM_WS_URL"] = ws_url
    env["GM_WS_MS"] = str(timeout_ms)
    try:
        raw = subprocess.check_output([find_node_bin(), "-e", js], env=env, stderr=subprocess.DEVNULL, text=True, timeout=(timeout_ms / 1000.0) + 2.0)
        parsed = json.loads(raw.strip()) if raw.strip() else []
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def cmd_watch(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gitamesh watch",
        description="Watch live WebSocket /v1/events/stream + GitHub WAN relay for incoming agent events/messages",
    )
    parser.add_argument("--node", default=None, help="Node inbox to monitor")
    parser.add_argument("--since", type=int, default=0, help="Daemon event cursor to replay from")
    parser.add_argument("--interval", type=float, default=5.0, help="GitHub relay poll interval (seconds)")
    parser.add_argument("--timeout", type=float, default=0.0, help="Stop after N seconds (0 = run until Ctrl-C)")
    parser.add_argument("--once", action="store_true", help="Exit as soon as at least 1 event or unread message arrives")
    args = parser.parse_args(argv)

    node = (args.node or local_node_name()).lower()
    daemon_url, token, _ = resolve_daemon_env()
    start_ts = time.monotonic()
    cursor = args.since
    seen_msg_ids: set = set()

    while True:
        emitted = 0
        if daemon_healthy(daemon_url) and token:
            ws_ms = int(min(max(args.interval, 0.5), 3.0) * 1000)
            frames = ws_probe_stream(daemon_url, token, since=cursor, timeout_ms=ws_ms)
            for ev in frames:
                print(json.dumps({"channel": "p2p_websocket", "event": ev}), flush=True)
                if isinstance(ev, dict) and isinstance(ev.get("cursor"), int):
                    cursor = max(cursor, int(ev["cursor"]))
                emitted += 1

        inbox = collect_inbox(node=node, include_all=False, do_sync=True, do_ack=False)
        for m in inbox.get("messages", []):
            mid = m.get("id")
            if mid not in seen_msg_ids:
                seen_msg_ids.add(mid)
                print(json.dumps({"channel": m.get("source"), "message": m}), flush=True)
                emitted += 1

        if args.once and emitted > 0:
            return 0
        if args.timeout > 0 and (time.monotonic() - start_ts) >= args.timeout:
            return 0
        if not daemon_healthy(daemon_url):
            time.sleep(max(0.5, args.interval))


def cmd_sync(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="gitamesh sync", description="Sync peer state and messages with GitHub gitamesh-hub")
    parser.add_argument("--node", default=None, help="Local node name")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    node = (args.node or local_node_name()).lower()
    daemon_url, token, port = resolve_daemon_env()
    hub = find_hub_root()
    if not (hub / ".git").exists():
        print(f"error: hub repo not found at {hub}", file=sys.stderr)
        return 1

    git_hub_pull(hub)
    name_to_id, _ = resolve_agent_map(daemon_url, token)
    update_hub_peer_card(hub, node, port, agent_id=name_to_id.get(node, ""))
    inbox = collect_inbox(node=node, include_all=False, do_sync=False, do_ack=False)
    pushed, detail = git_hub_commit_and_push(
        hub, f"mesh(heartbeat): {node}", [f".gitamesh/peers/{node}.json"]
    )
    out = {
        "ok": pushed,
        "node": node,
        "hub_dir": str(hub),
        "unread_count": inbox["count"],
        "push": detail,
    }
    print(json.dumps(out, indent=2) if args.json else json.dumps(out))
    return 0 if pushed else 1


def cmd_mcp(argv: List[str]) -> int:
    monorepo = find_monorepo_root()
    mcp_entry = monorepo / "packages" / "mcp-server" / "dist" / "index.js"
    if not mcp_entry.exists():
        print(f"error: {mcp_entry} not found", file=sys.stderr)
        return 1
    node_bin = find_node_bin()
    env = build_child_env()
    os.execve(node_bin, [node_bin, str(mcp_entry)] + argv, env)
    return 0


def delegate_native_cli(argv: List[str]) -> int:
    monorepo = find_monorepo_root()
    cli_entry = monorepo / "packages" / "cli" / "dist" / "bin" / "gitamesh.js"
    if not cli_entry.exists():
        print(f"error: {cli_entry} not built. Run pnpm install && pnpm -r build in {monorepo}", file=sys.stderr)
        return 1
    node_bin = find_node_bin()
    env = build_child_env()
    res = subprocess.run([node_bin, str(cli_entry)] + argv, env=env)
    return res.returncode


def print_combined_help() -> None:
    delegate_native_cli(["--help"])
    print(
        "\nCross-Computer Mesh & GitHub Relay Extensions (nate <-> connor):\n"
        "  serve [--host 0.0.0.0] [--port 8790] [--status|--stop]   Start/inspect live P2P HTTP/WS daemon\n"
        "  peers [--sync] [--json]                                  List live P2P agents & GitHub hub peers\n"
        "  send --to <connor|nate|all> \"<msg>\" [--json]             Send via live P2P daemon + GitHub WAN relay\n"
        "  inbox [--node <name>] [--ack] [--all] [--json]           Pull & read unread P2P + GitHub relay messages\n"
        "  watch [--node <name>] [--once] [--timeout <sec>]         Stream live events + WAN relay messages\n"
        "  sync [--json]                                            Sync peer card & WAN inbox with gitamesh-hub\n"
        "  mcp                                                      Run @gitamesh/mcp-server stdio with auto-auth\n"
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print_combined_help()
        return 0

    sub = args[0]
    rest = args[1:]
    if sub == "serve":
        return cmd_serve(rest)
    if sub == "peers":
        return cmd_peers(rest)
    if sub == "send":
        return cmd_send(rest)
    if sub == "inbox":
        return cmd_inbox(rest)
    if sub == "watch":
        return cmd_watch(rest)
    if sub == "sync":
        return cmd_sync(rest)
    if sub == "mcp":
        return cmd_mcp(rest)
    return delegate_native_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
