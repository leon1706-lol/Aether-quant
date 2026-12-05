"""The walk-forward with `--window-jobs` (V6.7.3): up to N windows' trainers run at once and the run's summary equals the sequential one's."""

from __future__ import annotations

import copy
import json
import sys
import threading
import types

import pytest

import train
import train_multitask
import train_sequence
import train_world as world
from retraining.compute import ComputeOptions
from test_train_pipeline_runtime import WALK_FORWARD, built  # noqa: F401  (built is a module-scoped fixture)

ARGV = ["--walk-forward", "--include-multitask", "--include-sequence", "--step-days", "100", "--mode", "expanding", "--min-ram-gb", "0.01"]


def locked_trainers(monkeypatch, root, fail_window=None, seen=None, stub=False):
    """The trainer subprocesses as in-process `main()` calls; one at a time, because they share `sys.argv` and the module globals.
    `stub` skips the trainers' work: in one process they would share torch's and numpy's random state with the parent's baseline, which
    separate subprocesses never do, so the identity test compares what the parent owns (its windows, baselines and aggregation)."""
    for module in (train_multitask, train_sequence):
        world.repoint(monkeypatch, module, root)
    lock = threading.Lock()

    def fake_run(command, **kwargs):
        script = command[1].replace("\\", "/").rsplit("/", 1)[-1]
        if seen is not None:
            seen.append((script, command[2:], kwargs.get("env")))
        if fail_window is not None and f"window_{fail_window}" in " ".join(map(str, command)) and "multitask" in script:
            raise RuntimeError("worker died")
        if stub:
            return types.SimpleNamespace(returncode=0, stderr="", stdout="")
        module = train_multitask if "multitask" in script else train_sequence
        with lock:
            monkeypatch.setattr(sys, "argv", [script, *command[2:]])
            code = module.main()
        return types.SimpleNamespace(returncode=code, stderr="failed" if code else "", stdout="")

    monkeypatch.setattr(train.subprocess, "run", fake_run)


def walk(monkeypatch, tmp_path, built, extra=(), **trainer_options):
    root = world.build_root(tmp_path, **WALK_FORWARD)
    world.repoint(monkeypatch, train, root)
    locked_trainers(monkeypatch, root, **trainer_options)
    dataset, metadata = built
    monkeypatch.setattr(train, "build_feature_dataset", lambda config: (dataset.copy(), copy.deepcopy(metadata)))
    monkeypatch.setattr(sys, "argv", ["train", *ARGV, *extra])
    walk.last_root = root  # a run that raises returns nothing: its test reads the folder from here
    return root, train.main()


def normalised(root):
    """Every window's saved result and the run summary, with the run id (a uuid) and the volatile stamps removed."""
    versions = root / "ml" / "versions"
    folder = next(path for path in versions.iterdir() if path.name.startswith("walk-forward"))
    texts = {path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8").replace(folder.name, "RUN")
             for path in sorted(folder.rglob("*")) if path.name in ("walk_forward_summary.json", train.WALK_FORWARD_WINDOW_RESULT_FILENAME)}
    return {name: json.loads(text) for name, text in texts.items()}, folder


def scrub(value):
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items() if "time" not in key and "created" not in key and key != "run_id"}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def test_parallel_windows_give_the_sequential_summary(monkeypatch, tmp_path, built):
    root_one, code_one = walk(monkeypatch, tmp_path / "one", built, stub=True)
    root_two, code_two = walk(monkeypatch, tmp_path / "two", built, ["--window-jobs", "2"], stub=True)
    assert code_one == code_two == 0
    (results_one, _), (results_two, _) = normalised(root_one), normalised(root_two)
    assert len(results_one) >= 3 and scrub(results_one) == scrub(results_two)


def test_the_trainers_get_the_compute_flags_and_a_shared_thread_budget(monkeypatch, tmp_path, built):
    seen = []
    walk(monkeypatch, tmp_path, built, ["--window-jobs", "2", "--device", "cpu", "--precision", "bf16", "--threads", "3"], seen=seen)
    assert seen and all("--precision" in args and "bf16" in args for _, args, _ in seen)
    assert all(env["OMP_NUM_THREADS"] == "3" for _, _, env in seen)


def test_a_window_that_fails_leaves_a_marker_and_a_resume_finishes_it(monkeypatch, tmp_path, built):
    real_write = train.atomic_write_json

    def failing_write(path, payload, *args, **kwargs):
        if path.parent.name == "window_1" and path.name == train.WALK_FORWARD_WINDOW_RESULT_FILENAME:
            raise OSError("disk full")
        return real_write(path, payload, *args, **kwargs)

    monkeypatch.setattr(train, "atomic_write_json", failing_write)
    with pytest.raises(OSError, match="disk full"):
        walk(monkeypatch, tmp_path, built, ["--window-jobs", "2"], stub=True)
    root = walk.last_root
    folder = next(path for path in (root / "ml" / "versions").iterdir() if path.name.startswith("walk-forward"))
    assert (folder / "window_1" / f"window{train.WALK_FORWARD_TRAINER_FAILED_SUFFIX}").exists()
    assert (folder / "window_0" / train.WALK_FORWARD_WINDOW_RESULT_FILENAME).exists() and (folder / "window_2" / train.WALK_FORWARD_WINDOW_RESULT_FILENAME).exists()
    assert not (folder / "window_1" / train.WALK_FORWARD_WINDOW_RESULT_FILENAME).exists()

    monkeypatch.setattr(train, "atomic_write_json", real_write)
    locked_trainers(monkeypatch, root, stub=True)
    monkeypatch.setattr(sys, "argv", ["train", *ARGV, "--resume-run-id", folder.name, "--window-jobs", "2"])
    assert train.main() == 0
    assert (folder / "window_1" / train.WALK_FORWARD_WINDOW_RESULT_FILENAME).exists()


def test_a_trainer_that_dies_in_a_worker_is_marked_and_the_run_goes_on(monkeypatch, tmp_path, built):
    root, code = walk(monkeypatch, tmp_path, built, ["--window-jobs", "2"], fail_window=1)
    folder = next(path for path in (root / "ml" / "versions").iterdir() if path.name.startswith("walk-forward"))
    assert code == 0 and (folder / "window_1" / "train_multitask.failed").exists()


def test_window_jobs_needs_walk_forward_and_a_positive_count_and_enough_memory(monkeypatch, tmp_path, built):
    for argv in (["--window-jobs", "0"], ["--window-jobs", "2"]):
        monkeypatch.setattr(sys, "argv", ["train", *argv])
        with pytest.raises(SystemExit, match="--window-jobs"):
            train.main()
    monkeypatch.setattr(sys, "argv", ["train", "--walk-forward", "--window-jobs", "2", "--min-ram-gb", "100000"])
    with pytest.raises(SystemExit, match="RAM"):
        train.main()


def test_compute_options_reach_the_in_process_trainers():
    assert train.compute_argv(ComputeOptions()) == []
    assert train.compute_env(ComputeOptions(), {"A": "1"}, jobs=1) == {"A": "1"}


def test_the_memory_floors_match_the_profiles():
    from evaluation.research_cycle import MIN_RAM_GB
    from retraining.slicing import PROFILES

    assert {name: profile.min_total_gb for name, profile in PROFILES.items()} == MIN_RAM_GB
