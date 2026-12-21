"""Re-export sd_client's proxy helpers — kept as a thin shim so callers
inside the poster package can `from poster.proxy import ...` if they want
to swap implementations later without changing import sites.
"""

from sd_client.proxy import (
    proxy_url_for,
    apply_to_instagrapi,
    env_for,
)

__all__ = ["proxy_url_for", "apply_to_instagrapi", "env_for"]
