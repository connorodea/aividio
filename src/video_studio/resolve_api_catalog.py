"""Inventory a local DaVinci Resolve Python interface without executing it."""

import argparse
import ast
import json
from pathlib import Path

DEFAULT_REFERENCE = Path(
    "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/DaVinciResolveScript.pyi"
)


def inventory(reference: Path = DEFAULT_REFERENCE) -> dict[str, list[str]]:
    """Return public methods by class; overloads appear only once.

    The installed stub is parsed as text, never imported or executed. TypedDict
    data structures without methods are omitted from the object API inventory.
    """
    tree = ast.parse(reference.read_text(encoding="utf-8"), filename=str(reference))
    classes = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = sorted(
                {
                    method.name
                    for method in node.body
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and not method.name.startswith("_")
                }
            )
            if methods:
                classes[node.name] = methods
    return classes


def compare_references(installed: Path, upstream: Path) -> dict[str, object]:
    """Compare documented names only; no claim is made about callable support."""

    def symbols(classes: dict[str, list[str]]) -> set[str]:
        return {f"{name}.{method}" for name, methods in classes.items() for method in methods}

    local = symbols(inventory(installed))
    remote = symbols(inventory(upstream))
    if not local or not remote:
        raise ValueError("both API references must contain public methods")
    return {
        "installed_count": len(local),
        "upstream_count": len(remote),
        "shared": sorted(local & remote),
        "installed_only": sorted(local - remote),
        "upstream_only": sorted(remote - local),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--compare", type=Path, help="Compare to a second installed or audited reference")
    args = parser.parse_args()
    try:
        if args.compare:
            print(json.dumps(compare_references(args.reference, args.compare), indent=2))
            return 0
        classes = inventory(args.reference)
    except (OSError, SyntaxError, UnicodeError, ValueError) as exc:
        parser.exit(1, f"Resolve API reference could not be read: {exc}\n")
    if not classes:
        parser.exit(1, "Resolve API reference contains no public methods\n")
    print(json.dumps({"classes": classes, "method_count": sum(map(len, classes.values()))}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
