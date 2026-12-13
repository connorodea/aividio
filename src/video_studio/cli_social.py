"""`video-studio social accounts list | show | connect | disconnect` and `video-studio social post create | list | show
| submit | approve | cancel | schedule` (VS-07-010, VS-09-001): TikTok, Instagram Reels, X and LinkedIn posts through
their official APIs, over /v1/channels/{id}/platforms and /v1/publications. docs/CLI.md, "social".

An access token never goes in argv: give it with --token-file (a file holding only the token) or --token-stdin. A
post is a draft until you submit and approve it; the worker then sends it at its publish time, once.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

PLATFORMS = ("tiktok", "instagram", "x", "linkedin")
POST_PLATFORMS = ("youtube", "tiktok", "instagram", "x", "linkedin")
PRIVACY_CHOICES = ("private", "public", "unlisted")


def _read_token(args: argparse.Namespace) -> str | None:
    """The token from --token-stdin or --token-file. On a problem, says so on stderr and returns None."""
    from video_studio import cli_channels

    if args.token_stdin:
        text = sys.stdin.read()
    else:
        path = Path(args.token_file).expanduser()
        if not path.is_file():
            print(f"error: token file not found: {path}", file=sys.stderr)
            return None
        if cli_channels.too_open(path):
            print(f"warning: {path} can be read by other users; run `chmod 600 {path}`", file=sys.stderr)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: cannot read {path}: {type(exc).__name__}", file=sys.stderr)
            return None
    token = text.strip()
    if not token:
        print("error: the token is empty", file=sys.stderr)
        return None
    return token


def _when(value: str) -> str:
    """An ISO 8601 time with an offset, as sent to the server. Naive times are refused here, not guessed."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use ISO 8601 with an offset, e.g. 2026-11-02T09:00:00-07:00") from None
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError("the time needs a timezone offset, e.g. 2026-11-02T09:00:00-07:00")
    return value


def _failed(exc: Exception, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc, args=args)


def _usage(message: str, args: argparse.Namespace) -> int:
    from video_studio import cli_output

    cli_output.emit_usage_error(message, json_mode=cli_output.is_json(args))
    return cli_output.EXIT_USAGE


def _accounts_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().social_accounts(args.channel)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit_table(
        rows,
        ("channel", "platform", "account", "account id"),
        lambda r: (r["channel_id"], r["platform"], f"@{r['account_name']}", r.get("account_id") or ""),
        title="Social accounts",
        args=args,
    )
    return 0


def _accounts_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        acct = cli._client().social_account(args.channel, args.platform)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(
        acct,
        lambda: cli._console().print_json(json.dumps(acct)),
        args=args,
        quiet_value=acct.get("account_name") or args.channel,
    )
    return 0


def _accounts_connect(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    token = _read_token(args)
    if token is None:
        return cli_output.EXIT_USAGE
    body = {"account_name": args.name, "account_id": args.account_id, "access_token": token}
    del token
    try:
        acct = cli._client().put_social_account(args.channel, args.platform, body)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(
        acct,
        lambda: cli._console().print(
            f"{args.platform} account @{acct['account_name']} connected to channel [magenta]{args.channel}[/]"
        ),
        args=args,
        quiet_value=args.channel,
    )
    return 0


def _accounts_disconnect(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    console = cli._console()
    question = (
        f"Disconnect the {args.platform} account of channel {args.channel}? "
        "Its approved posts will fail until it is reconnected."
    )
    if not cli.confirm_delete(console, question, args.yes):
        return cli_output.EXIT_ERROR
    try:
        out = cli._client().delete_social_account(args.channel, args.platform)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(
        out,
        lambda: console.print(f"{args.platform} account disconnected from channel {args.channel}"),
        args=args,
        quiet_value=args.channel,
    )
    return 0


def _post_create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    body: dict = {"job_id": args.job_id, "platform": args.platform, "privacy": args.privacy}
    if args.channel:
        body["channel_id"] = args.channel
    if args.title:
        body["title"] = args.title
    if args.description is not None:
        body["description"] = args.description
    if args.tags is not None:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.next_slot:
        body["next_slot"] = True
    if args.publish_at:
        body["publish_at"] = args.publish_at
    try:
        pub = cli._client().create_publication(body)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(pub, lambda: _print_post(pub), args=args, quiet_value=pub["id"])
    return 0


def _print_post(pub: dict) -> None:
    from video_studio import cli

    when = pub.get("publish_at_local") or "on approval"
    cli._console().print(
        f"{pub['platform']} post [magenta]{pub['id']}[/] {pub['state']} v{pub['metadata_version']} ({when})"
    )
    if pub.get("post_url"):
        cli._console().print(f"url: {pub['post_url']}")
    if pub.get("last_error"):
        cli._console().print(f"last error: {pub['last_error']}")


def _post_list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().social_posts(
            channel_id=args.channel, platform=args.platform, state=args.state, limit=args.limit
        )
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit_table(
        rows,
        ("id", "platform", "state", "title", "publish at (channel time)", "post url"),
        lambda p: (
            p["id"],
            p["platform"],
            p["state"],
            str(p["metadata"].get("title", ""))[:40],
            p.get("publish_at_local") or "",
            p.get("post_url") or "",
        ),
        title="Social posts",
        args=args,
    )
    return 0


def _post_show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        pub = cli._client().publication(args.post_id)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(pub, lambda: cli._console().print_json(json.dumps(pub)), args=args, quiet_value=pub["id"])
    return 0


def _post_action(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        pub = cli._client().publication_action(args.post_id, "submit")
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(pub, lambda: _print_post(pub), args=args, quiet_value=pub["id"])
    return 0


def _post_approve(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        pub = cli._client().publication(args.post_id)
        if not args.yes:
            # Approval sends the exact version and checksum shown here; without --yes nothing is approved.
            return _usage(
                f"approve {pub['platform']} post {pub['id']} with --yes: it sends metadata version "
                f"{pub['metadata_version']} and video sha256 {pub['artifact_sha256']} to the worker",
                args,
            )
        body = {"metadata_version": pub["metadata_version"], "artifact_sha256": pub["artifact_sha256"]}
        pub = cli._client().publication_action(args.post_id, "approve", body)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(pub, lambda: _print_post(pub), args=args, quiet_value=pub["id"])
    return 0


def _post_cancel(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    console = cli._console()
    if not cli.confirm_delete(console, f"Cancel social post {args.post_id}? It will not be sent.", args.yes):
        return cli_output.EXIT_ERROR
    try:
        out = cli._client().publication_action(args.post_id, "cancel")
    except ClientError as exc:
        return _failed(exc, args)
    pub = out["publication"]
    cli_output.emit(
        out,
        lambda: (console.print(out.get("note") or ""), _print_post(pub)),
        args=args,
        quiet_value=pub["id"],
    )
    return 0


def _post_schedule(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    if (args.at is None) == (not args.clear):
        return _usage("give --at <time> to schedule, or --clear to remove the schedule", args)
    body = {"publish_at": args.at} if args.at else {"publish_at": None}
    try:
        pub = cli._client().update_publication(args.post_id, body)
    except ClientError as exc:
        return _failed(exc, args)
    cli_output.emit(pub, lambda: _print_post(pub), args=args, quiet_value=pub["id"])
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "social",
        help="TikTok, Instagram Reels, X and LinkedIn: accounts per channel, posts, approval, schedule",
    )

    acc = g.add_parser(
        "accounts",
        help="A channel's TikTok, Instagram, X or LinkedIn account: list, show, connect, disconnect",
    )
    asub = acc.add_subparsers(dest="social_accounts_cmd", required=True, metavar="COMMAND")
    p = asub.add_parser("list", help="The social accounts connected to a channel (no tokens are shown)")
    p.add_argument("--channel", required=True, metavar="PROFILE_ID", help="the channel profile id")
    p.set_defaults(func=_accounts_list)
    p = asub.add_parser("show", help="Inspect one connected social account on a channel (no token is shown)")
    p.add_argument("--channel", required=True, metavar="PROFILE_ID", help="the channel profile id")
    p.add_argument("--platform", required=True, choices=PLATFORMS)
    p.set_defaults(func=_accounts_show)
    p = asub.add_parser("connect", help="Connect or replace a channel's TikTok, Instagram, X or LinkedIn account")
    p.add_argument("--channel", required=True, metavar="PROFILE_ID", help="the channel profile id")
    p.add_argument("--platform", required=True, choices=PLATFORMS)
    p.add_argument(
        "--name",
        required=True,
        help="the public handle, e.g. TikTok @name, Instagram username, X handle, or LinkedIn slug",
    )
    p.add_argument(
        "--account-id",
        dest="account_id",
        help="Instagram: numeric business id; LinkedIn: author URN (urn:li:person:... or urn:li:organization:...)",
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--token-file", help="a file holding only the access token (chmod 600)")
    src.add_argument("--token-stdin", action="store_true", help="read the access token from stdin")
    p.set_defaults(func=_accounts_connect)
    p = asub.add_parser("disconnect", help="Remove a channel's social account")
    p.add_argument("--channel", required=True, metavar="PROFILE_ID", help="the channel profile id")
    p.add_argument("--platform", required=True, choices=PLATFORMS)
    p.add_argument("--yes", action="store_true", help="do not ask to confirm")
    p.set_defaults(func=_accounts_disconnect)

    post = g.add_parser(
        "post",
        help="Posts to TikTok, Instagram Reels, X, LinkedIn or YouTube: create, review, schedule, cancel",
    )
    psub = post.add_subparsers(dest="social_post_cmd", required=True, metavar="COMMAND")
    p = psub.add_parser("create", help="Draft a post from a succeeded job's video (docs/PUBLICATIONS.md)")
    p.add_argument("job_id", help="a succeeded job whose files are still kept")
    p.add_argument("--platform", required=True, choices=POST_PLATFORMS)
    p.add_argument("--channel", help="channel profile id (default: the job's channel)")
    p.add_argument(
        "--privacy",
        default="private",
        choices=PRIVACY_CHOICES,
        help="TikTok: private or public; Instagram, X, LinkedIn: public",
    )
    p.add_argument("--title")
    p.add_argument("--description")
    p.add_argument("--tags", help="comma-separated")
    when = p.add_mutually_exclusive_group()
    when.add_argument("--publish-at", type=_when, help="send at this time, e.g. 2026-11-02T09:00:00-07:00")
    when.add_argument("--next-slot", action="store_true", help="the channel's next cadence slot")
    p.set_defaults(func=_post_create)
    p = psub.add_parser("list", help="Posts, optionally for one channel, platform or state")
    p.add_argument("--channel")
    p.add_argument("--platform", choices=POST_PLATFORMS)
    p.add_argument("--state")
    p.add_argument("--limit", type=int, default=100, help="1-500")
    p.set_defaults(func=_post_list)
    p = psub.add_parser("show", help="One post's full record, including its post URL once published")
    p.add_argument("post_id")
    p.set_defaults(func=_post_show)
    p = psub.add_parser("submit", help="Send a draft post for review")
    p.add_argument("post_id")
    p.set_defaults(func=_post_action)
    p = psub.add_parser("approve", help="Approve the post's exact video and metadata version (needs --yes)")
    p.add_argument("post_id")
    p.add_argument("--yes", action="store_true", help="confirm the approval")
    p.set_defaults(func=_post_approve)
    p = psub.add_parser("cancel", help="Cancel a post before it is sent")
    p.add_argument("post_id")
    p.add_argument("--yes", action="store_true", help="do not ask to confirm")
    p.set_defaults(func=_post_cancel)
    p = psub.add_parser("schedule", help="Set or clear when the queue sends a post (a change drops the approval)")
    p.add_argument("post_id")
    sched = p.add_mutually_exclusive_group()
    sched.add_argument("--at", type=_when, help="send at this time, e.g. 2026-11-02T09:00:00-07:00")
    sched.add_argument("--clear", action="store_true", help="remove the schedule")
    p.set_defaults(func=_post_schedule)
