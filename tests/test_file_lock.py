"""retraining/file_lock.py: a cross-process lock, on both backends, and the trial ledger's appends under it."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path

import pytest

from retraining import file_lock


class FakeBackend:
    """An OS locking module that refuses the first `busy` attempts."""

    LK_NBLCK, LK_UNLCK, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8, 16

    def __init__(self, busy: int = 0):
        self.busy, self.calls = busy, []

    def locking(self, fd, mode, size):
        self.calls.append(("locking", mode, size))
        if mode == self.LK_NBLCK and self.busy > 0:
            self.busy -= 1
            raise OSError("held")

    def flock(self, fd, mode):
        self.calls.append(("flock", mode))
        if mode & self.LOCK_NB and self.busy > 0:
            self.busy -= 1
            raise OSError("held")


def test_lock_path_is_stable_and_in_the_temp_folder(tmp_path):
    first = file_lock.lock_path("a")
    assert first == file_lock.lock_path("a") and first != file_lock.lock_path("b")
    assert first.suffix == ".lock" and first.parent.name == "aq-locks"


@pytest.mark.parametrize("platform, first_call", [("win32", "locking"), ("linux", "flock")])
def test_both_backends_lock_then_unlock(platform, first_call):
    backend = FakeBackend()
    with file_lock.exclusive_lock("backend-" + platform, platform=platform, module=backend):
        assert backend.calls and backend.calls[0][0] == first_call
    assert len(backend.calls) == 2 and backend.calls[-1][0] == first_call


def test_waits_for_a_busy_lock_then_gets_it():
    backend = FakeBackend(busy=3)
    with file_lock.exclusive_lock("busy", poll=0.001, platform="linux", module=backend):
        pass
    assert backend.busy == 0 and len(backend.calls) == 5  # 3 refused + the grant + the release


def test_times_out_when_the_lock_is_never_released():
    with pytest.raises(TimeoutError, match="still held"), file_lock.exclusive_lock("never", timeout=0.01, poll=0.001, platform="linux", module=FakeBackend(busy=10**6)):
        pass  # pragma: no cover - never reached; the lock is never granted


def test_releases_when_the_body_raises():
    backend = FakeBackend()
    with pytest.raises(RuntimeError), file_lock.exclusive_lock("raises", platform="linux", module=backend):
        raise RuntimeError("boom")
    assert backend.calls[-1][1] == FakeBackend.LOCK_UN


def test_the_real_os_lock_is_exclusive_within_a_process():
    with file_lock.exclusive_lock("real"), pytest.raises(TimeoutError), file_lock.exclusive_lock("real", timeout=0.05, poll=0.01):
        pass  # pragma: no cover - never reached


def _append(args):
    path, worker = args
    from evaluation.trial_ledger import append_trial

    for i in range(25):
        append_trial(path, trial_id=f"w{worker}-{i}", track="t", window="w", role="candidate", annualised_sharpe=0.1, n_obs=10, detail={"pad": "x" * 200})


def test_four_processes_append_a_hundred_intact_lines(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        pool.map(_append, [(str(ledger), worker) for worker in range(4)])
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100 and len({json.loads(line)["trial_id"] for line in lines}) == 100


def test_the_backend_table_names_windows_and_defaults_to_posix():
    assert file_lock.BACKENDS["win32"][0] == "msvcrt" and file_lock.DEFAULT_BACKEND[0] == "fcntl"
    assert isinstance(file_lock.lock_path("x"), Path)
