"""Database-backed creative revisions and image admission over the native Studio routes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

from fastapi.testclient import TestClient

from tests.test_creative_design import GREEN, MAGENTA, payload
from video_studio.api import app
from video_studio.graphics.creative_design import CreativeDesign
from video_studio.media_library import RightsAttestation
from video_studio.studio.drive_import import library

ELEMENTS = "/v1/creative/elements"
ELEMENT = ELEMENTS + "/editorial/explanation"
RIGHTS = RightsAttestation(True, "test-uploader", datetime(2026, 1, 1, tzinfo=UTC))


def manifest(*, revision=1, headline="Hello", assets=None):
    design = payload()
    design["revision"] = revision
    design["variables"][0]["default"] = headline
    if assets is None:
        design["composition"]["layers"] = [
            layer for layer in design["composition"]["layers"] if layer["kind"] != "image"
        ]
        design["variables"] = [variable for variable in design["variables"] if variable["kind"] != "image"]
    reference = CreativeDesign.model_validate(design).reference
    return {
        "format_version": 1,
        "library_id": "editorial",
        "reference": reference.model_dump(mode="json"),
        "title": "Comparison card",
        "license": "CC0-1.0",
        "source_url": "https://example.com/comparison-card",
        "design": design,
        "asset_bindings": assets or {},
    }


def resolve(client, body, headers, overrides=None):
    ref = body["reference"]
    return client.post(
        f"{ELEMENT}/{ref['revision']}/resolve",
        json={"sha256": ref["sha256"], "values": {"overrides": overrides or []}},
        headers=headers,
    )


def upload(tenant_id, filename, data):
    item = library().upload(tenant_id=tenant_id, category="image", filename=filename, data=data, attestation=RIGHTS)
    return str(item.media_id)


def test_publish_retry_export_and_revision_pin(client, make_tenant):
    _, owner = make_tenant()
    _, other = make_tenant()
    first = manifest()
    second = manifest(revision=2, headline="Revised")
    assert client.post(ELEMENTS, json=first).status_code == 401
    for body in (first, second):
        response = client.post(ELEMENTS, json=body, headers=owner)
        assert response.status_code == 201, response.text
    assert client.post(ELEMENTS, json=first, headers=owner).status_code == 200
    assert client.post(ELEMENTS, json=first | {"license": "CC BY 4.0"}, headers=owner).status_code == 409
    assert client.post(ELEMENTS, json=manifest(headline="New"), headers=owner).status_code == 409

    with TestClient(app) as fresh_client:
        results = fresh_client.get(ELEMENTS, params={"limit": 1, "offset": 1}, headers=owner).json()
        assert [row["reference"] for row in results] == [second["reference"]]
        assert results[0]["variables"]["headline"] == "text"
        assert fresh_client.get(ELEMENTS, params={"library_id": "other"}, headers=owner).json() == []
        assert fresh_client.get(ELEMENTS, headers=other).json() == []
        assert fresh_client.get(f"{ELEMENT}/1", headers=other).status_code == 404
        assert resolve(fresh_client, first, other).status_code == 404

        exported = fresh_client.get(f"{ELEMENT}/1", headers=owner).json()
        assert exported["reference"] == first["reference"]
        assert exported["source_url"] == first["source_url"]
        assert fresh_client.post(ELEMENTS, json=exported, headers=other).status_code == 201
        assert resolve(fresh_client, first, owner).json()["text"] == {"headline": "Hello"}
        assert resolve(fresh_client, second, owner).json()["text"] == {"headline": "Revised"}
        override = [{"kind": "text", "name": "headline", "value": "Project B"}]
        assert resolve(fresh_client, first, other, override).json()["text"] == {"headline": "Project B"}
        wrong = first | {"reference": first["reference"] | {"sha256": second["reference"]["sha256"]}}
        assert resolve(fresh_client, wrong, owner).status_code == 409
        assert resolve(fresh_client, first, owner, [override[0] | {"name": "missing"}]).status_code == 422


def test_reuses_rights_attested_images_and_rechecks_selected_assets(client, make_tenant):
    tenant, owner = make_tenant()
    other_tenant, other = make_tenant()
    green = upload(tenant, "green.png", GREEN)
    magenta = upload(tenant, "magenta.png", MAGENTA)
    body = manifest(assets={"green": green, "magenta": magenta})
    assert client.post(ELEMENTS, json=body, headers=other).status_code == 404
    wrong_pin = body | {"asset_bindings": {"green": magenta, "magenta": green}}
    assert client.post(ELEMENTS, json=wrong_pin, headers=owner).status_code == 422
    assert client.post(ELEMENTS, json=body | {"asset_bindings": {"green": green}}, headers=owner).status_code == 422
    response = client.post(ELEMENTS, json=body, headers=owner)
    assert response.status_code == 201, response.text
    assert resolve(client, body, owner).json()["assets"] == {"green": green}
    image_choice = [
        {
            "kind": "image",
            "name": "brand_image",
            "value": {
                "asset_id": "magenta",
                "asset_sha256": body["design"]["variables"][2]["options"][1]["asset_sha256"],
            },
        }
    ]
    assert resolve(client, body, owner, image_choice).json()["assets"] == {"magenta": magenta}

    other_green = upload(other_tenant, "green.png", GREEN)
    other_magenta = upload(other_tenant, "magenta.png", MAGENTA)
    portable = client.get(f"{ELEMENT}/1", headers=owner).json()
    portable["asset_bindings"] = {"green": other_green, "magenta": other_magenta}
    assert client.post(ELEMENTS, json=portable, headers=other).status_code == 201
    assert resolve(client, portable, other).json()["assets"] == {"green": other_green}
    library().delete(tenant, magenta)
    assert resolve(client, body, owner, image_choice).status_code == 404
    assert resolve(client, body, owner).status_code == 200
    assert resolve(client, portable, other, image_choice).status_code == 200
    assert client.post(ELEMENTS, json=body, headers=owner).status_code == 200
    original = library().storage_root / "tenants" / tenant / "media" / green / "source"
    original.write_bytes(MAGENTA)
    assert resolve(client, body, owner).status_code == 404
    assert resolve(client, portable, other).status_code == 200


def test_offers_one_winner_for_conflicting_concurrent_publications(client, make_tenant):
    _, headers = make_tenant()
    ready = Barrier(3)

    def publish(headline):
        ready.wait(timeout=10)
        return client.post(ELEMENTS, json=manifest(headline=headline), headers=headers).status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        codes = sorted(pool.map(publish, ("First", "First", "Second")))
    assert codes in ([200, 201, 409], [201, 409, 409])
    result = client.get(ELEMENTS, headers=headers).json()
    assert len(result) == 1
    assert result[0]["reference"]["sha256"] in {
        manifest(headline=headline)["reference"]["sha256"] for headline in ("First", "Second")
    }


def test_rejects_ambiguous_unbounded_and_unverified_input(client, make_tenant):
    _, headers = make_tenant()
    assert client.post(ELEMENTS, content=b'{"title": "first", "title": "second"}', headers=headers).status_code == 422
    assert client.post(ELEMENTS, content=b" " * (164 * 1024), headers=headers).status_code == 413
    body = manifest()
    assert client.post(ELEMENTS, json=body | {"format_version": 2}, headers=headers).status_code == 422
    assert (
        client.post(
            ELEMENTS, json=body | {"source_url": "https://user:secret@example.org"}, headers=headers
        ).status_code
        == 422
    )
    assert client.get(f"{ELEMENT}/0", headers=headers).status_code == 422
    assert client.get(f"{ELEMENTS}/bad!id/explanation/1", headers=headers).status_code == 422
