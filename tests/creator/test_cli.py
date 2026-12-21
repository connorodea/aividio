"""Exercise inbox lifecycle and credentials without publishing or launching services."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from video_studio.creator import cli
from video_studio.creator.config import CreatorConfig
from video_studio.creator.state import StateError, Store, write_json


@pytest.fixture
def config(tmp_path):
    return CreatorConfig(work_dir=str(tmp_path / "state"), inbox=str(tmp_path / "inbox"), stable_seconds=60)


@pytest.fixture
def fake_studio(monkeypatch):
    instances = []

    class FakeStudio:
        def __init__(self, config, store, client):
            self.store = store
            self.prepared = []
            self.resumed = []
            instances.append(self)

        def prepare(self, source, *, topic=None):
            self.prepared.append((source.name, topic))
            state = {
                "id": "a" * 64,
                "source_name": source.name,
                "status": "prepared",
                "prepared": True,
                "asset_count": 2,
                "deliveries": {},
            }
            self.store.save(state)
            return state

        def resume(self, state, *, check_account=True):
            self.resumed.append(state["id"])
            state.update(prepared=True, status="prepared")
            self.store.save(state)
            return state

    monkeypatch.setattr(cli, "CreatorStudio", FakeStudio)
    return instances


def account_client():
    return SimpleNamespace(cfg=SimpleNamespace(url="https://studio.example"), account=lambda: {"tenant_id": "tenant-a"})


def add_inbox_file(config, name="recording.mp4", *, mtime=900):
    inbox = Path(config.inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    source = inbox / name
    source.write_bytes(b"fake media consumed only by the mocked Studio")
    os.utime(source, (mtime, mtime))
    return source


def test_inbox_requires_two_stable_observations_then_does_not_reprepare(config, fake_studio, monkeypatch):
    source = add_inbox_file(config)
    source.with_suffix(".mp4.json").write_text(json.dumps({"topic": "AI and meditation"}))
    store = Store(config.root)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    assert cli.run_once(config, store, account_client()) == []
    clock[0] = 1061.0
    result = cli.run_once(config, store, account_client())
    assert result[0]["recording_id"] == "a" * 64
    assert fake_studio[-1].prepared == [("recording.mp4", "AI and meditation")]
    clock[0] = 1122.0
    cli.run_once(config, store, account_client())
    assert fake_studio[-1].prepared == []


def test_changing_copy_resets_stability_window(config, fake_studio, monkeypatch):
    source = add_inbox_file(config)
    store = Store(config.root)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    cli.run_once(config, store, account_client())
    source.write_bytes(b"more bytes copied")
    os.utime(source, (1060, 1060))
    clock[0] = 1061.0
    cli.run_once(config, store, account_client())
    assert fake_studio[-1].prepared == []
    clock[0] = 1122.0
    cli.run_once(config, store, account_client())
    assert fake_studio[-1].prepared


def test_watcher_ignores_symlinks_and_nonvideo_files(config, fake_studio, monkeypatch, tmp_path):
    source = add_inbox_file(config, "notes.txt")
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    (source.parent / "shortcut.mp4").symlink_to(outside)
    monkeypatch.setattr(cli.time, "time", lambda: 1000.0)
    store = Store(config.root)
    cli.run_once(config, store, account_client())
    monkeypatch.setattr(cli.time, "time", lambda: 2000.0)
    assert cli.run_once(config, store, account_client()) == []
    assert fake_studio[-1].prepared == []


def test_resume_uses_saved_recording_when_inbox_is_empty(config, fake_studio):
    store = Store(config.root)
    store.save({"id": "b" * 64, "source_name": "removed.mp4", "status": "preparing", "prepared": False})
    rows = cli.run_once(config, store, account_client())
    assert fake_studio[-1].resumed == ["b" * 64]
    assert rows[0]["preparation"] == "prepared"


def test_one_failed_recording_does_not_stop_later_recording(config, fake_studio, monkeypatch):
    add_inbox_file(config, "a-broken.mp4")
    add_inbox_file(config, "b-good.mp4")
    original = cli.CreatorStudio.prepare

    def prepare(self, source, *, topic=None):
        if source.name.startswith("a-"):
            raise ValueError("contains a private signed URL that must not be printed")
        return original(self, source, topic=topic)

    monkeypatch.setattr(cli.CreatorStudio, "prepare", prepare)
    store = Store(config.root)
    monkeypatch.setattr(cli.time, "time", lambda: 1000.0)
    cli.run_once(config, store, account_client())
    monkeypatch.setattr(cli.time, "time", lambda: 1061.0)
    rows = cli.run_once(config, store, account_client())
    assert rows[0] == {"recording": "a-broken.mp4", "state": "needs_attention", "error_type": "ValueError"}
    assert rows[1]["recording"] == "b-good.mp4"
    assert "private signed URL" not in json.dumps(rows)


def test_summary_never_claims_submitted_or_draft_is_published():
    state = {
        "id": "a" * 64,
        "deliveries": {
            "a": {"state": "submitted", "url": "https://example.com/not-live"},
            "b": {"state": "needs_action", "url": "https://example.com/draft"},
            "c": {"state": "published", "url": "https://youtube.com/watch?v=real"},
        },
    }
    assert cli.summary(state)["published_urls"] == ["https://youtube.com/watch?v=real"]


def test_environment_key_precedes_saved_credential(config, monkeypatch):
    monkeypatch.setenv(config.postiz_api_key_env, "environment-key")
    assert cli.publisher_key(config) == "environment-key"


def test_saved_credentials_require_private_permissions_and_matching_origin(config, monkeypatch):
    monkeypatch.delenv(config.postiz_api_key_env, raising=False)
    Store(config.root)
    path = config.root / "publisher-credential.json"
    write_json(path, {"base_url": config.postiz_base_url, "api_key": "saved-key"})
    assert cli.publisher_key(config) == "saved-key"
    os.chmod(path, 0o644)
    with pytest.raises(StateError, match="mode 600"):
        cli.publisher_key(config)
    write_json(path, {"base_url": "https://other.example/public/v1", "api_key": "saved-key"})
    with pytest.raises(StateError, match="publisher URL changed"):
        cli.publisher_key(config)


def test_saved_credentials_reject_symlinks(config, monkeypatch, tmp_path):
    monkeypatch.delenv(config.postiz_api_key_env, raising=False)
    Store(config.root)
    outside = tmp_path / "outside-secret.json"
    write_json(outside, {"base_url": config.postiz_base_url, "api_key": "saved-key"})
    (config.root / "publisher-credential.json").symlink_to(outside)
    with pytest.raises(StateError, match="mode 600"):
        cli.publisher_key(config)


@pytest.mark.parametrize("data", [{"topic": ""}, {"topic": 2}, {"topic": "hello", "account": "other"}, []])
def test_sidecar_cannot_change_accounts_or_contain_invalid_topic(tmp_path, data):
    source = tmp_path / "recording.mp4"
    source.with_suffix(".mp4.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        cli.sidecar_topic(source)


def test_no_automatic_publication_when_policy_is_off(config, monkeypatch):
    disabled = config.model_copy(update={"auto_publish": False})

    def unexpected(*_args):
        pytest.fail("publisher should not be constructed")

    monkeypatch.setattr(cli, "publisher", unexpected)
    cli._publish_if_enabled(disabled, Store(disabled.root), {"id": "a" * 64})


def test_publisher_poll_is_throttled_but_metadata_change_is_processed(config, monkeypatch):
    configured = config.model_copy(
        update={
            "targets": CreatorConfig(
                targets=[{"name": "youtube", "provider": "youtube", "integration_id": "channel-a"}]
            ).targets
        }
    )
    store = Store(configured.root)
    state = {"id": "c" * 64, "deliveries": {}}
    store.save(state)
    path = store.directory(state["id"]) / "manifest.json"
    write_json(path, {"version": 1, "recording_id": state["id"], "assets": []})
    calls = []
    remote = SimpleNamespace(close=lambda: calls.append("close"))
    fake = SimpleNamespace(
        postiz=remote,
        reconcile=lambda _state: calls.append("reconcile"),
        publish=lambda _state: calls.append("publish"),
    )
    monkeypatch.setattr(cli, "publisher", lambda *_args: fake)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    cli._publish_if_enabled(configured, store, state)
    assert calls == ["reconcile", "publish", "close"]
    assert store.load(state["id"])["publisher_check_after"] == 1600.0
    clock[0] = 1030.0
    cli._publish_if_enabled(configured, store, state)
    assert len(calls) == 3
    write_json(path, {"version": 1, "recording_id": state["id"], "assets": [], "reviewed": True})
    cli._publish_if_enabled(configured, store, state)
    assert len(calls) == 6
    clock[0] = 1631.0
    cli._publish_if_enabled(configured, store, state)
    assert len(calls) == 9


def test_failed_preparation_is_not_retried_again_during_same_sweep(config, fake_studio, monkeypatch):
    add_inbox_file(config)
    original = cli.CreatorStudio.prepare

    def prepare(self, source, *, topic=None):
        state = original(self, source, topic=topic)
        state.update(prepared=False, status="preparing")
        self.store.save(state)
        raise StateError("remote job failed")

    monkeypatch.setattr(cli.CreatorStudio, "prepare", prepare)
    store = Store(config.root)
    monkeypatch.setattr(cli.time, "time", lambda: 1000.0)
    cli.run_once(config, store, account_client())
    monkeypatch.setattr(cli.time, "time", lambda: 1061.0)
    rows = cli.run_once(config, store, account_client())
    assert len(rows) == 1
    assert rows[0]["state"] == "needs_attention"
    assert fake_studio[-1].resumed == []


def test_watcher_interrupt_closes_client_and_releases_profile_lock(config, monkeypatch, tmp_path):
    path = tmp_path / "creator.json"
    write_json(path, config.model_dump())
    client = account_client()
    closed = []
    client.http = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(cli, "studio_client", lambda: client)
    monkeypatch.setattr(cli, "run_once", lambda *_args: [])

    def interrupt(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupt)
    monkeypatch.setattr(cli.sys, "argv", ["creator", "--config", str(path), "watch"])
    assert cli.main() == 130
    assert closed == [True]
    with Store(config.root).locked():
        pass


def _fake_channels(monkeypatch, rows):
    class FakePostiz:
        def __init__(self, _base_url, _api_key):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def list_integrations(self):
            return rows

    monkeypatch.setattr(cli, "PostizClient", FakePostiz)
    monkeypatch.setattr(cli, "publisher_key", lambda _config: "not-a-real-key")


def _channel(identifier, *, provider="youtube", disabled=False):
    return {"id": identifier, "provider": provider, "name": f"Account {identifier}", "disabled": disabled}


def test_connect_channel_selects_exact_id_and_preserves_other_configuration(config, monkeypatch, tmp_path, capsys):
    path = tmp_path / "creator.json"
    original = config.model_dump()
    original["display_name"] = "Existing creator name"
    original["auto_publish"] = False
    original["editing"]["caption_style"] = "pop"
    original["targets"] = [
        {"name": "existing", "integration_id": "existing-channel", "provider": "instagram", "mode": "draft"}
    ]
    validated = CreatorConfig.model_validate(original)
    write_json(path, validated.model_dump())
    _fake_channels(monkeypatch, [_channel("first"), _channel("selected"), _channel("ig", provider="instagram")])
    args = cli.parser().parse_args(
        ["--config", str(path), "connect-channel", "youtube", "--integration-id", "selected", "--format", "both"]
    )
    cli.execute(args)
    saved = CreatorConfig.load(path)
    assert len(saved.targets) == 2
    assert saved.targets[0] == validated.targets[0]
    added = saved.targets[1]
    assert added.integration_id == "selected"
    assert added.provider == "youtube"
    assert added.formats == ["long", "short"]
    assert added.max_duration_seconds == 1800
    assert saved.model_dump(exclude={"targets"}) == validated.model_dump(exclude={"targets"})
    output = json.loads(capsys.readouterr().out)
    assert output["account_name"] == "Account selected"
    assert output["connected_target"]["integration_id"] == "selected"


@pytest.mark.parametrize(
    ("channels", "selection"),
    [
        ([_channel("first"), _channel("second")], None),
        ([_channel("first")], "missing"),
        ([_channel("first", disabled=True)], "first"),
        ([_channel("first", provider="instagram")], "first"),
        ([], None),
    ],
)
def test_connect_channel_refuses_ambiguous_missing_disabled_or_wrong_provider_without_writing(
    config, monkeypatch, tmp_path, channels, selection
):
    path = tmp_path / "creator.json"
    write_json(path, config.model_dump())
    before = path.read_bytes()
    _fake_channels(monkeypatch, channels)
    argv = ["--config", str(path), "connect-channel", "youtube"]
    if selection is not None:
        argv += ["--integration-id", selection]
    with pytest.raises(StateError, match="one exact account"):
        cli.execute(cli.parser().parse_args(argv))
    assert path.read_bytes() == before


def test_connect_channel_accepts_only_single_enabled_match_without_id(config, monkeypatch, tmp_path):
    path = tmp_path / "creator.json"
    write_json(path, config.model_dump())
    _fake_channels(
        monkeypatch,
        [_channel("disabled", disabled=True), _channel("other", provider="instagram"), _channel("selected")],
    )
    cli.execute(cli.parser().parse_args(["--config", str(path), "connect-channel", "youtube"]))
    assert [target.integration_id for target in CreatorConfig.load(path).targets] == ["selected"]


def test_connect_channel_does_not_replace_duplicate_existing_route(config, monkeypatch, tmp_path):
    path = tmp_path / "creator.json"
    original = CreatorConfig.model_validate(
        {
            **config.model_dump(),
            "targets": [{"name": "existing", "integration_id": "selected", "provider": "youtube", "mode": "draft"}],
        }
    )
    write_json(path, original.model_dump())
    before = path.read_bytes()
    _fake_channels(monkeypatch, [_channel("selected")])
    with pytest.raises(ValidationError):
        cli.execute(cli.parser().parse_args(["--config", str(path), "connect-channel", "youtube"]))
    assert path.read_bytes() == before


def test_attention_summary_names_the_delivery_and_reason_without_payload_or_secrets():
    state = {
        "id": "a" * 64,
        "distribution_error": "Postiz authentication failed. Reconnect the publisher.",
        "deliveries": {
            "held-key": {
                "target_name": "instagram-main",
                "asset_id": "clip-1",
                "state": "held",
                "reason": "target_account_is_missing_or_disabled",
                "payload": {"credential": "not-for-output"},
            },
            "warning-key": {
                "target_name": "youtube",
                "asset_id": "long",
                "state": "published",
                "warning": "media_or_metadata_changed_after_submission_no_duplicate_created",
                "url": "https://www.youtube.com/watch?v=published",
            },
            "clean-key": {"target_name": "another", "state": "submitted"},
        },
    }
    result = cli.summary(state)
    assert result["connection_error"] == state["distribution_error"]
    assert [row["delivery_key"] for row in result["attention"]] == ["held-key", "warning-key"]
    assert result["attention"][0]["target"] == "instagram-main"
    assert result["attention"][0]["asset"] == "clip-1"
    assert result["attention"][0]["reason"] == "target_account_is_missing_or_disabled"
    assert "not-for-output" not in json.dumps(result)
    assert result["published_urls"] == ["https://www.youtube.com/watch?v=published"]


def test_watcher_releases_state_lock_between_poll_intervals(config, monkeypatch, tmp_path):
    """The long-lived watcher excludes peer watchers, not idle operator commands."""
    config_path = tmp_path / "creator.json"
    write_json(config_path, config.model_dump())
    probe = Store(config.root)
    closed = []
    client = SimpleNamespace(http=SimpleNamespace(close=lambda: closed.append(True)))

    monkeypatch.setattr(cli, "studio_client", lambda: client)
    sweeps = []

    def sweep(_config, _store, _client):
        with pytest.raises(StateError, match="another creator worker"):
            with probe.locked():
                pass
        sweeps.append(True)
        return []

    monkeypatch.setattr(cli, "run_once", sweep)

    class StopWatch(Exception):
        pass

    def during_idle(_seconds):
        with probe.locked():
            pass  # Another CLI can inspect or update the profile between sweeps.
        with pytest.raises(StateError, match="another creator watcher"):
            with probe.watching():
                pass
        raise StopWatch

    monkeypatch.setattr(cli.time, "sleep", during_idle)
    args = SimpleNamespace(command="watch", config=config_path, once=False)
    with pytest.raises(StopWatch):
        cli.execute(args)
    assert sweeps == [True]
    assert closed == [True]
    # Both file locks are released when a watcher exits.
    with probe.watching(), probe.locked():
        pass


def test_watch_once_releases_watcher_and_profile_locks(config, monkeypatch, tmp_path):
    config_path = tmp_path / "creator.json"
    write_json(config_path, config.model_dump())
    probe = Store(config.root)
    closed = []
    client = SimpleNamespace(http=SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(cli, "studio_client", lambda: client)
    monkeypatch.setattr(cli, "run_once", lambda *_args: [])
    monkeypatch.setattr(cli.time, "sleep", lambda *_args: pytest.fail("watch --once must not sleep"))
    cli.execute(SimpleNamespace(command="watch", config=config_path, once=True))
    assert closed == [True]
    with probe.watching(), probe.locked():
        pass
