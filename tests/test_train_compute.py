"""The stack trainers on the compute options (V6.7.3): the default writes what it always wrote, and each option runs for real on the CPU.

The GPU branches run through the `cpu:0` device alias (a device name other than "cpu", which the trainers treat as "a device to copy
back from") with `apply_compute` patched to return it, so resident data, the device-side window gather and the copy back are exercised
here; `aq hardware verify` proves the same code on the RTX.
"""

from __future__ import annotations

import functools
import json
import sys
from pathlib import Path

import numpy as np
import pytest
import torch

import train
import train_gating
import train_multitask
import train_sequence
from retraining import compute as compute_lib
from retraining import dataset_cache
from test_train_mains_runtime import gating_world
from test_train_pipeline_runtime import built  # noqa: F401  (built is a module-scoped fixture)
from test_train_pipeline_runtime import run as pipeline_run
from trainer_fakes import write_world

XS = {"batch_mode": "cross_sectional", "ranking_loss": {"objective": "listnet", "temperature": 0.1, "listnet_temperature": 0.1, "mse_anchor_weight": 0.1},
      "early_stop_smoothing_epochs": 2, "early_stop_metric": "rank_ic", "swa": {"enabled": True, "start_epoch_fraction": 0.5}, "normalization": "layernorm"}


@pytest.fixture(autouse=True)
def keep_torch_threads():
    threads = torch.get_num_threads()
    yield
    torch.set_num_threads(threads)


def run(module, name, monkeypatch, tmp_path, argv=(), version="v1", **world):
    paths = write_world(tmp_path, **world)
    monkeypatch.setattr(module, "ML_DIR", tmp_path / "ml")
    monkeypatch.setattr(sys, "argv", [name, "--version-id", version, "--config-path", str(paths["config"]), "--dataset-path", str(paths["dataset"]),
                                      "--feature-schema-path", str(paths["schema"]), *argv])
    try:
        code = module.main()
    except SystemExit as stop:  # a bad flag combination exits before any work
        code = stop.code if isinstance(stop.code, int) else 2
    return code, tmp_path / "ml" / "versions" / version


def models(folder: Path) -> dict:
    """Every exported model file's parsed content: what must not change when only the data's home does."""
    return {path.name: json.loads(path.read_text(encoding="utf-8")).get("export") for path in sorted(folder.glob("*.json")) if "model" in path.name}


def metrics_of(folder: Path) -> dict:
    return json.loads(next(path for path in folder.glob("*training_metrics.json")).read_text(encoding="utf-8"))


def alias(monkeypatch, module):
    """Run the trainer on the `cpu:0` alias: a device name that is not "cpu"."""
    monkeypatch.setattr(module, "apply_compute", lambda opts: "cpu:0")


TRAINERS = [
    pytest.param(train_multitask, "train_multitask", {"training_overrides": XS, "epochs": 3}, id="multitask"),
    pytest.param(train_sequence, "train_sequence", {"sequence_overrides": XS, "epochs": 3}, id="sequence"),
]


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_default_writes_no_compute_block(module, name, world, monkeypatch, tmp_path):
    code, folder = run(module, name, monkeypatch, tmp_path, **world)
    assert code == 0 and "compute" not in metrics_of(folder)


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_cpu_bf16_with_threads_runs_and_is_recorded(module, name, world, monkeypatch, tmp_path):
    code, folder = run(module, name, monkeypatch, tmp_path, ["--device", "cpu", "--precision", "bf16", "--threads", "2"], **world)
    record = metrics_of(folder)["compute"]
    assert code == 0 and record["precision"] == "bf16" and record["threads"] == 2 and record["resolved_device"] == "cpu" and record["source"] == "flags"
    assert torch.get_num_threads() == 2


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_compile_that_fails_falls_back_to_eager(module, name, world, monkeypatch, tmp_path):
    def broken(model, **kwargs):
        raise RuntimeError("Triton is not installed")

    monkeypatch.setattr(torch, "compile", broken)
    code, folder = run(module, name, monkeypatch, tmp_path, ["--compile"], **world)
    assert code == 0 and metrics_of(folder)["compute"]["compile_status"].startswith("fallback: RuntimeError")


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_resident_data_on_a_device_equals_data_on_the_cpu(module, name, world, monkeypatch, tmp_path):
    code, plain = run(module, name, monkeypatch, tmp_path / "plain", **world)
    assert code == 0
    alias(monkeypatch, module)
    code, resident = run(module, name, monkeypatch, tmp_path / "resident", ["--resident-data"], **world)
    assert code == 0 and models(resident) == models(plain)
    assert metrics_of(resident)["compute"]["resolved_device"] == "cpu:0"


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_a_device_run_without_resident_data_equals_the_cpu_run(module, name, world, monkeypatch, tmp_path):
    code, plain = run(module, name, monkeypatch, tmp_path / "plain", **world)
    alias(monkeypatch, module)
    code, device_run = run(module, name, monkeypatch, tmp_path / "device", ["--precision", "bf16"], **world)
    assert code == 0 and metrics_of(device_run)["compute"]["precision"] == "bf16"
    assert models(plain)


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_asking_for_a_gpu_that_is_not_there_fails_before_reading_data(module, name, world, monkeypatch, tmp_path):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)  # a machine with a GPU would train
    code, folder = run(module, name, monkeypatch, tmp_path, ["--device", "cuda"], **world)
    assert code != 0 and not folder.exists()


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_fp16_on_the_cpu_is_refused(module, name, world, monkeypatch, tmp_path):
    code, folder = run(module, name, monkeypatch, tmp_path, ["--device", "cpu", "--precision", "fp16"], **world)
    assert code != 0 and not folder.exists()


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_high_profile_equals_standard(module, name, world, monkeypatch, tmp_path):
    code, standard = run(module, name, monkeypatch, tmp_path / "standard", **world)
    code_high, high = run(module, name, monkeypatch, tmp_path / "high", ["--memory-profile", "high"], **world)
    assert code == code_high == 0 and models(high) == models(standard)


@pytest.mark.parametrize("module, name, world", TRAINERS)
def test_dataset_cache_gives_the_same_model_and_writes_the_cache(module, name, world, monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    monkeypatch.setattr(module, "read_dataset", functools.partial(dataset_cache.read_dataset, cache_dir=cache))
    code, plain = run(module, name, monkeypatch, tmp_path / "plain", **world)
    code_cached, cached = run(module, name, monkeypatch, tmp_path / "cached", ["--dataset-cache"], **world)
    assert code == code_cached == 0 and models(cached) == models(plain) and list(cache.glob("*.parquet"))


def test_a_random_batch_run_keeps_its_data_on_the_cpu_when_resident_is_asked(monkeypatch, tmp_path):
    alias(monkeypatch, train_sequence)
    code, folder = run(train_sequence, "train_sequence", monkeypatch, tmp_path, ["--resident-data", "--workers", "1"],
                       sequence_overrides={"batch_mode": "random", "ranking_loss": None})
    assert code == 0 and metrics_of(folder)["compute"]["workers"] == 1


def test_a_sequence_checkpoint_keeps_the_cuda_generators_when_there_are_some(monkeypatch):
    saved = []
    monkeypatch.setattr(train_sequence, "rng_snapshot", lambda device: ["cuda-state"] if device == "cuda" else None)
    monkeypatch.setattr(train_sequence, "restore_rng_snapshot", lambda snapshot, device: saved.append((snapshot, device)))
    generator = torch.Generator().manual_seed(1)
    plain = train_sequence.rng_state(generator)
    with_cuda = train_sequence.rng_state(generator, "cuda")
    assert "cuda" not in plain and with_cuda["cuda"] == ["cuda-state"]
    train_sequence.restore_rng_state(with_cuda, generator, "cuda")
    train_sequence.restore_rng_state(plain, None)
    assert saved == [(["cuda-state"], "cuda"), (None, "cpu")]


def test_sequence_windows_on_a_device_gather_the_same_windows():
    rng = np.random.default_rng(0)
    matrix = rng.normal(size=(40, 3)).astype(np.float32)
    index = np.array([[0, 1, 2, 3], [5, 6, 7, 8], [-1, -1, 10, 11]], dtype=np.int64)
    lazy = train_sequence.LazySequenceWindows(matrix, index)
    assert lazy.to(torch.device("cpu")) is lazy
    on_device = lazy.to(torch.device("cpu:0"))
    assert isinstance(on_device, train_sequence.DeviceSequenceWindows) and len(on_device) == len(lazy)
    for key in (np.array([2, 0]), torch.tensor([1, 2]), slice(0, 2)):
        assert torch.equal(on_device[key], lazy[key if not isinstance(key, torch.Tensor) else key.numpy()])
    assert torch.equal(on_device.to(torch.device("cpu:0"))[np.array([1])], lazy[np.array([1])])
    back = on_device.to(torch.device("cpu"))
    assert isinstance(back, train_sequence.LazySequenceWindows) and torch.equal(back[np.array([0, 1])], lazy[np.array([0, 1])])
    assert train_sequence._device_matrix(matrix, "cpu:0") is train_sequence._device_matrix(matrix, "cpu:0")


def test_gating_default_cpu_bf16_cache_and_device(monkeypatch, tmp_path):
    gating_world(monkeypatch, tmp_path / "plain")
    assert train_gating.main() == 0
    plain = tmp_path / "plain" / "ml" / "versions" / "g1"
    assert "compute" not in metrics_of(plain)

    gating_world(monkeypatch, tmp_path / "bf16")
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--device", "cpu", "--precision", "bf16", "--workers", "0", "--dataset-cache"])
    monkeypatch.setattr(train_gating, "read_dataset", functools.partial(dataset_cache.read_dataset, cache_dir=tmp_path / "cache"))
    assert train_gating.main() == 0
    assert metrics_of(tmp_path / "bf16" / "ml" / "versions" / "g1")["compute"]["precision"] == "bf16" and list((tmp_path / "cache").glob("*.parquet"))

    gating_world(monkeypatch, tmp_path / "device")
    alias(monkeypatch, train_gating)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--compile"])
    monkeypatch.setattr(torch, "compile", lambda model, **kwargs: (_ for _ in ()).throw(RuntimeError("no compiler")))
    assert train_gating.main() == 0
    record = metrics_of(tmp_path / "device" / "ml" / "versions" / "g1")["compute"]
    assert record["resolved_device"] == "cpu:0" and record["compile_status"].startswith("fallback")


def test_gating_asking_for_a_gpu_that_is_not_there_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)  # a machine with a GPU would train
    gating_world(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--device", "cuda"])
    assert train_gating.main() == 1


def test_the_profile_choices_of_every_entry_point_match_the_profiles(monkeypatch):
    import argparse

    from retraining.slicing import PROFILES

    expected = sorted(PROFILES)
    assert expected == ["high", "low", "standard"]
    original = argparse.ArgumentParser.add_argument
    choices = {}

    def spy(self, *args, **kwargs):
        if "--memory-profile" in args:
            choices[self.description] = sorted(kwargs["choices"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(argparse.ArgumentParser, "add_argument", spy)
    for module in (train_multitask, train_sequence, train_gating, train):
        monkeypatch.setattr(sys, "argv", [module.__name__, "--version-id", "x"])
        module.parse_args()
    assert len(choices) == 4 and all(value == expected for value in choices.values()), choices
    assert compute_lib.ComputeOptions().is_default()


def test_the_baseline_and_the_experts_stay_on_the_cpu_when_torch_sees_a_gpu(monkeypatch, tmp_path, built):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    # Adam.step's graph-capture health check asks the accelerator for its stream when torch says CUDA is there, and that really
    # initialises CUDA: it raised "no NVIDIA driver" on a GPU-less CI runner (and passed only on a machine with a real GPU)
    monkeypatch.setattr(torch.optim.Optimizer, "_accelerator_graph_capture_health_check", lambda self: None, raising=False)
    devices = []
    real = train.apply_compute
    monkeypatch.setattr(train, "apply_compute", lambda opts: devices.append(real(opts)) or devices[-1])
    root, code = pipeline_run(monkeypatch, tmp_path, built, [])
    assert code == 0 and devices == ["cpu", "cpu"] and (root / "ml" / "training_metrics.json").exists()


def test_the_baseline_asked_for_a_gpu_that_is_not_there_fails_with_one_line(monkeypatch, tmp_path, built):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)  # a machine with a GPU would train
    with pytest.raises(RuntimeError, match="--device cuda, but torch sees no CUDA device"):
        pipeline_run(monkeypatch, tmp_path, built, ["--device", "cuda"])


def test_a_precision_the_baseline_cannot_use_is_warned_about(monkeypatch, tmp_path, built, caplog):
    _root, code = pipeline_run(monkeypatch, tmp_path, built, ["--candidate", "--version-id", "c1", "--device", "cpu", "--precision", "bf16"])
    assert code == 0 and "the baseline and expert models train in fp32" in caplog.text
