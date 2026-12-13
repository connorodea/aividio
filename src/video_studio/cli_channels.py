"""`video-studio channels version | credential set | credential remove` (CLI-12): older config versions and the
YouTube credential a channel profile publishes with, over /v1/channels.

The credential is a secret, so it never goes in argv: it comes from a file (--file) or from the token file that
`video-studio youtube login` saved (--from-youtube-login). It is never printed."""

import argparse
import json
import stat
import sys
from pathlib import Path

# CredentialIn on the server; the token file's other fields (access token, scopes, expiry) stay on this machine.
_FIELDS = ("client_id", "client_secret", "refresh_token")
# CredentialIn's max_length per field (channel_api.py; a test checks they match). Copied, not imported, so the CLI
# needs no server code. Checked here because the API's 422 body echoes the rejected value.
MAX_LENGTHS = {"client_id": 512, "client_secret": 512, "refresh_token": 2048}


def youtube_login_token_path() -> Path:
    """Where `video-studio youtube login` saves its token (cli._youtube_login)."""
    from video_studio import cli

    return cli.YT_DIR / cli.YT_TOKEN


def too_open(path: Path) -> bool:
    """True when the group or others can read the file."""
    return bool(path.stat().st_mode & (stat.S_IRGRP | stat.S_IROTH))


def _read_credential(path: Path, missing_hint: str) -> dict | None:
    """The credential fields from a token file, or None after an error on stderr. No message contains a value."""
    if not path.is_file():
        print(f"error: {missing_hint}", file=sys.stderr)
        return None
    if too_open(path):
        print(f"warning: {path} can be read by other users; run `chmod 600 {path}`", file=sys.stderr)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: cannot read {path}: {type(exc).__name__}", file=sys.stderr)
        return None
    except ValueError:
        print(f"error: {path} is not valid JSON", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"error: {path} must hold a JSON object", file=sys.stderr)
        return None
    missing = [k for k in _FIELDS if not isinstance(data.get(k), str) or not data[k]]
    if missing:
        print(f"error: {path} has no {', '.join(missing)}", file=sys.stderr)
        return None
    if long := [k for k in _FIELDS if len(data[k]) > MAX_LENGTHS[k]]:
        limits = ", ".join(f"{k} (at most {MAX_LENGTHS[k]} characters)" for k in long)
        print(f"error: {path} has a value that is too long: {limits}", file=sys.stderr)
        return None
    return {k: data[k] for k in _FIELDS}


def _version(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    ver = cli._client().channel_version(args.profile_id, args.version)
    cli_output.emit(ver, lambda: cli._console().print_json(json.dumps(ver)), args=args)
    return 0


def _credential_set(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    if args.file:
        path = Path(args.file).expanduser()
        credential = _read_credential(path, f"file not found: {path}")
    else:
        path = youtube_login_token_path()
        credential = _read_credential(path, "not logged in: run `video-studio youtube login` first")
    if credential is None:
        return 1
    ch = cli._client().put_channel_credential(args.profile_id, credential)
    state = "connected" if (ch.get("credential") or {}).get("connected") else "saved, but not connected"
    cli_output.emit(
        ch,
        lambda: cli._console().print(f"channel [magenta]{args.profile_id}[/] credential {state}"),
        args=args,
        quiet_value=args.profile_id,
    )
    return 0


def _credential_remove(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    question = f"Disconnect the YouTube credential of channel {args.profile_id}? It cannot publish until you set one."
    if not cli.confirm_delete(console, question, args.yes):
        return 1
    cli._client().delete_channel_credential(args.profile_id)
    cli_output.emit(
        {"profile_id": args.profile_id, "disconnected": True},
        lambda: console.print(f"channel [magenta]{args.profile_id}[/] credential disconnected"),
        args=args,
        quiet_value=args.profile_id,
    )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "channels")
    p = g.add_parser("version", help="One older config version of a channel, as jobs made from it saw it")
    p.add_argument("profile_id")
    p.add_argument("version", type=int)
    p.set_defaults(func=_version)

    p = g.add_parser("credential", help="The YouTube credential a channel publishes with: set, remove")
    csub = p.add_subparsers(dest="credential_cmd", required=True, metavar="COMMAND")
    s = csub.add_parser("set", help="Connect a credential; it must act for the profile's youtube channel id")
    s.add_argument("profile_id")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-youtube-login", action="store_true", help="the token `youtube login` saved")
    src.add_argument("--file", help="an OAuth authorized-user JSON file (client_id, client_secret, refresh_token)")
    s.set_defaults(func=_credential_set)
    r = csub.add_parser("remove", help="Disconnect the credential")
    r.add_argument("profile_id")
    r.add_argument("--yes", action="store_true", help="do not ask to confirm")
    r.set_defaults(func=_credential_remove)
