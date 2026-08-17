"""Minimal macOS menu-bar app for AutoCut: ingest now, edit latest, open output."""

from __future__ import annotations

import subprocess
from pathlib import Path

import rumps

from .config import load_config


class AutoCutBar(rumps.App):
    def __init__(self):
        super().__init__("AutoCut")
        self.menu = [
            rumps.MenuItem("Record + edit", callback=self.do_record),
            rumps.MenuItem("Ingest now", callback=self.do_ingest),
            rumps.MenuItem("Edit latest", callback=self.do_edit),
            rumps.MenuItem("Open output", callback=self.do_open),
            rumps.MenuItem("Open OBS", callback=self.do_obs),
            None,  # separator
            rumps.MenuItem("Quit", callback=rumps.quit_application),
        ]
        self.cfg = load_config()

    def _lib(self) -> Path:
        return Path(self.cfg.library_root).expanduser()

    def do_record(self, _):
        rumps.notification("AutoCut", "Recording", "Starting OBS recording (Ctrl+C to stop)")
        subprocess.Popen(["autocut", "record"])

    def do_ingest(self, _):
        subprocess.Popen(["autocut", "ingest"])

    def do_edit(self, _):
        res = subprocess.run(
            ["ls", "-t", str(Path(self.cfg.recording_root).expanduser())],
            capture_output=True, text=True,
        )
        newest = Path(self.cfg.recording_root).expanduser() / res.stdout.splitlines()[0]
        subprocess.Popen(["autocut", "edit", str(newest)])

    def do_open(self, _):
        subprocess.Popen(["open", str(self._lib())])

    def do_obs(self, _):
        subprocess.Popen(["open", "/Applications/OBS.app"])


def main():
    AutoCutBar().run()


if __name__ == "__main__":
    main()
