import builtins
import json

import httpx
import pytest

from video_studio.cli import main
from video_studio.client import Client, ClientConfig
from video_studio.graphics.render import GraphicsRenderError, RenderResult


@pytest.fixture
def design_file(tmp_path):
    design = {
        "design_id": "weekly-report",
        "revision": 1,
        "composition": {
            "width": 108,
            "height": 192,
            "fps": 24,
            "frame_count": 12,
            "layers": [
                {
                    "id": "title",
                    "kind": "text",
                    "width": 90,
                    "height": 40,
                    "font_size": 8,
                    "variable": "headline",
                    "end_frame": 12,
                    "keyframes": [{"frame": 0}],
                }
            ],
        },
        "variables": [{"kind": "text", "name": "headline", "default": "Default"}],
    }
    path = tmp_path / "design.json"
    path.write_text(json.dumps(design))
    return path


def test_compositions_applies_typed_props_and_quiet(design_file, tmp_path, capsys):
    props = tmp_path / "props.json"
    props.write_text('{"canvas":{"width":128,"height":192}}')
    assert main(["creative", "compositions", str(design_file), "--props", f"@{props}"]) == 0
    captured = capsys.readouterr()
    (row,) = json.loads(captured.out)
    assert (row["width"], row["height"], row["fps"], row["frame_count"]) == (128, 192, 24, 12)
    assert row["reference"]["revision"] == 1
    assert captured.err == ""
    assert main(["creative", "compositions", str(design_file), "-q"]) == 0
    assert capsys.readouterr().out == "weekly-report\n"


def test_remote_creative_commands_send_the_request_and_stable_key(tmp_path, monkeypatch, capsys):
    calls = []
    original_import = builtins.__import__

    def check_cli_import(name, *args, **kwargs):
        assert name not in {"video_studio.api", "video_studio.creative_batch_api", "video_studio.creative_render_job"}
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check_cli_import)

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "receipt"})

    config = ClientConfig("https://studio.example", "test-key")
    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))
        command = ["creative", "remote"]
        request = tmp_path / "request.json"
        body = {"name": "Variants", "data_format": "json", "data": '[{"price":0.00100}]'}
        request.write_text(json.dumps(body))
        assert main([*command, "batch", str(request), "--idempotency-key", "trial"]) == 0
        assert json.loads(capsys.readouterr().out) == {"id": "receipt"}
        assert json.loads(calls[-1].content) == body
        assert calls[-1].headers["idempotency-key"] == "trial"
        request.write_text('{"format":"png","frame":0}')
        assert main([*command, "render", str(request), "--idempotency-key", "still"]) == 0
        assert calls[-1].headers["idempotency-key"] == "still"
        assert main([*command, "estimate", str(request)]) == 0
        assert "idempotency-key" not in calls[-1].headers
        assert main([*command, "elements", "--library-id", "library", "--offset", "3"]) == 0
        assert dict(calls[-1].url.params) == {"library_id": "library", "offset": "3", "limit": "25"}
        assert main([*command, "element", "library", "card", "2"]) == 0
        assert main([*command, "status", "receipt"]) == 0
        assert main([*command, "batches", "--limit", "5", "--before", "2026-12-04T00:00:00Z"]) == 0
        assert dict(calls[-1].url.params) == {"limit": "5", "before": "2026-12-04T00:00:00Z"}
        assert main([*command, "cancel", "receipt"]) == 0
        request.write_text('{"format":"png","format":"jpeg"}')
        assert main([*command, "render", str(request), "--idempotency-key", "still"]) == 1
        assert "duplicate JSON key" in capsys.readouterr().err

    assert [(r.method, r.url.path) for r in calls] == [
        ("POST", "/v1/creative/batches"),
        ("POST", "/v1/creative/renders"),
        ("POST", "/v1/creative/renders/estimate"),
        ("GET", "/v1/creative/elements"),
        ("GET", "/v1/creative/elements/library/card/2"),
        ("GET", "/v1/creative/batches/receipt"),
        ("GET", "/v1/creative/batches"),
        ("POST", "/v1/creative/batches/receipt/cancel"),
    ]


def test_still_binds_final_frame_and_preserves_output(design_file, tmp_path, monkeypatch, capsys):
    from video_studio.graphics import render

    calls = []
    output = tmp_path / "last.png"

    def capture(spec, path, **kwargs):
        calls.append((spec, kwargs))
        assert '"still_frame":11' in spec.html
        assert '"text":"Quiet week"' in spec.html
        path.write_bytes(b"verified by renderer")
        return RenderResult(path, spec.frame_count, spec.width, spec.height, spec.fps)

    monkeypatch.setattr(render, "render_scene", capture)
    cmd = [
        "creative",
        "still",
        str(design_file),
        "--output",
        str(output),
        "--frame",
        "-1",
        "--timeout-ms",
        "2500",
        "--props",
        '{"overrides":[{"kind":"text","name":"headline","value":"Quiet week"}]}',
    ]
    assert main(cmd) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["frame"], receipt["frame_count"]) == (11, 1)
    assert calls[0][1] == {"timeout_s": 2.5}
    assert main(cmd) == 1
    assert "already exists" in capsys.readouterr().err
    assert len(calls) == 1
    assert main([*cmd, "--overwrite"]) == 0
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("kind", "extension", "extra", "error"),
    [
        ("still", ".png", ["--frame", "12"], "outside the composition"),
        ("still", ".jpg", ["--transparent"], "requires PNG"),
        ("render", ".webm", [], "output extension"),
        ("render", ".mp4", ["--asset", "wrong"], "ID=FILE"),
        ("render", ".mp4", ["--timeout-ms", "9" * 400], "--timeout-ms"),
        ("render", ".mp4", ["--props", '{"canvas":null,"canvas":null}'], "duplicate JSON key"),
    ],
)
def test_invalid_request_does_not_publish(design_file, tmp_path, monkeypatch, capsys, kind, extension, extra, error):
    from video_studio.graphics import render

    monkeypatch.setattr(render, "render_scene", lambda *args, **kwargs: pytest.fail("unexpected render"))
    target = tmp_path / ("bad" + extension)
    assert main(["creative", kind, str(design_file), str(target), *extra]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and error in captured.err
    assert not target.exists()


def test_renderer_failure_preserves_existing_output_even_with_overwrite(design_file, tmp_path, monkeypatch, capsys):
    from video_studio.graphics import render

    output = tmp_path / "render.mp4"
    output.write_bytes(b"prior")

    def fail(spec, path, **kwargs):
        path.write_bytes(b"partial")
        raise GraphicsRenderError("encoder failed")

    monkeypatch.setattr(render, "render_scene", fail)
    assert main(["creative", "render", str(design_file), str(output), "--overwrite"]) == 1
    assert "encoder failed" in capsys.readouterr().err
    assert output.read_bytes() == b"prior"
    assert list(tmp_path.glob(".creative-*")) == []


def test_no_overwrite_is_atomic_when_another_writer_wins(design_file, tmp_path, monkeypatch):
    from video_studio.graphics import render

    output = tmp_path / "render.mp4"

    def race(spec, path, **kwargs):
        output.write_bytes(b"winner")
        path.write_bytes(b"new")
        return RenderResult(path, spec.frame_count, spec.width, spec.height, spec.fps)

    monkeypatch.setattr(render, "render_scene", race)
    assert main(["creative", "render", str(design_file), str(output)]) == 1
    assert output.read_bytes() == b"winner"


@pytest.mark.parametrize("input_kind", ["design", "props", "asset"])
def test_explicit_overwrite_cannot_replace_source(design_file, tmp_path, monkeypatch, capsys, input_kind):
    from video_studio.graphics import render

    monkeypatch.setattr(render, "render_scene", lambda *args, **kwargs: pytest.fail("unexpected render"))
    path = tmp_path / "input.mp4"
    cmd = ["creative", "render", str(design_file), str(path), "--overwrite"]
    if input_kind == "design":
        cmd[2] = str(path)
        path.write_bytes(design_file.read_bytes())
    elif input_kind == "props":
        cmd.extend(["--props", f"@{path}"])
        path.write_text("{}")
    else:
        cmd.extend(["--asset", f"image={path}"])
        path.write_bytes(b"asset")
    original = path.read_bytes()
    assert main(cmd) == 1
    assert "output must differ" in capsys.readouterr().err
    assert path.read_bytes() == original


@pytest.mark.parametrize("alias_kind", ["case", "hardlink"])
def test_overwrite_rejects_an_alias_of_the_source(design_file, tmp_path, monkeypatch, capsys, alias_kind):
    from video_studio.graphics import render

    source = design_file.rename(tmp_path / "report.MP4")
    output = tmp_path / ("report.mp4" if alias_kind == "case" else "linked.mp4")
    if alias_kind == "hardlink":
        output.hardlink_to(source)
    elif not output.exists():
        pytest.skip("filesystem is case-sensitive")
    assert output.samefile(source)
    original = source.read_bytes()
    monkeypatch.setattr(render, "render_scene", lambda *args, **kwargs: pytest.fail("unexpected render"))
    assert main(["creative", "render", str(source), str(output), "--overwrite"]) == 1
    assert "output must differ" in capsys.readouterr().err
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    ("selection", "ranges", "count"),
    [
        ("2-5", [[2, 5]], 4),
        ("0, 3, 7", [[0, 0], [3, 3], [7, 7]], 3),
        ("2-3,6,9-", [[2, 3], [6, 6], [9, 11]], 6),
        ("11", [[11, 11]], 1),
    ],
)
def test_render_frame_selection(design_file, tmp_path, monkeypatch, capsys, selection, ranges, count):
    from video_studio.graphics import render

    def capture(spec, path, **kwargs):
        payload = spec.html.split('id="creative-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        compiled = json.loads(payload)
        assert compiled["frame_count"] == 12
        assert compiled["still_frame"] is None
        assert compiled["frame_ranges"] == ranges
        assert spec.frame_count == count
        path.write_bytes(b"render output")
        return RenderResult(path, spec.frame_count, spec.width, spec.height, spec.fps)

    monkeypatch.setattr(render, "render_scene", capture)
    output = tmp_path / "selected.mp4"
    assert main(["creative", "render", str(design_file), str(output), "--frames", selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["source_frame_ranges"], result["frame_count"], result["fps"]) == (ranges, count, 24)


@pytest.mark.parametrize(
    ("selection", "error"),
    [
        ("", "comma-separated"),
        ("-1", "comma-separated"),
        ("1,,2", "comma-separated"),
        ("1–3", "comma-separated"),
        ("1- 3", "comma-separated"),
        ("7-3", "outside the composition"),
        ("12-", "outside the composition"),
        ("10-12", "outside the composition"),
        ("4,4", "no overlap"),
        ("5,3", "ascending order"),
        ("2-4,4-6", "no overlap"),
        ("2-,5", "no overlap"),
        ("0" * 4097, "4096 characters"),
    ],
)
def test_render_rejects_invalid_frame_selection(design_file, tmp_path, monkeypatch, capsys, selection, error):
    from video_studio.graphics import render

    monkeypatch.setattr(render, "render_scene", lambda *args, **kwargs: pytest.fail("unexpected render"))
    output = tmp_path / "bad" / "selected.mp4"
    assert main(["creative", "render", str(design_file), str(output), f"--frames={selection}"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and error in captured.err
    assert not output.parent.exists()


def test_remote_upload_and_resolve(tmp_path, monkeypatch, capsys):
    calls = []

    def reply(request):
        calls.append(request)
        if request.url.path == "/v1/creative/elements":
            return httpx.Response(201, json={"library_id": "lib1", "reference": {"design_id": "card", "revision": 1}})
        return httpx.Response(
            200,
            json={
                "reference": {"design_id": "card", "revision": 1, "sha256": "a" * 64},
                "composition": {"width": 1080, "height": 1920},
                "text": {"headline": "Hello"},
                "assets": {},
            },
        )

    config = ClientConfig("https://studio.example", "test-key")
    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))

        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"library_id": "lib1", "design": {"design_id": "card", "revision": 1}}))
        assert main(["creative", "remote", "upload", str(manifest), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["library_id"] == "lib1"

        values_file = tmp_path / "values.json"
        values_file.write_text(json.dumps({"overrides": [{"kind": "text", "name": "headline", "value": "Hello"}]}))
        assert (
            main(
                [
                    "creative",
                    "remote",
                    "resolve",
                    "lib1",
                    "card",
                    "1",
                    "--sha256",
                    "a" * 64,
                    "--values",
                    f"@{values_file}",
                    "--json",
                ]
            )
            == 0
        )
        out = json.loads(capsys.readouterr().out)
        assert out["text"] == {"headline": "Hello"}
        assert json.loads(calls[-1].content) == {
            "sha256": "a" * 64,
            "values": {"overrides": [{"kind": "text", "name": "headline", "value": "Hello"}]},
        }

        req_file = tmp_path / "resolve.json"
        req_file.write_text(json.dumps({"sha256": "b" * 64, "values": {}}))
        assert main(["creative", "remote", "resolve", "lib1", "card", "1", "--request", str(req_file)]) == 0
        assert json.loads(calls[-1].content) == {"sha256": "b" * 64, "values": {}}
        capsys.readouterr()

        # Validation error: missing both --sha256 and --request
        assert main(["creative", "remote", "resolve", "lib1", "card", "1"]) == 1
        assert "provide --sha256 or --request" in capsys.readouterr().err

    assert [(r.method, r.url.path) for r in calls] == [
        ("POST", "/v1/creative/elements"),
        ("POST", "/v1/creative/elements/lib1/card/1/resolve"),
        ("POST", "/v1/creative/elements/lib1/card/1/resolve"),
    ]


def test_remote_render_wait_json_lines_and_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("video_studio.cli.time.sleep", lambda _s: None)
    polls = [
        {"id": "job-1", "status": "running", "stage": "render", "progress": 0.5, "detail": "encoding"},
        {"id": "job-1", "status": "succeeded", "stage": "render", "progress": 1.0, "result": {"duration_ms": 2000}},
    ]

    def reply(request):
        if request.method == "POST" and request.url.path == "/v1/creative/renders":
            return httpx.Response(202, json={"id": "job-1", "status": "queued", "stage": None, "progress": 0.0})
        if request.method == "GET" and request.url.path == "/v1/jobs/job-1":
            return httpx.Response(200, json=polls.pop(0))
        raise AssertionError(f"unexpected {request.method} {request.url}")

    req = tmp_path / "render.json"
    req.write_text('{"format":"mp4"}')
    config = ClientConfig("https://studio.example", "test-key")
    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))
        assert (
            main(
                [
                    "creative",
                    "remote",
                    "render",
                    str(req),
                    "--idempotency-key",
                    "k1",
                    "--wait",
                    "--poll-interval",
                    "0",
                    "--json",
                ]
            )
            == 0
        )
    captured = capsys.readouterr()
    assert "error:" not in captured.err and "render job-1:" not in captured.err
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert [line["event"] for line in lines] == ["progress", "progress", "final"]
    assert [line["status"] for line in lines] == ["queued", "running", "succeeded"]
    assert lines[-1]["result"] == {"duration_ms": 2000}

    # Failure exits 1 and prints stderr progress when not --json
    fail_polls = [{"id": "job-2", "status": "failed", "error": "bad frame", "progress": 0.2}]

    def reply_fail(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "job-2", "status": "queued", "progress": 0.0})
        return httpx.Response(200, json=fail_polls.pop(0))

    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply_fail)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))
        assert (
            main(
                ["creative", "remote", "render", str(req), "--idempotency-key", "k2", "--wait", "--poll-interval", "0"]
            )
            == 1
        )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "failed"
    assert "bad frame" in captured.err


def test_remote_batch_wait_json_lines_and_partial_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("video_studio.cli.time.sleep", lambda _s: None)
    polls = [
        {
            "id": "batch-1",
            "name": "Runs",
            "status": "running",
            "row_count": 2,
            "counts": {"queued": 1, "running": 1, "succeeded": 0, "failed": 0, "cancelled": 0, "rejected": 0},
            "rows": [],
        },
        {
            "id": "batch-1",
            "name": "Runs",
            "status": "completed",
            "row_count": 2,
            "counts": {"queued": 0, "running": 0, "succeeded": 2, "failed": 0, "cancelled": 0, "rejected": 0},
            "rows": [{"row": 1, "status": "succeeded"}, {"row": 2, "status": "succeeded"}],
        },
    ]

    def reply(request):
        if request.method == "POST" and request.url.path == "/v1/creative/batches":
            return httpx.Response(
                202,
                json={
                    "id": "batch-1",
                    "name": "Runs",
                    "status": "queued",
                    "row_count": 2,
                    "counts": {"queued": 2, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "rejected": 0},
                    "rows": [],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/creative/batches/batch-1":
            return httpx.Response(200, json=polls.pop(0))
        raise AssertionError(f"unexpected {request.method} {request.url}")

    req = tmp_path / "batch.json"
    req.write_text('{"name":"Runs"}')
    config = ClientConfig("https://studio.example", "test-key")
    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))
        assert (
            main(
                [
                    "creative",
                    "remote",
                    "batch",
                    str(req),
                    "--idempotency-key",
                    "bk1",
                    "--wait",
                    "--poll-interval",
                    "0",
                    "--json",
                ]
            )
            == 0
        )
    captured = capsys.readouterr()
    assert "error:" not in captured.err and "batch batch-1:" not in captured.err
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert [line["event"] for line in lines] == ["progress", "progress", "final"]
    assert lines[-1]["counts"]["succeeded"] == 2

    # Batch with failed row returns exit code 1
    def reply_failed(request):
        return httpx.Response(
            202,
            json={
                "id": "batch-2",
                "name": "Runs",
                "status": "completed",
                "row_count": 2,
                "counts": {"queued": 0, "running": 0, "succeeded": 1, "failed": 1, "cancelled": 0, "rejected": 0},
                "rows": [],
            },
        )

    with httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply_failed)) as http:
        monkeypatch.setattr("video_studio.cli._client", lambda: Client(config, http=http))
        assert main(["creative", "remote", "batch", str(req), "--idempotency-key", "bk2", "--wait", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out.strip())["event"] == "final"
    assert "1 failed" in captured.err
