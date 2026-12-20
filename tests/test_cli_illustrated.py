"""CLI and HTTP Client tests for `video-studio illustrated ...` (VS-15-002)."""

from __future__ import annotations

import base64
import json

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


def test_client_illustrated_methods_hit_expected_routes():
    seen: list[tuple[str, str, dict | None, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        seen.append((req.method, req.url.path, body, req.headers.get("Idempotency-Key")))
        if req.url.path == "/v1/illustrated/episodes":
            return httpx.Response(200, json=[{"episode_id": "ep_1"}])
        return httpx.Response(200, json={"ok": True})

    c = Client(
        ClientConfig(url="http://unit.test", api_key="k"),
        http=httpx.Client(base_url="http://unit.test", transport=httpx.MockTransport(handler)),
    )
    assert c.illustrated_styles() == {"ok": True}
    assert c.illustrated_style("editorial-ink") == {"ok": True}
    assert c.illustrated_plan({"title": "T"}) == {"ok": True}
    assert c.illustrated_validate({"plan": {}}) == {"ok": True}
    assert c.illustrated_character_check({"plan": {}}) == {"ok": True}
    assert c.illustrated_contact_sheet({"plan": {}}) == {"ok": True}
    assert c.illustrated_render({"plan": {}}, idempotency_key="ik-1") == {"ok": True}
    assert c.illustrated_episodes() == [{"episode_id": "ep_1"}]
    assert c.illustrated_episode("ep_1") == {"ok": True}

    assert [(m, p) for m, p, _, _ in seen] == [
        ("GET", "/v1/illustrated/styles"),
        ("GET", "/v1/illustrated/styles/editorial-ink"),
        ("POST", "/v1/illustrated/plan"),
        ("POST", "/v1/illustrated/validate"),
        ("POST", "/v1/illustrated/character-check"),
        ("POST", "/v1/illustrated/contact-sheet"),
        ("POST", "/v1/illustrated/render"),
        ("GET", "/v1/illustrated/episodes"),
        ("GET", "/v1/illustrated/episodes/ep_1"),
    ]
    assert seen[6][3] == "ik-1"


def test_cli_illustrated_all_subcommands_json_and_errors(tmp_path, monkeypatch, capsys):
    calls: list[tuple[str, str]] = []
    fake_png = b"\x89PNG\r\n\x1a\ncontact"

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/illustrated/styles":
            return httpx.Response(
                200,
                json={
                    "template_id": "illustrated-explainer",
                    "styles": [{"id": "editorial-ink", "name": "Editorial Ink"}],
                },
            )
        if req.url.path == "/v1/illustrated/styles/editorial-ink":
            return httpx.Response(200, json={"id": "editorial-ink", "name": "Editorial Ink"})
        if req.url.path == "/v1/illustrated/plan":
            return httpx.Response(
                201, json={"episode_id": "ep_1", "plan": {"title": "Demo"}, "plan_check": {"passed": True}}
            )
        if req.url.path == "/v1/illustrated/validate":
            body = json.loads(req.content.decode())
            passed = not body["plan"].get("force_fail")
            return httpx.Response(
                200, json={"passed": passed, "errors": [] if passed else [{"code": "missing_sentences"}]}
            )
        if req.url.path == "/v1/illustrated/character-check":
            body = json.loads(req.content.decode())
            passed = not body["plan"].get("force_fail")
            return httpx.Response(200, json={"passed": passed, "vision_check": {"passed": passed}})
        if req.url.path == "/v1/illustrated/contact-sheet":
            return httpx.Response(
                201,
                json={
                    "episode_id": "ep_1",
                    "contact_sheet": {"shot_count": 3},
                    "contact_sheet_png_b64": base64.b64encode(fake_png).decode("ascii"),
                },
            )
        if req.url.path == "/v1/illustrated/render":
            return httpx.Response(201, json={"episode_id": "ep_1", "receipt": {"output_mp4": "out/output.mp4"}})
        if req.url.path == "/v1/illustrated/episodes":
            return httpx.Response(200, json=[{"episode_id": "ep_1", "title": "Demo", "status": "rendered"}])
        if req.url.path == "/v1/illustrated/episodes/ep_1":
            return httpx.Response(200, json={"episode_id": "ep_1", "metadata": {"chapters": []}})
        return httpx.Response(404, json={"detail": "not found"})

    _install_http(monkeypatch, handler)

    # 1. styles
    assert cli.main(["--json", "illustrated", "styles"]) == 0
    assert json.loads(capsys.readouterr().out)["template_id"] == "illustrated-explainer"

    # 2. style
    assert cli.main(["--json", "illustrated", "style", "editorial-ink"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "editorial-ink"

    # 3. plan (writes -o atomically)
    in_file = tmp_path / "in.json"
    in_file.write_text(json.dumps({"title": "Demo", "chapters": [], "reference_profile": {}}), encoding="utf-8")
    out_plan = tmp_path / "plan.json"
    assert (
        cli.main(["--json", "illustrated", "plan", str(in_file), "--style", "editorial-ink", "-o", str(out_plan)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["episode_id"] == "ep_1"
    assert out_plan.is_file()

    # Refuses overwrite without --yes
    assert cli.main(["--json", "illustrated", "plan", str(in_file), "-o", str(out_plan)]) != 0
    capsys.readouterr()
    assert cli.main(["--json", "illustrated", "plan", str(in_file), "-o", str(out_plan), "--yes"]) == 0
    capsys.readouterr()

    # 4. validate (pass -> 0, fail -> 7)
    assert cli.main(["--json", "illustrated", "validate", str(out_plan)]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    bad_plan = tmp_path / "bad_plan.json"
    bad_plan.write_text(json.dumps({"force_fail": True}), encoding="utf-8")
    assert cli.main(["--json", "illustrated", "validate", str(bad_plan)]) == 7
    assert json.loads(capsys.readouterr().out)["passed"] is False

    # 5. character-check (pass -> 0, fail -> 7)
    assert cli.main(["--json", "illustrated", "character-check", str(out_plan)]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True
    assert cli.main(["--json", "illustrated", "character-check", str(bad_plan)]) == 7
    assert json.loads(capsys.readouterr().out)["passed"] is False

    # 6. contact-sheet (-o saves PNG)
    sheet_png = tmp_path / "sheet.png"
    assert cli.main(["--json", "illustrated", "contact-sheet", str(out_plan), "-o", str(sheet_png)]) == 0
    cs_out = json.loads(capsys.readouterr().out)
    assert cs_out["saved_png"] == str(sheet_png)
    assert sheet_png.read_bytes() == fake_png

    # 7. render (with optional narration WAV & idempotency key)
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFFtest")
    assert (
        cli.main(
            [
                "--json",
                "illustrated",
                "render",
                str(out_plan),
                "--narration",
                str(wav),
                "--idempotency-key",
                "idem-1",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["episode_id"] == "ep_1"

    # 8. list & show
    assert cli.main(["--json", "illustrated", "list"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["episode_id"] == "ep_1"

    assert cli.main(["--json", "illustrated", "show", "ep_1"]) == 0
    assert json.loads(capsys.readouterr().out)["episode_id"] == "ep_1"

    # 9. Non-zero on HTTP 404
    assert cli.main(["--json", "illustrated", "show", "missing"]) != 0
    capsys.readouterr()
