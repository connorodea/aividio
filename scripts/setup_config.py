"""Create private local configuration without printing credentials or changing an existing file."""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from pathlib import Path


def ensure_local_env(root: Path) -> bool:
    target = root / ".env"
    if target.exists() or target.is_symlink():
        return False
    text = (root / ".env.example").read_text()
    values = {
        "VS_ENV": "development",
        "VS_PUBLIC_BASE_URL": "http://localhost:8080",
        "VS_SIGNING_SECRET": secrets.token_urlsafe(48),
        "VS_REDIS_PASSWORD": secrets.token_urlsafe(32),
    }
    for name, value in values.items():
        text, count = re.subn(rf"(?m)^{name}=.*$", f"{name}={value}", text)
        if count == 0:
            text = text.rstrip() + f"\n{name}={value}\n"
    fd, temporary_name = tempfile.mkstemp(prefix=".env.setup-", dir=root)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    created = ensure_local_env(Path(__file__).resolve().parents[1])
    print("Created private local .env." if created else "Kept existing .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
