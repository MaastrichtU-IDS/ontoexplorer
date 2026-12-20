"""main._run_worker: the reasoning workers' subprocess runner (ontoexplorer #513)."""
import os
import subprocess
import sys
import time

import pytest

import main


def _gone(pid: int, wait_s: float = 5.0) -> bool:
    """Whether pid has exited (a zombie waiting for PID 1 to reap it counts)."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            with open(f"/proc/{pid}/stat") as fh:
                if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except FileNotFoundError:
            return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def test_run_worker_returns_like_subprocess_run():
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    r = main._run_worker([sys.executable, "-c", code], 30)
    assert r.returncode == 3
    assert r.stdout == "out\n"
    assert r.stderr == "err\n"


def test_run_worker_timeout_kills_the_process_the_worker_started(tmp_path):
    """A timed-out worker's child (km, Konclude, ROBOT) must die with it.

    subprocess.run killed only the worker, so the child was reparented to PID 1
    and kept running. Here the worker starts a long `sleep` as its reasoner.
    """
    pidfile = tmp_path / "child.pid"
    code = ("import subprocess, sys; p = subprocess.Popen(['sleep', '60']); "
            f"open({str(pidfile)!r}, 'w').write(str(p.pid)); p.wait()")
    with pytest.raises(subprocess.TimeoutExpired):
        main._run_worker([sys.executable, "-c", code], 2)
    child = int(pidfile.read_text())
    try:
        assert _gone(child), f"worker's child {child} survived the timeout"
    finally:
        try:
            os.kill(child, 9)
        except ProcessLookupError:
            pass
