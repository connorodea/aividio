"""`.env.example` lists every Settings field, and `.env.production.example` lists the server-only secrets (UPS-694).

A new field added to Settings without a line in `.env.example` fails here, so the template cannot drift behind the
code. Every line in both templates is a commented or blank placeholder for a secret; no real value belongs in them.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.config import Settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / ".env.example"
PRODUCTION = ROOT / ".env.production.example"

# Names that must be set on the production server. Each is marked "[prod]" in .env.example.
PRODUCTION_SETTINGS = (
    "database_url",
    "redis_url",
    "signing_secret",
    "public_base_url",
    "metrics_token",
    "stripe_secret_key",
    "stripe_webhook_secret",
)

# Server-only variables read by compose and the monitoring scripts, never by Settings.
PRODUCTION_SECRETS = (
    "POSTGRES_PASSWORD",
    "VS_REDIS_PASSWORD",
    "RESEND_API_KEY",
    "VS_ALERT_EMAIL_TO",
    "VS_ALERT_EMAIL_FROM",
    "VS_HEARTBEAT_URL",
    "VS_HEARTBEAT_TOKEN",
)


# Secret fields on Settings (marked repr=False so values never leak in logs), plus compose's Redis password.
def env_name(name: str) -> str:
    """The variable Settings reads for a field: its explicit VS_ alias if it has one, else VS_<NAME>."""
    alias = Settings.model_fields[name].validation_alias
    for choice in getattr(alias, "choices", [alias] if isinstance(alias, str) else []):
        if isinstance(choice, str) and choice.startswith("VS_"):
            return choice
    return f"VS_{name.upper()}"


EXAMPLE_SECRETS = frozenset(env_name(name) for name, field in Settings.model_fields.items() if not field.repr) | {
    "VS_REDIS_PASSWORD"
}

ASSIGNMENT = re.compile(r"^(?:# )?([A-Z][A-Z0-9_]*)=(.*)$", re.M)


def _documented_assignments(text: str) -> list[tuple[str, str]]:
    """(name, value) pairs that appear as an assignment line, commented (`# KEY=val`) or not (`KEY=val`)."""
    return [(m.group(1), m.group(2)) for m in ASSIGNMENT.finditer(text)]


def _documented_names(text: str) -> set[str]:
    """Variable names that appear as an assignment, commented or not."""
    return {name for name, _ in _documented_assignments(text)}


def test_every_settings_field_is_listed_in_env_example():
    documented = _documented_names(EXAMPLE.read_text())
    missing = sorted(env_name(name) for name in Settings.model_fields if env_name(name) not in documented)
    assert missing == [], f"Settings fields missing from .env.example: {missing}"


def test_env_example_lists_no_variable_that_settings_does_not_read():
    # Catches a typo or a removed field: a template line that does nothing.
    known = {env_name(name) for name in Settings.model_fields}
    extra = sorted(name for name in _documented_names(EXAMPLE.read_text()) if name not in known)
    # VS_ variables read outside Settings (compose, scripts, the web UI) are allowed; they are listed here on purpose.
    allowed_outside_settings = {"VS_EFFECTS_HOST_DIR", "VS_ALERT_EMAIL_FROM", "VS_REDIS_PASSWORD"}
    assert [n for n in extra if n not in allowed_outside_settings] == []


def test_env_example_lists_each_variable_once_and_ignores_prose_comments():
    assignments = _documented_assignments(EXAMPLE.read_text())
    names = [name for name, _ in assignments]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], f"Variables assigned more than once in .env.example: {duplicates}"
    for name, value in assignments:
        assert name.startswith("VS_"), f"Non-VS_ match in .env.example: {name}"
        assert not re.match(r"^[A-Za-z0-9_-]+:\s", value), (
            f"Prose comment matched as assignment in .env.example: {name}={value}"
        )


def test_env_example_holds_no_value_for_any_secret():
    by_name: dict[str, list[str]] = {}
    for name, value in _documented_assignments(EXAMPLE.read_text()):
        by_name.setdefault(name, []).append(value.strip())
    missing = sorted(EXAMPLE_SECRETS - by_name.keys())
    assert missing == [], f"Secret variables missing from .env.example: {missing}"
    populated = sorted(name for name in EXAMPLE_SECRETS if any(by_name[name]))
    assert populated == [], f"Secret variables carry a value in .env.example: {populated}"


@pytest.mark.parametrize("field", PRODUCTION_SETTINGS)
def test_production_settings_are_marked_prod(field):
    lines = EXAMPLE.read_text().splitlines()
    name = f"VS_{field.upper()}"
    index = next((i for i, line in enumerate(lines) if re.match(rf"^(?:# )?{name}=", line)), None)
    assert index is not None, f"{name} is not in .env.example"
    assert "[prod]" in lines[index - 1] or "[prod]" in lines[index], f"{name} is not marked [prod] in .env.example"


def test_production_template_exists_and_lists_every_server_secret():
    assert PRODUCTION.exists(), ".env.production.example is missing"
    names = _documented_names(PRODUCTION.read_text())
    missing = sorted(set(PRODUCTION_SECRETS) - names)
    assert missing == [], f"server-only variables missing from .env.production.example: {missing}"
    extra = sorted(names - set(PRODUCTION_SECRETS))
    assert extra == [], f"unexpected variables in .env.production.example: {extra}"


def test_production_template_marks_each_secret_required_and_holds_no_value():
    lines = PRODUCTION.read_text().splitlines()
    for secret in PRODUCTION_SECRETS:
        index = next((i for i, line in enumerate(lines) if re.match(rf"^{secret}\s*=", line)), None)
        assert index is not None, f"{secret} has no uncommented assignment in .env.production.example"
        assert "required" in lines[index - 1].lower(), f"{secret} is not marked required"
        value = lines[index].split("=", 1)[1].strip()
        assert value == "", f"{secret} carries a value in .env.production.example"


def test_render_alertmanager_variables_are_covered_by_production_templates(tmp_path):
    script_path = ROOT / "deploy" / "server" / "monitoring" / "render-alertmanager.sh"
    script = script_path.read_text()
    read_keys = set(re.findall(r"read_env_value\s+([A-Z0-9_]+)", script))
    covered = set(PRODUCTION_SECRETS) | {f"VS_{field.upper()}" for field in PRODUCTION_SETTINGS}
    assert read_keys and read_keys <= covered
    if shutil.which("envsubst"):
        filled = re.sub(r"^([A-Z0-9_]+)=$", r"\1=dummy_val", PRODUCTION.read_text(), flags=re.M)
        (tmp_path / ".env").write_text(filled + "\nVS_METRICS_TOKEN=dummy_val\n")
        (tmp_path / "alertmanager.yml.tmpl").write_text((script_path.parent / "alertmanager.yml.tmpl").read_text())
        patched = script.replace("/opt/video-studio/.env", str(tmp_path / ".env")).replace("chown 65534:65534", "true")
        render_sh = tmp_path / "render-alertmanager.sh"
        render_sh.write_text(patched)
        proc = subprocess.run(["bash", str(render_sh)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        assert (tmp_path / "alertmanager.yml").is_file()


def test_r3_f15_env_example_marks_direct_openai_image_generation_unavailable():
    """Round 3 Finding #15: `.env.example` must not advertise disabled OpenAI `dalle` image generation."""
    from video_studio.pipeline import ai_visuals_available, default_visuals
    from video_studio.providers.openai_images import APPROVED_MODELS

    text = EXAMPLE.read_text(encoding="utf-8")
    assert "dalle generates stills using VS_OPENAI_API_KEY" not in text
    assert "\nVS_OPENAI_IMAGE_MODEL=gpt-image-1" not in text
    assert "unavailable" in text.lower()
    assert APPROVED_MODELS == frozenset()

    cfg = Settings(_env_file=None, media_provider="dalle", openai_api_key="fixture")
    assert ai_visuals_available(cfg) is False
    assert default_visuals(cfg) == "stock"
