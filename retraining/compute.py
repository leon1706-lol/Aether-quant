"""Compute options for training (V6.7.3): the device, numeric precision, threads, loaders, compile and data placement a run opts into.

Every option is off by default: with none given, `compute_argv` is empty, `apply_compute` touches nothing and a trainer runs the
same operations as before this module existed. Torch is imported only inside the functions that need it (and only past the default
path), and every device-dependent branch lives here behind an injectable `torch_module`, so trainers call these helpers
unconditionally and a CPU-only machine can test all of it with a fake.

Precedence: any compute flag on the command line means the defaults plus those flags (source "flags"); with none, the profile file
(`~/.aq/compute.json`, `aq hardware profile`) applies; with neither, the defaults. A parent forwards its complete option set
(`compute_argv`) to every trainer it starts, so a child never reads the profile differently.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aether_quant.compute")

DEVICES = ("cpu", "cuda", "auto")
PRECISIONS = ("fp32", "tf32", "bf16", "fp16")
COMPILE_MODES = ("off", "default", "reduce-overhead", "max-autotune")
PROFILE_ENV = "AQ_COMPUTE_FILE"
DEFAULT_PROFILE_PATH = Path.home() / ".aq" / "compute.json"
WORKSTATION_PROFILE = {"device": "cuda", "precision": "bf16", "resident": True, "cudnn_benchmark": True, "dataset_cache": True}
CUBLAS_DETERMINISTIC = ":4096:8"


@dataclass(frozen=True)
class ComputeOptions:
    """One run's compute choices. `source` says where they came from ("default", "flags" or "profile:<path>") and is not an option."""
    device: str = "cpu"
    precision: str = "fp32"
    threads: int = 0
    interop_threads: int = 0
    workers: int = 0
    pin_memory: bool = False
    compile: str = "off"
    cudnn_benchmark: bool = False
    deterministic: bool = False
    resident: bool = False
    dataset_cache: bool = False
    source: str = "default"

    def is_default(self) -> bool:
        """True when every option equals its default (the source does not count)."""
        return all(getattr(self, f.name) == f.default for f in fields(self) if f.name != "source")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


OPTION_NAMES = tuple(f.name for f in fields(ComputeOptions) if f.name != "source")
_FLAG_OF = {"interop_threads": "--interop-threads", "pin_memory": "--pin-memory", "cudnn_benchmark": "--cudnn-benchmark", "resident": "--resident-data",
            "dataset_cache": "--dataset-cache"}
_BOOLEAN = ("pin_memory", "cudnn_benchmark", "deterministic", "resident", "dataset_cache")


def flag_name(option: str) -> str:
    return _FLAG_OF.get(option, "--" + option.replace("_", "-"))


def add_compute_arguments(parser: argparse.ArgumentParser) -> None:
    """The compute flags, every default None so 'not given' is visible to `options_from_args`."""
    group = parser.add_argument_group("compute (opt-in; default CPU, fp32)")
    group.add_argument("--device", choices=DEVICES, default=None, help="cpu (default), cuda, or auto (cuda when torch sees one)")
    group.add_argument("--precision", choices=PRECISIONS, default=None, help="fp32 (default), tf32, bf16 or fp16 (fp16 and tf32 need cuda)")
    group.add_argument("--threads", type=int, default=None, metavar="N", help="CPU threads for torch and BLAS (default: torch's own)")
    group.add_argument("--interop-threads", dest="interop_threads", type=int, default=None, metavar="N", help="torch inter-op threads")
    group.add_argument("--workers", type=int, default=None, metavar="N", help="DataLoader worker processes (random batches only)")
    group.add_argument("--pin-memory", dest="pin_memory", action="store_const", const=True, default=None, help="pin loader batches in page-locked memory (cuda only)")
    group.add_argument("--compile", nargs="?", const="default", choices=COMPILE_MODES, default=None, metavar="MODE",
                       help="torch.compile the training forward pass (falls back to eager, with a warning, where Triton is missing)")
    group.add_argument("--cudnn-benchmark", dest="cudnn_benchmark", action="store_const", const=True, default=None, help="let cuDNN time its kernels (cuda only)")
    group.add_argument("--deterministic", action="store_const", const=True, default=None, help="deterministic algorithms where torch has them (slower)")
    group.add_argument("--resident-data", dest="resident", action="store_const", const=True, default=None, help="keep the training tensors on the device for the whole run")
    group.add_argument("--dataset-cache", dest="dataset_cache", action="store_const", const=True, default=None, help="read the dataset from a parquet cache next to ml/ (built on first use)")


def _given(args: argparse.Namespace | Mapping[str, Any]) -> dict[str, Any]:
    source = args if isinstance(args, Mapping) else vars(args)
    return {name: source[name] for name in OPTION_NAMES if source.get(name) is not None}


def given_argv(args: argparse.Namespace | Mapping[str, Any]) -> list[str]:
    """The compute flags exactly as given (not the resolved options): what a wrapper command hands to the script it starts."""
    argv: list[str] = []
    for name, value in _given(args).items():
        argv += [flag_name(name)] if name in _BOOLEAN else [flag_name(name), str(value)]
    return argv


def profile_path(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ[PROFILE_ENV]) if os.environ.get(PROFILE_ENV) else DEFAULT_PROFILE_PATH


def read_profile(path: Path | str | None = None) -> dict[str, Any] | None:
    """The profile file's options, or None when there is none. A file with an unknown key or a bad value is an error naming it."""
    target = profile_path(path)
    try:
        values = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"compute profile {target}: {error}") from error
    unknown = sorted(set(values) - set(OPTION_NAMES)) if isinstance(values, dict) else ["(not an object)"]
    if unknown:
        raise ValueError(f"compute profile {target}: unknown key(s) {', '.join(unknown)}")
    return values


def write_profile(values: Mapping[str, Any], path: Path | str | None = None) -> Path:
    """Writes `values` (option names only) as the compute profile and returns its path; an unknown name is a ValueError."""
    unknown = sorted(set(values) - set(OPTION_NAMES))
    if unknown:
        raise ValueError(f"unknown compute option(s): {', '.join(unknown)}")
    validate(ComputeOptions(**dict(values)))
    target = profile_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(dict(values), indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return target


def clear_profile(path: Path | str | None = None) -> bool:
    """Deletes the compute profile; False when there was none."""
    target = profile_path(path)
    if not target.exists():
        return False
    target.unlink()
    return True


def validate(opts: ComputeOptions) -> ComputeOptions:
    """The options, or a one-line ValueError for a combination that cannot run."""
    if opts.device not in DEVICES:
        raise ValueError(f"unknown device {opts.device!r}; expected one of {', '.join(DEVICES)}")
    if opts.precision not in PRECISIONS:
        raise ValueError(f"unknown precision {opts.precision!r}; expected one of {', '.join(PRECISIONS)}")
    if opts.compile not in COMPILE_MODES:
        raise ValueError(f"unknown compile mode {opts.compile!r}; expected one of {', '.join(COMPILE_MODES)}")
    for name in ("threads", "interop_threads", "workers"):
        if int(getattr(opts, name)) < 0:
            raise ValueError(f"--{name.replace('_', '-')} must be 0 or more, got {getattr(opts, name)}")
    if opts.device == "cpu":
        for needs_cuda, label in ((opts.precision in ("fp16", "tf32"), f"--precision {opts.precision}"), (opts.pin_memory, "--pin-memory"), (opts.cudnn_benchmark, "--cudnn-benchmark")):
            if needs_cuda:
                raise ValueError(f"{label} needs --device cuda or auto")
    return opts


def options_from_args(args: argparse.Namespace | Mapping[str, Any], *, profile_file: Path | str | None = None) -> ComputeOptions:
    """Flags, else the profile file, else the defaults (see the module docstring)."""
    given = _given(args)
    if given:
        return validate(ComputeOptions(**given, source="flags"))
    values = read_profile(profile_file)
    if values is not None:
        return validate(ComputeOptions(**values, source=f"profile:{profile_path(profile_file)}"))
    return ComputeOptions()


def with_profile(opts: ComputeOptions, memory_profile: Any) -> ComputeOptions:
    """The options with what a memory profile implies (resident data, the dataset cache) switched on; the `source` stays.

    The low profile is for a machine without the memory for either: options that came from the profile file drop them, and an explicit
    `--dataset-cache` or `--resident-data` with it is an error."""
    if getattr(memory_profile, "name", "") == "low":
        if opts.source == "flags" and (opts.dataset_cache or opts.resident):
            raise ValueError("--dataset-cache and --resident-data need more memory than --memory-profile low has")
        return replace(opts, resident=False, dataset_cache=False)
    return replace(opts, resident=opts.resident or bool(getattr(memory_profile, "resident", False)),
                   dataset_cache=opts.dataset_cache or bool(getattr(memory_profile, "dataset_cache", False)))


def compute_argv(opts: ComputeOptions) -> list[str]:
    """The flags that reproduce `opts` in a child process: none for the defaults, else every option explicitly."""
    if opts.source == "default":
        return []
    argv: list[str] = []
    for name in OPTION_NAMES:
        value = getattr(opts, name)
        if name in _BOOLEAN:
            if value:
                argv.append(flag_name(name))
        else:
            argv += [flag_name(name), str(value)]
    return argv


def physical_cores(cores: int | None = None) -> int:
    """Physical cores (half the logical count where nothing better is known), at least 1."""
    if cores is not None:
        return max(1, int(cores))
    try:
        import psutil

        counted = psutil.cpu_count(logical=False)
        if counted:
            return int(counted)
    except ImportError:
        pass
    return max(1, (os.cpu_count() or 2) // 2)


def effective_threads(opts: ComputeOptions, *, jobs: int = 1, cores: int | None = None) -> int:
    """Threads per process: `--threads` if given, else the physical cores shared among `jobs` parallel processes, else 0 (torch's own)."""
    if opts.threads > 0:
        return int(opts.threads)
    if jobs > 1:
        return max(1, physical_cores(cores) // int(jobs))
    return 0


def compute_env(opts: ComputeOptions, base: Mapping[str, str] | None = None, *, jobs: int = 1, cores: int | None = None) -> dict[str, str]:
    """A child process's environment: `base` plus the thread variables BLAS reads before torch starts, and cuBLAS's deterministic workspace."""
    env = dict(os.environ if base is None else base)
    threads = effective_threads(opts, jobs=jobs, cores=cores)
    if threads > 0:
        env["OMP_NUM_THREADS"] = env["MKL_NUM_THREADS"] = str(threads)
    if opts.deterministic:
        env["CUBLAS_WORKSPACE_CONFIG"] = CUBLAS_DETERMINISTIC
    return env


def _torch(torch_module: Any = None) -> Any:
    if torch_module is not None:
        return torch_module
    import torch

    return torch


def resolve_device(opts: ComputeOptions, torch_module: Any = None) -> str:
    """'cpu' or 'cuda'. 'auto' picks cuda when torch sees one; 'cuda' without one is an error that says what torch is."""
    if opts.device == "cpu":
        return "cpu"
    torch = _torch(torch_module)
    if torch.cuda.is_available():
        return "cuda"
    if opts.device == "auto":
        return "cpu"
    built = getattr(torch.version, "cuda", None) or "none: a CPU build"
    raise RuntimeError(f"--device cuda, but torch sees no CUDA device (torch {torch.__version__}, built for CUDA {built})")


def apply_compute(opts: ComputeOptions, torch_module: Any = None, *, jobs: int = 1, log: Callable[[str], None] = LOGGER.info) -> str:
    """Sets torch up for `opts` and returns the device to train on. The defaults touch nothing and return 'cpu'."""
    if opts.is_default():
        return "cpu"
    torch = _torch(torch_module)
    device = resolve_device(opts, torch)
    threads = effective_threads(opts, jobs=jobs)
    if threads > 0:
        torch.set_num_threads(threads)
    if opts.interop_threads > 0:
        try:
            torch.set_num_interop_threads(opts.interop_threads)
        except RuntimeError as error:  # torch refuses once parallel work has started
            log(f"compute: --interop-threads not applied ({error})")
    if device == "cuda":
        tf32 = opts.precision == "tf32"
        torch.backends.cuda.matmul.allow_tf32 = tf32
        torch.backends.cudnn.allow_tf32 = tf32
        torch.set_float32_matmul_precision("high" if tf32 else "highest")
        torch.backends.cudnn.benchmark = bool(opts.cudnn_benchmark) and not opts.deterministic
    if opts.deterministic:
        os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", CUBLAS_DETERMINISTIC)
        torch.use_deterministic_algorithms(True, warn_only=True)
    gpu = f" ({torch.cuda.get_device_name(0)})" if device == "cuda" else ""
    log(f"compute: device={device}{gpu} precision={opts.precision} threads={threads or 'default'} compile={opts.compile} resident={opts.resident} source={opts.source}")
    return device


def _floats_to_float32(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _floats_to_float32(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_floats_to_float32(item) for item in value)
    return value.float() if hasattr(value, "is_floating_point") and value.is_floating_point() else value


class Amp:
    """Mixed precision for one trainer: autocast around the forward pass only (losses, validation and SWA stay fp32), plus a gradient
    scaler for fp16. With the default precision it is inert: `forward` is just `module(*inputs)`."""

    def __init__(self, opts: ComputeOptions, device: str, optimizer: Any = None, torch_module: Any = None) -> None:
        self.device_type = "cuda" if device == "cuda" else "cpu"
        self.dtype: Any = None
        self.scaler: Any = None
        self._torch: Any = None
        if opts.precision in ("bf16", "fp16"):
            self._torch = _torch(torch_module)
            self.dtype = self._torch.bfloat16 if opts.precision == "bf16" else self._torch.float16
        if opts.precision == "fp16":
            if optimizer is not None and hasattr(optimizer, "first_step"):
                raise ValueError("--precision fp16 needs a gradient scaler, which SAM's two-step update does not support: use bf16")
            self.scaler = self._torch.amp.GradScaler(self.device_type)
        self.enabled = self.dtype is not None

    def forward(self, module: Any, *inputs: Any) -> Any:
        if not self.enabled:
            return module(*inputs)
        with self._torch.autocast(device_type=self.device_type, dtype=self.dtype):
            out = module(*inputs)
        return _floats_to_float32(out)

    def backward_and_step(self, optimizer: Any, loss: Any) -> None:
        """The scaled backward and step an fp16 run takes (a plain backward and step otherwise)."""
        if self.scaler is None:
            loss.backward()
            optimizer.step()
            return
        self.scaler.scale(loss).backward()
        self.scaler.step(optimizer)
        self.scaler.update()


def maybe_compile(model: Any, opts: ComputeOptions, *, sample_inputs: tuple[Any, ...], torch_module: Any = None, compile_fn: Callable[..., Any] | None = None,
                  log: Callable[[str], None] = LOGGER.warning) -> tuple[Any, str]:
    """(module to run forward through, status). 'off' without --compile. A compile that fails at its first forward (no Triton on Windows,
    no C++ compiler) falls back to the eager model and says why in the status.

    The compiled wrapper's state_dict keys carry '_orig_mod.': save, load and copy state from the ORIGINAL model; use the returned
    module only for the training forward pass."""
    if opts.compile == "off":
        return model, "off"
    torch = _torch(torch_module)
    compile_fn = compile_fn or torch.compile
    try:
        compiled = compile_fn(model, mode=None if opts.compile == "default" else opts.compile)
        with torch.no_grad():
            compiled(*sample_inputs)
    except Exception as error:  # any compile failure means eager mode
        message = f"{type(error).__name__}: {' '.join(str(error).split())[:160]}"
        hint = " (torch.compile needs Triton, which has no official Windows build)" if "triton" in str(error).lower() else ""
        log(f"compute: --compile fell back to eager mode: {message}{hint}")
        return model, f"fallback: {message}"
    return compiled, "compiled"


def loader_kwargs(opts: ComputeOptions, device: str) -> dict[str, Any]:
    """Extra DataLoader arguments: none for the defaults. The sampler stays in the main process, so the shuffle order is unchanged."""
    out: dict[str, Any] = {}
    if opts.workers > 0:
        out.update(num_workers=int(opts.workers), persistent_workers=True)
    if opts.pin_memory and device == "cuda":
        out["pin_memory"] = True
    return out


def place(value: Any, opts: ComputeOptions, device: str) -> Any:
    """A tensor (or dict of tensors) on the device when the data is resident there, else unchanged."""
    if not opts.resident or device == "cpu":
        return value
    if isinstance(value, dict):
        return {key: item.to(device) for key, item in value.items()}
    return value.to(device)


def to_cpu(*objects: Any) -> Any:
    """Modules and tensors (alone, or in dicts, lists and tuples) moved to the CPU; one argument returns one object, several a tuple."""
    def move(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {key: move(item) for key, item in obj.items()}
        if isinstance(obj, (list, tuple)):
            return type(obj)(move(item) for item in obj)
        return obj.cpu() if hasattr(obj, "cpu") else obj

    moved = tuple(move(obj) for obj in objects)
    return moved[0] if len(moved) == 1 else moved


def load_checkpoint(path: Path | str, torch_module: Any = None) -> Any:
    """`torch.load` onto the CPU, so a checkpoint saved on a GPU loads anywhere (and its RNG bytes stay CPU tensors, which
    `torch.set_rng_state` needs); `load_state_dict` copies the weights across to wherever the model lives."""
    return _torch(torch_module).load(path, map_location="cpu", weights_only=False)


def rng_snapshot(device: str, torch_module: Any = None) -> list[Any] | None:
    """The CUDA generators' state (None on the CPU), for checkpoints."""
    if device != "cuda":
        return None
    return _torch(torch_module).cuda.get_rng_state_all()


def restore_rng_snapshot(snapshot: list[Any] | None, device: str, torch_module: Any = None) -> None:
    if device == "cuda" and snapshot is not None:
        _torch(torch_module).cuda.set_rng_state_all(snapshot)


def compute_record(opts: ComputeOptions, device: str, *, compile_status: str = "off", torch_module: Any = None) -> dict[str, Any] | None:
    """What a run's metrics say about its compute: None for the defaults (the metrics gain no key), else the options and what ran."""
    if opts.is_default():
        return None
    torch = _torch(torch_module)
    record = {**opts.as_dict(), "resolved_device": device, "torch": str(torch.__version__), "cuda": getattr(torch.version, "cuda", None), "gpu": None,
              "capability": None, "compile_status": compile_status}
    if device == "cuda":
        record["gpu"] = torch.cuda.get_device_name(0)
        major, minor = torch.cuda.get_device_capability(0)
        record["capability"] = f"{major}.{minor}"
    return record
