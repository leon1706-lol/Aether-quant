"""retraining/run_queue.py (V6.7.2): a queue of long runs works one run at a time to its end, retries a failure, survives a stop, and
refuses a second runner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types

import pytest

from retraining import run_queue as rq


def _fake_runner(codes):
    """A subprocess.run stand-in that answers each call with the next exit code and records the commands."""
    calls = []

    def run(command, **kwargs):
        calls.append(list(command))
        kwargs["stdout"].write(f"ran {command}\n")
        return types.SimpleNamespace(returncode=codes.pop(0))

    return run, calls


def test_runs_are_added_in_order_and_read_from_a_file(tmp_path):
    folder = tmp_path / "q"
    assert rq.load(folder)["runs"] == []
    added = rq.add(folder, [["aq", "train"], ["aq", "lab", "train", "m1", "--seeds", "1"]], labels=["first", None])
    assert [run["id"] for run in added] == ["r001", "r002"] and added[0]["label"] == "first" and added[1]["label"] == "aq lab train m1"
    with pytest.raises(ValueError, match="needs a command"):
        rq.add(folder, [[]])
    commands = tmp_path / "runs.txt"
    commands.write_text("# the night's runs\n\naq train --walk-forward\npython -c \"print('a b')\"\n", encoding="utf-8")
    assert rq.read_commands(commands) == [["aq", "train", "--walk-forward"], ["python", "-c", "print('a b')"]]
    assert not (folder / "queue.json.tmp").exists() and json.loads((folder / "queue.json").read_text(encoding="utf-8"))["runs"][1]["status"] == "waiting"


def test_a_file_of_commands_keeps_windows_paths_and_splits_posix_escapes_elsewhere(tmp_path, monkeypatch):
    commands = tmp_path / "runs.txt"
    commands.write_text('cmd /c ml\\tools\\a.cmd "two words"  # kept\n', encoding="utf-8")
    monkeypatch.setattr(rq.sys, "platform", "win32")
    assert rq.read_commands(commands) == [["cmd", "/c", "ml\\tools\\a.cmd", "two words", "#", "kept"]]
    monkeypatch.setattr(rq.sys, "platform", "linux")
    commands.write_text("ls a\\ b\n", encoding="utf-8")
    assert rq.read_commands(commands) == [["ls", "a b"]]


def test_the_queue_runs_to_its_end_retries_once_and_goes_on_after_a_failure(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["a"], ["b"], ["c"]])
    runner, calls = _fake_runner([0, 2, 2, 1, 0])
    lines = []
    result = rq.run_queue(folder, runner=runner, log=lines.append, cwd=tmp_path)
    assert calls == [["a"], ["b"], ["b"], ["c"], ["c"]], "b fails twice and is recorded, c fails once and passes on its retry"
    assert result["counts"] == {"waiting": 0, "running": 0, "done": 2, "failed": 1} and result["finished"]
    assert [run["status"] for run in result["runs"]] == ["done", "failed", "done"] and result["runs"][1]["attempts"] == 2
    assert "ran ['b']" in (folder / "r002.log").read_text(encoding="utf-8") and json.loads((folder / "queue.done").read_text())["failed"] == 1
    assert not (folder / "runner.json").exists() and any("the queue goes on" in line for line in lines)
    assert rq.retry(rq.load(folder)) == ["r002"]
    queue = rq.load(folder)
    assert rq.retry(queue, "r001") == [] and rq.retry(queue, "r002") == ["r002"] and queue["runs"][1]["status"] == "waiting"


def test_no_retries_and_a_command_that_cannot_start(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["missing"]])

    def cannot_start(command, **kwargs):
        raise FileNotFoundError("missing")

    result = rq.run_queue(folder, runner=cannot_start, retries=0, log=lambda line: None)
    assert result["runs"][0]["exit"] == 127 and result["runs"][0]["status"] == "failed"
    assert "could not start" in (folder / "r001.log").read_text(encoding="utf-8")


def test_a_stopped_queue_reruns_the_run_it_was_in_and_skips_the_done_ones(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["a"], ["b"]])
    queue = rq.load(folder)
    queue["runs"][0]["status"], queue["runs"][1]["status"], queue["runs"][1]["attempts"] = "done", "running", 1
    rq.save(folder, queue)
    (folder / "runner.json").write_text(json.dumps({"pid": 999999999}), encoding="utf-8")
    runner, calls = _fake_runner([0])
    lines = []
    result = rq.run_queue(folder, runner=runner, log=lines.append, alive=lambda pid: False)
    assert calls == [["b"]] and result["counts"]["done"] == 2 and result["runs"][1]["attempts"] == 2
    assert any("was running when the queue stopped" in line for line in lines)


def test_a_second_runner_is_refused_and_the_runner_pid_is_read(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["a"]])
    assert rq.runner_pid(folder) is None
    (folder / "runner.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert rq.runner_pid(folder) == os.getpid()
    with pytest.raises(FileExistsError, match="another runner"):
        rq.run_queue(folder, runner=lambda *a, **k: None, alive=lambda pid: True)
    assert rq.pid_alive(None) is False and rq.pid_alive(os.getpid()) is True


def test_pid_alive_reads_each_platform(monkeypatch):
    class ULong:
        value = 0

    def kernel(handle, code):
        def exit_code(_handle, ref):
            ref.value = code
            return 1

        return types.SimpleNamespace(OpenProcess=lambda *a: handle, GetExitCodeProcess=exit_code, CloseHandle=lambda h: 1)

    monkeypatch.setattr(rq.sys, "platform", "win32")
    for handle, code, expected in ((0, 0, False), (7, 259, True), (7, 0, False)):
        monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=kernel(handle, code)), c_ulong=ULong, byref=lambda x: x))
        assert rq.pid_alive(5) is expected, (handle, code)
    monkeypatch.setattr(rq.sys, "platform", "linux")
    monkeypatch.setattr(rq.os, "kill", lambda pid, signal: None)
    assert rq.pid_alive(5) is True
    monkeypatch.setattr(rq.os, "kill", lambda pid, signal: (_ for _ in ()).throw(OSError("gone")))
    assert rq.pid_alive(5) is False


def test_the_summary_says_when_a_queue_is_finished(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["a"]])
    data = rq.summary(rq.load(folder))
    assert data["counts"]["waiting"] == 1 and not data["finished"] and data["runs"][0]["id"] == "r001"


def test_a_detached_runner_gets_its_own_process_group(tmp_path, monkeypatch):
    seen = {}

    def popen(command, **kwargs):
        seen.update(command=command, **kwargs)
        return types.SimpleNamespace(pid=4321)

    assert rq.start_detached(tmp_path / "q", retries=2, cwd=tmp_path, python="py", popen=popen) == 4321
    assert seen["command"] == ["py", "-m", "retraining.run_queue", "run", str(tmp_path / "q"), "--retries", "2"] and seen["stdin"] == subprocess.DEVNULL
    assert ("creationflags" in seen) == (sys.platform == "win32") and ("start_new_session" in seen) == (sys.platform != "win32")
    other = "linux" if sys.platform == "win32" else "win32"
    monkeypatch.setattr(rq.sys, "platform", other)
    seen.clear()
    rq.start_detached(tmp_path / "q", popen=popen)
    assert ("creationflags" in seen) == (other == "win32")


def test_the_module_entry_point(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "q"
    rq.add(folder, [[sys.executable, "-c", "print('ok')"]])
    assert rq.main(["run", str(folder), "--retries", "0"]) == 0 and rq.load(folder)["runs"][0]["status"] == "done"
    rq.add(folder, [[sys.executable, "-c", "import sys; sys.exit(4)"]])
    assert rq.main(["run", str(folder), "--retries", "0"]) == 1
    (folder / "runner.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert rq.main(["run", str(folder)]) == 1 and "another runner" in capsys.readouterr().err
    (folder / "runner.json").unlink()
    rq.add(folder, [[sys.executable, "-c", "print('as a module')"]])
    done = subprocess.run([sys.executable, "-m", "retraining.run_queue", "run", str(folder), "--retries", "0"], cwd=str(rq.Path(rq.__file__).parents[1]),
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1 and "1 failed" in done.stdout, "the earlier failed run stays failed; the new one is done"
    assert rq.load(folder)["runs"][-1]["status"] == "done"


def test_a_run_added_or_retried_while_another_runs_is_kept(tmp_path):
    folder = tmp_path / "q"
    rq.add(folder, [["first"]])

    def runner(command, **kwargs):
        if command == ["first"]:
            rq.add(folder, [["added later"]])
        return types.SimpleNamespace(returncode=0)

    result = rq.run_queue(folder, runner=runner, log=lambda line: None)
    assert [run["status"] for run in result["runs"]] == ["done", "done"] and result["runs"][1]["label"] == "added later"

