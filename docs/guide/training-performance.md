# Training performance

Every speed-up here is an opt-in flag. With none of them, training runs as it always did: on the CPU, in float32, with the same files out. A run that uses any of them writes a `compute` record into its metrics, so an installed model says how it was trained.

## The flags

They are the same on `aq train`, `aq cycle retrain`, `aq lab train|sweep|ablate|seeds` and `aq bench train`.

| Flag | What it does | When it helps |
|---|---|---|
| `--device {cpu,cuda,auto}` | Trains on the GPU. `cuda` stops with one line if torch sees no GPU; `auto` falls back to the CPU. The model returns to the CPU before it is saved. | Any network of the stack |
| `--precision {fp32,tf32,bf16,fp16}` | Mixed precision of the forward pass only: losses, validation, early stopping and SWA evaluation stay in float32. | `bf16` on a GPU; `fp16` also needs a gradient scaler and cannot be combined with SAM |
| `--resident-data` | Keeps the training tensors on the device. The shipped cross-sectional batches index rows without a DataLoader, so this is the largest GPU gain. | A GPU with room for the dataset |
| `--threads N`, `--interop-threads N` | CPU threads for torch. | CPU training on many cores |
| `--workers N`, `--pin-memory` | DataLoader workers and pinned memory. Only random batch mode uses a DataLoader. | `batch_mode: random` |
| `--compile [MODE]` | torch.compile. Best effort: where it cannot compile (Windows without Triton) the run says so, trains eagerly and records the fallback. | Long GPU runs on Linux |
| `--cudnn-benchmark` | cuDNN autotuning. | The sequence trainer's convolutions |
| `--deterministic` | Deterministic kernels. It costs speed and does not make a GPU run equal a CPU run. | Debugging |
| `--dataset-cache` | Reads the dataset through a parquet cache in `ml/cache/datasets/`, rebuilt when the CSV changes. | Repeated runs on one big CSV |
| `--memory-profile high` | Whole-file reads, lazy windows in one resident matrix, a cache; needs 16 GB of RAM. | A workstation |
| `--window-jobs N` (`aq train --walk-forward`), `--jobs N` (`aq cycle retrain`, `aq lab sweep|ablate`) | Runs N walk-forward windows, sweep points or ablations at once. The result equals a sequential run's. | Many cores, enough RAM for N runs |

`aq test --workers N` runs the test suite on N processes. `aq doctor` prints a safe N: one per core and about 1.5 GB of RAM each, because every worker imports torch.

## Precedence

1. Any compute flag on the command: the options are the defaults plus exactly those flags.
2. Otherwise the profile `~/.aq/compute.json`, which `aq hardware profile --set workstation` writes (cuda, bf16, resident data, cuDNN benchmark, the dataset cache) and `--clear` removes.
3. Otherwise the defaults: CPU, float32.

A parent run hands its complete option set to every trainer it starts, so a child never reads the profile differently. A resumed run keeps the options it recorded unless the resume command gives flags.

## Proving a machine

```bash
aq hardware show                      # CPU, RAM, GPU, torch's CUDA build, Docker, the profile, a hint per gap
aq hardware verify                    # CUDA, arch list, matmul, bf16 step, a training run per device, compile, GPU-to-CPU checkpoint
aq hardware verify --cpu-only --quick # the same without a GPU: proves the plumbing anywhere
aq bench train --matrix --save        # rows per second and the IC reached, per configuration
```

A fast configuration that learns nothing is a bug, so the benchmark prints the IC next to every speed, and `verify` fails if a GPU run's IC differs from the CPU run's by more than 0.05.

From Python, the same options and benchmark, on any machine:

```python
from aether_quant.training import BenchConfig, ComputeOptions, compute_argv, run_train_bench

options = ComputeOptions(device="cpu", precision="bf16", threads=2, source="flags")
print(compute_argv(options))  # the flags a parent hands to its trainer subprocesses
rows = run_train_bench([BenchConfig("bf16", options)], rows=600, features=8, epochs=1)
assert rows[0]["rows_per_s"] > 0 and rows[0]["device"] == "cpu"
```

## What stays on the CPU

`train_cross_sectional.py`, `train_topology.py` and `train_strategy_selector.py` are scikit-learn or tiny models and take no device flag. The baseline and the regime experts of `train.py` honour the device and the threads; precision and compile apply to the multitask, sequence and gating trainers.

## Determinism

A GPU result differs from the CPU's at float precision, and a bf16 result differs more. Pin the comparison to the IC, not to a hash: a retrain done on a GPU and one done on a CPU are both valid candidates, judged by the same gates.
