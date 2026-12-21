"""Exercise actual POSIX terminal modes, rapid keys and cancellation; no fake key reader."""

import os
import select
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX terminal behavior")


def _choose(keys: bytes) -> tuple[str, list, list]:
    import pty
    import termios

    master, slave = pty.openpty()
    before = termios.tcgetattr(master)
    script = """
import fcntl
import termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from video_studio.cli_rails import RailSession, RadioOption
try:
    options = [RadioOption("approve", "Approve once"), RadioOption("deny", "Keep original")]
    value = RailSession(color=False).select("Choose action", options, default=1)
    print("RESULT:" + value, flush=True)
except KeyboardInterrupt:
    print("CANCELLED", flush=True)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", script], stdin=slave, stdout=slave, stderr=slave, start_new_session=True
    )
    os.close(slave)
    output = bytearray()
    sent = False
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                output.extend(data)
                if not sent and b"Choose action" in output:
                    os.write(master, keys)
                    sent = True
        child.wait(timeout=1)
        after = termios.tcgetattr(master)
        assert child.returncode == 0, output.decode(errors="replace")
        assert sent
        return output.decode(errors="replace"), before, after
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        os.close(master)


def test_fast_arrow_and_enter_are_not_flushed():
    output, before, after = _choose(b"\x1b[A\r")
    assert "RESULT:approve" in output
    assert after == before


@pytest.mark.parametrize("key", [b"\x1b", b"\x03", b"\x04"])
def test_cancel_keys_exit_without_hanging_and_restore_terminal(key):
    output, before, after = _choose(key)
    assert "CANCELLED" in output
    assert after == before
