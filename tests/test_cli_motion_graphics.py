"""CLI and HTTP Client tests for `video-studio motion-graphics ...` (VS-10-009)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from video_studio import cli
from video_studio.client import Client, ClientConfig


def _install_http(monkeypatch, handler):
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://unit.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def test_client_motion_graphics_methods_hit_expected_routes(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []
    sid = "11111111-1111-4111-8111-111111111111"

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.url.path.endswith("/artifacts/output.mp4"):
            return httpx.Response(200, content=b"ftypmp4mock")
        if req.method == "DELETE":
            return httpx.Response(204)
        if req.url.path == "/v1/motion-graphics/scenes" and req.method == "GET":
            return httpx.Response(200, json=[{"id": sid}])
        return httpx.Response(200, json={"ok": True, "id": sid})

    c = Client(
        ClientConfig(url="http://unit.test", api_key="k"),
        http=httpx.Client(base_url="http://unit.test", transport=httpx.MockTransport(handler)),
    )
    assert c.list_motion_graphics_templates()["ok"] is True
    assert c.get_motion_graphics_template("diagram")["ok"] is True
    assert c.validate_motion_graphics_spec({"template": "diagram"})["ok"] is True
    assert c.create_motion_graphics_scene("S1", {"template": "diagram"}, description="D")["id"] == sid
    assert c.list_motion_graphics_scenes(template="diagram", limit=10) == [{"id": sid}]
    assert c.get_motion_graphics_scene(sid)["id"] == sid
    assert c.update_motion_graphics_scene(sid, name="S2")["id"] == sid
    assert c.preview_motion_graphics_scene(sid, t_s=0.5)["ok"] is True
    assert c.render_motion_graphics_scene(sid, renderer="pillow", audio_cue="pop")["ok"] is True
    out = c.download_motion_graphics_artifact(sid, "output.mp4", tmp_path / "out.mp4")
    assert out.read_bytes() == b"ftypmp4mock"
    c.delete_motion_graphics_scene(sid)

    assert seen == [
        ("GET", "/v1/motion-graphics/templates"),
        ("GET", "/v1/motion-graphics/templates/diagram"),
        ("POST", "/v1/motion-graphics/validate"),
        ("POST", "/v1/motion-graphics/scenes"),
        ("GET", "/v1/motion-graphics/scenes"),
        ("GET", f"/v1/motion-graphics/scenes/{sid}"),
        ("PATCH", f"/v1/motion-graphics/scenes/{sid}"),
        ("POST", f"/v1/motion-graphics/scenes/{sid}/preview"),
        ("POST", f"/v1/motion-graphics/scenes/{sid}/render"),
        ("GET", f"/v1/motion-graphics/scenes/{sid}/artifacts/output.mp4"),
        ("DELETE", f"/v1/motion-graphics/scenes/{sid}"),
    ]


def test_cli_motion_graphics_all_subcommands_json_and_errors(tmp_path: Path, monkeypatch, capsys) -> None:
    sid = "22222222-2222-4222-8222-222222222222"
    spec_file = tmp_path / "scene.json"
    spec_file.write_text(
        json.dumps({"template": "kinetic_text", "params": {"layout": "headline", "title": "Hello"}}),
        encoding="utf-8",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/motion-graphics/templates":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "templates": [{"id": "kinetic_text", "category": "typography", "variants": [], "summary": "Text"}],
                },
            )
        if req.url.path == "/v1/motion-graphics/templates/kinetic_text":
            return httpx.Response(200, json={"id": "kinetic_text", "category": "typography"})
        if req.url.path == "/v1/motion-graphics/validate":
            body = json.loads(req.content.decode())
            ok = body.get("template") == "kinetic_text"
            return httpx.Response(200, json={"valid": ok, "errors": [] if ok else ["invalid template"]})
        if req.url.path == "/v1/motion-graphics/scenes" and req.method == "POST":
            return httpx.Response(201, json={"id": sid, "name": "Intro", "template": "kinetic_text", "version": 1})
        if req.url.path == "/v1/motion-graphics/scenes" and req.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": sid,
                        "name": "Intro",
                        "template": "kinetic_text",
                        "version": 1,
                        "updated_at": "2026-12-13T00:00:00Z",
                    }
                ],
            )
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}" and req.method == "GET":
            return httpx.Response(200, json={"id": sid, "name": "Intro", "template": "kinetic_text", "version": 1})
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}" and req.method == "PATCH":
            return httpx.Response(200, json={"id": sid, "name": "Intro v2", "template": "kinetic_text", "version": 2})
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}" and req.method == "DELETE":
            return httpx.Response(204)
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}/preview":
            return httpx.Response(
                200, json={"scene_id": sid, "width": 1080, "height": 1920, "t_s": 0.5, "filename": "preview.png"}
            )
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}/render":
            return httpx.Response(
                200,
                json={
                    "scene_id": sid,
                    "version": 2,
                    "filename": "output.mp4",
                    "receipt": {"width": 1080, "height": 1920, "duration_ms": 2000, "renderer_used": "pillow"},
                },
            )
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}/artifacts/preview.png":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nmock")
        if req.url.path == f"/v1/motion-graphics/scenes/{sid}/artifacts/output.mp4":
            return httpx.Response(200, content=b"mockmp4bytes")
        return httpx.Response(
            404,
            json={
                "detail": "motion scene not found",
                "error": {"code": "not_found", "message": "motion scene not found", "status": 404},
            },
        )

    _install_http(monkeypatch, handler)

    # 1. templates
    assert cli.main(["motion-graphics", "templates", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1

    # 2. template
    assert cli.main(["motion-graphics", "template", "kinetic_text", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "kinetic_text"

    # 3. validate (valid + invalid exit 7)
    assert cli.main(["motion-graphics", "validate", str(spec_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert cli.main(["motion-graphics", "validate", '{"template":"bad"}', "--json"]) == 7
    assert json.loads(capsys.readouterr().out)["valid"] is False

    # 4. create
    assert cli.main(["motion-graphics", "create", "--name", "Intro", "--spec", str(spec_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == sid

    # 5. list
    assert cli.main(["motion-graphics", "list", "--template", "kinetic_text", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == sid

    # 6. show
    assert cli.main(["motion-graphics", "show", sid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == sid

    # 7. update (valid + empty error)
    assert cli.main(["motion-graphics", "update", sid, "--name", "Intro v2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == 2
    assert cli.main(["motion-graphics", "update", sid, "--json"]) != 0
    capsys.readouterr()

    # 8. preview + download to disk
    prev_out = tmp_path / "prev.png"
    assert cli.main(["motion-graphics", "preview", sid, "--t", "0.5", "-o", str(prev_out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["saved_to"] == str(prev_out)
    assert prev_out.read_bytes().startswith(b"\x89PNG")

    # Overwrite guard without --yes, allowed with --yes
    assert cli.main(["motion-graphics", "preview", sid, "-o", str(prev_out), "--json"]) != 0
    capsys.readouterr()
    assert cli.main(["motion-graphics", "preview", sid, "-o", str(prev_out), "--yes", "--json"]) == 0
    capsys.readouterr()

    # 9. render + download to disk
    mp4_out = tmp_path / "scene.mp4"
    assert (
        cli.main(
            [
                "motion-graphics",
                "render",
                sid,
                "--renderer",
                "pillow",
                "--audio-cue",
                "pop",
                "-o",
                str(mp4_out),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["saved_to"] == str(mp4_out)
    assert mp4_out.read_bytes() == b"mockmp4bytes"

    # 10. download
    dl_out = tmp_path / "dl.mp4"
    assert cli.main(["motion-graphics", "download", sid, "output.mp4", "-o", str(dl_out), "--json"]) == 0
    dl_json = json.loads(capsys.readouterr().out)
    assert dl_json["size_bytes"] == len(b"mockmp4bytes")

    # 11. delete (--yes never prompts)
    assert cli.main(["motion-graphics", "delete", sid, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"id": sid, "deleted": True}

    # 12. 404 returns non-zero
    assert cli.main(["motion-graphics", "show", "33333333-3333-4333-8333-333333333333", "--json"]) != 0
    capsys.readouterr()
