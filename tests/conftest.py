import hashlib
import os
import tempfile
import uuid
from pathlib import Path

_DATA = Path(tempfile.mkdtemp(prefix="vs-test-"))
# One test database per checkout: the session fixture drops and recreates it, so a shared name lets
# parallel worktrees kill each other's connections mid-run.
_CHECKOUT = hashlib.sha1(str(Path(__file__).resolve().parents[1]).encode(), usedforsecurity=False).hexdigest()[:8]
_BASE_DB = os.environ.get(
    "VS_TEST_DATABASE_URL", f"postgresql+psycopg://video:video@localhost:55432/video_studio_test_{_CHECKOUT}"
)
_TEST_ENV = {
    "VS_DATABASE_URL": _BASE_DB,
    "VS_DATA_DIR": str(_DATA),
    "VS_SIGNING_SECRET": "test-signing-secret-not-for-production",
    "VS_CELERY_EAGER": "true",
    "VS_SCRIPT_PROVIDER": "deterministic",
    "VS_MEDIA_PROVIDER": "procedural",
    "VS_PUBLIC_BASE_URL": "http://testserver",
    "VS_RATE_LIMIT_BACKEND": "memory",
}
if _TEST_REDIS := os.environ.get("VS_TEST_REDIS_URL"):
    _TEST_ENV["VS_REDIS_URL"] = _TEST_REDIS
os.environ.update(_TEST_ENV)

# When the gate (or caller) disables .env via VS_ENV_FILE=/dev/null, also clear the class default so tests
# whose autouse fixtures strip VS_* from os.environ cannot accidentally reload a developer's .env.
from video_studio.config import Settings as _Settings  # noqa: E402
from video_studio.config import _env_file_disabled  # noqa: E402

if "VS_ENV_FILE" in os.environ and _env_file_disabled(os.environ["VS_ENV_FILE"]):
    _Settings.model_config["env_file"] = None

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

# Import the pipeline before any fixture can patch the modules it binds names from. pipeline.py does
# `from video_studio.render import verify_output`, so whichever test imports it first while `render.verify_output`
# is monkeypatched (tests/test_director_runner.py's fast_render) keeps the fake for the rest of the process.
# Which file that is depends on how the gate shards the suite, so it must not depend on test order.
import video_studio.pipeline  # noqa: E402,F401


@pytest.fixture(scope="module")
def chromium():
    from video_studio.graphics.render import browser_status

    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")


def _db_available() -> bool:
    url = make_url(_BASE_DB)
    admin = url.set(database="postgres")
    try:
        eng = create_engine(admin, isolation_level="AUTOCOMMIT")
        with eng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
            c.execute(text(f'CREATE DATABASE "{url.database}"'))
        eng.dispose()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def database() -> str:
    if not _db_available():
        pytest.skip("PostgreSQL not reachable; start it with `docker compose up -d postgres`")
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    command.upgrade(cfg, "head")
    return _BASE_DB


@pytest.fixture
def billing_env(monkeypatch):
    """Stripe mocked and the webhook secret set; yields the recorded Stripe calls."""
    import httpx

    from tests._billing import SECRET
    from video_studio.billing import StripeClient
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("VS_STRIPE_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.url.query.decode(), request.content.decode()))
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": f"cus_{uuid.uuid4().hex[:12]}"})
        if request.url.path == "/v1/prices":
            return httpx.Response(200, json={"data": [{"id": "price_pro"}]})
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/s1"})
        if request.url.path == "/v1/billing_portal/sessions":
            return httpx.Response(200, json={"url": "https://portal.stripe.test/p1"})
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    monkeypatch.setattr(
        "video_studio.api._stripe",
        lambda: StripeClient("sk_test_dummy", httpx.Client(transport=httpx.MockTransport(handler))),
    )
    yield calls
    get_settings.cache_clear()


@pytest.fixture
def data_dir() -> Path:
    return _DATA


@pytest.fixture
def client(database):
    from fastapi.testclient import TestClient

    from video_studio.api import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def make_tenant(database):
    from video_studio.db import create_tenant, session_scope

    def _make(name: str = "t", plan: str = "business") -> tuple[str, dict]:
        with session_scope() as db:
            tenant, key = create_tenant(db, name, plan)
            return str(tenant.id), {"Authorization": f"Bearer {key}"}

    return _make


@pytest.fixture
def only_own_webhooks(database, monkeypatch, tmp_path):
    """webhooks.deliver_due sweeps every tenant's due deliveries (terminal, job.stage and REST Hook subscriptions), and
    the shard database and data dir are shared: close what earlier tests left pending and give this test its own
    subscription store, so its exact counts and receiver calls are its own rows only."""
    from sqlalchemy import update

    from video_studio import automation_connectors
    from video_studio.db import WebhookDelivery, WebhookEventDelivery, session_scope

    store = tmp_path / "automation_connectors.sqlite3"
    monkeypatch.setattr(automation_connectors, "default_store_path", lambda _data_dir: store)
    with session_scope() as db:
        db.execute(update(WebhookDelivery).where(WebhookDelivery.status == "pending").values(status="failed"))
        db.execute(update(WebhookEventDelivery).where(WebhookEventDelivery.status == "pending").values(status="failed"))


@pytest.fixture
def only_own_schedules(database):
    """schedules.dispatch_due and recover sweep every tenant in batches of 50, and the shard database is shared: stop
    what earlier tests left due or leased, so this test's rows cannot fall outside the batch or be counted with it."""
    from sqlalchemy import update

    from video_studio.db import AgentOccurrence, AgentSchedule, session_scope

    with session_scope() as db:
        db.execute(
            update(AgentSchedule).where(AgentSchedule.status == "active").values(status="cancelled", next_run_at=None)
        )
        db.execute(
            update(AgentOccurrence).where(AgentOccurrence.status.in_(("queued", "running"))).values(status="lost")
        )


@pytest.fixture(autouse=True)
def _default_settings_per_test(monkeypatch):
    """Every test starts and ends with the default settings. A cached Settings from a test that turned DaVinci
    Resolve on must never reach the next test, or that test would launch Resolve for real."""
    from video_studio.config import get_settings

    monkeypatch.delenv("VS_RESOLVE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _offline_dns(monkeypatch):
    """Provider download URLs are resolved by netguard; tests are offline, so resolve every host to a public
    documentation address unless a test overrides socket.getaddrinfo itself."""
    import socket

    from video_studio.providers import netguard

    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]

    # Patch only netguard's resolver: patching socket.getaddrinfo itself also redirected Postgres connections.
    monkeypatch.setattr(netguard, "_resolve", fake)


@pytest.fixture(scope="session")
def effects_pack(tmp_path_factory):
    """(pack dir, manifest) built by scripts/effects_pack.py from a tiny synthetic library."""
    from tests.effects_fixtures import build_test_pack

    return build_test_pack(tmp_path_factory.mktemp("effects"))
