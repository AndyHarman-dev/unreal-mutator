"""A mutant that hangs is killed with its children, on every OS."""

import subprocess
import sys

import pytest
import time

from mutator.runner import CommandRunner

HANG = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"


def test_a_hanging_command_times_out_and_returns_promptly(tmp_path):
    started = time.monotonic()
    result = CommandRunner().run([sys.executable, "-c", HANG], tmp_path, timeout=1.5)
    assert result.timed_out is True
    assert result.code == 124
    assert time.monotonic() - started < 15


def test_a_finished_command_is_not_marked_timed_out(tmp_path):
    result = CommandRunner().run([sys.executable, "-c", "print('ok')"], tmp_path, timeout=30)
    assert (result.code, result.timed_out) == (0, False)
    assert "ok" in result.output


def test_a_killed_process_tree_releases_the_pipe_promptly(tmp_path):
    """A grandchild holding stdout cannot keep communicate() blocked forever."""

    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], close_fds=True)\n"
        "time.sleep(60)\n"
    )
    result = CommandRunner().run([sys.executable, "-c", script], tmp_path, timeout=1.5)
    assert result.timed_out is True
    assert result.code == 124


def test_a_timeout_kills_the_process_even_when_taskkill_fails(tmp_path, monkeypatch):
    import mutator.runner as runner

    monkeypatch.setattr(runner, "_windows_kill_tree", lambda process: False)
    monkeypatch.setattr(runner, "_WINDOWS", True)
    hang = "import time; time.sleep(60)"
    result = CommandRunner().run([sys.executable, "-c", hang], tmp_path, timeout=1.5)
    assert result.timed_out is True
    assert result.code == 124


def test_an_interrupted_run_kills_the_child(tmp_path, monkeypatch):
    """Ctrl+C while communicate() waits must not leave the child running."""

    import mutator.runner as runner

    hang = "import time; time.sleep(30)"
    killed = []
    real_popen = subprocess.Popen

    class InterruptedPopen(real_popen):
        def communicate(self, timeout=None):
            killed.append(self.pid)
            raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_WINDOWS", True)
    monkeypatch.setattr(runner.subprocess, "Popen", InterruptedPopen)
    monkeypatch.setattr(runner, "_windows_kill_tree", lambda process: killed.append("tree:" + str(process.pid)))
    with pytest.raises(KeyboardInterrupt):
        CommandRunner().run([sys.executable, "-c", hang], tmp_path, 30)
    assert len(killed) == 2 and str(killed[0]) == str(killed[1]).split(":")[1]
