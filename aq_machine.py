"""`aq hardware` and `aq migrate` (V6.7.3): what this machine can train with, and the move of a project's untracked state to another one.

* `aq hardware show` detects the CPU, RAM, GPU, torch's CUDA build, Docker and the compute profile, and says what is missing.
* `aq hardware verify` is the arrival proof: CUDA, the arch list, a matmul, a bf16 step, a synthetic training run per device and a
  checkpoint carried from the GPU to the CPU. `--cpu-only` runs everything but the GPU checks, so the plumbing is proved anywhere.
* `aq hardware profile` writes (or clears) `~/.aq/compute.json`, the compute options every training then uses by default.
* `aq migrate export | import | verify` carries the gitignored data, the vault, a git bundle, `~/.aq` and Claude Code's memory (remapped to the
  new path's project key) to a new machine with every file's sha256 checked on the way.

Every probe is injectable, so each state (no GPU, a CPU build of torch, a full workstation) is tested without the hardware.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aq_devtools as dev
from retraining import compute as compute_lib

ROOT_DIR = dev.ROOT_DIR
GIB = 1 << 30
GPU_CLASS_RAM_GB = 24.0
SMALL_RAM_GB = 8.0
GB_PER_TEST_WORKER = 1.5


# ---------------------------------------------------------------------------
# hardware detection
# ---------------------------------------------------------------------------


def torch_facts(torch_module: Any = None) -> dict[str, Any]:
    """What torch can do here: its build, whether it sees a CUDA device, and which GPU architectures it was compiled for."""
    if torch_module is None:
        try:
            import torch as torch_module
        except ImportError:
            return {"installed": False}
    torch = torch_module
    available = bool(torch.cuda.is_available())
    facts: dict[str, Any] = {"installed": True, "version": str(torch.__version__), "cuda_build": getattr(torch.version, "cuda", None), "cuda_available": available,
                             "arch_list": list(torch.cuda.get_arch_list())}
    if available:
        major, minor = torch.cuda.get_device_capability(0)
        facts.update(device=torch.cuda.get_device_name(0), capability=f"{major}.{minor}", vram_gb=round(torch.cuda.get_device_properties(0).total_memory / 1e9, 1))
    return facts


def cpu_facts(run: Callable[..., tuple[int, str]] = dev.run_capture, *, windows: bool | None = None, psutil_module: Any = None) -> dict[str, Any]:
    """The CPU's name and its logical and physical core counts: psutil when it is installed, else Windows' CIM, else half the logical count."""
    logical = os.cpu_count() or 1
    name, physical = platform.processor() or "unknown", None
    if psutil_module is not None:
        physical = psutil_module.cpu_count(logical=False)
    if physical is None and (sys.platform == "win32" if windows is None else windows):
        code, out = run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Processor | ForEach-Object { $_.Name + '|' + $_.NumberOfCores }"], timeout=15)
        rows = [line.strip().split("|") for line in out.splitlines() if "|" in line] if code == 0 else []
        if rows and all(row[1].strip().isdigit() for row in rows):
            name, physical = rows[0][0].strip(), sum(int(row[1]) for row in rows)
    return {"name": name, "logical": logical, "physical": int(physical) if physical else max(1, logical // 2)}


def gpu_facts(run: Callable[..., tuple[int, str]] = dev.run_capture) -> dict[str, Any] | None:
    """The first NVIDIA GPU `nvidia-smi` lists, or None when there is no driver or no device."""
    code, out = run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version,compute_cap", "--format=csv,noheader"], timeout=20)
    line = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    parts = [part.strip() for part in line.split(",")]
    if len(parts) != 4:
        return None
    memory = re.match(r"([\d.]+)\s*MiB", parts[1])
    return {"name": parts[0], "vram_gb": round(float(memory.group(1)) * (1 << 20) / 1e9, 1) if memory else None, "driver": parts[2], "capability": parts[3]}


def docker_facts(which: Callable[[str], str | None] = shutil.which, run: Callable[..., tuple[int, str]] = dev.run_capture) -> dict[str, Any]:
    if not which("docker"):
        return {"present": False, "running": False, "memory_gb": None}
    code, out = run(["docker", "info", "--format", "{{.MemTotal}}"], timeout=25)
    digits = out.strip().splitlines()[-1].strip() if code == 0 and out.strip() else ""
    return {"present": True, "running": code == 0, "memory_gb": round(int(digits) / 1e9, 1) if digits.isdigit() else None}


def default_probes() -> dict[str, Callable[..., Any]]:
    return {
        "cpu": cpu_facts, "gpu": gpu_facts, "torch": torch_facts, "docker": docker_facts, "ram_gb": dev._total_ram_gb,
        "wslconfig": lambda: (Path.home() / ".wslconfig").read_text(encoding="utf-8", errors="replace") if (Path.home() / ".wslconfig").is_file() else None,
    }


def recommended_workers(cores: int, ram_gb: float | None) -> int:
    """How many xdist workers `aq test --workers` can use: a core each, and about 1.5 GB of RAM each (every worker imports torch)."""
    by_memory = int((ram_gb or 0) // GB_PER_TEST_WORKER)
    return max(1, min(cores, by_memory if ram_gb is not None else cores))


def detect_hardware(probes: Mapping[str, Callable[..., Any]] | None = None) -> dict[str, Any]:
    """Everything `aq hardware show` reports, as one JSON-safe dict."""
    probes = {**default_probes(), **(probes or {})}
    cpu, ram = probes["cpu"](), probes["ram_gb"]()
    try:
        values, error = compute_lib.read_profile(), None
    except ValueError as problem:
        values, error = None, str(problem)
    return {
        "os": platform.platform(), "python": platform.python_version(), "cpu": cpu, "ram_gb": None if ram is None else round(ram, 1), "gpu": probes["gpu"](),
        "torch": probes["torch"](), "docker": probes["docker"](), "wslconfig": probes["wslconfig"](),
        "profile": {"path": str(compute_lib.profile_path()), "values": values, "error": error},
        "test_workers": recommended_workers(cpu["physical"], ram),
    }


def hardware_class(hardware: Mapping[str, Any]) -> str:
    """small (under 8 GB of RAM), workstation (24 GB or more and a GPU torch can use), else standard."""
    ram = hardware.get("ram_gb")
    if ram is not None and ram < SMALL_RAM_GB:
        return "small"
    if ram is not None and ram >= GPU_CLASS_RAM_GB and hardware.get("gpu") and (hardware.get("torch") or {}).get("cuda_available"):
        return "workstation"
    return "standard"


def hardware_hints(hardware: Mapping[str, Any]) -> list[str]:
    """One line per gap between this machine and a working GPU setup."""
    hints = []
    gpu, torch = hardware.get("gpu"), hardware.get("torch") or {}
    if gpu and not torch.get("installed"):
        hints.append("a GPU is present but torch is not installed: pip install --require-hashes -r requirements/lock/gpu.txt")
    elif gpu and not torch.get("cuda_build"):
        hints.append("a GPU is present but this torch is a CPU build: pip install --require-hashes -r requirements/lock/gpu.txt")
    elif gpu and not torch.get("cuda_available"):
        hints.append("torch has CUDA but sees no device: update the NVIDIA driver (the lock's CUDA build needs a recent one) and restart")
    elif gpu and f"sm_{str(gpu['capability']).replace('.', '')}" not in torch.get("arch_list", []) and f"compute_{str(gpu['capability']).replace('.', '')}" not in torch.get("arch_list", []):
        hints.append(f"torch's arch list {torch.get('arch_list')} lacks sm_{str(gpu['capability']).replace('.', '')}: this torch is too old for the GPU")
    if not gpu:
        hints.append("no NVIDIA GPU found (nvidia-smi): training runs on the CPU")
    docker = hardware.get("docker") or {}
    if docker.get("present") and docker.get("memory_gb") is not None and docker["memory_gb"] < 8 and hardware_class(hardware) == "workstation":
        hints.append(f"Docker has {docker['memory_gb']} GB: raise it in %USERPROFILE%\\.wslconfig ([wsl2] memory=...) for Lean backtests")
    if hardware["profile"].get("error"):
        hints.append(hardware["profile"]["error"])
    return hints


def render_hardware(hardware: Mapping[str, Any]) -> str:
    cpu, gpu, torch, docker = hardware["cpu"], hardware.get("gpu"), hardware.get("torch") or {}, hardware.get("docker") or {}
    profile = hardware["profile"]
    lines = [
        f"class:   {hardware_class(hardware)}",
        f"os:      {hardware['os']}  python {hardware['python']}",
        f"cpu:     {cpu['name']} ({cpu['physical']} cores, {cpu['logical']} threads)",
        f"ram:     {hardware['ram_gb']} GB   (aq test --workers {hardware['test_workers']})",
        f"gpu:     {gpu['name'] + ', ' + str(gpu['vram_gb']) + ' GB, driver ' + gpu['driver'] + ', sm_' + gpu['capability'].replace('.', '') if gpu else 'none'}",
        f"torch:   {'not installed' if not torch.get('installed') else torch['version'] + ' (CUDA build ' + str(torch['cuda_build']) + ', ' + ('sees a GPU' if torch['cuda_available'] else 'no GPU visible') + ')'}",
        f"docker:  {'absent' if not docker.get('present') else ('running, ' + str(docker['memory_gb']) + ' GB' if docker['running'] else 'not running')}",
        f"profile: {profile['values'] if profile['values'] is not None else 'none'}  ({profile['path']})",
    ]
    return "\n".join(lines + [f"hint:    {hint}" for hint in hardware_hints(hardware)])


def cmd_hardware_show(args: argparse.Namespace) -> int:
    hardware = detect_hardware()
    dev.emit({**hardware, "class": hardware_class(hardware), "hints": hardware_hints(hardware)}, args.json, lambda _: render_hardware(hardware))
    return dev.EXIT_OK


# ---------------------------------------------------------------------------
# hardware verify: the arrival proof
# ---------------------------------------------------------------------------


def _result(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _finite(torch: Any, values: Iterable[Any]) -> bool:
    return all(bool(torch.isfinite(value).all()) for value in values if value is not None)


def verify_hardware(*, cpu_only: bool = False, quick: bool = False, torch_module: Any = None, gpu_device: str = "cuda",
                    bench: Callable[..., list[dict[str, Any]]] | None = None, scratch: Path | None = None) -> list[dict[str, str]]:
    """The checks of `aq hardware verify`: each {name, status: ok|fail|skip, detail}. With `cpu_only` the three GPU checks are skipped and the
    rest run on the CPU, which proves the plumbing anywhere. `gpu_device` names the device the GPU checks use (tests pass a CPU alias)."""
    from retraining import train_bench

    bench = bench or train_bench.run_train_bench
    if torch_module is None:
        try:
            import torch as torch_module
        except ImportError:
            return [_result("torch", "fail", "torch is not installed")]
    torch = torch_module
    checks: list[dict[str, str]] = []
    on_gpu = False
    if cpu_only:
        checks += [_result(name, "skip", "--cpu-only") for name in ("cuda visible", "arch list", "matmul agreement")]
    else:
        on_gpu = bool(torch.cuda.is_available())
        checks.append(_result("cuda visible", "ok" if on_gpu else "fail", f"{torch.cuda.get_device_name(0)}" if on_gpu else "torch sees no CUDA device (aq hardware show says why)"))
        if on_gpu:
            major, minor = torch.cuda.get_device_capability(0)
            wanted = f"sm_{major}{minor}"
            arches = list(torch.cuda.get_arch_list())
            checks.append(_result("arch list", "ok" if wanted in arches or f"compute_{major}{minor}" in arches else "fail", f"{wanted} in {arches}"))
            generator = torch.Generator().manual_seed(3)
            a, b = torch.randn(2048, 2048, generator=generator), torch.randn(2048, 2048, generator=generator)
            device_product = (a.to(gpu_device) @ b.to(gpu_device)).cpu()
            error = float((device_product - a @ b).abs().max() / (a @ b).abs().max())
            checks.append(_result("matmul agreement", "ok" if error <= 1e-2 else "fail", f"2048x2048 on cuda vs cpu: relative error {error:.2e}"))
        else:
            checks += [_result("arch list", "skip", "no CUDA device"), _result("matmul agreement", "skip", "no CUDA device")]
    device = gpu_device if on_gpu else "cpu"
    sample = torch.randn(32, 16)
    network = train_bench.build_network("multitask", 16)
    try:
        with torch.autocast(device_type=device.split(":")[0], dtype=torch.bfloat16):
            output = network.to(device)(sample.to(device))[train_bench.HEAD]
        output.float().pow(2).mean().backward()
        grads = [parameter.grad for parameter in network.parameters()]
        checks.append(_result("bf16 step", "ok" if _finite(torch, grads) else "fail", f"autocast forward and backward on {device}: gradients {'finite' if _finite(torch, grads) else 'not finite'}"))
    except Exception as error:  # a device that cannot autocast is a finding, not a crash
        checks.append(_result("bf16 step", "fail", f"{type(error).__name__}: {str(error)[:160]}"))
    rows, epochs = (2_000, 1) if quick else (20_000, 2)
    compute = compute_lib.ComputeOptions
    configs = [train_bench.BenchConfig("cpu-fp32", compute())]
    configs += ([train_bench.BenchConfig("cuda-fp32", compute(device="cuda", source="flags")), train_bench.BenchConfig("cuda-bf16", compute(device="cuda", precision="bf16", source="flags"))]
                if on_gpu else [train_bench.BenchConfig("cpu-bf16", compute(precision="bf16", source="flags"))])
    results = bench(configs, model="multitask", rows=rows, features=32, window=8, epochs=epochs)
    broken = [row for row in results if "error" in row or row.get("ic") is None or not (-1.0 <= row["ic"] <= 1.0)]
    reference = results[0].get("ic") if results and "error" not in results[0] else None
    gaps = [abs(row["ic"] - reference) for row in results[1:] if "error" not in row and row.get("ic") is not None and reference is not None]
    agree = not broken and bool(gaps) and max(gaps) <= 0.05
    speeds = ", ".join(f"{row['name']} {row.get('rows_per_s')} rows/s IC {row.get('ic') if row.get('ic') is None else round(row['ic'], 3)}" if "error" not in row else f"{row['name']} {row['error']}" for row in results)
    checks.append(_result("training agreement", "ok" if agree else "fail", f"{speeds}; largest IC gap to cpu-fp32 {max(gaps):.3f} (limit 0.05)" if gaps else speeds))
    compiled, status = compute_lib.maybe_compile(network, compute(device=device, compile="default", source="flags"), sample_inputs=(sample.to(device),), torch_module=torch)
    checks.append(_result("torch.compile", "ok", status if status.startswith("fallback") else "compiled") if compiled is not None else _result("torch.compile", "fail", status))
    scratch = scratch or Path(tempfile.gettempdir())
    checkpoint = scratch / f"aq-verify-{os.getpid()}.pt"
    try:
        network.eval()
        reference_output = network.to(device)(sample.to(device))[train_bench.HEAD].detach().cpu()
        torch.save(network.state_dict(), checkpoint)
        clone = train_bench.build_network("multitask", 16)
        clone.load_state_dict(compute_lib.load_checkpoint(checkpoint, torch))
        clone.eval()
        same = bool(torch.allclose(clone(sample)[train_bench.HEAD].detach(), reference_output, atol=1e-3))
        checks.append(_result("checkpoint portability", "ok" if same else "fail", f"saved on {device}, loaded on cpu: outputs {'match' if same else 'differ'}"))
    finally:
        checkpoint.unlink(missing_ok=True)
    return checks


def render_verify(checks: Sequence[Mapping[str, str]]) -> str:
    mark = {"ok": "ok  ", "fail": "FAIL", "skip": "skip"}
    return "\n".join(f"[{mark[check['status']]}] {check['name']}: {check['detail']}" for check in checks)


def cmd_hardware_verify(args: argparse.Namespace) -> int:
    hardware = detect_hardware()
    checks = verify_hardware(cpu_only=args.cpu_only, quick=args.quick)
    passed = all(check["status"] != "fail" for check in checks)
    report = {"host": socket.gethostname(), "created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "class": hardware_class(hardware), "hardware": hardware,
              "checks": checks, "passed": passed, "cpu_only": args.cpu_only}
    out = Path(args.out) if args.out else Path.home() / ".aq" / "hardware" / f"{socket.gethostname()}-verify.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8", newline="\n")
    dev.emit(report, args.json, lambda _: render_verify(checks) + f"\n{'PASSED' if passed else 'FAILED'}: report written to {out}")
    return dev.EXIT_OK if passed else dev.EXIT_FAIL


# ---------------------------------------------------------------------------
# hardware profile: ~/.aq/compute.json
# ---------------------------------------------------------------------------


def cmd_hardware_profile(args: argparse.Namespace) -> int:
    path = compute_lib.profile_path()
    if args.set and args.clear:
        print("aq hardware profile: --set and --clear are exclusive", file=sys.stderr)
        return dev.EXIT_USAGE
    if not args.set and not args.clear:
        try:
            values = compute_lib.read_profile()
        except ValueError as error:
            print(f"aq hardware profile: {error}", file=sys.stderr)
            return dev.EXIT_FAIL
        dev.emit({"path": str(path), "values": values}, args.json, lambda data: f"{data['path']}: {data['values'] if data['values'] is not None else 'no profile (the defaults: CPU, fp32)'}")
        return dev.EXIT_OK
    if args.set == "workstation":
        hardware = detect_hardware()
        if hardware_class(hardware) != "workstation" and not args.yes:
            print(f"aq hardware profile: this machine is class {hardware_class(hardware)!r}, not a workstation (a GPU torch can use and 24 GB of RAM): pass --yes to write it anyway", file=sys.stderr)
            return dev.EXIT_USAGE
    action = "clear" if args.clear or args.set == "default" else "write"
    values = {} if action == "clear" else dict(compute_lib.WORKSTATION_PROFILE)
    if args.dry_run:
        dev.emit({"path": str(path), "would": action, "values": values}, args.json, lambda data: f"would {data['would']} {data['path']}" + (f": {data['values']}" if action == "write" else ""))
        return dev.EXIT_OK
    if action == "clear":
        removed = compute_lib.clear_profile()
        dev.emit({"path": str(path), "cleared": removed}, args.json, lambda data: f"{'removed' if removed else 'no profile at'} {data['path']}")
        return dev.EXIT_OK
    compute_lib.write_profile(values)
    dev.emit({"path": str(path), "values": values}, args.json, lambda data: f"wrote {data['path']}: {data['values']}: every training now defaults to it (aq hardware profile --clear undoes it)")
    return dev.EXIT_OK


# ---------------------------------------------------------------------------
# aq bench train
# ---------------------------------------------------------------------------


def cmd_bench_train(args: argparse.Namespace) -> int:
    from retraining import train_bench

    try:
        options = compute_lib.options_from_args(args)
    except ValueError as error:
        print(f"aq bench train: {error}", file=sys.stderr)
        return dev.EXIT_USAGE
    hardware = detect_hardware()
    if args.matrix:
        configs = train_bench.standard_matrix(cuda=bool((hardware.get("torch") or {}).get("cuda_available")), cores=hardware["cpu"]["physical"])
    else:
        configs = [train_bench.BenchConfig("flags" if not options.is_default() else "default", options)]
    results = train_bench.run_train_bench(configs, model=args.model, rows=args.rows, epochs=args.epochs, log=lambda line: print(line, file=sys.stderr))
    report = {"host": socket.gethostname(), "created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": args.model, "rows": args.rows, "epochs": args.epochs, "results": results}
    if args.save:
        out = Path.home() / ".aq" / "bench" / f"{socket.gethostname()}-train.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8", newline="\n")
    dev.emit(report, args.json, lambda data: train_bench.render(data["results"]))
    return dev.EXIT_FAIL if all("error" in row for row in results) else dev.EXIT_OK


# ---------------------------------------------------------------------------
# aq migrate
# ---------------------------------------------------------------------------

TRANSFER_DIR = "aq-transfer"
EXCLUDED_DIRS = (".venv", "venv", "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis", "coverage-report", "node_modules", ".cache", ".matplotlib_cache")
EXCLUDED_PREFIXES = ("build/", "dist/", "cpp_inference_ext/build/", "ml/cache/")
EXCLUDED_SUFFIXES = (".pyc", ".pyd", ".so", ".egg-info")
SECRET_PATTERNS = (".env", ".env.*", "ib_config.py", "*_config.local.py", "config.local.json", "lean.local.json", "lean.live.json", "lean.live.*.json", "accounts.json", "*.key", "*.pem")
SECRET_FOLDERS = ("state/", "secrets/")
NOT_SECRET_SUFFIXES = (".example", ".sample", ".template")


class TransferError(Exception):
    """A migration that cannot go on: the message is the one line the command prints."""


def claude_project_key(path: Path | str) -> str:
    """Claude Code's name for a project folder under ~/.claude/projects: the absolute path with every character outside [A-Za-z0-9-] a dash."""
    return re.sub(r"[^A-Za-z0-9-]", "-", str(Path(path).resolve()))


def is_secret(relative: str) -> bool:
    """A path the repo's .gitignore keeps out of git as a credential: copied only with --include-secrets."""
    name = relative.rsplit("/", 1)[-1]
    if name.endswith(NOT_SECRET_SUFFIXES):
        return False
    return relative.startswith(SECRET_FOLDERS) or any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_PATTERNS)


def is_excluded(relative: str) -> bool:
    """Caches, virtual environments and compiled files: rebuilt on the new machine, never copied."""
    parts = relative.split("/")
    return (any(part in EXCLUDED_DIRS for part in parts[:-1]) or relative.startswith(EXCLUDED_PREFIXES) or relative.endswith(EXCLUDED_SUFFIXES)
            or any(part.endswith(".egg-info") for part in parts))


def list_untracked(root: Path, run: Callable[..., tuple[int, str]], *, allow_dirty: bool) -> list[str]:
    """Every file git does not carry in the bundle: ignored and untracked ones, and with `allow_dirty` the modified tracked ones too."""
    names: list[str] = []
    commands = [["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"], ["git", "ls-files", "--others", "--exclude-standard", "-z"]]
    if allow_dirty:
        commands.append(["git", "diff", "--name-only", "-z", "HEAD"])
    for command in commands:
        code, out = run(command, cwd=root)
        if code != 0:
            raise TransferError(f"`{' '.join(command[:3])}` failed: {out.strip()[:200]}")
        names += [name for name in out.split("\0") if name]
    return sorted(dict.fromkeys(name.replace("\\", "/") for name in names))


def sha256_copy(source: Path, destination: Path | None) -> str:
    """The file's sha256, copying it to `destination` in the same pass (None: hash only)."""
    digest = hashlib.sha256()
    handle_out = None
    if destination is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle_out = destination.open("wb")
    try:
        with source.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
                if handle_out is not None:
                    handle_out.write(chunk)
    finally:
        if handle_out is not None:
            handle_out.close()
    if destination is not None:
        shutil.copystat(source, destination)
    return digest.hexdigest()


def _file_entries(root: Path, names: Iterable[str], area: str, *, include_secrets: bool, only: Sequence[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """The manifest rows of `names` under `root`, and the secrets left out. `only` keeps the paths under any of its prefixes."""
    entries, skipped = [], []
    prefixes = tuple(prefix.replace("\\", "/").rstrip("/") for prefix in only)
    for name in names:
        if is_excluded(name) or (prefixes and not any(name == prefix or name.startswith(prefix + "/") for prefix in prefixes)):
            continue
        secret = area == "repo" and is_secret(name)
        path = root / name
        if not path.is_file():
            continue
        if secret and not include_secrets:
            skipped.append(name)
            continue
        entries.append({"path": name, "area": area, "size": path.stat().st_size, "secret": secret})
    return entries, skipped


def _walk(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()) if folder.is_dir() else []


def plan_export(root: Path, *, run: Callable[..., tuple[int, str]], home: Path, include_secrets: bool, only: Sequence[str], allow_dirty: bool, include_claude: bool) -> dict[str, Any]:
    """What `aq migrate export` would carry: manifest rows per area, the secrets it leaves out, and warnings."""
    warnings = []
    code, out = run(["git", "worktree", "list", "--porcelain"], cwd=root)
    extra = [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")][1:] if code == 0 else []
    if extra:
        warnings.append(f"extra git worktrees are not carried: {', '.join(extra)}")
    repo, skipped = _file_entries(root, list_untracked(root, run, allow_dirty=allow_dirty), "repo", include_secrets=include_secrets, only=only)
    entries = list(repo)
    aq_home = home / ".aq"
    entries += _file_entries(aq_home, [name for name in _walk(aq_home) if not name.startswith(("hardware/", "migrate/"))], "aq_home", include_secrets=True, only=())[0]
    key = claude_project_key(root)
    if include_claude:
        claude = home / ".claude"
        names = [name for name in _walk(claude) if name.startswith((f"projects/{key}/", "plans/"))]
        entries += _file_entries(claude, names, "claude", include_secrets=True, only=())[0]
    return {"entries": entries, "secrets_skipped": skipped, "warnings": warnings, "claude_key": key}


def export_transfer(root: Path, destination: Path, *, include_secrets: bool = False, only: Sequence[str] = (), allow_dirty: bool = False, include_claude: bool = True,
                    dry_run: bool = False, run: Callable[..., tuple[int, str]] = dev.run_capture, home: Path | None = None,
                    disk_usage: Callable[[Path], Any] = shutil.disk_usage, log: Callable[[str], None] = lambda line: None) -> dict[str, Any]:
    """Copies the untracked state to `destination/aq-transfer/` with a sha256 manifest, and a git bundle of every branch."""
    home = home or Path.home()
    code, dirty = run(["git", "status", "--porcelain"], cwd=root)
    if code != 0:
        raise TransferError(f"git status failed: {dirty.strip()[:200]}")
    if dirty.strip() and not allow_dirty:
        raise TransferError("the working tree has uncommitted changes: commit them (the bundle carries commits only) or pass --allow-dirty to copy them as files")
    plan = plan_export(root, run=run, home=home, include_secrets=include_secrets, only=only, allow_dirty=allow_dirty, include_claude=include_claude)
    entries = plan["entries"]
    total = sum(entry["size"] for entry in entries)
    by_area: dict[str, dict[str, int]] = {}
    for entry in entries:
        top = entry["path"].split("/", 1)[0]
        row = by_area.setdefault(f"{entry['area']}:{top}", {"files": 0, "bytes": 0})
        row["files"] += 1
        row["bytes"] += entry["size"]
    summary = {"dest": str(destination / TRANSFER_DIR), "files": len(entries), "bytes": total, "by_folder": by_area, "secrets_skipped": plan["secrets_skipped"],
               "warnings": plan["warnings"], "dry_run": dry_run, "bundle": None, "manifest": None}
    if dry_run:
        return summary
    transfer = destination / TRANSFER_DIR
    transfer.mkdir(parents=True, exist_ok=True)
    free = disk_usage(transfer).free
    if free < total * 1.05:
        raise TransferError(f"{destination} has {free / GIB:.1f} GB free; the transfer needs {total * 1.05 / GIB:.1f} GB")
    code, out = run(["git", "bundle", "create", str(transfer / "repo.bundle"), "--all"], cwd=root)
    if code != 0:
        raise TransferError(f"git bundle failed: {out.strip()[:200]}")
    sources = {"repo": root, "aq_home": home / ".aq", "claude": home / ".claude"}
    for index, entry in enumerate(entries, 1):
        source = sources[entry["area"]] / entry["path"]
        target = transfer / entry["area"] / entry["path"]
        if target.is_file() and target.stat().st_size == entry["size"] and sha256_copy(target, None) == sha256_copy(source, None):
            entry["sha256"] = sha256_copy(target, None)
        else:
            entry["sha256"] = sha256_copy(source, target)
        if index % 500 == 0:
            log(f"{index}/{len(entries)} files")
    code, head = run(["git", "rev-parse", "HEAD"], cwd=root)
    manifest = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "source_root": str(root.resolve()), "source_home": str(home), "claude_key": plan["claude_key"],
                "git_head": head.strip() if code == 0 else None, "python": platform.python_version(), "files": entries}
    manifest_path = transfer / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8", newline="\n")
    (transfer / "README.txt").write_text(
        "Aether Quant transfer.\nOn the new machine, in the project folder:\n  aq migrate import --source <this folder> --repo <project folder> --yes\n  aq migrate verify --manifest <this folder>\\manifest.json\n",
        encoding="utf-8", newline="\n")
    return {**summary, "bundle": str(transfer / "repo.bundle"), "manifest": str(manifest_path)}


def remap_text(text: str, replacements: Mapping[str, str]) -> str:
    """`replacements` applied to `text`, each old path in both its slash styles."""
    for old, new in replacements.items():
        for style_old, style_new in ((old, new), (old.replace("\\", "/"), new.replace("\\", "/")), (old.replace("/", "\\"), new.replace("/", "\\"))):
            text = text.replace(style_old, style_new)
    return text


def _read_manifest(source: Path) -> tuple[dict[str, Any], Path]:
    transfer = source / TRANSFER_DIR if (source / TRANSFER_DIR).is_dir() else source
    manifest = transfer / "manifest.json"
    if not manifest.is_file():
        raise TransferError(f"no manifest.json in {source}: point --source at the folder `aq migrate export` wrote")
    return json.loads(manifest.read_text(encoding="utf-8")), transfer


def import_transfer(source: Path, repo: Path, *, home: Path | None = None, yes: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Checks every copied file's sha256, then puts the repo files in `repo`, `~/.aq` and Claude Code's memory (remapped to this path's key) in place."""
    home = home or Path.home()
    manifest, transfer = _read_manifest(source)
    problems = []
    for entry in manifest["files"]:
        path = transfer / entry["area"] / entry["path"]
        if not path.is_file():
            problems.append(f"missing: {entry['area']}/{entry['path']}")
        elif sha256_copy(path, None) != entry["sha256"]:
            problems.append(f"corrupt: {entry['area']}/{entry['path']}")
    if problems:
        raise TransferError(f"{len(problems)} file(s) failed their sha256 check, nothing was written: " + "; ".join(problems[:5]))
    new_key = claude_project_key(repo)
    replacements = {manifest["source_root"]: str(repo.resolve()), manifest["source_home"]: str(home)}
    old_prefix = f"projects/{manifest['claude_key']}/"
    targets: list[tuple[dict[str, Any], Path, bool]] = []  # (manifest row, destination, whether the text is rewritten for the new paths)
    for entry in manifest["files"]:
        if entry["area"] == "repo":
            targets.append((entry, repo / entry["path"], False))
        elif entry["area"] == "aq_home":
            targets.append((entry, home / ".aq" / entry["path"], False))
        else:
            in_old_key = entry["path"].startswith(old_prefix)
            targets.append((entry, home / ".claude" / entry["path"], not in_old_key and entry["path"].endswith(".md")))  # the old key's folder is kept as it was
            if in_old_key and new_key != manifest["claude_key"]:
                targets.append((entry, home / ".claude" / "projects" / new_key / entry["path"][len(old_prefix):], entry["path"].endswith(".md")))

    def wanted(entry: dict[str, Any], rewrite: bool) -> bytes | None:
        """The bytes a rewritten target must hold (None: the copied file's own bytes)."""
        if not rewrite:
            return None
        return remap_text((transfer / entry["area"] / entry["path"]).read_text(encoding="utf-8", errors="replace"), replacements).encode("utf-8")

    def current(entry: dict[str, Any], target: Path, rewrite: bool) -> bool:
        """The target already holds what the import would write."""
        if not target.is_file():
            return False
        expected = wanted(entry, rewrite)
        return sha256_copy(target, None) == (entry["sha256"] if expected is None else hashlib.sha256(expected).hexdigest())

    conflicts = [str(target) for entry, target, rewrite in targets if target.is_file() and not current(entry, target, rewrite)]
    result = {"files": len(manifest["files"]), "targets": len(targets), "conflicts": conflicts, "claude_key": new_key, "dry_run": dry_run, "written": 0, "skipped": 0}
    if dry_run:
        return result
    if conflicts and not yes:
        raise TransferError(f"{len(conflicts)} existing file(s) differ from the transfer's (first: {conflicts[0]}): pass --yes to overwrite them")
    for entry, target, rewrite in targets:
        if current(entry, target, rewrite):
            result["skipped"] += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = wanted(entry, rewrite)
        if expected is None:
            shutil.copy2(transfer / entry["area"] / entry["path"], target)
        else:
            target.write_bytes(expected)
        result["written"] += 1
    report = home / ".aq" / "migrate" / f"import-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({**result, "source": str(source), "repo": str(repo)}, indent=1), encoding="utf-8", newline="\n")
    return {**result, "report": str(report)}


def verify_transfer(manifest_path: Path, repo: Path) -> dict[str, Any]:
    """Rehashes every repo file of the manifest in place: {"checked", "missing", "different"}."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    missing, different, checked = [], [], 0
    for entry in manifest["files"]:
        if entry["area"] != "repo":
            continue
        path = repo / entry["path"]
        checked += 1
        if not path.is_file():
            missing.append(entry["path"])
        elif sha256_copy(path, None) != entry["sha256"]:
            different.append(entry["path"])
    return {"checked": checked, "missing": missing, "different": different, "ok": not missing and not different}


def _human(size: float) -> str:
    return f"{size / GIB:.2f} GB"


def cmd_migrate_export(args: argparse.Namespace) -> int:
    try:
        result = export_transfer(ROOT_DIR, Path(args.dest), include_secrets=args.include_secrets, only=args.only or (), allow_dirty=args.allow_dirty,
                                 include_claude=not args.no_claude, dry_run=args.dry_run, log=lambda line: print(line, file=sys.stderr))
    except TransferError as error:
        print(f"aq migrate export: {error}", file=sys.stderr)
        return dev.EXIT_FAIL

    def render(data: Mapping[str, Any]) -> str:
        lines = [f"{'would copy' if data['dry_run'] else 'copied'} {data['files']} files, {_human(data['bytes'])} to {data['dest']}"]
        lines += [f"  {name:<28}{row['files']:>8} files {_human(row['bytes']):>12}" for name, row in sorted(data["by_folder"].items(), key=lambda item: -item[1]["bytes"])]
        lines += [f"copy by hand (secrets): {name}" for name in data["secrets_skipped"]] + [f"warning: {warning}" for warning in data["warnings"]]
        return "\n".join(lines)

    dev.emit(result, args.json, render)
    return dev.EXIT_OK


def cmd_migrate_import(args: argparse.Namespace) -> int:
    repo = Path(args.repo) if args.repo else ROOT_DIR
    try:
        result = import_transfer(Path(args.source), repo, yes=args.yes, dry_run=args.dry_run)
    except TransferError as error:
        print(f"aq migrate import: {error}", file=sys.stderr)
        return dev.EXIT_USAGE if "--yes" in str(error) else dev.EXIT_FAIL
    dev.emit(result, args.json, lambda data: (f"would write {data['targets']} files ({len(data['conflicts'])} differ from the transfer's)" if data["dry_run"]
                                              else f"wrote {data['written']}, left {data['skipped']} identical files; Claude memory is under project key {data['claude_key']}\n"
                                                   "next: aq migrate verify --manifest <transfer>/manifest.json, aq doctor, aq hardware verify"))
    return dev.EXIT_OK


def cmd_migrate_verify(args: argparse.Namespace) -> int:
    try:
        result = verify_transfer(Path(args.manifest), Path(args.repo) if args.repo else ROOT_DIR)
    except (OSError, ValueError, KeyError) as error:
        print(f"aq migrate verify: {error}", file=sys.stderr)
        return dev.EXIT_FAIL
    dev.emit(result, args.json, lambda data: f"{data['checked']} files checked: " + ("all identical" if data["ok"] else f"{len(data['missing'])} missing, {len(data['different'])} different "
                                                                                                    f"(first: {(data['missing'] + data['different'])[0]})"))
    return dev.EXIT_OK if result["ok"] else dev.EXIT_FAIL


# ---------------------------------------------------------------------------
# aq doctor's machine checks
# ---------------------------------------------------------------------------


def machine_checks(hardware: Mapping[str, Any]) -> list[dict[str, str]]:
    """The doctor's CPU, GPU, torch, profile and Docker checks, each {name, status, detail, fix}."""
    cpu, gpu, torch, docker = hardware["cpu"], hardware.get("gpu"), hardware.get("torch") or {}, hardware.get("docker") or {}
    checks = [{"name": "CPU", "status": "ok", "detail": f"{cpu['physical']} cores, {cpu['logical']} threads", "fix": ""}]
    gaps = [hint for hint in hardware_hints(hardware) if "GPU" in hint or "torch" in hint or "driver" in hint]
    if gpu:
        status = "ok" if torch.get("cuda_available") and not gaps else "warn"
        checks.append({"name": "GPU", "status": status, "detail": f"{gpu['name']}, {gpu['vram_gb']} GB, driver {gpu['driver']}" + (f"; torch {torch['version']}" if torch.get("installed") else ""),
                       "fix": gaps[0] if gaps else ""})
    else:
        checks.append({"name": "GPU", "status": "skip", "detail": "no NVIDIA GPU: training runs on the CPU", "fix": ""})
    profile = hardware["profile"]
    checks.append({"name": "compute profile", "status": "fail" if profile.get("error") else "ok", "detail": profile["error"] or (str(profile["values"]) if profile["values"] is not None else "none (CPU, fp32)"),
                   "fix": "aq hardware profile --clear" if profile.get("error") else ""})
    if docker.get("present") and docker.get("memory_gb") is not None and hardware_class(hardware) == "workstation":
        checks.append({"name": "Docker memory", "status": "ok" if docker["memory_gb"] >= 8 else "warn", "detail": f"{docker['memory_gb']} GB", "fix": "raise [wsl2] memory in %USERPROFILE%\\.wslconfig"})
    return checks


# ---------------------------------------------------------------------------
# parsers
# ---------------------------------------------------------------------------


def register(subparsers) -> None:
    hardware = dev._parser(subparsers, "hardware", "What this machine trains with: show it, prove it works (the GPU arrival check), set its default compute profile",
                           "aq hardware show", "aq hardware verify --cpu-only", "aq hardware profile --set workstation")
    hardware_sub = hardware.add_subparsers(dest="hardware_command", required=True, parser_class=type(hardware))
    show = dev._parser(hardware_sub, "show", "CPU, RAM, GPU, torch's CUDA build, Docker and the compute profile, with a hint per gap", "aq hardware show", "aq hardware show --json")
    dev.add_json_flag(show)
    show.set_defaults(func=cmd_hardware_show)
    verify = dev._parser(hardware_sub, "verify", "The arrival proof: CUDA, arch list, matmul, bf16 step, a training run per device, torch.compile, a checkpoint from GPU to CPU (exit 1 on a failure)",
                         "aq hardware verify", "aq hardware verify --cpu-only --quick", "aq hardware verify --out verify.json --json")
    verify.add_argument("--cpu-only", action="store_true", help="Skip the GPU checks and run the rest on the CPU (proves the plumbing anywhere)")
    verify.add_argument("--quick", action="store_true", help="A smaller synthetic training run")
    verify.add_argument("--out", default=None, metavar="FILE", help="Write the report here (default: ~/.aq/hardware/<host>-verify.json)")
    dev.add_json_flag(verify)
    verify.set_defaults(func=cmd_hardware_verify)
    profile = dev._parser(hardware_sub, "profile", "Show, write or clear ~/.aq/compute.json: the compute options every training uses unless a flag says otherwise",
                          "aq hardware profile", "aq hardware profile --set workstation --dry-run", "aq hardware profile --clear")
    profile.add_argument("--set", choices=["workstation", "default"], default=None, help="workstation: cuda, bf16, resident data, cuDNN benchmark, dataset cache; default: remove the file")
    profile.add_argument("--clear", action="store_true", help="Delete the profile file")
    dev.add_yes_flag(profile)
    dev.add_dry_run_flag(profile)
    dev.add_json_flag(profile)
    profile.set_defaults(func=cmd_hardware_profile)

    migrate = dev._parser(subparsers, "migrate", "Move a project's untracked state to another machine: data, the vault, ~/.aq and Claude Code's memory, with sha256 checks",
                          "aq migrate export --dest E:\\ --dry-run", "aq migrate import --source E:\\ --repo D:\\aether --yes", "aq migrate verify --manifest E:\\aq-transfer\\manifest.json")
    migrate_sub = migrate.add_subparsers(dest="migrate_command", required=True, parser_class=type(migrate))
    export = dev._parser(migrate_sub, "export", "Copy every gitignored file, the vault, ~/.aq and Claude Code's memory to DEST/aq-transfer with a manifest, plus a git bundle",
                         "aq migrate export --dest E:\\ --dry-run", "aq migrate export --dest E:\\ --include-secrets")
    export.add_argument("--dest", required=True, metavar="DIR", help="The drive or folder to write aq-transfer/ into")
    export.add_argument("--include-secrets", action="store_true", help="Also copy .env files, lean.live*.json, accounts.json, state/, secrets/ and key files (the drive then holds secrets)")
    export.add_argument("--no-claude", action="store_true", help="Leave Claude Code's memory and plans out")
    export.add_argument("--only", action="append", metavar="PATH", help="Copy only the repo files under PATH (repeatable)")
    export.add_argument("--allow-dirty", action="store_true", help="Copy the uncommitted changes as files instead of refusing (the bundle carries commits only)")
    dev.add_dry_run_flag(export)
    dev.add_json_flag(export)
    export.set_defaults(func=cmd_migrate_export)
    imported = dev._parser(migrate_sub, "import", "Check every file's sha256, then put the transfer in place; Claude Code's memory moves to this path's project key",
                           "aq migrate import --source E:\\ --repo D:\\aether --dry-run", "aq migrate import --source E:\\ --yes")
    imported.add_argument("--source", required=True, metavar="DIR", help="The folder export wrote (the one holding aq-transfer/, or aq-transfer itself)")
    imported.add_argument("--repo", default=None, metavar="DIR", help="The project folder to fill (default: this checkout)")
    dev.add_yes_flag(imported)
    dev.add_dry_run_flag(imported)
    dev.add_json_flag(imported)
    imported.set_defaults(func=cmd_migrate_import)
    check = dev._parser(migrate_sub, "verify", "Rehash every repo file of a transfer's manifest in place (exit 1 if any is missing or different)",
                        "aq migrate verify --manifest E:\\aq-transfer\\manifest.json", "aq migrate verify --manifest m.json --repo D:\\aether --json")
    check.add_argument("--manifest", required=True, metavar="FILE", help="The transfer's manifest.json")
    check.add_argument("--repo", default=None, metavar="DIR", help="The project folder to check (default: this checkout)")
    dev.add_json_flag(check)
    check.set_defaults(func=cmd_migrate_verify)
