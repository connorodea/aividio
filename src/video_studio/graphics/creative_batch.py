"""Render each local data row against the same saved creative design."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

from pydantic import ValidationError

from video_studio.production.files import publish_project

from .creative_design import (
    CreativeDesign,
    DesignValues,
    TextValue,
    TextVariable,
    compile_design,
    parse_json_data,
)
from .creative_files import load_design_file, read_bounded_file
from .render import render_scene
from .scene import SceneSpec

MAX_DATA_BYTES = 1024 * 1024
MAX_ROWS = 100


def _rows(payload: bytes, suffix: str) -> list[dict]:
    text = payload.decode("utf-8-sig")
    if suffix == ".json":
        rows = parse_json_data(text, MAX_DATA_BYTES, preserve_number_text=True)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("JSON data must be an array of row objects")
    elif suffix == ".csv":
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        try:
            header = next(reader, [])
            if not header or not all(header) or len(set(header)) != len(header):
                raise ValueError("CSV requires unique nonempty column names")
            rows = []
            for record in reader:
                if not record:
                    continue
                if len(record) != len(header):
                    raise ValueError(f"wrong number of fields at CSV line {reader.line_num}")
                rows.append(dict(zip(header, record, strict=True)))
                if len(rows) > MAX_ROWS:
                    raise ValueError(f"data exceeds {MAX_ROWS} rows")
        except csv.Error as exc:
            raise ValueError(f"invalid CSV at line {reader.line_num}: {exc}") from exc
    else:
        raise ValueError("data must be a .csv or .json file")
    if not 1 <= len(rows) <= MAX_ROWS:
        raise ValueError(f"data must contain 1 to {MAX_ROWS} rows")
    return rows


def _bindings(design: CreativeDesign, entries: list[str]) -> dict[str, str]:
    slots = [slot.name for slot in design.variables if isinstance(slot, TextVariable)]
    if not slots:
        raise ValueError("batch design requires a text variable")
    if not entries:
        return {name: name for name in slots}
    mapping = {}
    for entry in entries:
        slot, separator, column = entry.partition("=")
        if not separator or not column or slot not in slots or slot in mapping:
            raise ValueError("each --bind requires a unique declared text SLOT=COLUMN")
        mapping[slot] = column
    return mapping


def _values(row: dict, mapping: dict[str, str]) -> DesignValues:
    values = []
    for slot, column in mapping.items():
        if column not in row:
            raise ValueError(f"missing column {column!r}")
        value = row[column]
        if isinstance(value, str):
            text = value
        elif type(value) in (bool, int, float):
            text = json.dumps(value, allow_nan=False)
        else:
            raise ValueError(f"column {column!r} must contain text, a number, or a boolean")
        values.append(TextValue(kind="text", name=slot, value=text))
    return DesignValues(overrides=tuple(values))


def render_batch(
    design_path: Path, data_path: Path, output: Path, bindings: list[str], images: dict[str, bytes]
) -> dict:
    # Resolve parent aliases but preserve the final entry for the no-overwrite check.
    output = Path(os.path.normpath(Path(os.path.realpath(output.parent)) / output.name))
    if os.path.lexists(output):
        raise FileExistsError(f"output directory already exists: {output}")
    design = load_design_file(design_path)
    reference = design.reference
    payload = read_bounded_file(data_path, MAX_DATA_BYTES, "data")
    rows = _rows(payload, data_path.suffix.lower())
    mapping = _bindings(design, bindings)
    # Validate every row before capture without retaining all compiled HTML in memory.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as scenes:
        for index, row in enumerate(rows, 1):
            try:
                values = _values(row, mapping)
                spec = compile_design(design, reference, values, resolved_images=images)
            except ValidationError as exc:
                issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
                raise ValueError(f"invalid data in row {index}: {issue['type']}") from exc
            except ValueError as exc:
                raise ValueError(f"invalid data in row {index}: {exc}") from exc
            scenes.write(spec.model_dump_json() + "\n")
        scenes.seek(0)

        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".creative-batch-") as work:
            stage = Path(work) / "result"
            stage.mkdir()
            files = []
            for index, encoded in enumerate(scenes, 1):
                name = f"row-{index:03d}.mp4"
                spec = SceneSpec.model_validate_json(encoded)
                render_scene(spec, stage / name)
                with (stage / name).open("rb") as video:
                    digest = hashlib.file_digest(video, "sha256").hexdigest()
                files.append({"row": index, "file": name, "sha256": digest})
            receipt = {
                "design": reference.model_dump(),
                "data_sha256": hashlib.sha256(payload).hexdigest(),
                "bindings": mapping,
                "files": files,
            }
            (stage / "manifest.json").write_text(
                json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            publish_project(stage, output)
        return receipt
