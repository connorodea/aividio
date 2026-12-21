"""Generate scripts for peptide topics with the plain OpenRouter provider (no research), for docs/research/BASELINE.md.

Usage: uv run python scripts/research_baseline.py OUT_DIR
Needs VS_OPENROUTER_API_KEY. Makes live calls; not part of the test suite.
"""

import json
import sys
from dataclasses import asdict
from pathlib import Path

from video_studio.config import get_settings
from video_studio.providers.openrouter_script import OpenRouterScriptProvider

TOPICS = [
    "BPC-157 benefits for healing injuries",
    "TB-500 vs BPC-157 for injury recovery",
    "Semaglutide vs tirzepatide for weight loss",
    "GHK-Cu copper peptide for skin and hair",
    "CJC-1295 and ipamorelin stack explained",
]


def main() -> int:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    s = get_settings()
    provider = OpenRouterScriptProvider(s.openrouter_api_key, s.openrouter_model)
    for i, topic in enumerate(TOPICS, start=1):
        script = provider.generate(topic)
        (out / f"{i:02d}.json").write_text(
            json.dumps({"topic": topic, "model": s.openrouter_model, **asdict(script)}, indent=2)
        )
        print(f"## {i}. {topic}\n" + "\n".join(f"- {line}" for line in script.sentences) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
