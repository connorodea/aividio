"""Jinja2 templates instance — extracted to break the circular import.

``web/app.py`` imports route modules, which need ``get_templates``.
Putting ``get_templates`` here means routes can import it without
triggering the partially-initialised ``web.app`` error.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from fastapi.templating import Jinja2Templates

TEMPLATES_DIR = Path(__file__).parent / "templates"


class _LegacyTemplates(Jinja2Templates):
    """Compatibility shim for the pre-starlette-0.29 TemplateResponse signature.

    The web routes were written against the old API::

        templates.TemplateResponse(name, {"request": request, ...})

    Starlette 1.x moved ``request`` to the first positional argument and made
    ``context`` keyword-only. This subclass accepts the old call shape and
    forwards to the new one, so the ~20 route call sites need no changes.
    """

    def TemplateResponse(
        self,
        name: str,
        context: dict[str, Any] | None = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: Any = None,
    ):
        context = context or {}
        request = context.get("request")
        if request is None:
            raise RuntimeError(
                "TemplateResponse context must include 'request' (old-style call)."
            )
        # The new API injects ``request`` itself; drop it to avoid a stale copy.
        ctx = {k: v for k, v in context.items() if k != "request"}
        return super().TemplateResponse(
            request,
            name,
            ctx,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
            background=background,
        )


@lru_cache
def get_templates() -> Jinja2Templates:
    """Get the (cached) Jinja2 templates instance with the old-style shim."""
    return _LegacyTemplates(directory=str(TEMPLATES_DIR))
