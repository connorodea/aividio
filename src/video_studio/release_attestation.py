"""CycloneDX 1.5 SBOM generation, offline vulnerability policy gate, SLSA provenance, and backup restore drills.

Uses only Python 3.13 standard library modules plus ``pydantic`` so production images built with
``uv sync --no-dev`` import and execute every release/restore verification path without extra packages.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import tomllib
import urllib.parse
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SeverityLevel = Literal["low", "medium", "high", "critical"]
EcosystemName = Literal["pypi", "npm"]

_SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_STRING_RE = re.compile(r"^v?\d+\.\d+(?:\.\d+)*(?:[-+._][A-Za-z0-9.+_-]+)?$")
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_IMAGE_KEY_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_RAW_OCI_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PINNED_OCI_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*@sha256:[0-9a-f]{64}$")
_PNPM_INTEGRITY_RE = re.compile(r"integrity:\s*(sha256|sha384|sha512)-([A-Za-z0-9+/=]+)")
_PEP503_NORM_RE = re.compile(r"[-_.]+")
_RANGE_CLAUSE_RE = re.compile(r"^\s*(>=|<=|==|!=|>|<)\s*(.+?)\s*$")
_VERSION_TOKEN_RE = re.compile(r"(\d+|[A-Za-z]+)")

_PRERELEASE_STAGE_MAP: dict[str, int] = {
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "c": 3,
    "rc": 3,
    "pre": 3,
    "preview": 3,
}

_STREAM_CHUNK_BYTES = 65_536


class ReleaseAttestationError(ValueError):
    """Raised when SBOM, vulnerability gate, provenance, or backup drill validation fails."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class ReleaseRecordNotFoundError(ReleaseAttestationError):
    """Raised when a stored release attestation or restore drill ID does not exist."""

    status_code: int = 404

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


def _ensure_utc_datetime(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ReleaseAttestationError(f"{field_name} must be a datetime instance")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ReleaseAttestationError(f"{field_name} must be timezone-aware UTC")
    return value.astimezone(UTC)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalize_pypi_name(name: str) -> str:
    cleaned = _PEP503_NORM_RE.sub("-", name.strip()).lower()
    if not cleaned:
        raise ReleaseAttestationError("Empty PyPI package name")
    return cleaned


def _normalize_npm_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ReleaseAttestationError("Empty npm package name")
    return cleaned


def _pypi_purl(name: str, version: str) -> str:
    norm = _normalize_pypi_name(name)
    encoded_ver = urllib.parse.quote(version.strip(), safe="")
    return f"pkg:pypi/{norm}@{encoded_ver}"


def _npm_purl(name: str, version: str) -> str:
    cleaned = _normalize_npm_name(name)
    encoded_ver = urllib.parse.quote(version.strip(), safe="")
    if cleaned.startswith("@") and "/" in cleaned:
        scope, pkg = cleaned[1:].split("/", 1)
        esc_scope = urllib.parse.quote(scope, safe="")
        esc_pkg = urllib.parse.quote(pkg, safe="")
        return f"pkg:npm/%40{esc_scope}/{esc_pkg}@{encoded_ver}"
    esc_name = urllib.parse.quote(cleaned, safe="")
    return f"pkg:npm/{esc_name}@{encoded_ver}"


def _open_regular_nofollow(path: Path, *, label: str) -> IO[bytes]:
    if path.is_symlink():
        raise ReleaseAttestationError(f"{label} must not be a symlink: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ReleaseAttestationError(f"Unable to open {label} safely: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ReleaseAttestationError(f"{label} is not a regular file: {path}")
        return os.fdopen(fd, "rb")
    except ReleaseAttestationError:
        raise
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise ReleaseAttestationError(f"Failed inspecting {label}: {exc}") from exc


# ---------------------------------------------------------------------------
# 1. CycloneDX 1.5 SBOM Models & Lockfile Parsers
# ---------------------------------------------------------------------------


class SbomBundle(BaseModel):
    """Deterministic CycloneDX 1.5 BOM bundle and canonical SHA-256 digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bom: dict[str, Any]
    canonical_json: str
    sbom_sha256: str
    pypi_count: int
    npm_count: int
    component_count: int
    dependency_edge_count: int


def _extract_uv_sha256_hashes(pkg_entry: Mapping[str, Any]) -> list[dict[str, str]]:
    digests: set[str] = set()
    sdist = pkg_entry.get("sdist")
    if isinstance(sdist, Mapping):
        raw_hash = sdist.get("hash")
        if isinstance(raw_hash, str) and raw_hash.startswith("sha256:"):
            candidate = raw_hash.removeprefix("sha256:").lower()
            if _SHA256_HEX_RE.match(candidate):
                digests.add(candidate)
    wheels = pkg_entry.get("wheels")
    if isinstance(wheels, Sequence) and not isinstance(wheels, (str, bytes)):
        for wheel in wheels:
            if isinstance(wheel, Mapping):
                raw_hash = wheel.get("hash")
                if isinstance(raw_hash, str) and raw_hash.startswith("sha256:"):
                    candidate = raw_hash.removeprefix("sha256:").lower()
                    if _SHA256_HEX_RE.match(candidate):
                        digests.add(candidate)
    return [{"alg": "SHA-256", "content": d} for d in sorted(digests)]


def _parse_uv_lock(
    uv_lock_path: Path,
) -> tuple[str | None, str | None, dict[str, dict[str, Any]], dict[str, set[str]], set[str]]:
    with _open_regular_nofollow(uv_lock_path, label="uv.lock") as fp:
        raw_text = fp.read().decode("utf-8", errors="strict")
    try:
        parsed = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseAttestationError(f"Malformed uv.lock TOML: {exc}") from exc

    packages = parsed.get("package")
    if not isinstance(packages, list):
        raise ReleaseAttestationError("uv.lock contains no [[package]] list")

    detected_root_name: str | None = None
    detected_root_version: str | None = None
    components_by_ref: dict[str, dict[str, Any]] = {}
    refs_by_norm_name: dict[str, list[str]] = {}
    raw_edges_by_source: list[tuple[str | None, list[str]]] = []

    for pkg in packages:
        if not isinstance(pkg, Mapping):
            continue
        raw_name = pkg.get("name")
        raw_ver = pkg.get("version")
        if not isinstance(raw_name, str) or not isinstance(raw_ver, str) or not raw_ver.strip():
            continue
        norm_name = _normalize_pypi_name(raw_name)
        version = raw_ver.strip()
        source = pkg.get("source")
        is_self_root = isinstance(source, Mapping) and ("editable" in source or "virtual" in source)

        dep_names: list[str] = []
        deps = pkg.get("dependencies")
        if isinstance(deps, list):
            for dep in deps:
                if isinstance(dep, Mapping) and isinstance(dep.get("name"), str):
                    dep_names.append(_normalize_pypi_name(dep["name"]))
        opt_deps = pkg.get("optional-dependencies")
        if isinstance(opt_deps, Mapping):
            for extra_items in opt_deps.values():
                if isinstance(extra_items, list):
                    for dep in extra_items:
                        if isinstance(dep, Mapping) and isinstance(dep.get("name"), str):
                            dep_names.append(_normalize_pypi_name(dep["name"]))

        if is_self_root:
            detected_root_name = norm_name
            detected_root_version = version
            raw_edges_by_source.append((None, dep_names))
            continue

        purl = _pypi_purl(norm_name, version)
        comp: dict[str, Any] = {
            "type": "library",
            "bom-ref": purl,
            "name": norm_name,
            "version": version,
            "purl": purl,
            "properties": [{"name": "cdx:ecosystem", "value": "pypi"}],
        }
        hashes = _extract_uv_sha256_hashes(pkg)
        if hashes:
            comp["hashes"] = hashes
        components_by_ref[purl] = comp
        refs_by_norm_name.setdefault(norm_name, []).append(purl)
        raw_edges_by_source.append((purl, dep_names))

    edges: dict[str, set[str]] = {ref: set() for ref in components_by_ref}
    root_direct_refs: set[str] = set()
    for src_ref, dep_names in raw_edges_by_source:
        resolved_targets: set[str] = set()
        for dep_name in dep_names:
            for target_ref in refs_by_norm_name.get(dep_name, ()):
                if target_ref != src_ref:
                    resolved_targets.add(target_ref)
        if src_ref is None:
            root_direct_refs.update(resolved_targets)
        else:
            edges.setdefault(src_ref, set()).update(resolved_targets)

    return detected_root_name, detected_root_version, components_by_ref, edges, root_direct_refs


def _strip_yaml_scalar(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and ((s[0] == "'" and s[-1] == "'") or (s[0] == '"' and s[-1] == '"')):
        return s[1:-1]
    return s


def _parse_pnpm_pkg_coord(raw_key: str) -> tuple[str, str]:
    unquoted = _strip_yaml_scalar(raw_key.rstrip(":").strip())
    if unquoted.startswith("/"):
        unquoted = unquoted[1:]
    base = unquoted.split("(", 1)[0].strip()
    at_idx = base.rfind("@")
    if at_idx <= 0:
        raise ReleaseAttestationError(f"Invalid pnpm package coordinate: {raw_key!r}")
    pkg_name = base[:at_idx].strip()
    version = base[at_idx + 1 :].strip()
    if not pkg_name or not version:
        raise ReleaseAttestationError(f"Incomplete pnpm package coordinate: {raw_key!r}")
    return pkg_name, version


def _resolve_pnpm_dep_version(dep_name: str, raw_ver: str) -> tuple[str, str] | None:
    cleaned = _strip_yaml_scalar(raw_ver).split("(", 1)[0].strip()
    if not cleaned or cleaned.startswith(("link:", "workspace:", "file:")):
        return None
    if cleaned.startswith("npm:"):
        aliased = cleaned.removeprefix("npm:")
        at_idx = aliased.rfind("@")
        if at_idx > 0:
            return aliased[:at_idx], aliased[at_idx + 1 :]
        return None
    return dep_name, cleaned


def _decode_pnpm_integrity(line: str) -> dict[str, str] | None:
    match = _PNPM_INTEGRITY_RE.search(line)
    if not match:
        return None
    alg_raw, b64_digest = match.group(1), match.group(2)
    alg_map = {
        "sha256": "SHA-256",
        "sha384": "SHA-384",
        "sha512": "SHA-512",
    }
    try:
        decoded = base64.b64decode(b64_digest, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ReleaseAttestationError(f"Invalid base64 integrity digest in pnpm-lock.yaml: {exc}") from exc
    if not decoded:
        raise ReleaseAttestationError("Empty integrity digest in pnpm-lock.yaml")
    return {"alg": alg_map[alg_raw], "content": decoded.hex()}


def _parse_pnpm_lock(
    pnpm_lock_path: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]], set[str]]:
    with _open_regular_nofollow(pnpm_lock_path, label="pnpm-lock.yaml") as fp:
        raw_text = fp.read().decode("utf-8", errors="strict")

    lines = raw_text.splitlines()
    has_lockfile_header = any(line.strip().startswith("lockfileVersion:") for line in lines[:20])
    if not has_lockfile_header:
        raise ReleaseAttestationError("Invalid pnpm-lock.yaml: missing lockfileVersion header")

    section: str | None = None
    current_pkg_ref: str | None = None
    current_snapshot_ref: str | None = None
    snapshot_subkey: str | None = None
    importer_subkey: str | None = None
    importer_dep_name: str | None = None

    components_by_ref: dict[str, dict[str, Any]] = {}
    hashes_by_ref: dict[str, dict[tuple[str, str], dict[str, str]]] = {}
    edges: dict[str, set[str]] = {}
    root_direct_refs: set[str] = set()

    def _ensure_npm_component(pkg_name: str, version: str) -> str:
        purl = _npm_purl(pkg_name, version)
        if purl not in components_by_ref:
            comp: dict[str, Any] = {
                "type": "library",
                "bom-ref": purl,
                "name": pkg_name,
                "version": version,
                "purl": purl,
                "properties": [{"name": "cdx:ecosystem", "value": "npm"}],
            }
            components_by_ref[purl] = comp
            edges.setdefault(purl, set())
        return purl

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            section = stripped.rstrip(":")
            current_pkg_ref = None
            current_snapshot_ref = None
            snapshot_subkey = None
            importer_subkey = None
            importer_dep_name = None
            continue

        if section == "packages":
            if indent == 2 and stripped.endswith(":"):
                pkg_name, version = _parse_pnpm_pkg_coord(stripped[:-1])
                current_pkg_ref = _ensure_npm_component(pkg_name, version)
            elif indent >= 4 and current_pkg_ref is not None and "integrity:" in stripped:
                hash_obj = _decode_pnpm_integrity(stripped)
                if hash_obj is not None:
                    hashes_by_ref.setdefault(current_pkg_ref, {})[(hash_obj["alg"], hash_obj["content"])] = hash_obj

        elif section == "importers":
            if indent == 2 and stripped.endswith(":"):
                importer_subkey = None
                importer_dep_name = None
            elif indent == 4 and stripped.endswith(":"):
                importer_subkey = stripped[:-1]
                importer_dep_name = None
            elif (
                indent == 6
                and importer_subkey in {"dependencies", "devDependencies", "optionalDependencies"}
                and stripped.endswith(":")
            ):
                importer_dep_name = _strip_yaml_scalar(stripped[:-1])
            elif indent == 8 and importer_dep_name is not None and stripped.startswith("version:"):
                ver_val = stripped.split(":", 1)[1].strip()
                resolved = _resolve_pnpm_dep_version(importer_dep_name, ver_val)
                if resolved is not None:
                    dep_pkg, dep_ver = resolved
                    target_ref = _ensure_npm_component(dep_pkg, dep_ver)
                    root_direct_refs.add(target_ref)

        elif section == "snapshots":
            if indent == 2:
                key_part = stripped[:-2].strip() if stripped.endswith("{}") else stripped.rstrip(":")
                pkg_name, version = _parse_pnpm_pkg_coord(key_part)
                current_snapshot_ref = _ensure_npm_component(pkg_name, version)
                snapshot_subkey = None
            elif indent == 4 and stripped.endswith(":"):
                snapshot_subkey = stripped[:-1]
            elif (
                indent == 6
                and current_snapshot_ref is not None
                and snapshot_subkey in {"dependencies", "optionalDependencies"}
                and ":" in stripped
            ):
                raw_dep_k, raw_dep_v = stripped.split(":", 1)
                dep_key = _strip_yaml_scalar(raw_dep_k)
                resolved = _resolve_pnpm_dep_version(dep_key, raw_dep_v)
                if resolved is not None:
                    dep_pkg, dep_ver = resolved
                    target_ref = _ensure_npm_component(dep_pkg, dep_ver)
                    if target_ref != current_snapshot_ref:
                        edges.setdefault(current_snapshot_ref, set()).add(target_ref)

    for ref, ref_hashes in hashes_by_ref.items():
        if ref in components_by_ref and ref_hashes:
            ordered = [ref_hashes[k] for k in sorted(ref_hashes)]
            components_by_ref[ref]["hashes"] = ordered

    return components_by_ref, edges, root_direct_refs


def generate_cyclonedx_sbom(
    uv_lock_path: Path | str | None = None,
    pnpm_lock_path: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
    app_name: str = "video-studio",
    app_version: str | None = None,
) -> SbomBundle:
    """Generate a deterministic CycloneDX 1.5 JSON SBOM from ``uv.lock`` and ``pnpm-lock.yaml``."""
    if uv_lock_path is None and pnpm_lock_path is None:
        resolved_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
        cand_uv = resolved_root / "uv.lock"
        cand_pnpm = resolved_root / "web" / "pnpm-lock.yaml"
        uv_path: Path | None = cand_uv if cand_uv.exists() else None
        pnpm_path: Path | None = cand_pnpm if cand_pnpm.exists() else None
    else:
        uv_path = Path(uv_lock_path) if uv_lock_path is not None else None
        pnpm_path = Path(pnpm_lock_path) if pnpm_lock_path is not None else None

    if uv_path is None and pnpm_path is None:
        raise ReleaseAttestationError("At least one lockfile (uv.lock or pnpm-lock.yaml) is required")

    all_components: dict[str, dict[str, Any]] = {}
    all_edges: dict[str, set[str]] = {}
    root_direct_deps: set[str] = set()
    pypi_count = 0
    npm_count = 0
    detected_name: str | None = None
    detected_version: str | None = None

    if uv_path is not None:
        if not uv_path.exists():
            raise ReleaseAttestationError(f"uv.lock not found: {uv_path}")
        u_name, u_ver, uv_comps, uv_edges, uv_root_deps = _parse_uv_lock(uv_path)
        detected_name = u_name
        detected_version = u_ver
        pypi_count = len(uv_comps)
        all_components.update(uv_comps)
        for ref, targets in uv_edges.items():
            all_edges.setdefault(ref, set()).update(targets)
        root_direct_deps.update(uv_root_deps)

    if pnpm_path is not None:
        if not pnpm_path.exists():
            raise ReleaseAttestationError(f"pnpm-lock.yaml not found: {pnpm_path}")
        npm_comps, npm_edges, npm_root_deps = _parse_pnpm_lock(pnpm_path)
        npm_count = len(npm_comps)
        all_components.update(npm_comps)
        for ref, targets in npm_edges.items():
            all_edges.setdefault(ref, set()).update(targets)
        root_direct_deps.update(npm_root_deps)

    effective_name = (app_name or detected_name or "video-studio").strip()
    effective_version = (app_version or detected_version or "0.0.0").strip()
    if not effective_name or not effective_version:
        raise ReleaseAttestationError("Application name and version must be non-empty")

    root_bom_ref = (
        f"pkg:generic/{urllib.parse.quote(effective_name, safe='')}@{urllib.parse.quote(effective_version, safe='')}"
    )
    sorted_components = [all_components[k] for k in sorted(all_components)]

    all_edges[root_bom_ref] = set(root_direct_deps)
    for comp in sorted_components:
        all_edges.setdefault(comp["bom-ref"], set())

    sorted_dependencies: list[dict[str, Any]] = []
    total_edges = 0
    for ref in sorted(all_edges):
        depends_on = sorted(target for target in all_edges[ref] if target in all_components)
        total_edges += len(depends_on)
        sorted_dependencies.append({"ref": ref, "dependsOn": depends_on})

    seed_payload = {
        "root": root_bom_ref,
        "components": sorted_components,
        "dependencies": sorted_dependencies,
    }
    deterministic_uuid = uuid.uuid5(uuid.NAMESPACE_OID, _canonical_json(seed_payload))

    bom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{deterministic_uuid}",
        "version": 1,
        "metadata": {
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "name": "video-studio-release-attestation",
                        "version": "1.0.0",
                    }
                ]
            },
            "component": {
                "type": "application",
                "bom-ref": root_bom_ref,
                "name": effective_name,
                "version": effective_version,
            },
        },
        "components": sorted_components,
        "dependencies": sorted_dependencies,
    }
    canonical = _canonical_json(bom)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return SbomBundle(
        bom=bom,
        canonical_json=canonical,
        sbom_sha256=digest,
        pypi_count=pypi_count,
        npm_count=npm_count,
        component_count=len(sorted_components),
        dependency_edge_count=total_edges,
    )


# ---------------------------------------------------------------------------
# 2. Pure-Stdlib PEP 440 / SemVer Comparator & Offline Vulnerability Gate
# ---------------------------------------------------------------------------


def _parse_version_key(
    raw_version: str,
) -> tuple[int, tuple[int, ...], tuple[int, int, str, int, int]]:
    cleaned = raw_version.strip()
    if not cleaned:
        raise ReleaseAttestationError("Version string must not be empty")

    # Strip local/build metadata (+...)
    cleaned = cleaned.split("+", 1)[0].strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]

    epoch = 0
    if "!" in cleaned:
        epoch_str, cleaned = cleaned.split("!", 1)
        if not epoch_str.isdigit():
            raise ReleaseAttestationError(f"Invalid version epoch in {raw_version!r}")
        epoch = int(epoch_str)

    tokens = _VERSION_TOKEN_RE.findall(cleaned.lower())
    if not tokens or not tokens[0].isdigit():
        raise ReleaseAttestationError(f"Invalid version {raw_version!r}")

    idx = 0
    release_nums: list[int] = []
    while idx < len(tokens) and tokens[idx].isdigit():
        release_nums.append(int(tokens[idx]))
        idx += 1

    # Strip trailing zeros so 1.2 == 1.2.0 while preserving at least (0,)
    while len(release_nums) > 1 and release_nums[-1] == 0:
        release_nums.pop()

    # Phase rank: -2 = pure dev, -1 = prerelease, 0 = final release, +1 = post release
    phase = 0
    pre_rank = 0
    pre_label = ""
    stage_num = 0
    sub_num = 0

    if idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        next_num = 0
        if idx < len(tokens) and tokens[idx].isdigit():
            next_num = int(tokens[idx])
            idx += 1

        if tok == "dev":
            phase = -2
            stage_num = next_num
        elif tok in {"post", "rev", "r"}:
            phase = 1
            stage_num = next_num
            if idx < len(tokens) and tokens[idx] == "dev":
                idx += 1
                sub_num = -1
                if idx < len(tokens) and tokens[idx].isdigit():
                    sub_num = -1_000_000 + int(tokens[idx])
        else:
            phase = -1
            pre_rank = _PRERELEASE_STAGE_MAP.get(tok, 9)
            pre_label = "" if tok in _PRERELEASE_STAGE_MAP else tok
            stage_num = next_num
            if idx < len(tokens) and tokens[idx] == "dev":
                idx += 1
                sub_num = -1
                if idx < len(tokens) and tokens[idx].isdigit():
                    sub_num = -1_000_000 + int(tokens[idx])

    return epoch, tuple(release_nums), (phase, pre_rank, pre_label, stage_num, sub_num)


def compare_versions(left: str, right: str) -> int:
    """Compare two PEP 440 / SemVer version strings using pure Python stdlib.

    Returns ``-1`` if ``left < right``, ``0`` if ``left == right``, or ``1`` if ``left > right``.
    """
    lk = _parse_version_key(left)
    rk = _parse_version_key(right)
    if lk < rk:
        return -1
    if lk > rk:
        return 1
    return 0


def version_matches_ranges(version: str, affected_ranges: str) -> bool:
    """Evaluate ``version`` against comma-separated AND clauses (with optional ``||`` OR groups)."""
    raw_spec = affected_ranges.strip()
    if not raw_spec:
        raise ReleaseAttestationError("affected_ranges must not be empty")
    if raw_spec == "*":
        _parse_version_key(version)
        return True

    or_groups = [grp.strip() for grp in raw_spec.split("||") if grp.strip()]
    if not or_groups:
        raise ReleaseAttestationError(f"Invalid affected_ranges: {affected_ranges!r}")

    for group in or_groups:
        clauses = [c.strip() for c in group.split(",") if c.strip()]
        if not clauses:
            raise ReleaseAttestationError(f"Empty range clause in {affected_ranges!r}")
        group_matched = True
        for clause in clauses:
            m = _RANGE_CLAUSE_RE.match(clause)
            if not m:
                raise ReleaseAttestationError(f"Unsupported version specifier {clause!r}")
            op, target = m.group(1), m.group(2)
            cmp_val = compare_versions(version, target)
            matched = (
                (op == "==" and cmp_val == 0)
                or (op == "!=" and cmp_val != 0)
                or (op == "<" and cmp_val < 0)
                or (op == "<=" and cmp_val <= 0)
                or (op == ">" and cmp_val > 0)
                or (op == ">=" and cmp_val >= 0)
            )
            if not matched:
                group_matched = False
                break
        if group_matched:
            return True
    return False


class VulnerabilityAdvisory(BaseModel):
    """Offline vulnerability advisory record evaluated against SBOM components."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    advisory_id: str = Field(min_length=1)
    cve_id: str | None = None
    ecosystem: EcosystemName
    package: str = Field(min_length=1)
    affected_ranges: str = Field(min_length=1)
    severity: SeverityLevel
    fixed_version: str | None = None
    summary: str = ""


class VulnerabilityWaiver(BaseModel):
    """Time-bounded, audited exception for a known advisory on a specific package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    advisory_id: str = Field(min_length=1)
    cve_id: str | None = None
    ecosystem: EcosystemName | None = None
    package: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _validate_tz_aware_expires_at(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, field_name="expires_at")


class VulnerabilityFinding(BaseModel):
    """Matched advisory on an installed SBOM component."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    advisory_id: str
    cve_id: str | None = None
    ecosystem: EcosystemName
    package: str
    installed_version: str
    purl: str
    severity: SeverityLevel
    fixed_version: str | None = None
    waived: bool
    waiver_approved_by: str | None = None
    waiver_expires_at: datetime | None = None


class ExpiredWaiverRecord(BaseModel):
    """Expired waiver surfaced during vulnerability gate evaluation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    advisory_id: str
    package: str
    approved_by: str
    expires_at: datetime


class VulnerabilityGateReport(BaseModel):
    """Deterministic result of running the vulnerability and waiver policy gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    fail_on_severity: SeverityLevel
    evaluated_at: datetime
    sbom_sha256: str
    scanned_components: int
    findings: tuple[VulnerabilityFinding, ...]
    blocking_findings: tuple[VulnerabilityFinding, ...]
    waived_findings: tuple[VulnerabilityFinding, ...]
    expired_waivers: tuple[ExpiredWaiverRecord, ...]
    report_sha256: str


def _normalize_pkg_for_ecosystem(ecosystem: EcosystemName, package: str) -> str:
    if ecosystem == "pypi":
        return _normalize_pypi_name(package)
    return _normalize_npm_name(package)


def _waiver_matches_advisory(
    waiver: VulnerabilityWaiver,
    advisory: VulnerabilityAdvisory,
) -> bool:
    if waiver.ecosystem is not None and waiver.ecosystem != advisory.ecosystem:
        return False
    norm_waiver_pkg = _normalize_pkg_for_ecosystem(advisory.ecosystem, waiver.package)
    norm_adv_pkg = _normalize_pkg_for_ecosystem(advisory.ecosystem, advisory.package)
    if norm_waiver_pkg != norm_adv_pkg:
        return False
    adv_ids = {advisory.advisory_id}
    if advisory.cve_id:
        adv_ids.add(advisory.cve_id)
    waiver_ids = {waiver.advisory_id}
    if waiver.cve_id:
        waiver_ids.add(waiver.cve_id)
    return bool(adv_ids & waiver_ids)


def evaluate_sbom_vulnerabilities(
    sbom: SbomBundle | Mapping[str, Any],
    *,
    advisories: Iterable[VulnerabilityAdvisory],
    waivers: Iterable[VulnerabilityWaiver] = (),
    fail_on_severity: SeverityLevel = "high",
    now: datetime | None = None,
) -> VulnerabilityGateReport:
    """Evaluate SBOM components against offline advisories and time-bounded UTC waivers."""
    if fail_on_severity not in _SEVERITY_RANK:
        raise ReleaseAttestationError(f"Unsupported fail_on_severity: {fail_on_severity!r}")

    eval_now = _ensure_utc_datetime(now, field_name="now") if now is not None else datetime.now(UTC)

    if isinstance(sbom, SbomBundle):
        bom_dict = sbom.bom
        sbom_sha = sbom.sbom_sha256
    elif isinstance(sbom, Mapping):
        bom_dict = dict(sbom)
        sbom_sha = hashlib.sha256(_canonical_json(bom_dict).encode("utf-8")).hexdigest()
    else:
        raise ReleaseAttestationError("sbom must be an SbomBundle or CycloneDX mapping")

    components = bom_dict.get("components")
    if not isinstance(components, list):
        raise ReleaseAttestationError("CycloneDX BOM missing components list")

    advisory_list = list(advisories)
    waiver_list = list(waivers)

    active_waivers: list[VulnerabilityWaiver] = []
    expired_records: list[ExpiredWaiverRecord] = []
    seen_expired_keys: set[tuple[str, str, str, str]] = set()

    for waiver in waiver_list:
        exp_utc = _ensure_utc_datetime(waiver.expires_at, field_name="waiver.expires_at")
        if exp_utc <= eval_now:
            exp_key = (waiver.advisory_id, waiver.package, waiver.approved_by, exp_utc.isoformat())
            if exp_key not in seen_expired_keys:
                seen_expired_keys.add(exp_key)
                expired_records.append(
                    ExpiredWaiverRecord(
                        advisory_id=waiver.advisory_id,
                        package=waiver.package,
                        approved_by=waiver.approved_by,
                        expires_at=exp_utc,
                    )
                )
        else:
            active_waivers.append(waiver)

    advisories_by_target: dict[tuple[EcosystemName, str], list[VulnerabilityAdvisory]] = {}
    for adv in advisory_list:
        norm_pkg = _normalize_pkg_for_ecosystem(adv.ecosystem, adv.package)
        advisories_by_target.setdefault((adv.ecosystem, norm_pkg), []).append(adv)

    findings: list[VulnerabilityFinding] = []
    for comp in components:
        if not isinstance(comp, Mapping):
            continue
        purl = str(comp.get("purl", ""))
        raw_name = str(comp.get("name", ""))
        version = str(comp.get("version", ""))
        if not purl or not raw_name or not version:
            continue

        ecosystem: EcosystemName | None = None
        if purl.startswith("pkg:pypi/"):
            ecosystem = "pypi"
        elif purl.startswith("pkg:npm/"):
            ecosystem = "npm"
        if ecosystem is None:
            continue

        norm_name = _normalize_pkg_for_ecosystem(ecosystem, raw_name)
        candidate_advisories = advisories_by_target.get((ecosystem, norm_name), ())
        for adv in candidate_advisories:
            if not version_matches_ranges(version, adv.affected_ranges):
                continue
            matched_waiver = next(
                (w for w in active_waivers if _waiver_matches_advisory(w, adv)),
                None,
            )
            findings.append(
                VulnerabilityFinding(
                    advisory_id=adv.advisory_id,
                    cve_id=adv.cve_id,
                    ecosystem=ecosystem,
                    package=norm_name,
                    installed_version=version,
                    purl=purl,
                    severity=adv.severity,
                    fixed_version=adv.fixed_version,
                    waived=matched_waiver is not None,
                    waiver_approved_by=matched_waiver.approved_by if matched_waiver else None,
                    waiver_expires_at=matched_waiver.expires_at if matched_waiver else None,
                )
            )

    findings.sort(key=lambda f: (-_SEVERITY_RANK[f.severity], f.ecosystem, f.package, f.advisory_id))
    threshold_rank = _SEVERITY_RANK[fail_on_severity]
    blocking = tuple(f for f in findings if not f.waived and _SEVERITY_RANK[f.severity] >= threshold_rank)
    waived_tuple = tuple(f for f in findings if f.waived)
    expired_tuple = tuple(expired_records)
    passed = len(blocking) == 0

    report_payload = {
        "passed": passed,
        "fail_on_severity": fail_on_severity,
        "evaluated_at": eval_now.isoformat(),
        "sbom_sha256": sbom_sha,
        "scanned_components": len(components),
        "findings": [f.model_dump(mode="json") for f in findings],
        "expired_waivers": [e.model_dump(mode="json") for e in expired_tuple],
    }
    report_sha = hashlib.sha256(_canonical_json(report_payload).encode("utf-8")).hexdigest()

    return VulnerabilityGateReport(
        passed=passed,
        fail_on_severity=fail_on_severity,
        evaluated_at=eval_now,
        sbom_sha256=sbom_sha,
        scanned_components=len(components),
        findings=tuple(findings),
        blocking_findings=blocking,
        waived_findings=waived_tuple,
        expired_waivers=expired_tuple,
        report_sha256=report_sha,
    )


# ---------------------------------------------------------------------------
# 3. HMAC-Signed SLSA-Style Release Provenance Attestation
# ---------------------------------------------------------------------------


def _validate_release_fields(
    *,
    attestation_id: str,
    predicate_type: str,
    version: str,
    git_commit_sha: str,
    alembic_head_revision: str,
    sbom_sha256: str,
    gate_report_sha256: str,
    restore_drill_id: str | None,
    image_digests: Mapping[str, str],
    builder_id: str,
) -> dict[str, str]:
    if not _SAFE_IDENTIFIER_RE.match(attestation_id):
        raise ReleaseAttestationError(f"Invalid attestation_id: {attestation_id!r}")
    if not predicate_type.strip():
        raise ReleaseAttestationError("predicate_type must be non-empty")
    if not _VERSION_STRING_RE.match(version):
        raise ReleaseAttestationError(f"Invalid release version: {version!r}")
    if not _GIT_COMMIT_SHA_RE.match(git_commit_sha):
        raise ReleaseAttestationError(f"git_commit_sha must be a 40-char lowercase hex SHA, got {git_commit_sha!r}")
    if not _SAFE_IDENTIFIER_RE.match(alembic_head_revision):
        raise ReleaseAttestationError(f"Invalid alembic_head_revision: {alembic_head_revision!r}")
    if not _SHA256_HEX_RE.match(sbom_sha256):
        raise ReleaseAttestationError("sbom_sha256 must be a 64-char lowercase hex SHA-256")
    if not _SHA256_HEX_RE.match(gate_report_sha256):
        raise ReleaseAttestationError("gate_report_sha256 must be a 64-char lowercase hex SHA-256")
    if restore_drill_id is not None and not _SAFE_IDENTIFIER_RE.match(restore_drill_id):
        raise ReleaseAttestationError(f"Invalid restore_drill_id: {restore_drill_id!r}")
    if not builder_id.strip():
        raise ReleaseAttestationError("builder_id must be non-empty")
    if not isinstance(image_digests, Mapping) or len(image_digests) == 0:
        raise ReleaseAttestationError("image_digests must be a non-empty mapping")

    validated_images: dict[str, str] = {}
    for raw_service, raw_ref in sorted(image_digests.items()):
        if not isinstance(raw_service, str) or not _SAFE_IMAGE_KEY_RE.match(raw_service):
            raise ReleaseAttestationError(f"Invalid image service key: {raw_service!r}")
        if not isinstance(raw_ref, str):
            raise ReleaseAttestationError(f"Image digest for {raw_service!r} must be a string")
        ref = raw_ref.strip()
        if not (_RAW_OCI_DIGEST_RE.match(ref) or _PINNED_OCI_REF_RE.match(ref)):
            raise ReleaseAttestationError(
                f"Mutable or malformed image reference {raw_ref!r} for {raw_service!r}; "
                "require immutable sha256:<64-hex> or <repo>@sha256:<64-hex>"
            )
        validated_images[raw_service] = ref
    return validated_images


def _build_attestation_signing_payload(
    *,
    attestation_id: str,
    predicate_type: str,
    version: str,
    git_commit_sha: str,
    alembic_head_revision: str,
    sbom_sha256: str,
    gate_report_sha256: str,
    restore_drill_id: str | None,
    image_digests: Mapping[str, str],
    builder_id: str,
    created_at: datetime,
    signature_alg: str,
) -> bytes:
    payload = {
        "_type": "https://in-toto.io/Statement/v1",
        "predicateType": predicate_type,
        "attestation_id": attestation_id,
        "version": version,
        "git_commit_sha": git_commit_sha,
        "alembic_head_revision": alembic_head_revision,
        "sbom_sha256": sbom_sha256,
        "gate_report_sha256": gate_report_sha256,
        "restore_drill_id": restore_drill_id,
        "image_digests": dict(sorted(image_digests.items())),
        "builder_id": builder_id,
        "created_at": created_at.astimezone(UTC).isoformat(),
        "signature_alg": signature_alg,
    }
    return _canonical_json(payload).encode("utf-8")


class ReleaseAttestation(BaseModel):
    """SLSA-style HMAC-SHA256 signed release provenance statement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attestation_id: str
    predicate_type: str = "https://slsa.dev/provenance/v1"
    version: str
    git_commit_sha: str
    alembic_head_revision: str
    sbom_sha256: str
    gate_report_sha256: str
    restore_drill_id: str | None = None
    image_digests: dict[str, str]
    builder_id: str = "video-studio/release-pipeline"
    created_at: datetime
    payload_sha256: str
    signature_alg: Literal["hmac-sha256"] = "hmac-sha256"
    signature: str


def create_release_attestation(
    *,
    version: str,
    git_commit_sha: str,
    alembic_head_revision: str,
    sbom_sha256: str,
    gate_report_sha256: str,
    image_digests: Mapping[str, str],
    signing_secret: str,
    restore_drill_id: str | None = None,
    attestation_id: str | None = None,
    builder_id: str = "video-studio/release-pipeline",
    predicate_type: str = "https://slsa.dev/provenance/v1",
    created_at: datetime | None = None,
) -> ReleaseAttestation:
    """Validate release provenance inputs and sign a canonical SLSA-style statement."""
    if not isinstance(signing_secret, str) or not signing_secret.strip():
        raise ReleaseAttestationError("signing_secret must be a non-empty string")

    att_id = attestation_id if attestation_id is not None else f"att_{uuid.uuid4().hex}"
    ts = _ensure_utc_datetime(created_at, field_name="created_at") if created_at is not None else datetime.now(UTC)

    validated_images = _validate_release_fields(
        attestation_id=att_id,
        predicate_type=predicate_type,
        version=version.strip(),
        git_commit_sha=git_commit_sha.strip(),
        alembic_head_revision=alembic_head_revision.strip(),
        sbom_sha256=sbom_sha256.strip(),
        gate_report_sha256=gate_report_sha256.strip(),
        restore_drill_id=restore_drill_id,
        image_digests=image_digests,
        builder_id=builder_id.strip(),
    )

    canonical_bytes = _build_attestation_signing_payload(
        attestation_id=att_id,
        predicate_type=predicate_type,
        version=version.strip(),
        git_commit_sha=git_commit_sha.strip(),
        alembic_head_revision=alembic_head_revision.strip(),
        sbom_sha256=sbom_sha256.strip(),
        gate_report_sha256=gate_report_sha256.strip(),
        restore_drill_id=restore_drill_id,
        image_digests=validated_images,
        builder_id=builder_id.strip(),
        created_at=ts,
        signature_alg="hmac-sha256",
    )
    payload_sha = hashlib.sha256(canonical_bytes).hexdigest()
    sig = hmac.new(signing_secret.encode("utf-8"), canonical_bytes, hashlib.sha256).hexdigest()

    return ReleaseAttestation(
        attestation_id=att_id,
        predicate_type=predicate_type,
        version=version.strip(),
        git_commit_sha=git_commit_sha.strip(),
        alembic_head_revision=alembic_head_revision.strip(),
        sbom_sha256=sbom_sha256.strip(),
        gate_report_sha256=gate_report_sha256.strip(),
        restore_drill_id=restore_drill_id,
        image_digests=validated_images,
        builder_id=builder_id.strip(),
        created_at=ts,
        payload_sha256=payload_sha,
        signature_alg="hmac-sha256",
        signature=sig,
    )


def verify_release_attestation(
    attestation: ReleaseAttestation | Mapping[str, Any],
    *,
    signing_secret: str,
) -> bool:
    """Verify structural invariants, payload digest, and constant-time HMAC-SHA256 signature."""
    if not isinstance(signing_secret, str) or not signing_secret.strip():
        return False

    try:
        att = (
            attestation
            if isinstance(attestation, ReleaseAttestation)
            else ReleaseAttestation.model_validate(attestation)
        )
        ts = _ensure_utc_datetime(att.created_at, field_name="created_at")
        validated_images = _validate_release_fields(
            attestation_id=att.attestation_id,
            predicate_type=att.predicate_type,
            version=att.version,
            git_commit_sha=att.git_commit_sha,
            alembic_head_revision=att.alembic_head_revision,
            sbom_sha256=att.sbom_sha256,
            gate_report_sha256=att.gate_report_sha256,
            restore_drill_id=att.restore_drill_id,
            image_digests=att.image_digests,
            builder_id=att.builder_id,
        )
    except (ReleaseAttestationError, ValueError, TypeError):
        return False

    if not (_SHA256_HEX_RE.match(att.payload_sha256) and _SHA256_HEX_RE.match(att.signature)):
        return False

    canonical_bytes = _build_attestation_signing_payload(
        attestation_id=att.attestation_id,
        predicate_type=att.predicate_type,
        version=att.version,
        git_commit_sha=att.git_commit_sha,
        alembic_head_revision=att.alembic_head_revision,
        sbom_sha256=att.sbom_sha256,
        gate_report_sha256=att.gate_report_sha256,
        restore_drill_id=att.restore_drill_id,
        image_digests=validated_images,
        builder_id=att.builder_id,
        created_at=ts,
        signature_alg=att.signature_alg,
    )
    expected_payload_sha = hashlib.sha256(canonical_bytes).hexdigest()
    expected_sig = hmac.new(
        signing_secret.encode("utf-8"),
        canonical_bytes,
        hashlib.sha256,
    ).hexdigest()

    payload_ok = hmac.compare_digest(att.payload_sha256, expected_payload_sha)
    sig_ok = hmac.compare_digest(att.signature, expected_sig)
    return payload_ok and sig_ok


# ---------------------------------------------------------------------------
# 4. Backup Integrity & Tar-Slip-Safe Restore Drill Verifier
# ---------------------------------------------------------------------------


class RestoreDrillReport(BaseModel):
    """Verified backup manifest & isolated sandbox restore drill report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    drill_id: str
    passed: bool
    backup_dir: str
    manifest_created_at: str
    alembic_revision: str
    db_dump_sha256: str
    db_dump_bytes: int
    data_archive_sha256: str
    data_archive_bytes: int
    restored_file_count: int
    restored_dir_count: int
    restored_total_bytes: int
    sandbox_cleaned: bool
    verified_at: datetime


def _stream_sha256_and_size(path: Path, *, label: str) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total_bytes = 0
    with _open_regular_nofollow(path, label=label) as fp:
        while True:
            chunk = fp.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total_bytes += len(chunk)
    return hasher.hexdigest(), total_bytes


def _validate_manifest_file_entry(
    files_map: Mapping[str, Any],
    filename: str,
    *,
    require_non_empty: bool,
) -> tuple[str, int]:
    entry = files_map.get(filename)
    if not isinstance(entry, Mapping):
        raise ReleaseAttestationError(f"MANIFEST.json missing file entry for {filename!r}")
    sha = entry.get("sha256")
    size = entry.get("bytes")
    if not isinstance(sha, str) or not _SHA256_HEX_RE.match(sha):
        raise ReleaseAttestationError(f"MANIFEST.json has invalid sha256 for {filename!r}")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ReleaseAttestationError(f"MANIFEST.json has invalid byte count for {filename!r}")
    if require_non_empty and size == 0:
        raise ReleaseAttestationError(f"{filename} must be non-empty (> 0 bytes)")
    return sha, size


def _validate_and_resolve_tar_member_dest(
    member: tarfile.TarInfo,
    sandbox_resolved: Path,
) -> Path | None:
    raw_name = member.name
    if not raw_name or "\x00" in raw_name:
        raise ReleaseAttestationError("Tar archive contains empty or NUL-byte member name")
    if raw_name.startswith(("/", "\\")) or "\\" in raw_name:
        raise ReleaseAttestationError(f"Tar archive contains unsafe path {raw_name!r}")
    if re.match(r"^[A-Za-z]:", raw_name):
        raise ReleaseAttestationError(f"Tar archive contains drive-prefixed path {raw_name!r}")

    posix_path = PurePosixPath(raw_name)
    parts = posix_path.parts
    if ".." in parts:
        raise ReleaseAttestationError(f"Tar archive contains parent traversal {raw_name!r}")

    if member.issym():
        raise ReleaseAttestationError(f"Tar archive contains forbidden symlink member {raw_name!r}")
    if member.islnk():
        raise ReleaseAttestationError(f"Tar archive contains forbidden hardlink member {raw_name!r}")
    if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
        raise ReleaseAttestationError(f"Tar archive contains forbidden special/device member {raw_name!r}")
    if not (member.isfile() or member.isdir()):
        raise ReleaseAttestationError(f"Tar archive contains unsupported member type for {raw_name!r}")
    if member.size < 0:
        raise ReleaseAttestationError(f"Tar archive member {raw_name!r} has negative size")

    clean_parts = [p for p in parts if p not in ("", ".")]
    if not clean_parts:
        if member.isdir():
            return None
        raise ReleaseAttestationError(f"Tar archive regular file resolves to root: {raw_name!r}")

    candidate = (sandbox_resolved / Path(*clean_parts)).resolve()
    if candidate != sandbox_resolved and sandbox_resolved not in candidate.parents:
        raise ReleaseAttestationError(f"Tar archive path {raw_name!r} escapes drill sandbox")
    return candidate


def _extract_tar_gz_into_sandbox(
    archive_path: Path,
    sandbox_dir: Path,
    *,
    max_extracted_bytes: int,
    max_member_count: int,
) -> tuple[int, int, int]:
    sandbox_resolved = sandbox_dir.resolve()
    restored_files = 0
    restored_dirs = 0
    actual_bytes = 0

    with _open_regular_nofollow(archive_path, label="data.tar.gz") as raw_fp:
        try:
            with tarfile.open(fileobj=raw_fp, mode="r:gz") as tf:
                members = tf.getmembers()
                if len(members) > max_member_count:
                    raise ReleaseAttestationError(
                        f"Tar archive member count {len(members)} exceeds cap {max_member_count}"
                    )

                # PASS 1: Strict pre-extraction validation of EVERY member before touching disk.
                planned: list[tuple[tarfile.TarInfo, Path]] = []
                declared_bytes = 0
                for member in members:
                    dest = _validate_and_resolve_tar_member_dest(member, sandbox_resolved)
                    if member.isfile():
                        declared_bytes += member.size
                        if declared_bytes > max_extracted_bytes:
                            raise ReleaseAttestationError(
                                f"Tar archive declared size {declared_bytes} exceeds cap {max_extracted_bytes}"
                            )
                    if dest is not None:
                        planned.append((member, dest))

                # PASS 2: Create directories (0o700) first, then stream regular files (0o600, O_EXCL).
                seen_dirs: set[Path] = set()
                for member, dest in planned:
                    if member.isdir():
                        dest.mkdir(parents=True, exist_ok=True, mode=0o700)
                        os.chmod(dest, 0o700)
                        seen_dirs.add(dest)

                for member, dest in planned:
                    if not member.isfile():
                        continue
                    parent = dest.parent
                    if parent != sandbox_resolved and parent not in seen_dirs:
                        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        os.chmod(parent, 0o700)
                        seen_dirs.add(parent)

                    src_stream = tf.extractfile(member)
                    if src_stream is None:
                        raise ReleaseAttestationError(f"Unable to stream regular tar member {member.name!r}")

                    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    try:
                        out_fd = os.open(dest, open_flags, 0o600)
                    except OSError as exc:
                        src_stream.close()
                        raise ReleaseAttestationError(
                            f"Refusing duplicate or unsafe extraction target {member.name!r}: {exc}"
                        ) from exc

                    member_written = 0
                    with src_stream, os.fdopen(out_fd, "wb") as out_fp:
                        while True:
                            chunk = src_stream.read(_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            actual_bytes += len(chunk)
                            member_written += len(chunk)
                            if actual_bytes > max_extracted_bytes:
                                raise ReleaseAttestationError(f"Decompressed bytes exceeded cap {max_extracted_bytes}")
                            out_fp.write(chunk)

                    if member_written != member.size:
                        raise ReleaseAttestationError(
                            f"Tar member {member.name!r} byte count {member_written} != header {member.size}"
                        )
                    st = dest.stat(follow_symlinks=False)
                    if (st.st_mode & (stat.S_ISUID | stat.S_ISGID)) != 0:
                        raise ReleaseAttestationError(f"Unexpected setuid/setgid bit on {dest}")
                    restored_files += 1

                restored_dirs = len(seen_dirs)
        except ReleaseAttestationError:
            raise
        except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError) as exc:
            raise ReleaseAttestationError(f"Corrupt or unreadable data.tar.gz: {exc}") from exc

    return restored_files, restored_dirs, actual_bytes


def verify_backup_and_run_restore_drill(
    backup_dir: Path | str,
    *,
    expected_alembic_revision: str | None = None,
    max_extracted_bytes: int = 512 * 1024 * 1024,
    max_member_count: int = 50_000,
    sandbox_parent_dir: Path | str | None = None,
    store: ReleaseDrillStore | None = None,
    drill_id: str | None = None,
    now: datetime | None = None,
) -> RestoreDrillReport:
    """Verify a ``scripts/backup.sh`` backup directory and run an isolated tar-slip-safe restore drill."""
    if max_extracted_bytes <= 0:
        raise ReleaseAttestationError("max_extracted_bytes must be > 0")
    if max_member_count <= 0:
        raise ReleaseAttestationError("max_member_count must be > 0")

    verified_ts = _ensure_utc_datetime(now, field_name="now") if now is not None else datetime.now(UTC)
    resolved_drill_id = drill_id if drill_id is not None else f"drill_{uuid.uuid4().hex}"
    if not _SAFE_IDENTIFIER_RE.match(resolved_drill_id):
        raise ReleaseAttestationError(f"Invalid drill_id: {resolved_drill_id!r}")

    bdir = Path(backup_dir)
    if bdir.is_symlink():
        raise ReleaseAttestationError(f"Backup directory must not be a symlink: {bdir}")
    if not bdir.exists() or not bdir.is_dir():
        raise ReleaseAttestationError(f"Backup directory does not exist or is not a directory: {bdir}")

    failed_marker = bdir / "FAILED"
    if failed_marker.exists() or failed_marker.is_symlink():
        raise ReleaseAttestationError(f"Backup directory contains FAILED sentinel: {failed_marker}")

    manifest_path = bdir / "MANIFEST.json"
    db_dump_path = bdir / "db.dump"
    data_tar_path = bdir / "data.tar.gz"
    for req_path, label in (
        (manifest_path, "MANIFEST.json"),
        (db_dump_path, "db.dump"),
        (data_tar_path, "data.tar.gz"),
    ):
        if req_path.is_symlink():
            raise ReleaseAttestationError(f"{label} must not be a symlink: {req_path}")
        if not req_path.exists():
            raise ReleaseAttestationError(f"Missing required backup artifact {label} in {bdir}")

    with _open_regular_nofollow(manifest_path, label="MANIFEST.json") as mfp:
        try:
            manifest = json.loads(mfp.read().decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReleaseAttestationError(f"Malformed MANIFEST.json: {exc}") from exc

    if not isinstance(manifest, Mapping):
        raise ReleaseAttestationError("MANIFEST.json root must be a JSON object")

    manifest_created_at = manifest.get("created_at")
    alembic_rev = manifest.get("alembic_revision")
    files_map = manifest.get("files")
    if not isinstance(manifest_created_at, str) or not manifest_created_at.strip():
        raise ReleaseAttestationError("MANIFEST.json missing non-empty created_at")
    if not isinstance(alembic_rev, str) or not _SAFE_IDENTIFIER_RE.match(alembic_rev):
        raise ReleaseAttestationError(f"MANIFEST.json has invalid alembic_revision: {alembic_rev!r}")
    if not isinstance(files_map, Mapping):
        raise ReleaseAttestationError("MANIFEST.json missing files mapping")

    if expected_alembic_revision is not None and alembic_rev != expected_alembic_revision:
        raise ReleaseAttestationError(
            f"Backup alembic_revision {alembic_rev!r} != expected {expected_alembic_revision!r}"
        )

    expected_db_sha, expected_db_bytes = _validate_manifest_file_entry(
        files_map,
        "db.dump",
        require_non_empty=True,
    )
    expected_tar_sha, expected_tar_bytes = _validate_manifest_file_entry(
        files_map,
        "data.tar.gz",
        require_non_empty=False,
    )

    actual_db_sha, actual_db_bytes = _stream_sha256_and_size(db_dump_path, label="db.dump")
    if actual_db_bytes <= 0:
        raise ReleaseAttestationError("db.dump is empty (0 bytes)")
    if actual_db_bytes != expected_db_bytes or not hmac.compare_digest(actual_db_sha, expected_db_sha):
        raise ReleaseAttestationError("db.dump size or SHA-256 does not match MANIFEST.json")

    actual_tar_sha, actual_tar_bytes = _stream_sha256_and_size(data_tar_path, label="data.tar.gz")
    if actual_tar_bytes != expected_tar_bytes or not hmac.compare_digest(actual_tar_sha, expected_tar_sha):
        raise ReleaseAttestationError("data.tar.gz size or SHA-256 does not match MANIFEST.json")

    parent_dir_arg: str | None = None
    if sandbox_parent_dir is not None:
        pdir = Path(sandbox_parent_dir)
        if pdir.is_symlink() or not pdir.is_dir():
            raise ReleaseAttestationError(f"Invalid sandbox_parent_dir: {pdir}")
        parent_dir_arg = str(pdir)

    sandbox_dir = Path(tempfile.mkdtemp(prefix="restore-drill-", dir=parent_dir_arg))
    os.chmod(sandbox_dir, 0o700)
    try:
        restored_files, restored_dirs, restored_bytes = _extract_tar_gz_into_sandbox(
            data_tar_path,
            sandbox_dir,
            max_extracted_bytes=max_extracted_bytes,
            max_member_count=max_member_count,
        )
    finally:
        shutil.rmtree(sandbox_dir, ignore_errors=True)

    sandbox_cleaned = not sandbox_dir.exists()
    report = RestoreDrillReport(
        drill_id=resolved_drill_id,
        passed=sandbox_cleaned,
        backup_dir=str(bdir),
        manifest_created_at=manifest_created_at,
        alembic_revision=alembic_rev,
        db_dump_sha256=actual_db_sha,
        db_dump_bytes=actual_db_bytes,
        data_archive_sha256=actual_tar_sha,
        data_archive_bytes=actual_tar_bytes,
        restored_file_count=restored_files,
        restored_dir_count=restored_dirs,
        restored_total_bytes=restored_bytes,
        sandbox_cleaned=sandbox_cleaned,
        verified_at=verified_ts,
    )
    if store is not None:
        store.save_drill_report(report)
    return report


# ---------------------------------------------------------------------------
# 5. SQLite WAL Store for Restore Drill Reports & Release Attestations
# ---------------------------------------------------------------------------


_INIT_STORE_SQL = """
CREATE TABLE IF NOT EXISTS release_drill_reports (
    drill_id TEXT PRIMARY KEY,
    passed INTEGER NOT NULL,
    alembic_revision TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    report_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_release_drill_reports_verified_at
    ON release_drill_reports (verified_at DESC);

CREATE TABLE IF NOT EXISTS release_attestations (
    attestation_id TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    git_commit_sha TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attestation_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_release_attestations_created_at
    ON release_attestations (created_at DESC);
"""


class ReleaseDrillStore:
    """SQLite WAL durable audit store for restore drill reports and release attestations."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_INIT_STORE_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def save_drill_report(self, report: RestoreDrillReport) -> RestoreDrillReport:
        payload_json = _canonical_json(report.model_dump(mode="json"))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO release_drill_reports (
                    drill_id, passed, alembic_revision, verified_at, report_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(drill_id) DO UPDATE SET
                    passed = excluded.passed,
                    alembic_revision = excluded.alembic_revision,
                    verified_at = excluded.verified_at,
                    report_json = excluded.report_json
                """,
                (
                    report.drill_id,
                    1 if report.passed else 0,
                    report.alembic_revision,
                    report.verified_at.astimezone(UTC).isoformat(),
                    payload_json,
                ),
            )
        return report

    def get_drill_report(self, drill_id: str) -> RestoreDrillReport:
        row = self._conn.execute(
            "SELECT report_json FROM release_drill_reports WHERE drill_id = ?",
            (drill_id,),
        ).fetchone()
        if row is None:
            raise ReleaseRecordNotFoundError(f"Restore drill report not found: {drill_id}")
        return RestoreDrillReport.model_validate_json(str(row["report_json"]))

    def list_drill_reports(self, *, limit: int = 50) -> list[RestoreDrillReport]:
        if limit <= 0:
            raise ReleaseAttestationError("limit must be > 0")
        rows = self._conn.execute(
            "SELECT report_json FROM release_drill_reports ORDER BY verified_at DESC, drill_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [RestoreDrillReport.model_validate_json(str(r["report_json"])) for r in rows]

    def save_release_attestation(self, attestation: ReleaseAttestation) -> ReleaseAttestation:
        payload_json = _canonical_json(attestation.model_dump(mode="json"))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO release_attestations (
                    attestation_id, version, git_commit_sha, created_at, attestation_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(attestation_id) DO UPDATE SET
                    version = excluded.version,
                    git_commit_sha = excluded.git_commit_sha,
                    created_at = excluded.created_at,
                    attestation_json = excluded.attestation_json
                """,
                (
                    attestation.attestation_id,
                    attestation.version,
                    attestation.git_commit_sha,
                    attestation.created_at.astimezone(UTC).isoformat(),
                    payload_json,
                ),
            )
        return attestation

    def get_release_attestation(self, attestation_id: str) -> ReleaseAttestation:
        row = self._conn.execute(
            "SELECT attestation_json FROM release_attestations WHERE attestation_id = ?",
            (attestation_id,),
        ).fetchone()
        if row is None:
            raise ReleaseRecordNotFoundError(f"Release attestation not found: {attestation_id}")
        return ReleaseAttestation.model_validate_json(str(row["attestation_json"]))

    def list_release_attestations(self, *, limit: int = 50) -> list[ReleaseAttestation]:
        if limit <= 0:
            raise ReleaseAttestationError("limit must be > 0")
        rows = self._conn.execute(
            "SELECT attestation_json FROM release_attestations ORDER BY created_at DESC, attestation_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [ReleaseAttestation.model_validate_json(str(r["attestation_json"])) for r in rows]
