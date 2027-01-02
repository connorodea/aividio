"""Media tools: single-purpose operations (trim, remove background, upscale, ...) with one shared contract."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar


class ToolInputError(ValueError):
    """Invalid params or inputs. `errors` lists {"path", "message"}."""

    def __init__(self, errors: list[dict[str, str]]):
        super().__init__("; ".join(f"{e['path']}: {e['message']}" for e in errors))
        self.errors = errors


@dataclass(frozen=True)
class ToolOutput:
    files: list[Path]
    data: dict[str, Any] = field(default_factory=dict)  # JSON results (e.g. colors, diff score, coordinates)


class Tool:
    name: ClassVar[str]
    category: ClassVar[str]  # "video" | "audio" | "image"
    summary: ClassVar[str]
    inputs: ClassVar[dict[str, str]]  # input name -> accepted kinds, e.g. {"video": "video/*"}
    params_schema: ClassVar[dict[str, Any]]  # JSON Schema
    license: ClassVar[str] = "proprietary"  # SPDX of the model/library it relies on
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False

    def available(self) -> tuple[bool, str]:
        return True, ""

    def validate_input_keys(self, keys: Collection[str]) -> None:
        """Check input slot names before resolving files or queueing a job."""

    def validate_params(self, params: dict[str, Any]) -> None:
        """Raise ToolInputError on semantic parameter problems that can be checked before queueing."""

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        """Raise ToolInputError on any problem."""

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        raise NotImplementedError
