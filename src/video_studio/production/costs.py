"""Read episode-wide OpenRouter receipts, including abandoned runs and explicit retries."""

import json
import sys
from collections import defaultdict
from decimal import Decimal

from rich.console import Console
from rich.table import Table

from .openrouter import MeteredChat, report


def collect(paths):
    calls = []
    seen_ids = {}
    episode = None
    for directory in dict.fromkeys(path.resolve() for path in paths):
        path = directory / "agent-costs.json"
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing episode cost report in {directory}")
        saved = json.loads(path.read_bytes())
        if not isinstance(saved, dict) or not isinstance(saved.get("episode"), str):
            raise ValueError(f"Invalid episode cost report in {directory}")
        name = saved["episode"]
        if episode is not None and episode != name:
            raise ValueError("Only combine runs of the same episode")
        episode = name
        chat = MeteredChat(path, episode)
        checkpoint = directory / "checkpoint.json"
        if checkpoint.is_file():
            chat.check_history(json.loads(checkpoint.read_bytes())["stages"])
        for row in chat.summary()["calls"]:
            keys = [(field, row[field]) for field in ("generation_id", "dispatch_id") if row.get(field)]
            existing = [seen_ids[key] for key in keys if key in seen_ids]
            if existing:
                if any(prior != row for prior in existing):
                    raise ValueError("Two reports disagree about one OpenRouter request")
                continue
            for key in keys:
                seen_ids[key] = row
            calls.append(row)
    summary = report(calls, episode)
    stages = defaultdict(list)
    for row in calls:
        stages[row["stage"]].append(row)
    summary["stages"] = {}
    for stage, rows in stages.items():
        totals = report(rows, episode)
        summary["stages"][stage] = {
            "attempts": len(rows),
            "prompt_tokens": totals["prompt_tokens_measured"],
            "completion_tokens": totals["completion_tokens_measured"],
            "cost_usd": totals["openrouter_cost_usd"],
            "known_subtotal_usd": totals["known_subtotal_usd"],
        }
    return summary


def money(amount):
    if amount is None:
        return "Unconfirmed"
    return "$" + format(Decimal(str(amount)), "f")


def run(args):
    result = collect(args.run_dirs)
    if args.json or not sys.stdout.isatty():
        print(json.dumps(result, indent=2))
        return 0
    table = Table(title=result["episode"], title_style="bold cyan")
    for title in ("Agent", "Attempts", "Input tokens", "Output tokens", "OpenRouter USD"):
        table.add_column(title, justify="left" if title == "Agent" else "right")
    for stage, row in result["stages"].items():
        table.add_row(
            stage.replace("_", " "),
            str(row["attempts"]),
            str(row["prompt_tokens"]),
            str(row["completion_tokens"]),
            money(row["cost_usd"]),
        )
    table.add_section()
    table.add_row(
        "Total",
        str(len(result["calls"])),
        str(result["prompt_tokens_measured"]),
        str(result["completion_tokens_measured"]),
        money(result["openrouter_cost_usd"]),
        style="bold cyan",
    )
    Console(highlight=False).print(table)
    return 0
