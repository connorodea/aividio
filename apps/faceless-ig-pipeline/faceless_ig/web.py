"""Public post context, safe outbound links and privacy-minimal request counts."""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .affiliate import offer_eligible, offer_matches_snapshot, tracked_offer_url
from .config import load_config
from .funnel import record_request, sync_tracking
from .store import Store


logger = logging.getLogger(__name__)


def _safe_https(url: str, allowed_domains: list[str] | None = None) -> bool:
    """Validate a saved public destination without accepting request input."""
    if not isinstance(url, str) or any(ord(char) < 33 or ord(char) == 127 for char in url) or "\\" in url:
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password
                or parsed.port not in (None, 443) or "." not in host
                or host == "localhost" or host.endswith((".localhost", ".local", ".internal"))):
            return False
        try:
            if not ipaddress.ip_address(host).is_global:
                return False
        except ValueError:
            pass
        if allowed_domains is not None and not any(
                host == domain.casefold().rstrip(".") or host.endswith("." + domain.casefold().rstrip("."))
                for domain in allowed_domains if isinstance(domain, str) and domain):
            return False
        return True
    except ValueError:
        return False


def _document(title: str, content: str, *, tracking: bool) -> str:
    privacy = ("We count eligible page and outbound link requests without storing IP addresses, cookies or visitor identifiers. "
               "Request counts do not identify unique people or sales." if tracking else
               "Page and outbound link request counting is disabled.")
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>:root{{color-scheme:dark}}body{{background:#0c1113;color:#f5f5ee;font:17px/1.6 system-ui;margin:0}}main{{max-width:800px;margin:auto;padding:32px 20px}}h1{{font-size:clamp(32px,6vw,52px);line-height:1.08;letter-spacing:-1.5px}}h2{{line-height:1.2;font-size:27px}}article{{padding:30px 0;border-top:1px solid #36413d}}img{{display:block;width:100%;height:auto;max-width:440px;border-radius:8px}}em,a{{color:#c7f24b}}em{{font-style:normal}}a:focus-visible{{outline:3px solid #f5f5ee;outline-offset:5px}}.button{{display:inline-block;padding:12px 18px;background:#c7f24b;color:#101515;border-radius:6px;font-weight:700;text-decoration:none}}.ad,small,.eyebrow{{color:#bac5bd}}.context{{white-space:pre-line}}.offer{{border-left:3px solid #c7f24b;padding:4px 0 8px 20px;margin:28px 0}}.source{{margin:24px 0}}footer{{font-size:13px;color:#abb6af;margin-top:36px;border-top:1px solid #36413d;padding-top:20px}}</style></head><body><main>{content}<footer>Some links earn us a commission when you purchase. Editorial images are illustrative. {privacy} Affiliate providers may apply their own tracking.</footer></main></body></html>'''


def create_app(config: dict):
    data_dir = Path(config["data_dir"])
    pages = {page["id"]: page for page in config["pages"]}
    offers = {offer["id"]: offer for offer in config.get("offers", [])}
    tracking = config.get("funnel_tracking", {}).get("enabled", True)
    if type(tracking) is not bool:
        raise ValueError("funnel_tracking.enabled must be boolean")

    def enabled_page(page_id):
        page = pages.get(page_id)
        return page if page and page.get("enabled", True) is True else None

    def public_post(store, post_id):
        post = store.get(post_id)
        return post if post and post["status"] == "published" and enabled_page(post["page_id"]) else None

    def payload_for(post):
        try:
            payload = json.loads(post["payload"])
            return payload if isinstance(payload, dict) and isinstance(payload.get("draft"), dict) else None
        except (ValueError, TypeError):
            return None

    def source_url(post):
        page = enabled_page(post["page_id"])
        url = post.get("source_url")
        return url if page and _safe_https(url, page.get("allowed_domains")) else None

    def current_offer(post, payload):
        offer = offers.get(post.get("offer_id"))
        if (enabled_page(post["page_id"]) and offer_eligible(offer, post["page_id"])
                and offer_matches_snapshot(offer, payload) and _safe_https(offer.get("url"))):
            return offer
        return None

    def offer_cta(post, payload):
        offer = current_offer(post, payload)
        if not offer:
            return ""
        url = (f"/go/{post['id']}" if offer.get("allow_redirect") is True
               else tracked_offer_url(offer, post["id"]))
        return (f'<aside class="offer" aria-label="Related affiliate offering"><p class="ad">Affiliate link — we may earn a commission.</p>'
                f'<a class="button" rel="sponsored nofollow noopener" href="{html.escape(url, quote=True)}">Explore {html.escape(str(offer["name"]))}</a></aside>')

    def photo_credit(payload):
        photo = payload.get("photo", {})
        if isinstance(photo, dict) and _safe_https(photo.get("source_url"), ["pexels.com"]):
            return (f'<p><a rel="noopener" href="{html.escape(photo["source_url"], quote=True)}">'
                    f'{html.escape(str(photo.get("credit") or "Photo source on Pexels"))}</a></p>')
        return '<p><small>Original illustrative editorial image.</small></p>'

    def source_link(post, payload):
        if not source_url(post):
            return '<p class="source">The source link is currently unavailable.</p>'
        source, draft = payload.get("article", {}), payload.get("draft", {})
        source_title = ((source.get("title") if isinstance(source, dict) else None)
                        or (draft.get("source_title") if isinstance(draft, dict) else None)
                        or payload.get("source_title"))
        label = f'<br><small>{html.escape(str(source_title))}</small>' if source_title else ""
        return f'<p class="source"><a rel="noopener" href="/read/{post["id"]}">Read the source</a>{label}</p>'

    def observe_request(store, post_id, kind, environ):
        # Request counts are optional telemetry; never block an already
        # authorized page or outbound link on an observation failure.
        try:
            record_request(store, post_id, kind, environ, enabled=tracking)
        except Exception as exc:
            # Errors may contain SQL, URLs or other request data. Only emit
            # the operation and exception class; never the exception message.
            logger.warning("funnel_observation_failed operation=record_request error_type=%s",
                           type(exc).__name__)

    def app(environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")

        def respond(status, body, content_type="text/html; charset=utf-8", extra=()):
            if isinstance(body, str):
                body = body.encode("utf-8")
            headers = [("Content-Type", content_type), ("Content-Length", str(len(body))),
                       ("X-Content-Type-Options", "nosniff"),
                       ("Referrer-Policy", "strict-origin-when-cross-origin"),
                       ("Content-Security-Policy", "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"),
                       *extra]
            start_response(status, headers)
            return [] if method == "HEAD" else [body]

        if method not in {"GET", "HEAD"}:
            return respond("405 Method Not Allowed", "Method not allowed", extra=[("Allow", "GET, HEAD")])
        if path == "/healthz":
            return respond("200 OK", '{"status":"ok"}', "application/json")
        store = Store(data_dir / "state.sqlite3")
        try:
            try:
                sync_tracking(store, tracking)
            except Exception as exc:
                # Funnel coverage may be incomplete after this error. It is
                # never safe to infer traffic, successful tracking or sales.
                logger.warning("funnel_observation_failed operation=sync_tracking error_type=%s",
                               type(exc).__name__)
            match = re.fullmatch(r"/media/([a-f0-9]{16})\.jpg", path)
            if match:
                post = store.get(match[1])
                if not post or not enabled_page(post["page_id"]):
                    return respond("404 Not Found", "Not found")
                # Enabled pages' queued media must remain fetchable by Meta.
                image_path = data_dir / "media" / f"{post['id']}.jpg"
                if not image_path.is_file():
                    return respond("404 Not Found", "Not found")
                return respond("200 OK", image_path.read_bytes(), "image/jpeg", [("Cache-Control", "no-cache")])
            match = re.fullmatch(r"/(go|read)/([a-f0-9]{16})", path)
            if match:
                post = public_post(store, match[2])
                if not post:
                    return respond("404 Not Found", "Not found")
                if match[1] == "read":
                    destination, kind = source_url(post), "source_click"
                else:
                    offer = current_offer(post, post["payload"])
                    destination = (tracked_offer_url(offer, post["id"])
                                   if offer and offer.get("allow_redirect") is True else None)
                    kind = "offer_click"
                if not destination:
                    return respond("404 Not Found", "Link unavailable")
                observe_request(store, post["id"], kind, environ)
                return respond("302 Found", "", extra=[("Location", destination), ("Cache-Control", "no-store")])
            match = re.fullmatch(r"/posts/([a-f0-9]{16})", path)
            if match:
                post = public_post(store, match[1])
                payload = payload_for(post) if post else None
                if not post or payload is None:
                    return respond("404 Not Found", "Post unavailable")
                page, draft = pages[post["page_id"]], payload["draft"]
                headline = str(draft.get("headline", "Post context"))
                title = f"{headline} — {page['brand']}"
                content = (f'<nav aria-label="Page navigation"><a href="/pages/{html.escape(page["id"], quote=True)}">← {html.escape(str(page["brand"]))}</a></nav>'
                           f'<p class="eyebrow">CONTEXT &amp; SOURCES</p><h1>{html.escape(headline)} <em>{html.escape(str(draft.get("highlight", "")))}</em></h1>'
                           f'<img src="/media/{post["id"]}.jpg" alt="{html.escape(headline, quote=True)}" width="1080" height="1350">'
                           f'<div class="context"><p>{html.escape(str(draft.get("caption", "")))}</p></div>'
                           f'{source_link(post, payload)}{offer_cta(post, payload)}{photo_credit(payload)}<small>Post reference: {post["id"]}</small>')
                observe_request(store, post["id"], "post_view", environ)
                return respond("200 OK", _document(title, content, tracking=tracking), extra=[("Cache-Control", "no-store")])
            match = re.fullmatch(r"/pages/([a-z0-9-]+)", path)
            if path != "/" and not match:
                return respond("404 Not Found", "Not found")
            selected = match[1] if match else None
            if selected and not enabled_page(selected):
                return respond("404 Not Found", "Page not found")
            title = str(pages[selected]["brand"]) if selected else "The reading list"
            cards = []
            for post in store.rows():
                if (post["status"] != "published" or not enabled_page(post["page_id"])
                        or (selected and post["page_id"] != selected)):
                    continue
                payload = payload_for(post)
                if payload is None:
                    continue
                draft, post_url = payload["draft"], f"/posts/{post['id']}"
                headline = str(draft.get("headline", "Post context"))
                cards.append(f'<article><a href="{post_url}" aria-label="Read context for {html.escape(headline, quote=True)}"><img src="/media/{post["id"]}.jpg" alt="{html.escape(headline, quote=True)}" width="1080" height="1350" loading="lazy"></a><h2>{html.escape(headline)} <em>{html.escape(str(draft.get("highlight", "")))}</em></h2><p class="context">{html.escape(str(draft.get("caption", "")))}</p><a class="button" href="{post_url}" aria-label="Read context and sources for {html.escape(headline, quote=True)}">Read context and sources</a>{offer_cta(post, payload)}{source_link(post, payload)}{photo_credit(payload)}<small>Post reference: {post["id"]}</small></article>')
                if len(cards) == 30:
                    break
            content = f'<h1>{html.escape(title)}</h1><p>Useful ideas. Original context. Sources you can check.</p>{"".join(cards) or "<p>Our first posts are on their way.</p>"}'
            return respond("200 OK", _document(title, content, tracking=tracking), extra=[("Cache-Control", "no-store")])
        except Exception:
            return respond("500 Internal Server Error", "Temporarily unavailable")
        finally:
            store.close()
    return app


def application(environ, start_response):
    config_path = Path(os.environ.get("FGI_CONFIG", "config.json"))
    return create_app(load_config(config_path))(environ, start_response)
