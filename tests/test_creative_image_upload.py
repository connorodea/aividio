"""Real tenant admission for stills used in creative renders."""

import hashlib
import io
import uuid

import pytest
from PIL import Image, ImageDraw, PngImagePlugin

from tests._creative_motion_evidence import _decode
from tests.test_creative_footage_worker import FRAMES, SIZE, _overlay, _picture
from tests.test_creative_video_stage import FakeStore
from tests.test_upload_api import upload
from video_studio.db import Upload, session_scope
from video_studio.graphics.creative_spec import CreativeSpec
from video_studio.graphics.image_stage import stage_creative_images
from video_studio.graphics.motion_worker import render_creative_motion
from video_studio.graphics.render import browser_status
from video_studio.ingest import part_path, source_path
from video_studio.timeline import Asset, Provenance, Timeline, VisualClip

pytestmark = pytest.mark.db


@pytest.mark.parametrize(
    ("suffix", "format_name", "container"),
    [
        ("png", "PNG", "png"),
        ("jpg", "JPEG", "jpeg"),
    ],
)
def test_ready_image_upload(client, make_tenant, suffix, format_name, container):
    tenant_id, headers = make_tenant()
    _, foreign = make_tenant()
    buffer = io.BytesIO()
    Image.new("RGB", (300, 240), "#3078AF").save(buffer, format=format_name)
    data = buffer.getvalue()
    result = upload(client, headers, data, name=f"scene.{suffix}", chunk=128)
    assert (result["status"], result["kind"], result["width"], result["height"]) == ("ready", "image", 300, 240)
    assert result["duration_ms"] is None
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    with session_scope() as db:
        row = db.get(Upload, uuid.UUID(result["id"]))
        assert (str(row.tenant_id), row.container, row.has_audio, row.sha256) == (
            tenant_id,
            container,
            False,
            hashlib.sha256(data).hexdigest(),
        )
    route = "/v1/uploads/" + result["id"]
    assert client.get(route, headers=foreign).status_code == 404
    assert client.post("/v1/jobs", headers=headers, json={"source_upload_id": result["id"]}).status_code == 422
    assert client.post("/v1/studio/projects", headers=headers, json={"upload_id": result["id"]}).status_code == 422


def _picture_upload(client, headers, *, color, fmt):
    canvas = Image.new("RGB", SIZE, color)
    ImageDraw.Draw(canvas).rectangle((38, 60, 60, 100), fill="white")
    buffer = io.BytesIO()
    canvas.save(buffer, format=fmt)
    data = buffer.getvalue()
    up = upload(client, headers, data, name="shot.png" if fmt == "PNG" else "shot.jpg")
    assert up["status"] == "ready"
    asset = Asset(
        id=up["id"],
        kind="image",
        path="ignored.png",
        sha256=hashlib.sha256(data).hexdigest(),
        provenance=Provenance(source="upload", license="user"),
    )
    return asset, data


@pytest.mark.render
def test_worker_pans_uploaded_pictures_through_a_dissolve(client, make_tenant, data_dir, tmp_path):
    ready, reason = browser_status()
    if not ready:
        pytest.skip(reason)
    tenant_id, headers = make_tenant()
    red, _ = _picture_upload(client, headers, color=(220, 12, 6), fmt="PNG")
    blue, _ = _picture_upload(client, headers, color=(6, 12, 220), fmt="JPEG")
    picture = _picture([red, blue])
    picture.visuals()[0].motion = "zoom_in"
    picture.visuals()[1].motion = "pan_right"
    # One upload appears both as source footage and as a graphic. The client
    # supplies only its ID and content digest; the worker obtains the bytes.
    spec = _overlay().model_dump(mode="json")
    spec["layers"].append(
        {
            "kind": "image",
            "id": "inset",
            "width": 36,
            "height": 64,
            "fit": "fill",
            "asset_id": blue.id,
            "asset_sha256": blue.sha256,
            "end_frame": FRAMES,
            "keyframes": [{"frame": 0, "x": 210, "y": 400}],
        }
    )
    out = tmp_path / "publish" / "image-integrated-footage.mp4"
    with session_scope() as db:
        render_creative_motion(
            db,
            uuid.UUID(tenant_id),
            data_dir,
            out,
            CreativeSpec.model_validate(spec),
            footage_timeline=picture,
            timeout_s=60,
        )
    rgb = _decode("ffmpeg", out, ["-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo"])
    stride = SIZE[0] * SIZE[1] * 3
    assert len(rgb) == FRAMES * stride
    centroids = {}
    for frame in range(FRAMES):
        image = Image.frombytes("RGB", SIZE, rgb[frame * stride : (frame + 1) * stride])
        r, _, b = image.getpixel((250, 100))
        blend = min(1, max(0, (frame - 18) / 12))
        assert b / (r + b) == pytest.approx(blend, abs=0.10)
        assert image.getpixel((236, 448))[2] > 140
        if frame in (0, 16, 31, 47):
            y_range = range(32, 115)
            xs = [x for x in range(20, 85) for y in y_range if min(image.getpixel((x, y))) > 185]
            assert len(xs) > 400
            centroids[frame] = sum(xs) / len(xs)
    assert centroids[0] - centroids[16] > 3
    assert centroids[31] - centroids[47] > 3
    assert list(out.parent.iterdir()) == [out]
    assert all(a.path == "ignored.png" for a in picture.assets)


@pytest.mark.parametrize("case", ["valid", "foreign", "stale", "changed", "dimensions", "deleted", "missing"])
def test_image_snapshot_s3_authority_and_cleanup(client, make_tenant, data_dir, tmp_path, case):
    tenant_id, headers = make_tenant()
    tenant = uuid.UUID(tenant_id)
    asset, data = _picture_upload(client, headers, color="red", fmt="PNG")
    uid = uuid.UUID(asset.id)
    store = FakeStore(data if case != "changed" else b"x" + data[1:])
    caller = uuid.UUID(make_tenant()[0]) if case == "foreign" else tenant
    if case == "deleted":
        assert client.delete("/v1/uploads/" + asset.id, headers=headers).status_code in (200, 204)
    else:
        source_path(data_dir, tenant, uid).unlink()
    root = tmp_path / "work"
    root.mkdir()
    pins = {str(uuid.uuid4()) if case == "missing" else asset.id: "0" * 64 if case == "stale" else asset.sha256}
    with session_scope() as db:
        if case == "dimensions":
            db.get(Upload, uid).width += 2
            db.flush()
        if case == "valid":
            with stage_creative_images(db, caller, data_dir, root, pins, object_store=store) as staged:
                entry = staged[asset.id]
                assert entry.source.read_bytes() == data
                picture = root / entry.asset.path
                assert hashlib.sha256(picture.read_bytes()).hexdigest() == entry.asset.sha256
                assert picture.stat().st_mode & 0o777 == 0o400
        else:
            with pytest.raises(ValueError, match="image"):
                with stage_creative_images(db, caller, data_dir, root, pins, object_store=store):
                    pytest.fail("invalid source was accepted")
    assert store.calls == ([(tenant, uid, len(data))] if case in {"valid", "changed", "dimensions"} else [])
    assert not list(root.iterdir())


@pytest.mark.parametrize(
    "case",
    ["extension_mismatch", "invalid", "oversize_pixels", "animation", "oversize_bytes", "xmp", "transparency"],
)
def test_invalid_images_cannot_become_ready(client, make_tenant, data_dir, case):
    tenant, headers = make_tenant()
    if case == "oversize_bytes":
        r = client.post("/v1/uploads", json={"filename": "shot.png", "size_bytes": 512 * 1024 + 1}, headers=headers)
        assert r.status_code == 413
        return
    dimensions = (2049, 20) if case == "oversize_pixels" else (32, 32)
    buffer = io.BytesIO()
    first = Image.new("RGB", dimensions, "red")
    if case == "animation":
        first.save(
            buffer,
            format="PNG",
            save_all=True,
            append_images=[Image.new("RGB", dimensions, "blue")],
            duration=80,
            loop=0,
        )
    elif case in {"xmp", "transparency"}:
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text(case, "not structured metadata")
        first.save(buffer, format="PNG", pnginfo=metadata)
    else:
        first.save(buffer, format="JPEG" if case == "extension_mismatch" else "PNG")
    data = buffer.getvalue() if case != "invalid" else b"not an image"
    created = client.post("/v1/uploads", json={"filename": "still.png", "size_bytes": len(data)}, headers=headers)
    assert created.status_code == 201
    uid = created.json()["id"]
    route = "/v1/uploads/" + uid
    assert client.patch(route, headers={**headers, "Upload-Offset": "0"}, content=data).status_code == 200
    assert client.post(route + "/complete", headers=headers).status_code == 422
    result = client.get(route, headers=headers).json()
    assert result["status"] == "rejected" and result["sha256"] is None
    assert not source_path(data_dir, uuid.UUID(tenant), uuid.UUID(uid)).exists()
    assert not part_path(data_dir, uuid.UUID(tenant), uuid.UUID(uid)).exists()
    assert client.post(route + "/complete", headers=headers).status_code == 409


def test_changed_image_preserves_previous_worker_output(client, make_tenant, data_dir, tmp_path, monkeypatch):
    tenant_id, headers = make_tenant()
    tenant = uuid.UUID(tenant_id)
    asset, data = _picture_upload(client, headers, color="red", fmt="PNG")
    path = source_path(data_dir, tenant, uuid.UUID(asset.id))
    path.write_bytes(b"x" + data[1:])
    out = tmp_path / "publish" / "last.mp4"
    out.parent.mkdir()
    out.write_bytes(b"existing output")
    monkeypatch.setattr(
        "video_studio.graphics.motion_worker.render_scene",
        lambda *a, **kw: pytest.fail("capture ran before source verification"),
    )
    picture = Timeline(
        width=SIZE[0],
        height=SIZE[1],
        fps=24,
        duration_ms=2000,
        assets=[asset],
        items=[VisualClip(asset_id=asset.id, start_ms=0, duration_ms=2000, motion="zoom_in")],
    )
    with session_scope() as db, pytest.raises(ValueError, match="image upload"):
        render_creative_motion(db, tenant, data_dir, out, _overlay(), footage_timeline=picture)
    assert out.read_bytes() == b"existing output"
    assert list(out.parent.iterdir()) == [out]
