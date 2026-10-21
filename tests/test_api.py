"""Integration tests for FastAPI endpoints."""

import pytest
from fastapi.testclient import TestClient
from video_studio.main import app
from video_studio.database import SessionLocal, Base, engine, Tenant
import uuid


@pytest.fixture(scope="function")
def setup_db():
    """Create test database and seed test tenant."""
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()

    # Create test tenant
    tenant = Tenant(
        id=uuid.uuid4(),
        name="Test Tenant",
        api_key="test-key-12345",
    )
    db.add(tenant)
    db.commit()

    yield db, tenant

    db.close()
    Base.metadata.drop_all(bind=engine)


def test_health(setup_db):
    """Test health endpoint."""
    client = TestClient(app)
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_create_job_missing_auth(setup_db):
    """Creating a job without auth should fail."""
    client = TestClient(app)
    response = client.post(
        "/jobs",
        json={"topic": "Test topic"}
    )

    assert response.status_code == 401


def test_create_job_success(setup_db):
    """Creating a job with valid auth."""
    client = TestClient(app)
    db, tenant = setup_db

    response = client.post(
        "/jobs",
        json={"topic": "How AI changes everything"},
        headers={"Authorization": f"Bearer test-key-12345"}
    )

    assert response.status_code == 202
    data = response.json()
    assert data["topic"] == "How AI changes everything"
    assert data["status"] == "queued"
    assert "id" in data


def test_get_job(setup_db):
    """Retrieve a job by ID."""
    client = TestClient(app)
    db, tenant = setup_db

    # Create job
    create_resp = client.post(
        "/jobs",
        json={"topic": "Test"},
        headers={"Authorization": "Bearer test-key-12345"}
    )
    job_id = create_resp.json()["id"]

    # Get job
    get_resp = client.get(
        f"/jobs/{job_id}",
        headers={"Authorization": "Bearer test-key-12345"}
    )

    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == job_id
