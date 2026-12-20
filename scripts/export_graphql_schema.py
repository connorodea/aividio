"""Write the GraphQL SDL the server serves to docs/graphql/schema.graphql (or the path given).

The checked-in file is compared against the live schema by tests/test_graphql_schema.py, so
re-run this after any change to a slice in src/video_studio/gql/.
Usage: python scripts/export_graphql_schema.py [OUTPUT_PATH]
"""

import sys
from pathlib import Path

from video_studio.gql.schema import build_schema

DEFAULT = Path(__file__).resolve().parents[1] / "docs" / "graphql" / "schema.graphql"


def main(argv: list[str]) -> int:
    out = Path(argv[0]) if argv else DEFAULT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(str(build_schema()))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
