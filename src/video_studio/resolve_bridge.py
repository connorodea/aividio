"""Read-only local DaVinci Resolve connectivity check.

Resolve's scripting bridge can control the active application. This module deliberately
does not open projects, import files, or expose the bridge through the server API.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

MACOS_RESOLVE_PYTHON = Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolvePython")

# Use Resolve's bundled interpreter to keep its native scripting library out of the
# FilmFusion server process. Only read application identity; never open a project.
_PROBE = """
import json
import DaVinciResolveScript as bridge
resolve = bridge.scriptapp('Resolve')
if resolve is None:
    print(json.dumps({'connected': False}))
else:
    print(json.dumps({'connected': True, 'product': resolve.GetProductName(),
                      'version': resolve.GetVersionString()}))
"""


def probe_resolve(executable: Path = MACOS_RESOLVE_PYTHON, timeout: float = 10.0) -> dict:
    """Check the local Resolve bridge without inspecting or changing its projects."""
    if not executable.is_file():
        return {"connected": False, "error": "Resolve Python interpreter not found"}
    try:
        result = subprocess.run(
            [str(executable), "-c", _PROBE],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"connected": False, "error": "Resolve connection timed out"}
    except OSError:
        return {"connected": False, "error": "Could not start Resolve Python"}
    if result.returncode:
        return {"connected": False, "error": "Resolve scripting probe failed"}
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError):
        return {"connected": False, "error": "Resolve scripting probe returned invalid output"}
    if not isinstance(data, dict) or not isinstance(data.get("connected"), bool):
        return {"connected": False, "error": "Resolve scripting probe returned invalid output"}
    if not data["connected"]:
        return {"connected": False, "error": "Resolve is not available for local scripting"}
    if not all(isinstance(data.get(key), str) and data[key] for key in ("product", "version")):
        return {"connected": False, "error": "Resolve scripting probe returned invalid identity"}
    return {"connected": True, "product": data["product"], "version": data["version"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interpreter", type=Path, default=MACOS_RESOLVE_PYTHON)
    args = parser.parse_args()
    result = probe_resolve(args.interpreter)
    print(json.dumps(result))
    return 0 if result["connected"] else 1


if __name__ == "__main__":
    sys.exit(main())
