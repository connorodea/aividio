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
