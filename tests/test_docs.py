import re
from pathlib import Path

import pytest

from video_studio.api import app
from video_studio.config import Settings

DOC = Path(__file__).resolve().parents[1] / "docs" / "API.md"


def test_every_api_route_is_documented():
    live = {f"{m.upper()} {p}" for p, ops in app.openapi()["paths"].items() for m in ops}
    headings = set(re.findall(r"^### `((?:GET|POST|PUT|PATCH|DELETE) [^`]+)`", DOC.read_text(), re.M))
    assert live - headings == set(), "routes missing from docs/API.md"
    assert headings - live == set(), "docs/API.md documents routes that do not exist"


def test_api_doc_names_the_running_version():
    from video_studio import __version__

    doc = (Path(__file__).parent.parent / "docs/API.md").read_text()
    assert f"API version {__version__})" in doc


README = Path(__file__).resolve().parents[1] / "README.md"
ROOT = README.parent
# Every component gets a "Run it" section, even when the component is not a runnable service (GraphQL is not).
README_COMPONENTS = [
    "Docker stack",
    "Configuration",
    "API",
    "Worker",
    "Web app",
    "CLI",
    "MCP server",
    "GraphQL",
    "Conversational agent",
    "Director pipeline",
    "DaVinci Resolve",
    "Tests",
    "Deploy",
]


def test_readme_has_a_run_section_for_every_component():
    text = README.read_text()
    for name in README_COMPONENTS:
        assert re.search(rf"^### {re.escape(name)}\b", text, re.M), f"README has no '### {name}' section"


def test_readme_has_a_docs_index():
    assert re.search(r"^## Docs$", README.read_text(), re.M), "README has no '## Docs' index"


def test_readme_relative_links_and_repo_paths_exist():
    text = README.read_text()
    links = re.findall(r"\]\((?!https?://|#|mailto:)([^)#\s]+)", text)
    paths = re.findall(r"`((?:docs|scripts|deploy|tests|web|src|migrations)/[^`\s]+)`", text)
    missing = [p for p in links + paths if not (ROOT / p).exists()]
    assert missing == [], f"README points at files that do not exist: {missing}"


def test_readme_env_vars_and_cli_commands_exist_in_the_repo():
    text = README.read_text()
    corpus = []
    for pattern in ("src/**/*.py", "tests/**/*.py", "scripts/*", "web/app/**/*", "web/lib/*", "migrations/**/*.py"):
        corpus += [p.read_text(errors="ignore") for p in ROOT.glob(pattern) if p.is_file()]
    corpus += [
        (ROOT / name).read_text()
        for name in (".env.example", "compose.yaml", "compose.effects.yaml", "Dockerfile", "pyproject.toml")
    ]
    corpus += [(ROOT / "deploy/server/compose.prod.yaml").read_text()]
    blob = "\n".join(corpus)
    env_vars = sorted(set(re.findall(r"\bVS_[A-Z0-9_]+\b", text)))
    unknown = [v for v in env_vars if v not in blob]
    assert unknown == [], f"README names env vars that the repo does not use: {unknown}"

    cli = "\n".join(p.read_text() for p in (ROOT / "src/video_studio").glob("cli*.py"))
    subcommands = set(re.findall(r"^\s*(?:uv run )?video-studio ([a-z][a-z-]*)", text, re.M))
    unknown_cmds = sorted(c for c in subcommands if f'"{c}"' not in cli)
    assert unknown_cmds == [], f"README names CLI commands that do not exist: {unknown_cmds}"

    from video_studio.cli import GROUP_MODULES

    missing_groups = sorted(g for g in GROUP_MODULES if g not in subcommands)
    assert missing_groups == [], f"README CLI section omits command groups: {missing_groups}"
    assert "VS_PUBLIC_BASE_URL" in env_vars, "README must document VS_PUBLIC_BASE_URL"


PIPELINE_DOC = Path(__file__).resolve().parents[1] / "docs" / "pipeline" / "PIPELINE.md"


@pytest.mark.parametrize(
    ("env", "field"),
    [
        ("VS_DIRECTOR_WRITER_MODEL", "director_writer_model"),
        ("VS_DIRECTOR_JUDGE_MODEL", "director_judge_model"),
        ("VS_DIRECTOR_VISION_MODEL", "director_vision_model"),
        ("VS_DIRECTOR_CHEAP_MODEL", "director_cheap_model"),
        ("VS_ORCHESTRATOR_MODEL", "orchestrator_model"),
    ],
)
def test_pipeline_doc_states_each_director_model_default(env, field):
    default = Settings.model_fields[field].default
    row = next(line for line in PIPELINE_DOC.read_text().splitlines() if f"`{env}`" in line)
    assert f"`{default}`" in row, f"{env} row in PIPELINE.md does not state the default {default}"


def test_pipeline_doc_no_setting_defaults_to_sonnet():
    rows = [line for line in PIPELINE_DOC.read_text().splitlines() if line.startswith("| `VS_")]
    assert rows, "PIPELINE.md has no settings table"
    assert [line for line in rows if "sonnet" in line.lower()] == []
