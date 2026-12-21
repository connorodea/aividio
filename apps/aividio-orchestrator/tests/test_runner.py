from lanes_mcp.runner import SubprocessRunner


def test_subprocess_runner_captures_output():
    r = SubprocessRunner().run(["sh", "-c", "echo hi; echo err >&2; exit 3"])
    assert (r.code, r.stdout.strip(), r.stderr.strip()) == (3, "hi", "err")


def test_subprocess_runner_timeout_returns_124():
    r = SubprocessRunner().run(["sleep", "5"], timeout=0.2)
    assert r.code == 124
    assert "timeout" in r.stderr
