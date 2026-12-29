from __future__ import annotations

import env_utils


def _write_env(tmp_path, body):
    p = tmp_path / ".env"
    p.write_text(body)
    return p


class TestLoadDotenvSafe:
    def test_empty_export_does_not_shadow_dotenv(self, mocker, tmp_path):
        # the actual bug: shell exports KEY='' → plain load_dotenv keeps it empty
        mocker.patch.dict("os.environ", {"MYKEY": ""}, clear=False)
        env_utils.load_dotenv_safe(_write_env(tmp_path, "MYKEY=real-value\n"))
        import os
        assert os.environ["MYKEY"] == "real-value"

    def test_unset_key_is_filled(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {}, clear=False)
        import os
        os.environ.pop("MYKEY2", None)
        env_utils.load_dotenv_safe(_write_env(tmp_path, "MYKEY2=from-env\n"))
        assert os.environ["MYKEY2"] == "from-env"

    def test_non_empty_export_wins(self, mocker, tmp_path):
        # a real (non-empty) shell export must still take precedence over .env
        mocker.patch.dict("os.environ", {"MYKEY3": "from-shell"}, clear=False)
        env_utils.load_dotenv_safe(_write_env(tmp_path, "MYKEY3=from-env\n"))
        import os
        assert os.environ["MYKEY3"] == "from-shell"

    def test_missing_file_is_noop(self, tmp_path):
        env_utils.load_dotenv_safe(tmp_path / "does-not-exist.env")  # must not raise
