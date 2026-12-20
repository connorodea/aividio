"""CLI for an original-recording inbox. Runs on the operator's Mac/Linux worker."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import time
import webbrowser
from collections import Counter
from pathlib import Path

import httpx
from pydantic import ValidationError

from video_studio.client import CONFIG_PATH, Client, ClientConfig, ClientError
from video_studio.creator.config import CreatorConfig, Target, checked_origin
from video_studio.creator.distribution import Publisher, delivery_payload
from video_studio.creator.metadata import write_review
from video_studio.creator.postiz import PostizClient, PostizError
from video_studio.creator.state import StateError, Store, fingerprint, now_iso, write_json
from video_studio.creator.studio import CreatorStudio

EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v"})


def _print(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False), flush=True)


def summary(state: dict) -> dict:
    deliveries = list(state.get("deliveries", {}).values())
    return {
        "recording_id": state["id"],
        "recording": state.get("source_name"),
        "preparation": state.get("status"),
        "assets": state.get("asset_count", 0),
        "distribution": state.get("distribution_state", "not_submitted"),
        "deliveries": dict(Counter(row.get("state", "unknown") for row in deliveries)),
        "published_urls": [row["url"] for row in deliveries if row.get("state") == "published" and row.get("url")],
        "connection_error": state.get("distribution_error"),
        "attention": [
            {
                "delivery_key": key,
                "target": row.get("target_name"),
                "asset": row.get("asset_id"),
                "state": row.get("state"),
                "reason": row.get("reason"),
                "warning": row.get("warning"),
            }
            for key, row in state.get("deliveries", {}).items()
            if row.get("reason") or row.get("warning")
        ],
    }


def publisher_key(config: CreatorConfig) -> str:
    key = os.environ.get(config.postiz_api_key_env)
    if key:
        return key
    secret_file = config.root / "publisher-credential.json"
    if not secret_file.exists():
        raise StateError(
            "connect the publisher with login-publisher, or set the configured API-key environment variable"
        )
    if (
        secret_file.is_symlink()
        or stat.S_IMODE(secret_file.stat().st_mode) & 0o077
        or secret_file.stat().st_uid != os.getuid()
    ):
        raise StateError("publisher credential file must be owned locally with mode 600")
    data = json.loads(secret_file.read_text())
    if data.get("base_url") != config.postiz_base_url:
        raise StateError("publisher URL changed; reconnect before sending the saved credential to another service")
    if not isinstance(data.get("api_key"), str) or not data["api_key"]:
        raise StateError("publisher credential is empty; reconnect")
    return data["api_key"]


def publisher(config: CreatorConfig, store: Store) -> Publisher:
    return Publisher(config, store, PostizClient(config.postiz_base_url, publisher_key(config)))


def studio_client() -> Client:
    config = ClientConfig.load()
    checked_origin(config.url)
    return Client(config)


def bind_client(config: CreatorConfig, store: Store, client: Client) -> None:
    account = client.account()
    if not isinstance(account.get("tenant_id"), str) or not account["tenant_id"]:
        raise StateError("Studio did not identify the authenticated tenant")
    store.bind(client.cfg.url, account["tenant_id"], config.postiz_base_url)


def sidecar_topic(source: Path) -> str | None:
    sidecar = source.with_suffix(source.suffix + ".json")
    if not sidecar.exists():
        return None
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) - {"topic"}:
        raise ValueError("recording sidecar supports only a topic field")
    topic = data.get("topic")
    if topic is not None and (not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 200):
        raise ValueError("sidecar topic must be 1 to 200 characters")
    return topic


def _publish_if_enabled(config: CreatorConfig, store: Store, state: dict) -> None:
    if not config.auto_publish or not config.targets:
        return
    manifest_path = store.directory(state["id"]) / "manifest.json"
    revision = fingerprint(
        {
            "targets": [target.model_dump() for target in config.targets],
            "manifest": json.loads(manifest_path.read_text()),
        }
    )
    if state.get("publisher_revision") == revision and time.time() < state.get("publisher_check_after", 0):
        return
    state["publisher_revision"] = revision
    state["publisher_check_after"] = time.time() + config.publication_poll_seconds
    store.save(state)
    pub = publisher(config, store)
    try:
        pub.reconcile(state)
        pub.publish(state)
    finally:
        pub.postiz.close()


def run_once(config: CreatorConfig, store: Store, client: Client) -> list[dict]:
    """One durable inbox pass; an exception for one recording cannot stop the rest."""
    bind_client(config, store, client)
    inbox = Path(config.inbox).expanduser().resolve()
    inbox.mkdir(parents=True, exist_ok=True)
    observations_file = store.root / "inbox-observations.json"
    previous = json.loads(observations_file.read_text()) if observations_file.exists() else {}
    observations: dict = {}
    outputs: list[dict] = []
    attempted_ids: set[str] = set()
    now = time.time()
    workflow = CreatorStudio(config, store, client)
    for source in sorted(inbox.iterdir()):
        if source.is_symlink() or not source.is_file() or source.suffix.lower() not in EXTENSIONS:
            continue
        current = source.stat()
        key = source.name
        signature = {"size": current.st_size, "mtime_ns": current.st_mtime_ns}
        old = previous.get(key, {})
        observed = old if old.get("signature") == signature else {"signature": signature, "since": now}
        observations[key] = observed
        if observed.get("recording_id"):
            continue
        if now - observed["since"] < config.stable_seconds or now - current.st_mtime < config.stable_seconds:
            continue
        try:
            state = workflow.prepare(source, topic=sidecar_topic(source))
            observed["recording_id"] = state["id"]
            _publish_if_enabled(config, store, state)
            outputs.append(summary(state))
        except (ClientError, httpx.HTTPError, PostizError, StateError, ValueError, OSError) as exc:
            # Exception class only: third-party transport exceptions may include signed URLs or request headers.
            outputs.append({"recording": key, "state": "needs_attention", "error_type": type(exc).__name__})
        finally:
            attempted_ids.update(item["id"] for item in store.all() if item.get("source_name") == source.name)
    write_json(observations_file, observations)
    # The inbox may have been cleared; the immutable copy and saved upload session still allow recovery.
    for state in store.all():
        if state["id"] in attempted_ids:
            continue
        try:
            if not state.get("prepared"):
                workflow.resume(state, check_account=False)
            _publish_if_enabled(config, store, state)
            outputs.append(summary(state))
        except (ClientError, httpx.HTTPError, PostizError, StateError, ValueError, OSError) as exc:
            outputs.append({"recording_id": state["id"], "state": "needs_attention", "error_type": type(exc).__name__})
    return outputs


def install_service(config_path: Path, config: CreatorConfig) -> dict:
    if sys.platform != "darwin":
        raise StateError("install-service is for macOS; on Linux run watch under your existing service manager")
    if not CONFIG_PATH.exists():
        raise StateError("save the Studio login with video-studio login before installing the background service")
    if config.targets and not (config.root / "publisher-credential.json").exists():
        raise StateError("run login-publisher before installing the service; launchd does not inherit shell API keys")
    label = f"com.aividio.creator.{config.profile}"
    directory = Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    plist = directory / f"{label}.plist"
    if plist.exists():
        raise StateError("service already exists; stop and remove it before installing a different configuration")
    # No tokens in launchd. Normal Studio login and login-publisher persist protected local credentials.
    document = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "video_studio.creator.cli", "--config", str(config_path), "watch"],
        "WorkingDirectory": str(config_path.parent),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        "StandardOutPath": str(config.root / "worker.log"),
        "StandardErrorPath": str(config.root / "worker-error.log"),
    }
    with plist.open("xb") as stream:
        plistlib.dump(document, stream)
    os.chmod(plist, 0o600)
    result = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], capture_output=True, timeout=30
    )
    if result.returncode:
        plist.unlink(missing_ok=True)
        raise StateError("launchd could not start the creator service; run watch in the terminal to diagnose")
    return {"service": label, "plist": str(plist), "state": "installed"}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Your recorded voice → edited videos → connected social channels")
    root.add_argument("--config", type=Path, default=Path("creator.json"))
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create a starter policy with no guessed account IDs")
    commands.add_parser("login-publisher", help="securely save a Postiz API key after verifying it")
    commands.add_parser("channels", help="list actual connected publishing accounts")
    connect = commands.add_parser("connect-channel", help="add one verified publisher account to this routing policy")
    connect.add_argument(
        "provider",
        choices=[
            "youtube",
            "instagram",
            "instagram-standalone",
            "tiktok",
            "facebook",
            "linkedin",
            "linkedin-page",
            "x",
            "threads",
        ],
    )
    connect.add_argument("--integration-id")
    connect.add_argument("--format", choices=["short", "long", "both"], default="short")
    commands.add_parser("doctor", help="check Studio login, capabilities, local renderer, and publisher")
    commands.add_parser("status", help="show local recording and delivery receipts")
    commands.add_parser("install-service", help="run the configured inbox automatically on this Mac at login")
    for name in ("prepare", "run"):
        cmd = commands.add_parser(
            name, help="prepare a recording" + (" and apply the publishing policy" if name == "run" else "")
        )
        cmd.add_argument("video", type=Path)
        cmd.add_argument("--topic")
    for name in ("resume", "publish", "review"):
        commands.add_parser(name).add_argument("recording_id")
    reconcile = commands.add_parser("reconcile", help="refresh actual publication states")
    reconcile.add_argument("recording_id", nargs="?")
    watch = commands.add_parser("watch", help="process stable files and reconcile existing deliveries")
    watch.add_argument("--once", action="store_true")
    payload = commands.add_parser("payload", help="inspect the exact metadata and consent digest for a destination")
    consent = commands.add_parser("record-tiktok-consent", help="record creator controls already reviewed for one clip")
    for cmd in (payload, consent):
        cmd.add_argument("recording_id")
        cmd.add_argument("asset_id")
        cmd.add_argument("target")
    consent.add_argument("--payload-sha256", required=True)
    consent.add_argument("--creator-controls-confirmed", action="store_true", required=True)
    link = commands.add_parser("link-post", help="recover a lost scheduler receipt after inspecting the publisher")
    link.add_argument("recording_id")
    link.add_argument("delivery_key")
    link.add_argument("post_id")
    retry = commands.add_parser("retry-rejected", help="retry a corrected HTTP 4xx refusal that created no post")
    retry.add_argument("recording_id")
    retry.add_argument("delivery_key")
    return root


def execute(args: argparse.Namespace) -> None:
    config_path = args.config.expanduser().resolve()
    if args.command == "init":
        if config_path.exists():
            raise StateError("configuration already exists")
        write_json(config_path, CreatorConfig().model_dump())
        _print({"config": str(config_path), "next": "video-studio login, then login-publisher and channels"})
        return
    config = CreatorConfig.load(config_path)
    store = Store(config.root)
    if args.command == "watch":
        # Keep one long-lived watcher, but acquire the profile state lock only
        # for a sweep so operator review and TikTok consent work while idle.
        with store.watching():
            client = studio_client()
            try:
                last = None
                while True:
                    with store.locked():
                        result = run_once(config, store, client)
                    if result != last:
                        _print(result)
                        last = result
                    if args.once:
                        break
                    time.sleep(config.poll_seconds)
            finally:
                client.http.close()
        return
    with store.locked():
        if args.command == "status":
            _print([summary(state) for state in store.all()])
            return
        if args.command == "login-publisher":
            key = getpass.getpass("Postiz API key (hidden): ").strip()
            with PostizClient(config.postiz_base_url, key) as remote:
                channels = remote.list_integrations()
            write_json(store.root / "publisher-credential.json", {"base_url": config.postiz_base_url, "api_key": key})
            _print({"state": "connected", "accounts": len(channels)})
            return
        if args.command == "channels":
            with PostizClient(config.postiz_base_url, publisher_key(config)) as remote:
                _print(remote.list_integrations())
            return
        if args.command == "connect-channel":
            with PostizClient(config.postiz_base_url, publisher_key(config)) as remote:
                channels = [
                    item
                    for item in remote.list_integrations()
                    if item["provider"] == args.provider and not item["disabled"]
                ]
            if args.integration_id:
                channels = [item for item in channels if item["id"] == args.integration_id]
            if len(channels) != 1:
                _print({"matching_accounts": channels})
                raise StateError("connect the account in Postiz, then select one exact account with --integration-id")
            channel = channels[0]
            formats = ["long", "short"] if args.format == "both" else [args.format]
            target = Target(
                name=f"{args.provider}-{channel['id']}",
                integration_id=channel["id"],
                provider=args.provider,
                formats=formats,
                max_duration_seconds=1800 if "long" in formats else 180,
            )
            revised = CreatorConfig.model_validate(
                {
                    **config.model_dump(),
                    "targets": [item.model_dump() for item in config.targets] + [target.model_dump()],
                }
            )
            write_json(config_path, revised.model_dump())
            _print({"connected_target": target.model_dump(), "account_name": channel["name"]})
            return
        if args.command == "review":
            directory = store.directory(store.resolve(args.recording_id))
            manifest = json.loads((directory / "manifest.json").read_text())
            review = write_review(directory, manifest)
            webbrowser.open(review.as_uri())
            _print({"review": str(review), "metadata": str(directory / "manifest.json")})
            return
        if args.command in {"payload", "record-tiktok-consent"}:
            directory = store.directory(store.resolve(args.recording_id))
            manifest = json.loads((directory / "manifest.json").read_text())
            asset = next((item for item in manifest["assets"] if item["id"] == args.asset_id), None)
            target = next((item for item in config.targets if item.name == args.target), None)
            if asset is None or target is None:
                raise StateError("asset or target not found")
            payload = delivery_payload(asset, target)
            digest = fingerprint(payload)
            if args.command == "record-tiktok-consent":
                if target.provider != "tiktok" or args.payload_sha256 != digest:
                    raise StateError("consent must match this TikTok clip's exact current payload")
                asset.setdefault("tiktok_consents", {})[target.integration_id] = {
                    "payload_sha256": digest,
                    "reviewed_at": now_iso(),
                    "creator_controls_confirmed": True,
                }
                write_json(directory / "manifest.json", manifest)
            _print({"payload": payload, "payload_sha256": digest})
            return
        client = studio_client()
        try:
            bind_client(config, store, client)
            workflow = CreatorStudio(config, store, client)
            if args.command == "doctor":
                account = client.account()
                capabilities = client.studio("GET", "/v1/studio/capabilities")
                _print(
                    {
                        "tenant_id": account["tenant_id"],
                        "limits": account.get("limits"),
                        "capabilities": capabilities,
                        "ffmpeg": bool(shutil.which("ffmpeg")),
                        "ffprobe": bool(shutil.which("ffprobe")),
                        "configured_targets": len(config.targets),
                    }
                )
                if config.targets:
                    with PostizClient(config.postiz_base_url, publisher_key(config)) as remote:
                        _print({"connected_channels": remote.list_integrations()})
                return
            if args.command == "install-service":
                if config.targets:
                    publisher_key(config)
                _print(install_service(config_path, config))
                return
            if args.command in {"prepare", "run"}:
                state = workflow.prepare(args.video, topic=args.topic or sidecar_topic(args.video))
                if args.command == "run":
                    _publish_if_enabled(config, store, state)
            elif args.command == "resume":
                state = workflow.resume(store.load(store.resolve(args.recording_id)))
                _publish_if_enabled(config, store, state)
            else:
                states = [store.load(store.resolve(args.recording_id))] if args.recording_id else store.all()
                pub = publisher(config, store)
                try:
                    for state in states:
                        if args.command == "publish":
                            pub.publish(state)
                        elif args.command == "link-post":
                            pub.link_receipt(state, args.delivery_key, args.post_id)
                        elif args.command == "retry-rejected":
                            pub.retry_rejected(state, args.delivery_key)
                        else:
                            pub.reconcile(state)
                    _print([summary(state) for state in states])
                finally:
                    pub.postiz.close()
                return
            _print({**summary(state), "package": str(store.directory(state["id"]))})
        finally:
            client.http.close()


def main() -> int:
    args = parser().parse_args()
    try:
        execute(args)
        return 0
    except KeyboardInterrupt:
        return 130
    except (StateError, PostizError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValidationError as exc:
        # Pydantic's default string includes input values; configuration should never echo accidentally supplied keys.
        _print({"error": "invalid configuration", "fields": [list(error["loc"]) for error in exc.errors()]})
        return 1
    except ClientError as exc:
        _print({"error": "Studio request failed", "http_status": exc.status, "code": exc.code})
        return 1
    except (httpx.HTTPError, ValueError, OSError) as exc:
        print(
            f"Operation stopped ({type(exc).__name__}). Credentials and raw provider responses are omitted.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
