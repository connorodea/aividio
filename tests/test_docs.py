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
    subcommands = set(re.findall(r"^\s*(?:uv run )?video-studio ([a-z][a-z0-9-]*)", text, re.M))
    unknown_cmds = sorted(c for c in subcommands if f'"{c}"' not in cli)
    assert unknown_cmds == [], f"README names CLI commands that do not exist: {unknown_cmds}"

    from video_studio.cli import GROUP_MODULES

    # Most cli_<name>.py modules register a top-level `<name>` command; modules whose
    # registered command(s) differ from the module suffix map explicitly here.
    group_commands = {
        "style_bible": ("style-bible",),
        "visual_styles": ("visual-styles",),
        "render_templates": ("render-templates",),
        "publish_adapter": ("publish-adapter",),
        "localize": ("translate", "subtitles", "dub"),
        "catalog": ("commands",),
        "destinations": ("destinations", "serve", "ingest"),
        "magic_clips": ("magic-clips",),
        "transcript_cuts": ("transcript-cuts",),
        "brand_kits": ("brand-kits",),
        "scene_editor": ("scene-editor",),
        "post_analytics": ("post-analytics",),
        "youtube_analytics": ("youtube-analytics",),
        "retention_timeline": ("retention-timeline",),
        "demo_capture": ("demo-capture",),
        "motion_graphics": ("motion-graphics",),
        "public_tools": ("public-tools",),
        "music_videos": ("music-videos",),
        "characters": ("characters", "photo-effects"),
        "voice_studio": ("voice-studio",),
        "self_avatars": ("self-avatars",),
        "link_imports": ("link-imports",),
        "channel_studio": ("channel-studio",),
        "researched_scripts": ("researched-scripts",),
    }
    missing_groups = sorted(cmd for g in GROUP_MODULES for cmd in group_commands.get(g, (g,)) if cmd not in subcommands)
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


REPO_ROOT = Path(__file__).resolve().parents[1]
SITE_TO_VIDEO_DOC = REPO_ROOT / "docs" / "design" / "site-to-video.md"
PLANNED_PATH_PREFIXES = (
    "src/video_studio/sites/",
    "src/video_studio/sites_api.py",
    "src/video_studio/cli_sites.py",
    "src/video_studio/nexserp/",
    "src/video_studio/commissioning/",
    "src/video_studio/grow/",
    "migrations/versions/0031_sites.py",
    "tests/test_sites_",
)


def test_readme_links_to_site_to_video_design_doc():
    readme = (REPO_ROOT / "README.md").read_text()
    assert "(docs/design/site-to-video.md)" in readme
    assert SITE_TO_VIDEO_DOC.is_file()


def test_design_docs_citations_resolve():
    design_docs = sorted((REPO_ROOT / "docs" / "design").glob("*.md"))
    assert design_docs, "expected at least one docs/design/*.md file"
    cite_re = re.compile(
        r"`((?:src/video_studio/[^\s`:]+|migrations/[^\s`:]+|docs/[^\s`:]+|tests/[^\s`:]+))"
        r"(?::([0-9,-]+))?(?::\s*([a-zA-Z0-9_]+))?`"
    )
    checked = 0
    for doc_path in design_docs:
        for lineno, line in enumerate(doc_path.read_text().splitlines(), 1):
            for match in cite_re.finditer(line):
                rel_path, lines_str, sym = match.group(1), match.group(2), match.group(3)
                if (
                    any(rel_path.startswith(p) for p in PLANNED_PATH_PREFIXES)
                    or "*" in rel_path
                    or "{" in rel_path
                    or "<" in rel_path
                ):
                    continue
                target = REPO_ROOT / rel_path
                assert target.exists(), f"{doc_path.name}:{lineno} cites missing path {rel_path}"
                if target.is_dir():
                    checked += 1
                    continue
                file_lines = target.read_text().splitlines()
                if lines_str:
                    for part in lines_str.split(","):
                        start, end = map(int, part.split("-")) if "-" in part else (int(part), int(part))
                        assert 1 <= start <= end <= len(file_lines), (
                            f"{doc_path.name}:{lineno} {rel_path}:{part} out of bounds (1..{len(file_lines)})"
                        )
                        if sym:
                            window = "\n".join(file_lines[max(0, start - 2) : min(len(file_lines), end + 2)])
                            assert sym in window, (
                                f"{doc_path.name}:{lineno} symbol {sym!r} not found at {rel_path}:{part}"
                            )
                checked += 1
    assert checked >= 50


def test_site_to_video_similarity_guard_and_brand_bypasses():
    text = SITE_TO_VIDEO_DOC.read_text()
    blocks = re.findall(r"```python\n(.*?)```", text, re.S)
    guard_code = next(b for b in blocks if "def check_script_similarity" in b)
    ns: dict = {}
    exec(guard_code, ns)  # noqa: S102 - executes the design doc's own reference snippet in test
    check = ns["check_script_similarity"]

    sources = {
        "https://example.org/study": (
            "randomized trial showed magnesium glycinate reduced sleep onset latency by twelve minutes in adults"
        )
    }

    # 1. Original script passes.
    ok = check(
        script_text="Clinical trials show magnesium supplementation helps adults fall asleep faster at night.",
        source_texts_by_url=sources,
        forbidden_brand_terms=("Forbes", "forbes.com"),
    )
    assert ok.passed is True
    assert ok.brand_violations == ()

    # 2. 8+ contiguous word copy fails.
    copied = check(
        script_text="A randomized trial showed magnesium glycinate reduced sleep onset latency in patients.",
        source_texts_by_url=sources,
        forbidden_brand_terms=("Forbes",),
    )
    assert copied.passed is False
    assert copied.max_contiguous_words >= 8

    # 3. Direct and obfuscated brand mentions (zero-width, fullwidth, Cyrillic, hyphenated, spaced) all fail.
    for probe in ("Forbes", "forbes.com", "For\u200bbes", "ＦＯＲＢＥＳ", "Forb\u0435s", "f-o-r-b-e-s", "F orbes"):
        res = check(
            script_text=f"According to {probe}, retirement savers should review tax brackets annually.",
            source_texts_by_url=sources,
            forbidden_brand_terms=("Forbes",),
        )
        assert res.passed is False, f"brand probe {probe!r} was not blocked"
        assert res.brand_violations == ("Forbes",)


ERRORS_DOC = REPO_ROOT / "docs" / "ERRORS.md"


def test_api_doc_errors_section_matches_error_envelope_catalog():
    from video_studio import api_errors

    api_text = DOC.read_text()
    errors_text = ERRORS_DOC.read_text()

    assert "docs/ERRORS.md" in api_text, "docs/API.md must reference docs/ERRORS.md"
    assert "(ERRORS.md)" in api_text, "docs/API.md must link to ERRORS.md"
    assert "single top-level" not in api_text.lower(), (
        "docs/API.md must not claim `detail` is the only top-level error field"
    )
    assert "ErrorResponse" in api_text
    assert "X-Request-ID" in api_text
    for field_name in api_errors.ErrorBody.model_fields:
        assert f"`error.{field_name}`" in api_text, f"docs/API.md missing error.{field_name}"

    for spec in api_errors.ERROR_CATALOG:
        assert f"`{spec.code}`" in errors_text, f"error code {spec.code!r} from api_errors.py missing in docs/ERRORS.md"


def test_llms_txt_documents_error_envelope_cli_and_live_routes():
    from video_studio import api_errors, llms

    rendered = llms.render("https://api.example.com/")
    assert rendered.startswith("# Video Studio\n\n> ")
    assert "Base URL: https://api.example.com\n" in rendered
    assert "{" not in rendered.replace('{"topic": "How tides work"}', "").replace("{id}", ""), (
        "llms.txt rendered unexpected `{` placeholder"
    )

    for needle in (
        "ErrorResponse",
        "error.code",
        "error.retryable",
        "error.request_id",
        "X-Request-ID",
        "docs/ERRORS.md",
        "/v1/jobs/{id}/events",
        "video-studio",
        "--json",
        "--yes",
        "docs/CLI.md",
    ):
        assert needle in rendered, f"llms.txt missing {needle!r}"

    # Every error code named in the ## Errors section must belong to api_errors.ERROR_CODES.
    errors_section = rendered.split("## Errors\n", 1)[1].split("\n## ", 1)[0]
    code_tokens = [tok for tok in re.findall(r"`([a-z][a-z0-9_]+)`", errors_section) if tok not in {"detail", "error"}]
    assert code_tokens, "expected error codes in llms.txt ## Errors section"
    unknown_codes = sorted(set(code_tokens) - api_errors.ERROR_CODES)
    assert unknown_codes == [], f"llms.txt ## Errors names unknown error codes: {unknown_codes}"

    # Every concrete /v1/... route cited in llms.txt must exist in the live OpenAPI schema.
    def _norm(path: str) -> str:
        return re.sub(r"\{[^}]+\}|<[^>]+>", "{param}", path)

    live_paths = {_norm(p) for p in app.openapi()["paths"]}
    cited_paths = re.findall(r"(/v1/[A-Za-z0-9_/{}<>*-]+)", rendered)
    assert cited_paths, "expected /v1/ routes in llms.txt"
    missing_routes = sorted(p for p in set(cited_paths) if "*" not in p and _norm(p.rstrip(".,;:")) not in live_paths)
    assert missing_routes == [], f"llms.txt cites routes missing from live OpenAPI schema: {missing_routes}"


@pytest.mark.db
def test_api_doc_preset_media_resolve_and_yaml_import_requests_succeed(client, make_tenant):
    """Finding 20: documented field names in docs/API.md match live handlers and succeed without 422."""
    import io

    from PIL import Image

    doc_text = DOC.read_text(encoding="utf-8")

    # Verify docs/API.md names the live fields for each of the three routes
    ch_sec = doc_text.split("### `POST /v1/channels/presets/{preset_key}/import`", 1)[1].split("\n##", 1)[0]
    assert "`slug`" in ch_sec and "`name`" in ch_sec and "`description`" not in ch_sec

    media_sec = doc_text.split("### `GET /v1/media/resolve`", 1)[1].split("\n### ", 1)[0]
    assert "`category`" in media_sec and "`name`" in media_sec and "`tag`" in media_sec
    assert "`kind`" not in media_sec and "`asset_id`" not in media_sec

    yaml_sec = doc_text.split("### `POST /v1/brand-kits/import-yaml`", 1)[1].split("\n##", 1)[0]
    assert "`yaml`" in yaml_sec and "`is_default`" in yaml_sec
    assert "`yaml_text`" not in yaml_sec and "`set_default`" not in yaml_sec

    _, headers = make_tenant("doc-requests")

    # 1. POST /v1/channels/presets/{preset_key}/import with documented slug & name
    r_ch = client.post(
        "/v1/channels/presets/default/import",
        headers=headers,
        json={"slug": "doc-default", "name": "Doc Default"},
    )
    assert r_ch.status_code == 201, r_ch.text

    # 2. POST /v1/brand-kits/import-yaml with documented yaml, name, slug, is_default
    r_yaml = client.post(
        "/v1/brand-kits/import-yaml",
        headers=headers,
        json={"yaml": "name: Doc Kit\n", "name": "Doc Kit", "slug": "doc-kit", "is_default": True},
    )
    assert r_yaml.status_code == 201, r_yaml.text
    kit_id = r_yaml.json()["id"]

    # 3. PUT /v1/brand-kits/{kit_id}/watermark
    buf = io.BytesIO()
    Image.new("RGBA", (32, 32), (255, 255, 255, 200)).save(buf, format="PNG")
    r_wm = client.put(
        f"/v1/brand-kits/{kit_id}/watermark",
        headers={**headers, "Content-Type": "image/png"},
        params={"filename": "mark.png", "position": "bottom-right", "opacity": 0.4},
        content=buf.getvalue(),
    )
    assert r_wm.status_code == 200, r_wm.text

    # 4. GET /v1/media/resolve with documented category, name, tag
    r_up = client.post(
        "/v1/media",
        headers=headers,
        files={"file": ("logo_mark.png", buf.getvalue(), "image/png")},
        data={
            "category": "watermark",
            "tags": "brand",
            "rights_attested": "true",
            "license_basis": "customer-owned",
        },
    )
    assert r_up.status_code == 201, r_up.text
    r_res = client.get(
        "/v1/media/resolve",
        headers=headers,
        params={"category": "watermark", "name": "logo_mark", "tag": "brand"},
    )
    assert r_res.status_code == 200, r_res.text
