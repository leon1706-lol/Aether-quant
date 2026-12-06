"""retraining/train_bench.py: the training benchmark runs for real on the CPU and its GPU-only helpers are checked with a fake torch."""

from __future__ import annotations

import types

import numpy as np
import pytest

from retraining import train_bench as bench
from retraining.compute import ComputeOptions

SMALL = dict(rows=600, features=8, window=4, epochs=1, batch_size=100)


def test_the_panel_has_a_planted_signal_in_either_shape():
    x, y = bench.synthetic_panel(400, 6, seed=1)
    assert x.shape == (400, 6) and x.dtype == np.float32 and bench.spearman(x[:, 0] * 0.6 + x[:, 1] * 0.4, y) > 0.4
    windows, wy = bench.synthetic_panel(300, 6, window=5, seed=1)
    assert windows.shape == (300, 5, 6) and bench.spearman(windows[:, -1, 0], wy) > 0.2
    assert np.array_equal(bench.synthetic_panel(10, 3, seed=2)[0], bench.synthetic_panel(10, 3, seed=2)[0])


def test_spearman_is_none_without_variation_or_data():
    assert bench.spearman(np.ones(10), np.arange(10.0)) is None and bench.spearman(np.arange(2.0), np.arange(2.0)) is None
    assert bench.spearman(np.arange(10.0), np.arange(10.0)) == pytest.approx(1.0)


@pytest.mark.parametrize("model", bench.MODELS)
def test_each_network_trains_on_the_cpu_and_learns(model):
    (row,) = bench.run_train_bench([bench.BenchConfig("cpu", ComputeOptions())], model=model, **SMALL)
    assert row["device"] == "cpu" and row["rows"] == 480 and row["epochs"] == 1 and row["compile_status"] == "off"
    assert row["rows_per_s"] > 0 and row["seconds_per_epoch"] > 0 and row["peak_vram_gb"] is None and row["ic"] is not None and row["ic"] > 0.05


def test_threads_and_bf16_run_on_the_cpu_with_the_same_result_shape():
    configs = bench.standard_matrix(cuda=False, cores=2)
    assert [config.name for config in configs] == ["cpu-fp32", "cpu-fp32-cores", "cpu-bf16"] and configs[0].options.is_default()
    results = bench.run_train_bench(configs, **SMALL)
    assert [row["name"] for row in results] == ["cpu-fp32", "cpu-fp32-cores", "cpu-bf16"] and all("error" not in row for row in results)
    assert results[1]["threads"] == 2 and results[2]["precision"] == "bf16"
    assert results[0]["ic"] == pytest.approx(results[1]["ic"]), "threads change the speed, not the answer"


def test_the_gpu_matrix_adds_five_configurations():
    names = [config.name for config in bench.standard_matrix(cuda=True, cores=16)]
    assert names[3:] == ["cuda-fp32", "cuda-tf32", "cuda-bf16", "cuda-bf16-resident", "cuda-bf16-compile"]


def test_a_failing_configuration_is_a_row_and_the_others_still_run(monkeypatch):
    import torch

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)  # a machine with a GPU would train
    results = bench.run_train_bench([bench.BenchConfig("gpu", ComputeOptions(device="cuda", source="flags")), bench.BenchConfig("cpu", ComputeOptions())], **SMALL)
    assert "RuntimeError: --device cuda, but torch sees no CUDA device" in results[0]["error"] and "error" not in results[1]
    table = bench.render(results)
    assert "FAILED: RuntimeError" in table and "cpu" in table and "rows/s" in table


def test_a_compile_that_falls_back_is_named_in_the_table(monkeypatch):
    import torch

    monkeypatch.setattr(torch, "compile", lambda model, **kwargs: (_ for _ in ()).throw(RuntimeError("no Triton")))
    (row,) = bench.run_train_bench([bench.BenchConfig("c", ComputeOptions(compile="default", source="flags"))], **SMALL)
    assert row["compile_status"].startswith("fallback") and "compile: fallback" in bench.render([row])


def test_the_gpu_helpers_synchronise_and_read_the_peak_through_the_torch_they_are_given():
    calls = []
    fake = types.SimpleNamespace(cuda=types.SimpleNamespace(synchronize=lambda: calls.append("sync"), max_memory_allocated=lambda: 2_500_000_000))
    bench.synchronize(fake, "cpu")
    bench.synchronize(fake, "cuda")
    assert calls == ["sync"] and bench.peak_vram_gb(fake, "cuda") == 2.5 and bench.peak_vram_gb(fake, "cpu") is None


def test_a_model_that_does_not_exist_is_refused():
    with pytest.raises(ValueError, match="unknown model"):
        bench.run_train_bench([], model="forest")
    with pytest.raises(ValueError, match="unknown model"):
        bench.build_network("forest", 4)


def test_the_log_hears_every_epoch_with_the_warm_up_marked():
    lines: list[str] = []
    bench.run_train_bench([bench.BenchConfig("cpu", ComputeOptions())], log=lines.append, **SMALL)
    assert len(lines) == 2 and "(warm-up)" in lines[0] and "(warm-up)" not in lines[1]
    assert bench.render([{"name": "x", "device": "cuda", "precision": "bf16", "rows_per_s": 10.0, "seconds_per_epoch": 1.0, "ic": None, "compile_status": "off", "peak_vram_gb": 1.5}]).count("vram 1.5 GB") == 1
