"""Whop-style CLI help formatting, section registry, and color-aware rendering for `video-studio`.

Formats three levels of `--help` output modeled after the Whop CLI layout (with Video Studio branding):
- Root help: `video-studio <version> — <tagline>`, `Usage: video-studio <command>`, UPPERCASE section groups with
  globally aligned `  name   one-line description` rows, `Global Options`, and epilog.
- Group help: `video-studio <group> — <description>`, `Usage`, `Commands`, group options (if any), `Global Options`.
- Command help: `video-studio <path> — <summary>`, `Usage`, optional `Aliases`, `Arguments`, `Options` (choices
  rendered as `<a|b|c>`), `Examples`, and `Global Options`.

Respects `NO_COLOR`, `--no-color`, `TERM=dumb`, and non-TTY stdout (plain text with zero ANSI escapes).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import TextIO

from video_studio import __version__

CLI_NAME = "video-studio"
CLI_TAGLINE = "Create, edit, and publish videos from your terminal."

SECTIONS: tuple[str, ...] = (
    "GET STARTED",
    "CREATE",
    "EDIT",
    "RENDER",
    "STUDIO",
    "AGENT",
    "ASSETS",
    "PUBLISH",
    "ACCOUNT",
    "ADVANCED",
)

# Every top-level command registered in `cli.build_parser()` belongs to an explicit UPPERCASE section.
COMMAND_SECTIONS: dict[str, str] = {
    # GET STARTED
    "menu": "GET STARTED",
    "login": "GET STARTED",
    "doctor": "GET STARTED",
    "demo": "GET STARTED",
    "commands": "GET STARTED",
    "version": "GET STARTED",
    "completion": "GET STARTED",
    # CREATE
    "make": "CREATE",
    "batch": "CREATE",
    "drafts": "CREATE",
    "dialogues": "CREATE",
    "scripts": "CREATE",
    "estimate": "CREATE",
    "anim": "CREATE",
    "illustrated": "CREATE",
    "gallery": "CREATE",
    "chart": "CREATE",
    "research": "CREATE",
    "researched-scripts": "CREATE",
    "sources": "CREATE",
    "intel": "CREATE",
    "opportunities": "CREATE",
    "scout": "CREATE",
    "commissioning": "CREATE",
    "production": "CREATE",
    "film": "CREATE",
    "demo-capture": "CREATE",
    "motion-graphics": "CREATE",
    "public-tools": "CREATE",
    "music-videos": "CREATE",
    "avatars": "CREATE",
    "self-avatars": "CREATE",
    "longform": "CREATE",
    "music": "CREATE",
    "storyboard": "CREATE",
    "channel-studio": "CREATE",
    "director": "CREATE",
    # EDIT
    "caption": "EDIT",
    "enhance": "EDIT",
    "broll": "EDIT",
    "repurpose": "EDIT",
    "clips": "EDIT",
    "magic-clips": "EDIT",
    "clip-suggest": "EDIT",
    "scenes": "EDIT",
    "scene-editor": "EDIT",
    "export": "EDIT",
    "exports": "EDIT",
    "reframe": "EDIT",
    "record": "EDIT",
    "tools": "EDIT",
    "translate": "EDIT",
    "subtitles": "EDIT",
    "dub": "EDIT",
    "audio": "EDIT",
    "transcript-cuts": "EDIT",
    # RENDER
    "jobs": "RENDER",
    "watch": "RENDER",
    "show": "RENDER",
    "cancel": "RENDER",
    "purge": "RENDER",
    "batches": "RENDER",
    "render": "RENDER",
    "renders": "RENDER",
    "render-templates": "RENDER",
    "dlq": "RENDER",
    "scorecard": "RENDER",
    # STUDIO
    "studio": "STUDIO",
    "publish-adapter": "STUDIO",
    "creative": "STUDIO",
    "model3d": "STUDIO",
    # AGENT
    "ask": "AGENT",
    "agent": "AGENT",
    "fish-agent": "AGENT",
    # ASSETS
    "assets": "ASSETS",
    "media": "ASSETS",
    "uploads": "ASSETS",
    "link-imports": "ASSETS",
    "ingest": "ASSETS",
    "serve": "ASSETS",
    "templates": "ASSETS",
    "custom-templates": "ASSETS",
    "transitions": "ASSETS",
    "voices": "ASSETS",
    "caption-styles": "ASSETS",
    "fonts": "ASSETS",
    "visuals": "ASSETS",
    "visual-styles": "ASSETS",
    "presets": "ASSETS",
    "brand-kits": "ASSETS",
    "characters": "ASSETS",
    "photo-effects": "STUDIO",
    "styles": "ASSETS",
    "style-bible": "ASSETS",
    "catalog": "ASSETS",
    "voicebox": "ASSETS",
    "voice-studio": "ASSETS",
    # PUBLISH
    "publish": "PUBLISH",
    "publications": "PUBLISH",
    "destinations": "PUBLISH",
    "gdrive": "PUBLISH",
    "social": "PUBLISH",
    "channels": "PUBLISH",
    "youtube": "PUBLISH",
    "experiment": "PUBLISH",
    "recommend": "PUBLISH",
    "stats": "PUBLISH",
    "post-analytics": "PUBLISH",
    "youtube-analytics": "PUBLISH",
    "retention-timeline": "PUBLISH",
    # ACCOUNT
    "signup": "ACCOUNT",
    "logout": "ACCOUNT",
    "auth": "ACCOUNT",
    "team": "ACCOUNT",
    "account": "ACCOUNT",
    "keys": "ACCOUNT",
    "billing": "ACCOUNT",
    "budget": "ACCOUNT",
    "webhooks": "ACCOUNT",
    "integrations": "ACCOUNT",
    # ADVANCED
    "desktop": "ADVANCED",
    "colab": "ADVANCED",
    "graphql": "ADVANCED",
    "pilot": "ADVANCED",
    "pilot-register": "ADVANCED",
    "create-tenant": "ADVANCED",
    "create-key": "ADVANCED",
    "revoke-key": "ADVANCED",
    "agent-costs": "ADVANCED",
    "agent-reconcile": "ADVANCED",
}

# Curated multi-line examples shown in `Examples:` on high-traffic commands.
_CURATED_EXAMPLES: dict[str, tuple[str, ...]] = {
    "login": (
        "video-studio login                                        # Interactive login prompt",
        "video-studio login --url https://api.example.com --key <k> # Non-interactive login",
    ),
    "team invites create": ("video-studio team invites create --email dev@acme.com --role editor --json",),
    "team sso set": ("video-studio team sso set --slug acme --issuer https://idp.acme.com --client-id vs --json",),
    "make": (
        'video-studio make "How ocean tides work"                  # Render, watch, and download',
        'video-studio make "How ocean tides work" --no-wait --json # Queue and return job JSON',
        'video-studio make "How ocean tides work" --dry-run        # Estimate duration and cost',
    ),
    "watch": (
        "video-studio watch <job-id>                               # Watch live stage progress",
        "video-studio watch <job-id> --format jsonl                # Stream progress events as JSONL",
    ),
    "jobs": (
        "video-studio jobs                                         # List recent jobs as a table",
        "video-studio jobs --limit 10 --format json                # Emit recent jobs as JSON",
        "video-studio jobs --format jsonl                          # Emit one job JSON object per line",
    ),
    "publish": (
        "video-studio publish <job-id> --privacy unlisted          # Upload as unlisted YouTube Short/video",
        "video-studio publish <job-id> --kind short --json         # Publish and emit JSON receipt",
    ),
    "ask": (
        'video-studio ask "Make a 30s video about ocean tides"     # Start an interactive conversation',
        'video-studio ask --once --json "How many jobs ran today?" # Single-turn JSON response',
    ),
    "commands": (
        "video-studio commands --json                              # Machine-readable catalog of all commands",
        "video-studio commands --markdown --write                  # Regenerate docs/CLI_REFERENCE.md",
    ),
    "keys list": (
        "video-studio keys list                                    # List API keys in a table",
        "video-studio keys list --format json                      # List API keys as JSON",
    ),
    "keys revoke": (
        "video-studio keys revoke <key-id>                         # Confirm interactively and revoke",
        "video-studio keys revoke <key-id> --yes --json            # Revoke without prompting",
    ),
    "billing plans": (
        "video-studio billing plans                                # List all plans, top-ups, and licenses",
        "video-studio billing plans --kind topup --format json     # List top-up packs as JSON",
    ),
    "billing usage": (
        "video-studio billing usage                                # Show render minutes, AI credits & top-ups",
        "video-studio billing usage --month 2026-12 --json         # Emit billing usage as JSON",
    ),
    "billing topup": (
        "video-studio billing topup topup_s --yes --json           # Create Polar checkout URL for Top-Up S",
        "video-studio billing topup --pack topup_m --open          # Open Top-Up M checkout in browser",
    ),
    "billing checkout": (
        "video-studio billing checkout creator --json              # Start Creator monthly checkout",
        "video-studio billing checkout pro --interval year --json  # Start Pro annual checkout",
    ),
    "sources url": (
        "video-studio sources url https://example.com/article --json # Queue video from article URL",
        "video-studio sources url https://example.com/post --wait    # Wait for render completion",
    ),
    "sources pdf": (
        "video-studio sources pdf report.pdf --json                # Upload PDF and queue video",
        "video-studio sources pdf --upload-id <uuid> --json        # Queue video from ready PDF upload",
    ),
    "sources social": (
        'video-studio sources social "1/2 Ship fast." --json       # Queue video from social post',
        "video-studio sources social --file thread.txt --json      # Queue video from thread file",
    ),
    "sources audio": (
        "video-studio sources audio clip.wav --json                # Upload audio, transcribe, match visuals",
        "video-studio sources audio --upload-id <uuid> --json      # Queue video from ready audio upload",
    ),
    "transcript-cuts fillers": (
        "video-studio transcript-cuts fillers                      # List default fillers for every language",
        "video-studio transcript-cuts fillers --language es --json # Spanish filler words & phrases as JSON",
    ),
    "transcript-cuts show": (
        "video-studio transcript-cuts show <job-id>                # View indexed words & cut status",
        "video-studio transcript-cuts show <job-id> --json         # Emit full transcript view as JSON",
    ),
    "transcript-cuts apply": (
        "video-studio transcript-cuts apply <job-id> --delete-words 4-6 --json # Cut words 4..6 into a child job",
        "video-studio transcript-cuts apply <job-id> --remove-fillers --filler-language es --wait --json",
    ),
    "brand-kits create": (
        'video-studio brand-kits create "Acme" --primary-color "#00F5D4" --default --json',
        'video-studio brand-kits create "Acme" --logo logo.png --intro intro.mp4 --outro outro.mp4 --json',
    ),
    "brand-kits set-logo": (
        "video-studio brand-kits set-logo <kit-id> logo.png --position top-right --opacity 0.85 --json",
    ),
    "custom-templates list": (
        "video-studio custom-templates list                        # List built-ins and your custom templates",
        "video-studio custom-templates list --origin tenant --json # List only your custom templates as JSON",
    ),
    "presets save-from-job": (
        'video-studio presets save-from-job <job-id> "My Style"    # Save a job\'s settings as a reusable preset',
        'video-studio presets save-from-job <job-id> "My Style" --json',
    ),
    "visual-styles": (
        "video-studio visual-styles list --json                    # List built-in & custom visual styles and tiers",
        "video-studio visual-styles tiers --json                   # Inspect fal.ai quality tiers and per-job caps",
        'video-studio make "How tides work" --visual-style anime --quality-tier high --no-wait --json',
    ),
    "scene-editor list": (
        "video-studio scene-editor list <job-id>                   # Inspect scenes, timings, and assets",
        "video-studio scene-editor list <job-id> --json            # Emit scene inventory as JSON",
    ),
    "voice-studio design": (
        'video-studio voice-studio design "Warm Narrator" --description "Warm calm British narrator" --json',
    ),
    "voice-studio clone": (
        "video-studio voice-studio consent-phrase --speaker-name 'Alex Rivera' --json",
        "video-studio voice-studio clone 'My Voice' --sample-upload-id <uuid> "
        "--consent-upload-id <uuid> --consent-phrase-id <id> --account-holder --json",
    ),
    "scene-editor reorder": (
        "video-studio scene-editor reorder <job-id> --order 2,0,1  # Reorder scenes into a new child job",
        "video-studio scene-editor reorder <job-id> --order 2,0,1 --wait --json",
    ),
    "scene-editor replace": (
        "video-studio scene-editor replace <job-id> --scene 1 --upload-id <upload-id>",
        "video-studio scene-editor replace <job-id> --scene 1 --upload-id <upload-id> --motion zoom_out --json",
    ),
    "scene-editor regenerate": (
        'video-studio scene-editor regenerate <job-id> --scene 2 --prompt "Neon skyline"',
        'video-studio scene-editor regenerate <job-id> --scene 2 --prompt "Neon skyline" --wait --json',
    ),
    "scene-editor versions": (
        "video-studio scene-editor versions <job-id>               # Show verified v1..vK child job lineage",
        "video-studio scene-editor versions <job-id> --json        # Emit version history as JSON",
    ),
    "demo-capture run": (
        "video-studio demo-capture run --seed 42 --json            # Run synthetic demo capture and print summary",
        "video-studio demo-capture run --seed 42 -o demo.mp4 --yes # Run capture and download 1080x1920 MP4",
    ),
    "sources fetch": (
        "video-studio sources fetch https://reuters.com/article --allow-domain reuters.com --json",
        "video-studio sources fetch https://feeds.example.com/rss.xml --kind feed --channel <channel-id> --json",
    ),
    "sources verify-claims": ("video-studio sources verify-claims --claims-file claims.json --strict --json",),
    "sources check-originality": (
        'video-studio sources check-originality --title "Ocean currents" --script-file s.txt --channel <id> --json',
    ),
    "self-avatars create": (
        'video-studio self-avatars create --name "My Studio Self" --account-holder "Alex Rivera" '
        "--video me.mp4 --consent-recording consent.wav --confirm-self "
        '--spoken-statement "I, Alex Rivera, consent to creating an AI avatar of myself from my own recording." '
        '--rights-confirmation "I own this video recording and my likeness." --json',
    ),
    "self-avatars render": (
        'video-studio self-avatars render <avatar-id> --title "Weekly Update" '
        '--script "Welcome back to our weekly engineering recap." -o update.mp4 --yes --json',
    ),
    "self-avatars delete": (
        "video-studio self-avatars delete <avatar-id> --yes --json  # Purge avatar, recordings, and all renders",
    ),
}

_GLOBAL_OPTION_ROWS: tuple[tuple[str, str], ...] = (
    ("--format <table|json|jsonl>", "Output format (default: table)"),
    ("--json", "Alias for --format json"),
    ("--no-input", "Never prompt interactively; fail instead (auto on non-TTY)"),
    ("--url <url>", "Override API URL (VS_API_URL / config)"),
    ("--api-key <key>", "Override API key (VS_API_KEY / config)"),
    ("--idempotency-key <key>", "Idempotency-Key header sent on POST-creating commands"),
    ("--timeout <seconds>", "HTTP client request timeout in seconds (default: 30)"),
    ("--quiet", "Suppress non-essential output"),
    ("--no-color", "Disable ANSI color output (same as NO_COLOR=1)"),
    ("--llms, --llms-full", "Print LLM-readable command manifest"),
    ("--version", "Show program version and exit"),
    ("-h, --help", "Show help"),
)

_GLOBAL_FLAG_NAMES = frozenset(
    {
        "--format",
        "--json",
        "--no-input",
        "--quiet",
        "--no-color",
        "--url",
        "--api-key",
        "--idempotency-key",
        "--timeout",
        "--llms",
        "--llms-full",
    }
)

# ANSI SGR codes (emitted ONLY when color is enabled)
_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_CYAN = "\x1b[36m"
_GREEN = "\x1b[32m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"


def use_color(stream: TextIO | None = None, *, color: bool | None = None) -> bool:
    """True when ANSI color codes should be emitted for `stream`."""
    if color is not None:
        return bool(color)
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target and target.isatty())
    except Exception:
        return False


def style(text: str, *codes: str, enabled: bool) -> str:
    if not enabled or not codes:
        return text
    return f"{''.join(codes)}{text}{_RESET}"


def section_for_command(name: str) -> str:
    """Return the uppercase root help section for a top-level command name."""
    return COMMAND_SECTIONS.get(name, "ADVANCED")


def _clean_text(text: object) -> str:
    if text is None or text is argparse.SUPPRESS:
        return ""
    raw = str(text).replace("%(prog)s", CLI_NAME).replace("%%", "%")
    return " ".join(raw.split())


def _summary_for_parser(parser: argparse.ArgumentParser, choice_help: str = "") -> str:
    if choice_help:
        return _clean_text(choice_help)
    if getattr(parser, "_whop_summary", None):
        return _clean_text(parser._whop_summary)
    if parser.description:
        return _clean_text(parser.description)
    func = parser.get_default("func")
    if callable(func) and func.__doc__:
        first_line = func.__doc__.strip().splitlines()[0]
        return _clean_text(first_line)
    return ""


def attach_help_metadata(root: argparse.ArgumentParser) -> None:
    """Walk the argparse tree and attach command path, summary, and aliases for Whop-style help rendering."""
    root._whop_is_root = True  # type: ignore[attr-defined]
    root._whop_command_path = ()  # type: ignore[attr-defined]
    root._whop_summary = CLI_TAGLINE  # type: ignore[attr-defined]
    root._whop_aliases = ()  # type: ignore[attr-defined]

    def _walk(parser: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        parser._whop_command_path = prefix  # type: ignore[attr-defined]
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        for sub_action in subs:
            help_by_name = {
                ca.dest: _clean_text(ca.help) for ca in sub_action._choices_actions if ca.help is not argparse.SUPPRESS
            }
            canonical_by_id: dict[int, tuple[str, argparse.ArgumentParser, list[str]]] = {}
            ordered_ids: list[int] = []
            for choice, subp in sub_action.choices.items():
                pid = id(subp)
                if pid not in canonical_by_id:
                    canonical_by_id[pid] = (choice, subp, [])
                    ordered_ids.append(pid)
                else:
                    canonical_by_id[pid][2].append(choice)

            for pid in ordered_ids:
                choice, subp, child_aliases = canonical_by_id[pid]
                child_help = help_by_name.get(choice, "")
                subp._whop_is_root = False  # type: ignore[attr-defined]
                subp._whop_aliases = tuple(child_aliases)  # type: ignore[attr-defined]
                subp._whop_summary = _summary_for_parser(subp, child_help)  # type: ignore[attr-defined]
                _walk(subp, (*prefix, choice))

    _walk(root, ())


def _format_choices(choices: Sequence[object]) -> str:
    return "<" + "|".join(str(c) for c in choices) + ">"


def _format_option_spec(action: argparse.Action) -> str:
    if isinstance(action, argparse.BooleanOptionalAction):
        return ", ".join(action.option_strings)

    flags = ", ".join(action.option_strings)
    if action.nargs == 0:
        return flags
    if action.choices is not None:
        return f"{flags} {_format_choices(list(action.choices))}"
    if isinstance(action.metavar, tuple):
        mv = " ".join(f"<{m.lower()}>" for m in action.metavar)
        return f"{flags} {mv}"
    if isinstance(action.metavar, str) and action.metavar:
        mv = action.metavar.strip("<>").lower()
        return f"{flags} <{mv}>"
    mv = action.dest.replace("_", "-").lower()
    return f"{flags} <{mv}>"


def _format_positional_spec(action: argparse.Action) -> str:
    if action.choices is not None:
        return _format_choices(list(action.choices))
    if isinstance(action.metavar, str) and action.metavar:
        return action.metavar.strip("<>").lower()
    return action.dest.replace("_", "-").lower()


def _format_usage_token(action: argparse.Action) -> str:
    label = _format_positional_spec(action)
    if action.nargs == "?":
        return f"[{label}]"
    if action.nargs == "*":
        return f"[{label}...]"
    if action.nargs == "+":
        return f"<{label}...>" if not label.startswith("<") else label
    return f"<{label}>" if not label.startswith("<") else label


def _is_suppressed_or_inherited_global(action: argparse.Action) -> bool:
    if isinstance(action, argparse._HelpAction | argparse._SubParsersAction | argparse._VersionAction):
        return True
    if action.help is argparse.SUPPRESS:
        return True
    if action.option_strings and not action.required:
        if all(opt in _GLOBAL_FLAG_NAMES for opt in action.option_strings):
            # Keep command-specific overrides with distinct semantics (e.g. `login --url`, `studio ... --format`).
            if "--url" in action.option_strings and action.dest == "url" and _clean_text(action.help):
                return False
            if "--format" in action.option_strings and action.dest != "output_format":
                return False
            if "--timeout" in action.option_strings and action.dest != "client_timeout":
                return False
            return True
    return False


def _render_aligned_rows(
    rows: Sequence[tuple[str, str]],
    *,
    pad_width: int | None = None,
    color_enabled: bool = False,
    label_codes: tuple[str, ...] = (),
) -> list[str]:
    if not rows:
        return []
    width = pad_width if pad_width is not None else max(len(label) for label, _ in rows)
    out: list[str] = []
    for label, desc in rows:
        gap = " " * (width - len(label) + 2)
        styled_label = style(label, *label_codes, enabled=color_enabled)
        if desc:
            out.append(f"  {styled_label}{gap}{desc}")
        else:
            out.append(f"  {styled_label}")
    return out


def _render_global_options(
    *, color_enabled: bool, include_version: bool = False, pad_width: int | None = None
) -> list[str]:
    rows = [row for row in _GLOBAL_OPTION_ROWS if include_version or row[0] != "--version"]
    header = style("Global Options:", _BOLD, enabled=color_enabled)
    return [header, *_render_aligned_rows(rows, pad_width=pad_width, color_enabled=color_enabled)]


def _subcommand_entries(parser: argparse.ArgumentParser) -> list[tuple[str, str]]:
    """Return canonical (name, one-line summary) entries for direct subcommands of `parser`."""
    entries: list[tuple[str, str]] = []
    seen_ids: set[int] = set()
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        help_by_name = {
            ca.dest: _clean_text(ca.help) for ca in action._choices_actions if ca.help is not argparse.SUPPRESS
        }
        for name, subp in action.choices.items():
            if id(subp) in seen_ids:
                continue
            seen_ids.add(id(subp))
            summary = _summary_for_parser(subp, help_by_name.get(name, ""))
            entries.append((name, summary))
    return entries


def _format_root_help(parser: argparse.ArgumentParser, *, color_enabled: bool) -> str:
    entries = _subcommand_entries(parser)
    by_section: dict[str, list[tuple[str, str]]] = {sec: [] for sec in SECTIONS}
    for name, desc in entries:
        sec = section_for_command(name)
        by_section.setdefault(sec, []).append((name, desc))

    all_names = [name for name, _ in entries]
    cmd_width = max((len(n) for n in all_names), default=12)

    program = parser.prog or CLI_NAME
    header_title = style(f"{program} {__version__}", _BOLD, enabled=color_enabled)
    lines: list[str] = [
        f"{header_title} — {CLI_TAGLINE}",
        "",
        f"{style('Usage:', _BOLD, enabled=color_enabled)} {program} <command>",
    ]

    order_index = {name: i for i, name in enumerate(COMMAND_SECTIONS)}
    for sec in SECTIONS:
        sec_rows = by_section.get(sec) or []
        if not sec_rows:
            continue
        sec_rows.sort(key=lambda pair: (order_index.get(pair[0], len(order_index)), pair[0]))
        lines.append("")
        lines.append(style(sec, _BOLD, _CYAN, enabled=color_enabled))
        lines.extend(_render_aligned_rows(sec_rows, pad_width=cmd_width, color_enabled=color_enabled))

    lines.append("")
    lines.extend(_render_global_options(color_enabled=color_enabled, include_version=True))

    if parser.epilog:
        epilog_text = parser.epilog.strip("\n")
        if epilog_text:
            lines.append("")
            lines.append(style(epilog_text, _DIM, enabled=color_enabled))

    return "\n".join(lines) + "\n"


def _examples_for_command(parser: argparse.ArgumentParser, path: str) -> list[str]:
    if path in _CURATED_EXAMPLES:
        return list(_CURATED_EXAMPLES[path])

    from video_studio import cli_catalog

    args: list[dict] = []
    for action in parser._actions:
        if _is_suppressed_or_inherited_global(action):
            continue
        args.append(cli_catalog._action_to_dict(action))
    return [cli_catalog._synthesize_example(path, args)]


def _format_subparser_help(parser: argparse.ArgumentParser, *, color_enabled: bool) -> str:
    path_tokens: tuple[str, ...] = getattr(parser, "_whop_command_path", ())
    program = (parser.prog or CLI_NAME).split()[0]
    if path_tokens:
        full_name = f"{program} {' '.join(path_tokens)}"
        path_str = " ".join(path_tokens)
    else:
        full_name = parser.prog or CLI_NAME
        path_str = full_name.removeprefix(f"{program} ").strip()

    summary = _summary_for_parser(parser)
    sub_entries = sorted(_subcommand_entries(parser), key=lambda pair: pair[0])
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    has_subcommands = bool(sub_entries)
    sub_required = any(a.required for a in sub_actions)

    positionals: list[argparse.Action] = []
    options: list[argparse.Action] = []
    for action in parser._actions:
        if _is_suppressed_or_inherited_global(action):
            continue
        if action.option_strings:
            options.append(action)
        else:
            positionals.append(action)

    header_left = style(full_name, _BOLD, enabled=color_enabled)
    header = f"{header_left} — {summary}" if summary else header_left

    usage_parts = [full_name]
    for pos in positionals:
        usage_parts.append(_format_usage_token(pos))
    if has_subcommands:
        usage_parts.append("<command>" if sub_required else "[command]")
    if options or not has_subcommands:
        usage_parts.append("[options]")
    usage_line = f"{style('Usage:', _BOLD, enabled=color_enabled)} {' '.join(usage_parts)}"

    lines: list[str] = [header, "", usage_line]

    aliases: tuple[str, ...] = getattr(parser, "_whop_aliases", ())
    if aliases:
        lines.append(f"{style('Aliases:', _BOLD, enabled=color_enabled)} {', '.join(aliases)}")

    if has_subcommands:
        lines.append("")
        lines.append(style("Commands:", _BOLD, enabled=color_enabled))
        lines.extend(_render_aligned_rows(sub_entries, color_enabled=color_enabled))

    if positionals:
        pos_rows = [(_format_positional_spec(a), _clean_text(a.help)) for a in positionals]
        lines.append("")
        lines.append(style("Arguments:", _BOLD, enabled=color_enabled))
        lines.extend(_render_aligned_rows(pos_rows, color_enabled=color_enabled))

    if options:
        opt_rows: list[tuple[str, str]] = []
        for a in options:
            spec = _format_option_spec(a)
            desc = _clean_text(a.help)
            if not desc and a.default not in (None, False, argparse.SUPPRESS):
                desc = f"(default: {a.default})"
            if a.required:
                desc = f"{desc} (required)" if desc else "(required)"
            opt_rows.append((spec, desc))
        lines.append("")
        lines.append(style("Options:", _BOLD, enabled=color_enabled))
        lines.extend(_render_aligned_rows(opt_rows, color_enabled=color_enabled))

    if not has_subcommands and path_str:
        examples = _examples_for_command(parser, path_str)
        if examples:
            lines.append("")
            lines.append(style("Examples:", _BOLD, enabled=color_enabled))
            for ex in examples:
                if ex.startswith(f"{CLI_NAME} "):
                    ex = program + ex[len(CLI_NAME) :]
                lines.append(f"  {ex}")

    lines.append("")
    lines.extend(_render_global_options(color_enabled=color_enabled, include_version=False))

    if parser.epilog:
        epilog_text = parser.epilog.strip("\n")
        if epilog_text:
            lines.append("")
            lines.append(style(epilog_text, _DIM, enabled=color_enabled))

    return "\n".join(lines) + "\n"


def format_parser_help(parser: argparse.ArgumentParser, *, color: bool | None = None) -> str:
    """Render Whop-style help text for root, group, or leaf `parser`."""
    color_enabled = use_color(sys.stdout, color=color)
    if getattr(parser, "_whop_is_root", False):
        return _format_root_help(parser, color_enabled=color_enabled)
    return _format_subparser_help(parser, color_enabled=color_enabled)


class WhopStyleHelpFormatter(argparse.HelpFormatter):
    """Custom argparse HelpFormatter supporting `<a|b|c>` choices and clean alignment.

    Full Whop-style layout for root/group/command help is orchestrated via `_StudioArgumentParser.format_help()`,
    which delegates to `format_parser_help()`. This formatter ensures any direct argparse formatting (such as
    usage lines on parse errors) also formats choices as `<a|b|c>`.
    """

    def _metavar_formatter(self, action: argparse.Action, default_metavar: str):
        if action.metavar is not None:
            result = action.metavar
        elif action.choices is not None:
            result = _format_choices(list(action.choices))
        else:
            result = default_metavar

        def format_tuple(tuple_size: int) -> tuple[str, ...]:
            if isinstance(result, tuple):
                return result
            return (result,) * tuple_size

        return format_tuple
