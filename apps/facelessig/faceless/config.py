from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    openai_key: str | None
    anthropic_key: str | None
    output_dir: Path

    @classmethod
    def load(cls) -> Config:
        return cls(
            openai_key=os.getenv("OPENAI_API_KEY"),
            anthropic_key=os.getenv("ANTHROPIC_API_KEY"),
            output_dir=Path(os.getenv("FACELESSIG_OUTPUT_DIR", "./output")).resolve(),
        )

    def require_openai(self) -> str:
        if not self.openai_key:
            raise RuntimeError("OPENAI_API_KEY missing — set it in .env or your shell")
        return self.openai_key

    def require_anthropic(self) -> str:
        if not self.anthropic_key:
            raise RuntimeError("ANTHROPIC_API_KEY missing — set it in .env")
        return self.anthropic_key
