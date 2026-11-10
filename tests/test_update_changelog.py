"""scripts/update_changelog.py: regenerates only the [Unreleased] section, from commits since the latest tag."""

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_changelog.py"
_spec = importlib.util.spec_from_file_location("update_changelog", SCRIPT)
update_changelog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_changelog)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    out = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout


def _commit(repo: Path, subject: str) -> None:
    _git(repo, "commit", "--allow-empty", "-q", "-m", subject)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo with a released v0.1.0, then work on origin/main that is not released yet."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _commit(r, "chore: initial scaffold")
    _commit(r, "feat(api): first endpoint (#1)")
    _git(r, "tag", "-a", "v0.1.0", "-m", "0.1.0")
    # The remote-tracking ref the script reads by default; in a clone this is set by `git fetch`.
    _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r


def _unreleased_work(repo: Path) -> None:
    _commit(repo, "feat(captions): add a caption look (UPS-101) (#10)")
    _commit(repo, "fix(web): stop the poll loop on 404 (#11)")
    _commit(repo, "fix(auth): reject expired tokens (SEC-4) (#12)")
    _commit(repo, "feat(api): add response headers to every reply (#13)")
    _commit(repo, "refactor(db): share one session factory (#14)")
    _commit(repo, "perf(render): cache font metrics (#15)")
    _commit(repo, "docs(api): document the webhook retry policy (#16)")
    _commit(repo, "test(api): cover the empty batch (#17)")
    _commit(repo, "ci: pin the runner image (#18)")
    _commit(repo, "fix(tests): give the slow suite more time (#23)")
    _commit(repo, "chore(release): 0.1.1 (#19)")
    _commit(repo, "chore(gate): run migrations on Modal under load (#20)")
    _commit(repo, "chore(tracker): sync plan.json (#21)")
    _commit(repo, "Fix FFmpeg transitions and settings navigation (#22)")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


def _run(repo: Path, *extra: str) -> int:
    return update_changelog.main(["--repo", str(repo), *extra])


def test_unreleased_groups_commits_by_keep_a_changelog_type(repo: Path):
    _unreleased_work(repo)
    assert _run(repo) == 0
    text = (repo / "CHANGELOG.md").read_text()
    body = update_changelog.unreleased_body(text)

    assert "### Added\n\n- api: add response headers to every reply (#13)" in body
    assert "- captions: add a caption look (UPS-101) (#10)" in body
    assert "### Fixed\n\n- web: stop the poll loop on 404 (#11)" in body
    assert "### Security\n\n- auth: reject expired tokens (SEC-4) (#12)" in body
    assert "- db: share one session factory (#14)" in body  # refactor -> Changed
    assert "- render: cache font metrics (#15)" in body  # perf -> Changed
    assert "- gate: run migrations on Modal under load (#20)" in body  # behaviour-changing chore
    assert "- Fix FFmpeg transitions and settings navigation (#22)" in body  # no prefix -> Changed
    assert "### Docs\n\n- api: document the webhook retry policy (#16)" in body


def test_unreleased_drops_test_ci_and_release_noise(repo: Path):
    _unreleased_work(repo)
    _run(repo)
    body = update_changelog.unreleased_body((repo / "CHANGELOG.md").read_text())
    for noise in ("cover the empty batch", "pin the runner image", "0.1.1", "sync plan.json", "slow suite"):
        assert noise not in body


def test_entries_keep_newest_first_and_the_first_release_is_excluded(repo: Path):
    _unreleased_work(repo)
    _run(repo)
    text = (repo / "CHANGELOG.md").read_text()
    body = update_changelog.unreleased_body(text)
    assert body.index("(#13)") < body.index("(#10)")  # git log order, newest first in Added
    assert "first endpoint" not in body  # already released in v0.1.0


def test_rerun_is_idempotent(repo: Path):
    _unreleased_work(repo)
    _run(repo)
    first = (repo / "CHANGELOG.md").read_bytes()
    assert _run(repo) == 0
    assert (repo / "CHANGELOG.md").read_bytes() == first
    assert _run(repo, "--check") == 0


def test_released_sections_are_never_touched(repo: Path):
    released = (
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        "stale hand-written text\n\n"
        "## [0.1.0] - 2026-01-02\n\n"
        "### Added\n\n"
        "- hand-written release note that is not in git (keep me)\n\n"
        "[Unreleased]: https://example.invalid/compare/v0.1.0...HEAD\n"
        "[0.1.0]: https://example.invalid/releases/v0.1.0\n"
    )
    changelog = repo / "CHANGELOG.md"
    changelog.write_text(released)
    _unreleased_work(repo)
    _run(repo)
    text = changelog.read_text()
    assert "stale hand-written text" not in text
    tail = text[text.index("## [0.1.0]") :]
    assert tail == released[released.index("## [0.1.0]") :]


def test_check_reports_stale_without_writing(repo: Path):
    _unreleased_work(repo)
    changelog = repo / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n- nothing yet\n\n")
    before = changelog.read_bytes()
    assert _run(repo, "--check") == 1
    assert changelog.read_bytes() == before  # --check never writes


def test_check_passes_after_a_regeneration(repo: Path):
    _unreleased_work(repo)
    _run(repo)
    assert _run(repo, "--check") == 0
    _commit(repo, "fix(api): one more fix (#30)")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert _run(repo, "--check") == 1  # a new merge makes [Unreleased] out of date
    assert _run(repo) == 0
    assert "one more fix (#30)" in update_changelog.unreleased_body((repo / "CHANGELOG.md").read_text())


def test_missing_unreleased_heading_is_inserted_before_the_first_release(repo: Path):
    _unreleased_work(repo)
    changelog = repo / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [0.1.0] - 2026-01-02\n\n### Added\n\n- kept\n")
    assert _run(repo) == 0
    text = changelog.read_text()
    assert text.index("## [Unreleased]") < text.index("## [0.1.0]")
    assert text.endswith("### Added\n\n- kept\n")


def test_unknown_ref_is_an_error(repo: Path):
    assert _run(repo, "--ref", "origin/does-not-exist") == 2


def test_unreleased_is_empty_placeholder_when_nothing_new(repo: Path):
    assert _run(repo) == 0
    body = update_changelog.unreleased_body((repo / "CHANGELOG.md").read_text())
    assert body.strip() == "_No unreleased changes yet._"
