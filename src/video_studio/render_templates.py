"""Parameterized RenderSpec templates with typed ``{{merge}}`` substitution and batch row parsing.

Templates store a validated RenderSpec JSON blueprint containing ``{{variable}}`` placeholders alongside
typed variable declarations (``string``, ``integer``, ``number``, ``boolean``, ``color``, ``uuid``).
Whole-string placeholders (e.g. ``"{{duration_ms}}"``) resolve to typed JSON scalars; embedded placeholders
(e.g. ``"Hello {{name}}"``) interpolate string values safely.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.render_spec import MAX_RENDER_SPEC_BYTES, ValidationIssue, validate_spec_payload

MergeVarType = Literal["string", "integer", "number", "boolean", "color", "uuid"]

MAX_TEMPLATE_VARIABLES = 64
MAX_BATCH_ROWS = 100
MAX_BATCH_CSV_BYTES = 256 * 1024
MAX_MERGE_STRING_CHARS = 4000

_VAR_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]{0,63})\s*\}\}")
_WHOLE_PLACEHOLDER_RE = re.compile(r"^\{\{\s*([A-Za-z_][A-Za-z0-9_]{0,63})\s*\}\}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")


class MergeError(ValueError):
    """Typed variable substitution or template validation failure."""

    def __init__(self, message: str, *, issues: list[ValidationIssue] | None = None) -> None:
        super().__init__(message)
        self.issues = issues or []


class MergeVariableSpec(BaseModel):
    """One typed ``{{merge}}`` variable declaration on a ``RenderTemplate``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    name: str = Field(min_length=1, max_length=64, pattern=_VAR_NAME_PATTERN)
    type: MergeVarType = "string"
    required: bool = True
    default: Any | None = None
    description: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _validate_default(self) -> MergeVariableSpec:
        if self.default is not None:
            self.default = coerce_merge_value(self, self.default, from_csv=False)
        return self


def coerce_merge_value(var: MergeVariableSpec, raw: Any, *, from_csv: bool = False) -> Any:
    """Validate and coerce ``raw`` according to ``var.type``."""
    vtype = var.type
    if raw is None:
        raise MergeError(f"variable {var.name!r} cannot be null")

    if vtype == "string":
        if not isinstance(raw, str):
            raise MergeError(f"variable {var.name!r} must be a string")
        if "\0" in raw:
            raise MergeError(f"variable {var.name!r} contains a null character")
        if len(raw) > MAX_MERGE_STRING_CHARS:
            raise MergeError(f"variable {var.name!r} exceeds {MAX_MERGE_STRING_CHARS} characters")
        return raw

    if vtype == "integer":
        if isinstance(raw, bool):
            raise MergeError(f"variable {var.name!r} must be an integer, not boolean")
        if isinstance(raw, int):
            return raw
        if from_csv and isinstance(raw, str):
            text = raw.strip()
            if re.fullmatch(r"[+-]?[0-9]+", text):
                return int(text)
        raise MergeError(f"variable {var.name!r} must be an integer")

    if vtype == "number":
        if isinstance(raw, bool):
            raise MergeError(f"variable {var.name!r} must be a number, not boolean")
        if isinstance(raw, (int, float)):
            val = float(raw)
            if not math.isfinite(val):
                raise MergeError(f"variable {var.name!r} must be finite")
            return val
        if from_csv and isinstance(raw, str):
            try:
                val = float(raw.strip())
            except ValueError as exc:
                raise MergeError(f"variable {var.name!r} must be a number") from exc
            if not math.isfinite(val):
                raise MergeError(f"variable {var.name!r} must be finite")
            return val
        raise MergeError(f"variable {var.name!r} must be a number")

    if vtype == "boolean":
        if isinstance(raw, bool):
            return raw
        if from_csv and isinstance(raw, str):
            lower = raw.strip().lower()
            if lower in ("true", "1", "yes"):
                return True
            if lower in ("false", "0", "no"):
                return False
        raise MergeError(f"variable {var.name!r} must be a boolean")

    if vtype == "color":
        if not isinstance(raw, str) or not _HEX_COLOR_RE.fullmatch(raw.strip()):
            raise MergeError(f"variable {var.name!r} must be a hex color (#RRGGBB or #RRGGBBAA)")
        return raw.strip()

    if vtype == "uuid":
        if not isinstance(raw, str):
            raise MergeError(f"variable {var.name!r} must be a UUID string")
        try:
            return str(uuid.UUID(raw.strip()))
        except ValueError as exc:
            raise MergeError(f"variable {var.name!r} must be a valid UUID") from exc

    raise MergeError(f"unsupported variable type {vtype!r}")


def extract_placeholders(value: Any) -> list[str]:
    """Return sorted unique ``{{name}}`` placeholder identifiers found anywhere in ``value``."""
    found: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            for match in _PLACEHOLDER_RE.finditer(node):
                found.add(match.group(1))
        elif isinstance(node, Mapping):
            for k, v in node.items():
                if isinstance(k, str):
                    for match in _PLACEHOLDER_RE.finditer(k):
                        found.add(match.group(1))
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(value)
    return sorted(found)


def _sample_value(var: MergeVariableSpec) -> Any:
    if var.default is not None:
        return var.default
    if var.type == "string":
        return f"sample_{var.name}"
    if var.type == "integer":
        return 1000
    if var.type == "number":
        return 1.0
    if var.type == "boolean":
        return False
    if var.type == "color":
        return "#112233"
    if var.type == "uuid":
        return str(uuid.UUID(int=1))
    return "sample"


def validate_template_definition(
    spec_template: dict[str, Any],
    variables: Sequence[MergeVariableSpec] | None = None,
) -> list[MergeVariableSpec]:
    """Validate template size, variable declarations, placeholder coverage, and sample RenderSpec compilation."""
    if not isinstance(spec_template, dict):
        raise MergeError(
            "spec_template must be a JSON object",
            issues=[ValidationIssue(pointer="/spec_template", code="invalid_type", message="must be a JSON object")],
        )
    encoded_size = len(json.dumps(spec_template, ensure_ascii=False).encode("utf-8"))
    if encoded_size > MAX_RENDER_SPEC_BYTES:
        raise MergeError(f"spec_template exceeds {MAX_RENDER_SPEC_BYTES} bytes")

    placeholders = extract_placeholders(spec_template)
    if variables is None:
        declared = [MergeVariableSpec(name=name, type="string", required=True) for name in placeholders]
    else:
        if len(variables) > MAX_TEMPLATE_VARIABLES:
            raise MergeError(f"at most {MAX_TEMPLATE_VARIABLES} variables are allowed per template")
        declared = list(variables)
        seen: set[str] = set()
        for var in declared:
            if var.name in seen:
                raise MergeError(f"duplicate variable declaration {var.name!r}")
            seen.add(var.name)
        undeclared = [p for p in placeholders if p not in seen]
        if undeclared:
            raise MergeError(
                f"undeclared template placeholders: {', '.join(undeclared)}",
                issues=[
                    ValidationIssue(
                        pointer="/variables",
                        code="undeclared_placeholder",
                        message=f"placeholder '{{{{{name}}}}}' is used in spec_template but missing from variables",
                    )
                    for name in undeclared
                ],
            )

    # Dry-run merge with typed sample values and validate resulting RenderSpec structure + semantics.
    sample_values = {var.name: _sample_value(var) for var in declared}
    merged = merge_template(spec_template, declared, sample_values)
    spec, result = validate_spec_payload(merged)
    if spec is None or not result.valid:
        raise MergeError(
            "spec_template does not produce a valid RenderSpec when merged with sample values",
            issues=result.errors,
        )
    return declared


def merge_template(
    spec_template: dict[str, Any],
    variables: Sequence[MergeVariableSpec],
    values: Mapping[str, Any],
    *,
    from_csv: bool = False,
) -> dict[str, Any]:
    """Substitute typed ``values`` into ``spec_template`` ``{{merge}}`` placeholders."""
    by_name = {v.name: v for v in variables}
    unknown = sorted(k for k in values if k not in by_name)
    if unknown:
        raise MergeError(
            f"unknown template variables: {', '.join(unknown)}",
            issues=[
                ValidationIssue(
                    pointer=f"/variables/{k}",
                    code="unknown_variable",
                    message=f"variable {k!r} is not declared on this template",
                )
                for k in unknown
            ],
        )

    resolved: dict[str, Any] = {}
    issues: list[ValidationIssue] = []
    for var in variables:
        has_val = var.name in values and values[var.name] is not None
        if (
            from_csv
            and has_val
            and isinstance(values[var.name], str)
            and values[var.name] == ""
            and var.type != "string"
        ):
            has_val = False
        if has_val:
            try:
                resolved[var.name] = coerce_merge_value(var, values[var.name], from_csv=from_csv)
            except MergeError as exc:
                issues.append(
                    ValidationIssue(pointer=f"/variables/{var.name}", code="invalid_variable_type", message=str(exc))
                )
        elif var.default is not None:
            resolved[var.name] = var.default
        elif var.required:
            issues.append(
                ValidationIssue(
                    pointer=f"/variables/{var.name}",
                    code="missing_variable",
                    message=f"missing required variable {var.name!r}",
                )
            )
    if issues:
        raise MergeError("; ".join(i.message for i in issues), issues=issues)

    def _sub(node: Any) -> Any:
        if isinstance(node, str):
            whole = _WHOLE_PLACEHOLDER_RE.fullmatch(node)
            if whole is not None:
                name = whole.group(1)
                if name in resolved:
                    return resolved[name]
                raise MergeError(f"unresolved placeholder '{{{{{name}}}}}'")

            def _repl(match: re.Match[str]) -> str:
                name = match.group(1)
                if name not in resolved:
                    raise MergeError(f"unresolved placeholder '{{{{{name}}}}}'")
                val = resolved[name]
                if isinstance(val, bool):
                    return "true" if val else "false"
                return str(val)

            return _PLACEHOLDER_RE.sub(_repl, node)
        if isinstance(node, list):
            return [_sub(item) for item in node]
        if isinstance(node, Mapping):
            return {k: _sub(v) for k, v in node.items()}
        return node

    merged = _sub(spec_template)
    if not isinstance(merged, dict):
        raise MergeError("merged template must be a JSON object")
    return merged


def parse_batch_inputs(
    *,
    rows: list[dict[str, Any]] | None = None,
    csv_data: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse batch rows from either a JSON list of dicts or a UTF-8 CSV string."""
    if (rows is None and csv_data is None) or (rows is not None and csv_data is not None):
        raise MergeError("provide exactly one of rows or csv")
    if rows is not None:
        if not rows:
            raise MergeError("rows must contain at least 1 entry")
        if len(rows) > MAX_BATCH_ROWS:
            raise MergeError(f"batch exceeds maximum of {MAX_BATCH_ROWS} rows")
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise MergeError(f"row {idx + 1} must be a JSON object")
        return rows, False

    assert csv_data is not None
    raw_bytes = csv_data.encode("utf-8")
    if len(raw_bytes) > MAX_BATCH_CSV_BYTES:
        raise MergeError(f"csv payload exceeds {MAX_BATCH_CSV_BYTES} bytes")
    reader = csv.DictReader(io.StringIO(csv_data))
    if not reader.fieldnames or any(f is None or not f.strip() for f in reader.fieldnames):
        raise MergeError("csv must have a non-empty header row")
    parsed: list[dict[str, Any]] = []
    for row in reader:
        if None in row:
            raise MergeError("csv row has more columns than header")
        parsed.append({k.strip(): (v if v is not None else "") for k, v in row.items()})
        if len(parsed) > MAX_BATCH_ROWS:
            raise MergeError(f"batch exceeds maximum of {MAX_BATCH_ROWS} rows")
    if not parsed:
        raise MergeError("csv must contain at least 1 data row")
    return parsed, True
