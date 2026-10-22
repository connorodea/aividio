"""Fail the build if a runtime dependency (or anything it pulls in) has a forbidden license.

Policy (docs/P0_LICENSE_AUDIT.md): copyleft GPL code must never be imported into video_studio;
AGPL/SSPL/BUSL/non-commercial licenses are forbidden outright. LGPL is allowed (dynamic use).
Usage: python scripts/license_check.py [--json]
"""

import argparse
import importlib.metadata as md
import json
import re
import sys
import tomllib
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
# Packages allowed despite a GPL license because they are only ever run as separate processes.
ALLOW_SUBPROCESS_ONLY: set[str] = set()
_DENY = [
    re.compile(r"\bagpl|affero", re.I),
    re.compile(r"\bsspl|server side public", re.I),
    re.compile(r"\bbusl|business source", re.I),
    re.compile(r"polyform[\s-]*noncommercial", re.I),
    re.compile(r"cc[\s-]*by[\s-]*nc|non[\s-]?commercial", re.I),
]
_GPL = re.compile(r"(?<![lL])\bgpl|(?<!lesser )general public license", re.I)
_LGPL = re.compile(r"\blgpl|lesser general public", re.I)


def norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def license_text(expression: str | None, license_field: str | None, classifiers: list[str] | None) -> str:
    if expression and expression.strip():
        return expression.strip()
    if license_field and license_field.strip() and license_field.strip().upper() != "UNKNOWN":
        return license_field.strip().splitlines()[0][:120]
    found = [c.split("::")[-1].strip() for c in classifiers or [] if c.startswith("License ::")]
    return "; ".join(found) or "UNKNOWN"


def classify(expression: str | None = None, license_field: str | None = None,
             classifiers: list[str] | None = None, name: str = "") -> tuple[str, str]:
    """Return (license text, verdict) where verdict is ALLOW, WARN or DENY."""
    text = license_text(expression, license_field, classifiers)
    if any(p.search(text) for p in _DENY):
        return text, "DENY"
    if _GPL.search(text) and not _LGPL.search(text) and norm_name(name) not in ALLOW_SUBPROCESS_ONLY:
        return text, "DENY"
    return text, "WARN" if text == "UNKNOWN" else "ALLOW"


def _installed() -> dict[str, md.Distribution]:
    out: dict[str, md.Distribution] = {}
    for d in md.distributions():
        if d.metadata.get("Name"):
            out.setdefault(norm_name(d.metadata["Name"]), d)
    return out


def runtime_closure(requirements: list[str], installed: dict[str, md.Distribution] | None = None
                    ) -> dict[str, md.Distribution]:
    """Installed distributions reachable from `requirements`, honouring markers and requested extras."""
    installed = _installed() if installed is None else installed
    env = default_environment()
    seen: dict[str, md.Distribution] = {}
    visited: set[tuple[str, frozenset[str]]] = set()
    queue = [Requirement(r) for r in requirements]
    while queue:
        req = queue.pop()
        key = norm_name(req.name)
        state = (key, frozenset(req.extras))
        if state in visited or key not in installed:
            continue
        visited.add(state)
        dist = seen.setdefault(key, installed[key])
        for sub in dist.requires or []:
            sub_req = Requirement(sub)
            wanted = req.extras or {""}
            if sub_req.marker is None or any(sub_req.marker.evaluate({**env, "extra": e}) for e in wanted):
                queue.append(sub_req)
    return seen


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    # Optional extras ship to users too (e.g. `asr`), so they are held to the same policy.
    deps = project["dependencies"] + [d for extra in project.get("optional-dependencies", {}).values() for d in extra]
    rows = []
    for key, dist in sorted(runtime_closure(deps).items()):
        meta = dist.metadata
        text, verdict = classify(meta.get("License-Expression"), meta.get("License"),
                                 meta.get_all("Classifier"), key)
        rows.append({"name": key, "version": dist.version, "license": text, "verdict": verdict})
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        width = max(len(r["name"]) for r in rows)
        for r in rows:
            print(f"{r['verdict']:5}  {r['name']:<{width}}  {r['version']:<12}  {r['license'][:70]}")
        counts = {v: sum(r["verdict"] == v for r in rows) for v in ("ALLOW", "WARN", "DENY")}
        print(f"\n{len(rows)} runtime packages: {counts}")
    return 1 if any(r["verdict"] == "DENY" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
