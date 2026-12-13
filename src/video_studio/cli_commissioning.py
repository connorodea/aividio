"""`video-studio commissioning run | list | show | revise | submit | approve | reject | brief | dispatch | receipt`
(UPS-691): concept commissions from synthetic evidence, reviewed over /v1/commissioning.

A decision is bound to one revision and its content hash: pass the --hash that `show` printed for that revision.
Approval authorizes a production brief only. Nothing here publishes.
"""

import argparse
import json

REVISABLE = ("title", "hook", "angle", "outline", "visual_plan", "production_mode", "target_length_seconds")
FIXTURES = ("synthetic-sufficient", "synthetic-insufficient")


def _emit(data: object) -> None:
    from video_studio import cli, cli_output

    if cli_output.is_json():
        cli_output.emit_json(data)
        return
    cli._console().print_json(json.dumps(data))


def _failed(exc: Exception) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc)


def _run(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body = {"channel_profile_id": args.channel, "fixture_id": args.fixture, "requested_count": args.count}
    try:
        _emit(cli._client().commission_run(body))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().commissions(run_id=args.run, status=args.status)
    except ClientError as exc:
        return _failed(exc)
    cli_output.emit_table(
        rows,
        ("commission", "topic", "revision", "status", "content hash"),
        lambda row: (
            row["commission_id"],
            row["topic_key"],
            str(row["revision"]["revision"]),
            row["status"],
            row["revision"]["content_hash"],
        ),
        id_key="commission_id",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        _emit(cli._client().commission(args.commission_id))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _revise(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    changes = {}
    for field in REVISABLE:
        value = getattr(args, field)
        if value is not None:
            changes[field] = value
    body = {
        "decision": "revise",
        "revision": args.revision,
        "content_hash": args.content_hash,
        "notes": args.notes,
        "changes": changes,
    }
    try:
        _emit(cli._client().commission_decide(args.commission_id, body))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _submit(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        _emit(cli._client().commission_submit(args.commission_id, args.revision))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _decide(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body = {
        "decision": args.decision,
        "revision": args.revision,
        "content_hash": args.content_hash,
        "notes": args.notes,
    }
    try:
        _emit(cli._client().commission_decide(args.commission_id, body))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _brief(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        _emit(cli._client().commission_brief(args.commission_id))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body = {"producer": args.producer, "brief_hash": args.brief_hash}
    try:
        _emit(cli._client().commission_dispatch(args.commission_id, body, args.idempotency_key))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _receipt(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        _emit(cli._client().commission_receipt(args.receipt_id))
    except ClientError as exc:
        return _failed(exc)
    return 0


def _decision_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("commission_id")
    p.add_argument("--revision", type=int, required=True, help="the revision you reviewed")
    p.add_argument("--hash", dest="content_hash", required=True, help="that revision's content_hash (from show)")
    p.add_argument("--notes", default="", help="a note kept with the decision")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "commissioning", help="Concept commissions: run, review, approve, brief, dispatch")

    p = g.add_parser("run", help="Start a run on a channel profile (synthetic fixture evidence)")
    p.add_argument("--channel", required=True, metavar="PROFILE_ID", help="the channel profile id")
    p.add_argument("--fixture", default="synthetic-sufficient", choices=FIXTURES)
    p.add_argument("--count", type=int, default=5, choices=range(1, 6), help="concepts requested, 1-5")
    p.set_defaults(func=_run)

    p = g.add_parser("list", help="Commissions, optionally for one run or status")
    p.add_argument("--run", help="only this run's commissions")
    p.add_argument("--status", help="only this status, e.g. ready_for_review")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="One commission with its revisions, decisions and brief")
    p.add_argument("commission_id")
    p.set_defaults(func=_show)

    p = g.add_parser("revise", help="Request changes: makes the next revision (a draft)")
    p.add_argument("commission_id")
    p.add_argument("--revision", type=int, required=True)
    p.add_argument("--hash", dest="content_hash", required=True)
    p.add_argument("--notes", default="")
    p.add_argument("--title")
    p.add_argument("--hook")
    p.add_argument("--angle")
    p.add_argument("--outline", action="append", help="one outline beat; repeat for each beat")
    p.add_argument("--visual-plan", dest="visual_plan", action="append", help="one visual item; repeatable")
    p.add_argument("--production-mode", dest="production_mode", choices=("filmfusion", "animation"))
    p.add_argument("--target-length", dest="target_length_seconds", type=int)
    p.set_defaults(func=_revise)

    p = g.add_parser("submit", help="Send a draft revision for review")
    p.add_argument("commission_id")
    p.add_argument("--revision", type=int, required=True)
    p.set_defaults(func=_submit)

    p = g.add_parser("decide", help="Record a decision on a revision (approve, reject or defer)")
    p.add_argument("decision", choices=("approve", "reject", "defer"))
    _decision_args(p)
    p.set_defaults(func=_decide)

    p = g.add_parser("approve", help="Approve a revision: materializes its brief (never publishes)")
    _decision_args(p)
    p.set_defaults(func=_decide, decision="approve")

    p = g.add_parser("reject", help="Reject a revision")
    _decision_args(p)
    p.set_defaults(func=_decide, decision="reject")

    p = g.add_parser("brief", help="The approved production brief")
    p.add_argument("commission_id")
    p.set_defaults(func=_brief)

    p = g.add_parser("dispatch", help="Hand an approved brief to a producer (idempotent per key)")
    p.add_argument("commission_id")
    p.add_argument("--brief-hash", dest="brief_hash", required=True, help="brief_hash from `brief`")
    p.add_argument("--producer", default="dry_run", choices=("dry_run",), help="only dry_run in this release")
    p.add_argument("--idempotency-key", dest="idempotency_key", required=True, help="reuse only to retry")
    p.set_defaults(func=_dispatch)

    p = g.add_parser("receipt", help="A dispatch receipt")
    p.add_argument("receipt_id")
    p.set_defaults(func=_receipt)
