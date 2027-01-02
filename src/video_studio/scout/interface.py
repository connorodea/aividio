"""Local-only research dashboard and portable offline results."""

import json
from pathlib import Path
from threading import Lock

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from video_studio.providers.base import ProviderError
from video_studio.scout.discovery import GPTError, research, shortlist


def dashboard(rows, plan, live=False, paid=False):
    payload = json.dumps(dict(rows=rows, plan=plan.model_dump(), live=live, paid=paid)).replace("<", r"\u003c")
    return Path(__file__).with_name("discover.html").read_text(encoding="utf8").replace("__SCOUT__", payload)


class Query(BaseModel):
    topic: str = Field(min_length=2, max_length=60, pattern=r"^[A-Za-z0-9][A-Za-z0-9 +.#-]+$")


def app_for(rows, plan, source, gpt, limit):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    lock = Lock()

    @app.get("/", response_class=HTMLResponse)
    def home():
        return dashboard(rows, plan, source.source if source else False, bool(source and hasattr(gpt, "key")))

    @app.post("/research")
    def find(q: Query):
        if source is None:
            raise HTTPException(403, "Offline replay")
        if not lock.acquire(blocking=False):
            raise HTTPException(429, "A search is already running")
        try:
            scan = research(q.topic.strip().lower(), limit, source, gpt)
            return shortlist([scan], plan)
        except GPTError as exc:
            raise HTTPException(502, str(exc)) from exc
        except (httpx.HTTPError, ProviderError) as exc:
            raise HTTPException(502, "YouTube unavailable. Check key, quota and connectivity.") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, "No usable YouTube results. Try a wider topic.") from exc
        finally:
            lock.release()

    return app


def serve(*args):
    import uvicorn

    uvicorn.run(app_for(*args), host="127.0.0.1", port=8787)
