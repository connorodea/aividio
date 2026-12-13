"""Tests for the paid-provider spend gate in `scripts/mvp_acceptance.sh`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "mvp_acceptance.sh"


def _write_fake_live_env(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "VS_OPENROUTER_API_KEY=sk-or-test-live-key",
                "VS_ANTHROPIC_API_KEY=sk-ant-test-live-key",
                "VS_OPENAI_API_KEY=sk-openai-test-live-key",
                "VS_FISH_API_KEY=fish-test-live-key",
                "VS_DEEPGRAM_API_KEY=dg-test-live-key",
                "VS_ELEVENLABS_API_KEY=el-test-live-key",
                "VS_PEXELS_API_KEY=pexels-test-live-key",
                "VS_PIXABAY_API_KEY=pixabay-test-live-key",
                "VS_FAL_API_KEY=fal-test-live-key",
                "VS_REPLICATE_API_TOKEN=r8_test_live_token",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _run_gate(
    args: list[str],
    *,
    env_file: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(REPO_ROOT)),
        "MVP_ENV_FILE": str(env_file),
        # Also inject inherited shell keys to verify offline mode clears them too.
        "VS_OPENROUTER_API_KEY": "sk-or-inherited",
        "VS_FISH_API_KEY": "fish-inherited",
        "VS_PEXELS_API_KEY": "pexels-inherited",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_mvp_acceptance_defaults_to_offline_even_with_live_keys_in_env(tmp_path):
    env_file = _write_fake_live_env(tmp_path / ".env")
    res = _run_gate(["--check-spend-gate"], env_file=env_file)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["live_spend_enabled"] is False
    assert data["max_spend_usd"] == 0.0
    assert data["vs_env_file"] == "none"
    assert data["script_provider"] == "deterministic"
    assert data["tts_provider"] == "espeak"
    assert data["media_provider"] == "procedural"
    assert data["provider_monthly_budget_usd"] == "0"
    assert data["non_empty_paid_keys"] == []


def test_mvp_acceptance_explicit_mvp_live_0_and_offline_flag_stay_offline(tmp_path):
    env_file = _write_fake_live_env(tmp_path / ".env")
    for args, extra in (
        (["--check-spend-gate"], {"MVP_LIVE": "0"}),
        (["--offline", "--check-spend-gate"], {}),
        (["--check-spend-gate"], {"MVP_OFFLINE": "1"}),
    ):
        res = _run_gate(args, env_file=env_file, extra_env=extra)
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        assert data["live_spend_enabled"] is False
        assert data["non_empty_paid_keys"] == []


@pytest.mark.parametrize(
    ("args", "extra_env", "expected_err"),
    [
        (["--check-spend-gate"], {"MVP_LIVE": "1"}, "--allow-spend"),
        (["--allow-spend", "--check-spend-gate"], {}, "MVP_LIVE=1"),
        (["--allow-spend", "--max-spend-usd", "0.50", "--check-spend-gate"], {}, "MVP_LIVE=1"),
        (["--allow-spend", "--max-spend-usd", "0.50", "--check-spend-gate"], {"MVP_LIVE": "0"}, "conflicts"),
        (["--allow-spend", "--check-spend-gate"], {"MVP_LIVE": "1"}, "budget cap"),
        (["--allow-spend", "--max-spend-usd", "0", "--check-spend-gate"], {"MVP_LIVE": "1"}, "invalid budget"),
        (["--allow-spend", "--max-spend-usd", "-1", "--check-spend-gate"], {"MVP_LIVE": "1"}, "invalid budget"),
        (["--allow-spend", "--max-spend-usd", "25.00", "--check-spend-gate"], {"MVP_LIVE": "1"}, "invalid budget"),
        (["--allow-spend", "--max-spend-usd", "abc", "--check-spend-gate"], {"MVP_LIVE": "1"}, "invalid budget"),
        (["--max-spend-usd", "0.50", "--check-spend-gate"], {}, "--allow-spend"),
        (
            ["--offline", "--allow-spend", "--max-spend-usd", "0.50", "--check-spend-gate"],
            {"MVP_LIVE": "1"},
            "conflicting",
        ),
    ],
)
def test_mvp_acceptance_refuses_incomplete_or_unsafe_spend_opt_in(tmp_path, args, extra_env, expected_err):
    env_file = _write_fake_live_env(tmp_path / ".env")
    res = _run_gate(args, env_file=env_file, extra_env=extra_env)
    assert res.returncode == 2
    assert expected_err.lower() in res.stderr.lower()


def test_mvp_acceptance_allows_live_only_with_mvp_live_allow_spend_and_cap(tmp_path):
    env_file = _write_fake_live_env(tmp_path / ".env")

    res = _run_gate(
        ["--allow-spend", "--max-spend-usd", "0.50", "--check-spend-gate"],
        env_file=env_file,
        extra_env={"MVP_LIVE": "1"},
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["live_spend_enabled"] is True
    assert data["max_spend_usd"] == 0.5
    assert data["provider_monthly_budget_usd"] == "0.5000"
    assert "VS_OPENROUTER_API_KEY" in data["non_empty_paid_keys"]

    # Also accepts --budget-usd=<USD> alias
    res2 = _run_gate(
        ["--allow-spend", "--budget-usd=1.25", "--check-spend-gate"],
        env_file=env_file,
        extra_env={"MVP_LIVE": "1"},
    )
    assert res2.returncode == 0, res2.stderr
    data2 = json.loads(res2.stdout)
    assert data2["live_spend_enabled"] is True
    assert data2["max_spend_usd"] == 1.25
    assert data2["provider_monthly_budget_usd"] == "1.2500"
