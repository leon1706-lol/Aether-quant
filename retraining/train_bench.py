"""A training benchmark on synthetic data (V6.7.3): how fast the production networks train under each compute option, and whether they still learn.

`run_train_bench` trains the multitask MLP or the sequence TCN for a few epochs on an in-memory panel with a planted signal (no `ml/`, no
dataset), once per configuration, after one untimed warm-up epoch. It reports rows per second, seconds per epoch, the out-of-sample rank IC
(a configuration that trains fast and learns nothing is a bug, so the IC is part of every row) and, on a GPU, the peak VRAM. `aq bench
train` prints it, `aq hardware verify` uses the same function for its CPU/GPU agreement check.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from retraining.compute import Amp, ComputeOptions, apply_compute, maybe_compile, place, to_cpu

MODELS = ("multitask", "sequence")
HEAD = "rank_20d"


@dataclass(frozen=True)
class BenchConfig:
    """One benchmark row: its name and the compute options it trains with."""

    name: str
    options: ComputeOptions


def synthetic_panel(rows: int, features: int, *, window: int = 1, seed: int = 7) -> tuple[np.ndarray, np.ndarray]:
    """(x, y): `x` is (rows, features), or (rows, window, features) when `window` > 1; `y` a noisy linear function of the first two features
    (of the last time step for windows), so a network that trains has something to find."""
    rng = np.random.default_rng(seed)
    shape = (rows, features) if window <= 1 else (rows, window, features)
    x = rng.normal(size=shape).astype(np.float32)
    last = x if window <= 1 else x[:, -1, :]
    y = (0.6 * last[:, 0] + 0.4 * last[:, 1] + rng.normal(0.0, 1.0, rows)).astype(np.float32)
    return x, y


def build_network(model: str, features: int):
    """A production network of the stack, small enough for a benchmark: the multitask MLP or the sequence TCN."""
    from lab.architectures import AetherNetMultiTaskHorizons, AetherNetSequenceMultiTaskHorizons

    if model == "multitask":
        return AetherNetMultiTaskHorizons(input_dim=features, hidden_layers=[256, 128], dropout=0.1, normalization="layernorm")
    if model == "sequence":
        return AetherNetSequenceMultiTaskHorizons(input_dim=features, channels=[64, 64], kernel_size=3, dropout=0.1, normalization="layernorm")
    raise ValueError(f"unknown model {model!r}; expected one of {', '.join(MODELS)}")


def spearman(a: np.ndarray, b: np.ndarray) -> float | None:
    """Rank correlation of two arrays, None when either is constant or too short."""
    if len(a) < 3 or float(np.std(a)) == 0.0 or float(np.std(b)) == 0.0:
        return None
    ranks_a = np.argsort(np.argsort(a)).astype(np.float64)
    ranks_b = np.argsort(np.argsort(b)).astype(np.float64)
    return float(np.corrcoef(ranks_a, ranks_b)[0, 1])


def synchronize(torch: Any, device: str) -> None:
    """Waits for the GPU's queued work, so a timing includes it. A no-op on the CPU."""
    if device == "cuda":
        torch.cuda.synchronize()


def peak_vram_gb(torch: Any, device: str) -> float | None:
    """The run's peak allocated VRAM in GB, or None on the CPU."""
    if device != "cuda":
        return None
    return round(torch.cuda.max_memory_allocated() / 1e9, 3)


def standard_matrix(*, cuda: bool, cores: int) -> list[BenchConfig]:
    """The configurations `aq bench train --matrix` runs: the default CPU, the CPU on every physical core, CPU bf16, and with a GPU its
    fp32, tf32, bf16, bf16 with resident data, and bf16 compiled."""
    def flags(**changes: Any) -> ComputeOptions:
        return ComputeOptions(source="flags", **changes)

    configs = [BenchConfig("cpu-fp32", ComputeOptions()), BenchConfig("cpu-fp32-cores", flags(threads=cores)), BenchConfig("cpu-bf16", flags(threads=cores, precision="bf16"))]
    if cuda:
        configs += [
            BenchConfig("cuda-fp32", flags(device="cuda")), BenchConfig("cuda-tf32", flags(device="cuda", precision="tf32")),
            BenchConfig("cuda-bf16", flags(device="cuda", precision="bf16")),
            BenchConfig("cuda-bf16-resident", flags(device="cuda", precision="bf16", resident=True, cudnn_benchmark=True)),
            BenchConfig("cuda-bf16-compile", flags(device="cuda", precision="bf16", resident=True, compile="default")),
        ]
    return configs


def run_one(config: BenchConfig, *, model: str, rows: int, features: int, window: int, epochs: int, seed: int, batch_size: int = 512,
            torch_module: Any = None, log: Callable[[str], None] = lambda line: None) -> dict[str, Any]:
    """Trains one configuration and measures it. The first epoch is a warm-up (CUDA context, cuDNN autotune, compile) and is not timed."""
    import torch as real_torch

    from lab.training_utils import optimizer_step

    torch = torch_module or real_torch
    opts = config.options
    device = apply_compute(opts, torch)
    torch.manual_seed(seed)
    network = build_network(model, features).to(device)
    optimizer = torch.optim.AdamW(network.parameters(), lr=1e-3)
    amp = Amp(opts, device, optimizer, torch)
    x, y = synthetic_panel(rows, features, window=window if model == "sequence" else 1, seed=seed)
    split = int(rows * 0.8)
    train_x, train_y = place(torch.from_numpy(x[:split]), opts, device), place(torch.from_numpy(y[:split]), opts, device)
    forward_module, compile_status = maybe_compile(network, opts, sample_inputs=(train_x[:8].to(device),) if opts.compile != "off" else (), torch_module=torch)
    generator = np.random.default_rng(seed)
    seconds: list[float] = []
    loss = None
    for epoch in range(epochs + 1):
        network.train()
        order = generator.permutation(split)
        started = time.perf_counter()
        for start in range(0, split, batch_size):
            index = torch.from_numpy(order[start:start + batch_size])
            batch_x, batch_y = train_x[index].to(device), train_y[index].to(device)

            def batch_loss(batch_x=batch_x, batch_y=batch_y):
                prediction = amp.forward(forward_module, batch_x)[HEAD].reshape(-1)
                return torch.nn.functional.mse_loss(prediction, batch_y)

            loss = optimizer_step(optimizer, batch_loss, amp)
        synchronize(torch, device)
        elapsed = time.perf_counter() - started
        log(f"{config.name}: epoch {epoch}{' (warm-up)' if epoch == 0 else ''} {elapsed:.2f}s")
        if epoch > 0:
            seconds.append(elapsed)
    vram = peak_vram_gb(torch, device)
    network, held_x = to_cpu(network, torch.from_numpy(x[split:]))
    network.eval()
    with torch.no_grad():
        predicted = network(held_x)[HEAD].reshape(-1).float().numpy()
    per_epoch = float(np.mean(seconds)) if seconds else None
    return {
        "name": config.name, "model": model, "device": device, "precision": opts.precision, "threads": opts.threads, "resident": opts.resident, "compile_status": compile_status,
        "rows": split, "epochs": epochs, "seconds_per_epoch": None if per_epoch is None else round(per_epoch, 4),
        "rows_per_s": None if not per_epoch else round(split / per_epoch, 1), "ic": spearman(predicted, y[split:]), "final_loss": None if loss is None else float(loss),
        "peak_vram_gb": vram,
    }


def run_train_bench(configs: Sequence[BenchConfig], *, model: str = "multitask", rows: int = 20_000, features: int = 66, window: int = 30, epochs: int = 2, seed: int = 7,
                    batch_size: int = 512, torch_module: Any = None, log: Callable[[str], None] = lambda line: None) -> list[dict[str, Any]]:
    """`run_one` for each configuration. A configuration that fails (an unavailable GPU, an unsupported combination) becomes a row with its
    error instead of stopping the others."""
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}; expected one of {', '.join(MODELS)}")
    results = []
    for config in configs:
        try:
            results.append(run_one(config, model=model, rows=rows, features=features, window=window, epochs=epochs, seed=seed, batch_size=batch_size, torch_module=torch_module, log=log))
        except Exception as error:  # one broken configuration must not hide the others' numbers
            results.append({"name": config.name, "model": model, "error": f"{type(error).__name__}: {str(error)[:200]}"})
    return results


def render(results: Sequence[Mapping[str, Any]]) -> str:
    """A table of the benchmark: one line per configuration."""
    lines = [f"{'config':<22}{'device':<7}{'prec':<6}{'rows/s':>10}{'s/epoch':>9}{'IC':>8}  notes"]
    for row in results:
        if "error" in row:
            lines.append(f"{row['name']:<22}FAILED: {row['error']}")
            continue
        ic = "-" if row["ic"] is None else f"{row['ic']:+.3f}"
        notes = [f"vram {row['peak_vram_gb']} GB"] if row["peak_vram_gb"] is not None else []
        if row["compile_status"] != "off":
            notes.append(f"compile: {row['compile_status']}")
        lines.append(f"{row['name']:<22}{row['device']:<7}{row['precision']:<6}{row['rows_per_s'] or 0:>10.0f}{row['seconds_per_epoch'] or 0:>9.2f}{ic:>8}  {'; '.join(notes)}")
    return "\n".join(lines)
