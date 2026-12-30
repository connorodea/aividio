"""sd_client — unified scrape.do client. Five entry points, one config."""

from sd_client.api import APIClient
from sd_client.proxy import proxy_url_for, apply_to_instagrapi

__all__ = ["APIClient", "proxy_url_for", "apply_to_instagrapi"]
__version__ = "0.1.0"
