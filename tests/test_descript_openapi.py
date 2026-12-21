from video_studio.api import app


def test_compatibility_schemas_match_the_served_contract():
    paths = app.openapi()["paths"]
    for path, verb, name, errors in (
        ("/status", "get", "getStatus", set()),
        ("/projects", "get", "listProjects", {"400"}),
        ("/projects/{project_id}", "get", "getProject", {"400", "404"}),
        ("/export/transcript", "post", "exportTranscript", {"400", "403"}),
    ):
        operation = paths["/v1/descript" + path][verb]
        assert operation["operationId"] == name
        responses = operation["responses"]
        assert "422" not in responses
        for code in errors | {"401", "429"}:
            assert responses[code]["content"]["application/json"]["schema"]["$ref"].endswith("/DescriptError")
        assert "X-RateLimit-Remaining" in responses["429"]["headers"]
    formats = paths["/v1/descript/export/transcript"]["post"]["responses"]["200"]["content"]
    assert all(entry["schema"]["type"] == "string" for entry in formats.values())
    assert (
        formats["application/vnd.openxmlformats-officedocument.wordprocessingml.document"]["schema"]["format"]
        == "binary"
    )
    assert "422" in paths["/v1/jobs/{job_id}"]["get"]["responses"]


def test_compatibility_auth_uses_the_bearer_scheme():
    paths = app.openapi()["paths"]
    for path, operations in paths.items():
        if not path.startswith("/v1/descript/"):
            continue
        for operation in operations.values():
            assert operation["security"] == [{"ApiKey": []}]
            assert "authorization" not in _header_names(operation)

    imports = paths["/v1/descript/jobs/import/drive_media"]["post"]
    assert {"idempotency-key", "x-studio-media-rights"} <= _header_names(imports)


def _header_names(operation):
    return {p["name"].lower() for p in operation.get("parameters", []) if p["in"] == "header"}
