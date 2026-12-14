"""Caption style pack over the API (VS-07-005): style catalogue + previews, tenant fonts, per-job caption options."""

import uuid
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from tests.caption_font_fixtures import OTF, TTF
from video_studio import caption_styles as cs
from video_studio import fonts
from video_studio.pipeline import CaptionChoice, with_caption_choice
from video_studio.timeline import Timeline

LICENSE = "SIL Open Font License 1.1"


@pytest.fixture(autouse=True)
def slow_host_font_check(monkeypatch):
    # the font check subprocess can take over its 15 s limit on a loaded host; no test here checks the timeout
    monkeypatch.setattr(fonts, "CHECK_TIMEOUT_S", 120)


@pytest.fixture
def no_enqueue(monkeypatch):
    calls: list = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.fixture
def font_env(tmp_path, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _upload(client, h, path: Path = TTF, **params):
    q = {"filename": path.name, "license_attestation": LICENSE, **params}
    return client.post("/v1/caption-fonts", params=q, content=path.read_bytes(), headers=h)


# --- font validation (unit) --------------------------------------------------------------------------------------


def test_check_font_accepts_ttf_and_otf():
    assert fonts.check_font(TTF.read_bytes(), "a.ttf", 10**6).format == "ttf"
    checked = fonts.check_font(OTF.read_bytes(), "A.OTF", 10**6)
    assert checked.format == "otf" and "VS Test Blocks" in checked.family


@pytest.mark.parametrize(
    ("data", "name", "message"),
    [
        (b"", "a.ttf", "empty"),
        (b"\x00\x01\x00\x00" + b"\x00" * 64, "a.woff", "only .ttf and .otf"),
        (b"wOFF" + b"\x00" * 64, "a.ttf", "not a TrueType"),
        (b"ttcf" + b"\x00" * 64, "a.ttf", "not a TrueType"),
        (b"\x00\x01\x00\x00" + b"\x00" * 64, "a.ttf", "could not be loaded"),
        (b"OTTO" + b"x" * 2000, "a.otf", "limit"),
    ],
)
def test_check_font_rejects(data, name, message):
    with pytest.raises(fonts.FontRejected, match=message):
        fonts.check_font(data, name, 1000)


def test_font_paths_are_built_from_uuids_only(tmp_path):
    t, f = uuid.uuid4(), uuid.uuid4()
    assert fonts.font_path(tmp_path, t, f, "ttf") == tmp_path / "tenants" / str(t) / "fonts" / f"{f}.ttf"
    with pytest.raises(ValueError):
        fonts.font_path(tmp_path, t, "../../etc/passwd", "ttf")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fonts.font_path(tmp_path, t, f, "woff")


# --- catalogue + previews ----------------------------------------------------------------------------------------


@pytest.mark.db
def test_api_lists_twelve_plus_styles_with_previews(client, make_tenant):
    _, h = make_tenant()
    r = client.get("/v1/caption-styles", headers=h)
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) >= 12 and [s["id"] for s in rows] == [s["id"] for s in cs.catalog()]
    assert [s["id"] for s in rows[: len(cs.STYLES)]] == list(cs.STYLES)
    for s in rows:
        assert s["preview_url"] == f"/v1/caption-styles/{s['id']}/preview.png"
        assert {"font", "position", "box", "emoji", "active_word", "animation", "accent_color"} <= set(s)
    assert client.get("/v1/caption-styles").status_code == 401

    png = client.get("/v1/caption-styles/neon/preview.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    img = Image.open(BytesIO(png.content))
    assert img.size == (360, 640)
    assert client.get("/v1/caption-styles/headline/preview.png").content != png.content
    assert client.get("/v1/caption-styles/nope/preview.png").status_code == 404
    assert client.get("/v1/caption-styles/..%2Fetc/preview.png").status_code == 404


# --- fonts -------------------------------------------------------------------------------------------------------


@pytest.mark.db
def test_api_font_upload_list_get_delete(client, make_tenant, font_env):
    tenant, h = make_tenant()
    r = _upload(client, h, name="  My   Blocks ")
    assert r.status_code == 201, r.text
    font = r.json()
    assert font["name"] == "My Blocks" and font["format"] == "ttf" and font["license_attestation"] == LICENSE
    assert font["size_bytes"] == TTF.stat().st_size and len(font["sha256"]) == 64
    stored = fonts.font_path(font_env, uuid.UUID(tenant), uuid.UUID(font["id"]), "ttf")
    assert stored.read_bytes() == TTF.read_bytes()

    otf = _upload(client, h, OTF).json()
    assert otf["name"].startswith("VS Test Blocks") and otf["format"] == "otf"
    listed = client.get("/v1/caption-fonts", headers=h).json()
    assert {f["id"] for f in listed} == {font["id"], otf["id"]}
    assert client.get(f"/v1/caption-fonts/{font['id']}", headers=h).json() == font

    assert client.delete(f"/v1/caption-fonts/{font['id']}", headers=h).status_code == 200
    assert not stored.exists()
    assert client.get(f"/v1/caption-fonts/{font['id']}", headers=h).status_code == 404
    assert client.delete(f"/v1/caption-fonts/{font['id']}", headers=h).status_code == 404


@pytest.mark.db
def test_api_font_upload_rejections(client, make_tenant, font_env, monkeypatch):
    _, h = make_tenant()
    assert _upload(client, h, filename="font.woff").status_code == 422
    assert _upload(client, h, license_attestation="").status_code == 422  # attestation required
    assert _upload(client, h, license_attestation="short").status_code == 422
    q = {"filename": "x.ttf", "license_attestation": LICENSE}
    assert client.post("/v1/caption-fonts", params=q, content=b"not a font file", headers=h).status_code == 422
    assert client.post("/v1/caption-fonts", params={"filename": "x.ttf"}, content=b"x", headers=h).status_code == 422
    assert client.post("/v1/caption-fonts", params=q, content=TTF.read_bytes()).status_code == 401

    monkeypatch.setenv("VS_CAPTION_FONT_MAX_BYTES", "2048")
    from video_studio.config import get_settings

    get_settings.cache_clear()
    assert _upload(client, h).status_code == 413
    monkeypatch.setenv("VS_CAPTION_FONT_MAX_BYTES", str(5 * 1024 * 1024))
    monkeypatch.setenv("VS_CAPTION_FONTS_PER_TENANT", "1")
    get_settings.cache_clear()
    assert _upload(client, h).status_code == 201
    assert _upload(client, h).status_code == 409
    assert client.get("/v1/caption-fonts", headers=h).json()[0]["format"] == "ttf"


@pytest.mark.db
def test_api_fonts_are_tenant_isolated(client, make_tenant, font_env, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    font = _upload(client, ha).json()
    assert client.get("/v1/caption-fonts", headers=hb).json() == []
    assert client.get(f"/v1/caption-fonts/{font['id']}", headers=hb).status_code == 404
    assert client.delete(f"/v1/caption-fonts/{font['id']}", headers=hb).status_code == 404
    body = {"topic": "How tides work", "caption_style": "neon", "caption_font": font["id"]}
    assert client.post("/v1/jobs", json=body, headers=hb).status_code == 404
    assert no_enqueue == []
    assert client.get(f"/v1/caption-fonts/{font['id']}", headers=ha).status_code == 200


# --- per-job options ---------------------------------------------------------------------------------------------


@pytest.mark.db
def test_api_job_caption_options_validation(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    topic = {"topic": "How tides work"}
    for bad in (
        {"caption_style": "nope"},
        {"caption_style": 5},
        {"caption_emoji": True},  # emoji needs a style
        {"caption_style": "neon", "caption_font": "not-a-uuid"},
    ):
        r = client.post("/v1/jobs", json={**topic, **bad}, headers=h)
        assert r.status_code == 422, (bad, r.text)
    r = client.post("/v1/jobs", json={**topic, "caption_style": "neon", "caption_font": str(uuid.uuid4())}, headers=h)
    assert r.status_code == 404
    up = {"source_upload_id": str(uuid.uuid4()), "caption_style": "neon"}
    assert client.post("/v1/jobs", json=up, headers=h).status_code == 422
    assert no_enqueue == []


@pytest.mark.db
def test_api_job_records_caption_options_and_defaults_stay_the_same(client, make_tenant, font_env, no_enqueue):
    _, h = make_tenant()
    plain = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=h).json()
    assert not plain.get("options")  # no caption keys when none were given: old behaviour

    font = _upload(client, h).json()
    body = {"topic": "How bees fly", "caption_style": "bounce", "caption_emoji": False, "caption_font": font["id"]}
    key = {**h, "Idempotency-Key": "caps-1"}
    r = client.post("/v1/jobs", json=body, headers=key)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["options"] == {"caption_style": "bounce", "caption_emoji": False, "caption_font": font["id"]}
    assert client.post("/v1/jobs", json=body, headers=key).json()["id"] == job["id"]
    assert client.post("/v1/jobs", json={**body, "caption_style": "neon"}, headers=key).status_code == 409
    assert (
        client.post("/v1/jobs", json={k: v for k, v in body.items() if k != "caption_font"}, headers=key).status_code
        == 409
    )
    assert len(no_enqueue) == 2


# --- timeline ----------------------------------------------------------------------------------------------------


def test_caption_choice_copies_the_font_into_the_job(tmp_path):
    tl = Timeline(duration_ms=1000, assets=[], items=[])
    assert with_caption_choice(tl, tmp_path, CaptionChoice()) == tl
    choice = CaptionChoice(style="neon", emoji=True, font_id="abc", font_name="Blocks", font_file=TTF, font_sha256="f")
    out = with_caption_choice(tl, tmp_path, choice)
    assert out.caption_preset.style == "neon" and out.caption_preset.emoji is True
    assert (tmp_path / out.caption_font.path).read_bytes() == TTF.read_bytes()
    missing = CaptionChoice(style="neon", font_id="x", font_file=tmp_path / "gone.ttf", font_sha256="f")
    assert with_caption_choice(tl, tmp_path, missing).caption_font is None
