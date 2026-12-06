"""`aq` — a thin convenience CLI wrapping Aether Quant's day-to-day commands.

Matches this codebase's existing CLI convention exactly (see
`retraining/orchestrator.py`'s `argparse` + `subparsers.add_parser(...)`
shape) - a single-file dispatcher, not a framework. Every subcommand other
than `trade-lock` and `fetch` is a thin `subprocess.run(...)` wrapper around
a command that already exists and is already documented elsewhere
(README.md, development/infrastructure.md) - no logic is reimplemented
here, this file only saves typing. `trade-lock` and `fetch` are the two
exceptions: they call `risk/manual_override.py` and
`data_pipeline/fetch.py` directly, in-process, no subprocess.

Deliberately scoped for v1 - wraps the commands already in daily use, not
every command mentioned anywhere in the project. Designed to be extended
incrementally: add a new `subparsers.add_parser(...)` block plus one `elif`
branch in `main()` for each new command, following the existing pattern.

Install once (registers the `aq` command on PATH inside the active venv):
    pip install -e .
Then:
    aq --help
"""

from __future__ import annotations

import argparse
import copy
import difflib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date
from importlib.metadata import version as installed_version
from pathlib import Path

from retraining import compute as compute_lib

# Heavy modules load on first use (`aq --help` used to import pandas through data_pipeline.fetch, 5.7 s on the 4 GB PC).
# A name reads through `_lazy(name)`, which honours a value a test has set on this module first.
_LAZY_NAMES = {
    "fetch_adhoc_asset": "data_pipeline.fetch", "IBNotConfiguredError": "data_pipeline.ib_backfill", "attempt_connection": "data_pipeline.ib_backfill",
    "connect_ib": "data_pipeline.ib_backfill", "disconnect_ib": "data_pipeline.ib_backfill", "fetch_future_historical_bars": "data_pipeline.ib_backfill",
    "fetch_option_historical_bars": "data_pipeline.ib_backfill", "ib_readiness_status": "data_pipeline.ib_backfill",
    "load_futures_contract_specs": "data_pipeline.ib_backfill", "secret_env": "execution.secrets_io",
    "read_kill_switch_manual_override": "risk.manual_override", "read_manual_trade_lock_override": "risk.manual_override",
    "write_kill_switch_manual_override": "risk.manual_override", "write_manual_trade_lock_override": "risk.manual_override",
}
_FETCH_ASSET_CLASSES = ("crypto", "stock", "futures", "options", "forex")  # data_pipeline.fetch.ASSET_CLASSES (a test keeps them equal)


def __getattr__(name: str):
    if name in _LAZY_NAMES:
        import importlib

        value = getattr(importlib.import_module(_LAZY_NAMES[name]), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'aq_cli' has no attribute {name!r}")


def _lazy(name: str):
    return globals()[name] if name in globals() else __getattr__(name)


IB_ASSET_CLASSES = ("futures", "options")

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
LEAN_JSON_PATH = ROOT_DIR / "lean.json"
WEBUI_DIR = ROOT_DIR / "webui"
README_PATH = ROOT_DIR / "README.md"
ML_DIR = ROOT_DIR / "ml"
FORMAL_DIR = ROOT_DIR / "formal"
FORMAL_CASES_DIR = ROOT_DIR / "aether_quant" / "_formal_cases"

PACKAGE_NAME = "aether-quant"
UPDATE_CACHE_PATH = Path.home() / ".aq" / "update_check.json"
UPDATE_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
UPDATE_CHECK_TIMEOUT_SECONDS = 2

# `lean backtest .` resolves quantconnect/lean:latest by default when no
# --image is given - a MUTABLE tag, so Docker re-checks and re-pulls
# whatever layers changed on every single run, even against an already-
# fully-cached local image (confirmed directly: a ~42.5GB re-pull kicked
# off on this exact machine because Docker Hub's `latest` had moved to a
# newer build than what was cached). Pinned here to a specific numbered
# QuantConnect build tag instead (confirmed to exist on Docker Hub) so
# every clone of this repo - not just this machine - gets a byte-
# identical, one-time-download engine image that never silently re-pulls.
# To intentionally move to a newer Lean engine: pull the new tag by hand
# first (`docker pull quantconnect/lean:<new-tag>`), confirm it works,
# then bump this constant - never let it drift back to `latest`.
PINNED_LEAN_ENGINE_IMAGE = "quantconnect/lean:17900"
# Local derivative used by `aq backtest` by default. It is built once from
# PINNED_LEAN_ENGINE_IMAGE and installs the packages this project needs but
# the official image does not provide (redis, httpx - see requirements/
# lean-runtime.txt). Keeping them in the image avoids Lean CLI's Windows-host
# bind mount of a generated requirements.txt file, which fails on some
# Docker Desktop setups. Tag is DERIVED from PINNED_LEAN_ENGINE_IMAGE's own
# tag, never a second hardcoded copy - _ensure_local_lean_engine_image()'s
# cache check is a `docker image inspect` on this exact tag, so if the two
# constants could drift apart, bumping the pinned base without remembering
# to bump this one too would silently keep reusing a stale local image
# built from the old base forever.
LOCAL_LEAN_ENGINE_IMAGE = f"aether-quant-lean:{PINNED_LEAN_ENGINE_IMAGE.rsplit(':', 1)[-1]}"

_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*m")


def _run(cmd: list[str], cwd: Path = ROOT_DIR, env: Mapping[str, str] | None = None) -> int:
    """Runs a command with inherited stdout/stderr (live output), returns its exit code. `env` (V6.7.3: the compute options' thread
    variables) replaces the environment only when given."""
    result = subprocess.run(cmd, cwd=str(cwd), check=False, **({"env": dict(env)} if env else {}))
    return result.returncode


def _run_with_env(cmd: list[str], env: Mapping[str, str] | None) -> int:
    """`_run`, handing it an environment only when the run asks for one (the compute options' thread variables)."""
    return _run(cmd, env=env) if env else _run(cmd)


def _find_quantconnect_lean_binary() -> str | None:
    """Plain `lean` on PATH is ambiguous on machines with `elan` (Lean 4, the
    theorem prover) installed - it ships its own `lean` binary under the same
    name as QuantConnect's Lean CLI (`pip install lean`). Disambiguate by
    checking `--version` output (Lean 4 prints "Lean (version 4...."; the
    QuantConnect CLI does not), preferring this repo's own venv first."""
    bin_dir_name = "Scripts" if sys.platform == "win32" else "bin"
    binary_name = "lean.exe" if sys.platform == "win32" else "lean"
    candidates = [str(ROOT_DIR / ".venv" / bin_dir_name / binary_name)]
    on_path = shutil.which("lean")
    if on_path:
        candidates.append(on_path)

    for candidate in candidates:
        if candidate != on_path and not Path(candidate).exists():
            continue
        try:
            # the CLI's own startup takes 20-40 s on the 4 GB dev PC under memory pressure: 30 s reported a real CLI as missing
            result = subprocess.run([candidate, "--version"], capture_output=True, text=True, timeout=120, check=False)
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            continue
        if "Lean (version" not in (result.stdout or "") + (result.stderr or ""):
            return candidate
    return None


def _ensure_local_lean_engine_image() -> bool:
    """Build the small project-specific LEAN image when it is not cached."""
    image_check = subprocess.run(
        ["docker", "image", "inspect", LOCAL_LEAN_ENGINE_IMAGE],
        cwd=str(ROOT_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, check=False,
    )
    if image_check.returncode == 0:
        return True

    dockerfile = ROOT_DIR / "Dockerfile.lean"
    if not dockerfile.is_file():
        print(f"error: missing local LEAN image definition: {dockerfile}", file=sys.stderr)
        return False

    print(
        f"Building {LOCAL_LEAN_ENGINE_IMAGE} from {PINNED_LEAN_ENGINE_IMAGE} "
        "(one-time setup; the large base image is reused)..."
    )
    return _run(
        [
            "docker",
            "build",
            "--file",
            str(dockerfile),
            "--tag",
            LOCAL_LEAN_ENGINE_IMAGE,
            "--build-arg",
            f"LEAN_BASE_IMAGE={PINNED_LEAN_ENGINE_IMAGE}",
            str(ROOT_DIR),
        ]
    ) == 0


def _parse_simple_version(value: str) -> tuple[int, ...] | None:
    """Best-effort "X.Y.Z" -> (X, Y, Z) parse. Returns None for anything that
    isn't a clean dotted-integer release version - dev/local builds (e.g.
    setuptools-scm's "0.1.dev35+gc744f9ca4.d20260704" fallback for untagged
    installs) simply never get flagged as outdated, which is the correct
    behavior here."""
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        return None


def _iso_date(value: str) -> str:
    """Validates --start/--end as strict ISO 8601 YYYY-MM-DD, matching the
    convention used everywhere else in this repo (config.json,
    yfinance_backfill.py) - rejects other formats (e.g. DD.MM.YYYY) with a
    clear error instead of a confusing downstream yfinance failure."""
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date {value!r} - expected ISO 8601 YYYY-MM-DD") from exc
    return value


def _read_update_cache() -> dict:
    if not UPDATE_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(UPDATE_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_update_cache(latest_version: str) -> None:
    UPDATE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"last_checked": time.time(), "latest_version": latest_version}
    UPDATE_CACHE_PATH.write_text(json.dumps(payload), encoding="utf-8")


def _fetch_latest_version_from_pypi() -> str | None:
    try:
        url = f"https://pypi.org/pypi/{PACKAGE_NAME}/json"
        with urllib.request.urlopen(url, timeout=UPDATE_CHECK_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload["info"]["version"]
    except Exception:
        return None


def _latest_known_version() -> str | None:
    cache = _read_update_cache()
    last_checked = cache.get("last_checked", 0)
    if time.time() - last_checked < UPDATE_CHECK_INTERVAL_SECONDS:
        return cache.get("latest_version")

    # Update the cache timestamp even on a failed fetch, so an offline user
    # doesn't pay the network timeout again on every single command - only
    # once per interval.
    latest = _fetch_latest_version_from_pypi()
    _write_update_cache(latest or cache.get("latest_version", ""))
    return latest or cache.get("latest_version")


def check_for_update() -> None:
    """Prints a one-line notice to stderr if a newer aether-quant release is
    available on PyPI. Never raises, never blocks a real command by more
    than the short network timeout, and only actually checks PyPI once per
    24h (cached in ~/.aq/update_check.json). Opt out with
    AQ_SKIP_UPDATE_CHECK=1 (e.g. for CI/scripted usage)."""
    if os.environ.get("AQ_SKIP_UPDATE_CHECK"):
        return
    try:
        installed = installed_version(PACKAGE_NAME)
        latest = _latest_known_version()
        if not latest:
            return
        installed_tuple = _parse_simple_version(installed)
        latest_tuple = _parse_simple_version(latest)
        if installed_tuple is None or latest_tuple is None:
            return
        if installed_tuple < latest_tuple:
            print(
                f"aq: a newer version is available ({latest}, you have {installed}) - "
                f"upgrade with: pip install --upgrade {PACKAGE_NAME}",
                file=sys.stderr,
            )
    except Exception:
        pass


TRAIN_RUNS_DIR: Path | None = None  # the run folders' root; tests point it at a temporary folder
MULTITASK_OBJECTIVES = ("mse", "soft_spearman", "listnet")
TRAIN_SETTINGS = (
    "dataset_only", "init_only", "experts_only", "candidate", "gating_only", "multitask_only", "sequence_only", "topology_only",
    "strategy_selector_only", "rl_sizing_only", "walk_forward", "step_days", "mode", "include_multitask", "include_sequence", "metrics",
    "resume_run_id", "seed", "ranking_objective", "memory_profile",
    *compute_lib.OPTION_NAMES, "window_jobs",
)


TRAIN_COMPANIONS = {
    "step_days": ("walk_forward",), "mode": ("walk_forward",), "include_multitask": ("walk_forward",), "include_sequence": ("walk_forward",),
    "resume_run_id": ("walk_forward",), "metrics": ("walk_forward",), "seed": ("multitask_only", "sequence_only"),
    "ranking_objective": ("multitask_only", "sequence_only"), "window_jobs": ("walk_forward",),
}


def _compute_flags(args: argparse.Namespace) -> tuple[list[str], dict[str, str] | None]:
    """The compute options of an `aq train` / `aq cycle retrain` run as trainer flags, and the thread environment they ask for (None
    when the run changes nothing). Raises ValueError for a combination that cannot run."""
    options = compute_lib.options_from_args(args)
    return compute_lib.compute_argv(options), (compute_lib.compute_env(options) if options.threads else None)


def companion_errors(args: argparse.Namespace, table: Mapping[str, Sequence[str]]) -> list[str]:
    """`--x needs --y` for each flag given without one of the flags it only works with (#417: they used to be ignored)."""
    problems = []
    for flag, parents in table.items():
        value = getattr(args, flag, None)
        if value in (None, False, [], "") or any(getattr(args, parent, None) not in (None, False, [], "") for parent in parents):
            continue
        problems.append(f"--{flag.replace('_', '-')} needs {' or '.join('--' + parent.replace('_', '-') for parent in parents)}")
    return problems


def _train_runs_dir() -> Path:
    return TRAIN_RUNS_DIR or ROOT_DIR / "ml" / "cycle"


def cmd_train(args: argparse.Namespace) -> int:
    """`aq train`: every mode records a run folder (`ml/cycle/train_<id>/`) when it starts, so `aq train --resume` continues a
    stopped run with its own settings: finished steps are skipped, a walk-forward continues its windows, the sequence trainer its
    checkpoint (V6.6.10). `--init-only` takes seconds and keeps no folder."""
    from retraining import run_resume

    runs = _train_runs_dir()
    if getattr(args, "list_runs", False):
        rows = run_resume.list_runs(runs, ["train_", "retrain_"], last_step="report")
        print(json.dumps(rows, indent=2, default=str) if getattr(args, "json", False) else run_resume.render_runs(rows))
        return 0
    problems = companion_errors(args, TRAIN_COMPANIONS)
    if problems:
        print("aq train: " + "; ".join(problems), file=sys.stderr)
        return 2
    try:
        _compute_flags(args)
    except ValueError as error:
        print(f"aq train: {error}", file=sys.stderr)
        return 2
    if getattr(args, "dry_run", False):
        mode = next((name for name in TRAIN_SETTINGS[:11] if getattr(args, name, False)), "full pipeline")
        settings = {name: getattr(args, name, None) for name in TRAIN_SETTINGS if getattr(args, name, None) not in (None, False)}
        print(f"aq train would run: {mode} with {settings or 'the config.json defaults'}")
        return 0
    resume = getattr(args, "resume", None)
    folder: Path | None = None
    if resume:
        folder = run_resume.find_resumable(runs, "train_", None if resume == "latest" else resume)
        if folder is None:
            print("aq train --resume: no stopped `aq train` run to continue (`aq train --list-runs` lists them)", file=sys.stderr)
            return 1
        record = run_resume.read_json(folder / run_resume.RECORD, {}) or {}
        if record.get("finished"):
            print(f"aq train --resume: run {folder.name[len('train_'):]} already finished")
            return 0
        # the recorded settings win, except a compute option given on the resume command: a GPU run may continue on the CPU
        given = {name: getattr(args, name) for name in (*compute_lib.OPTION_NAMES, "window_jobs") if getattr(args, name, None) is not None}
        args = argparse.Namespace(**{**vars(args), **record.get("settings", {}), **given})
        done = run_resume.done_steps(folder)
        print(f"aq train: resuming run {folder.name[len('train_'):]}" + (f" (done: {', '.join(done)})" if done else ""))
    elif not getattr(args, "init_only", False):
        folder = runs / f"train_{run_resume.new_run_id()}"
        run_resume.start_record(folder, {"settings": {name: getattr(args, name, None) for name in TRAIN_SETTINGS}, "version_ids": {}})
        print(f"aq train: run {folder.name[len('train_'):]} (after a stop: aq train --resume)")
    code = _train_steps(args, folder, resumed=bool(resume))
    if code == 0 and folder is not None:
        run_resume.update_record(folder, finished=True)
    return code


def _profile_flag(memory_profile: str) -> list[str]:
    return ["--memory-profile", memory_profile] if memory_profile and memory_profile != "standard" else []


def _train_step(folder: Path | None, step: str, action: Callable[[], int]) -> int:
    """One step of a recorded run: skipped when the run finished it before, marked done when it exits 0."""
    from retraining import run_resume

    if folder is not None and step in run_resume.done_steps(folder):
        print(f"aq train: {step} finished before - skipped")
        return 0
    code = action()
    if code == 0 and folder is not None:
        run_resume.mark_done(folder, step, code)
    return code


def _train_version_id(folder: Path | None, step: str, prefix: str) -> str:
    """A step's version id, kept in the run's record so a resumed step writes into the same version folder (and finds its checkpoint)."""
    from retraining import run_resume

    assert folder is not None, "only --init-only runs without a folder, and it trains no versioned step"
    record = run_resume.read_json(folder / run_resume.RECORD, {}) or {}
    version_ids = record.get("version_ids") or {}
    if step not in version_ids:
        version_ids[step] = f"{prefix}-{uuid.uuid4()}"
        run_resume.update_record(folder, version_ids=version_ids)
    return version_ids[step]


def _train_steps(args: argparse.Namespace, folder: Path | None, *, resumed: bool = False) -> int:
    seed = getattr(args, "seed", None)
    ranking_objective = getattr(args, "ranking_objective", None)
    profile = getattr(args, "memory_profile", None) or "standard"
    try:
        compute, compute_environment = _compute_flags(args)
    except ValueError as error:
        print(f"aq train: {error}", file=sys.stderr)
        return 2
    if getattr(args, "multitask_only", False) and ranking_objective not in (None, *MULTITASK_OBJECTIVES):
        print(f"aq train: --ranking-objective {ranking_objective} needs the sequence trainer's row context (--sequence-only); "
              f"the multitask trainer takes {', '.join(MULTITASK_OBJECTIVES)}", file=sys.stderr)
        return 2

    def gating() -> int:
        return _train_gating_only(version_id=_train_version_id(folder, "gating", "gating-only"), memory_profile=profile, compute=compute, env=compute_environment)

    def multitask() -> int:
        return _train_multitask_only(seed=seed, ranking_objective=ranking_objective, version_id=_train_version_id(folder, "multitask", "multitask-only"),
                                     memory_profile=profile, compute=compute, env=compute_environment)

    def sequence() -> int:
        return _train_sequence_only(seed=seed, ranking_objective=ranking_objective, version_id=_train_version_id(folder, "sequence", "sequence-only"),
                                    memory_profile=profile, resume=resumed, compute=compute, env=compute_environment)

    for flag, step, action in (
        ("gating_only", "gating", gating), ("multitask_only", "multitask", multitask), ("sequence_only", "sequence", sequence),
        ("topology_only", "topology", _train_topology_only), ("strategy_selector_only", "strategy_selector", _train_strategy_selector_only),
        ("rl_sizing_only", "rl_sizing", _train_rl_sizing_only),
    ):
        if getattr(args, flag, False):
            return _train_step(folder, step, action)
    cmd = [sys.executable, "train.py"]
    # A fully bare `aq train` (no scope flag at all) is the only case that
    # chains gating/multitask/sequence training on top of train.py's own
    # baseline+experts run below - --dataset-only/--init-only/--experts-only/
    # --candidate/--walk-forward all still mean exactly what they say and stop there.
    candidate = getattr(args, "candidate", False)
    bare_run = not (args.dataset_only or args.init_only or args.experts_only or args.walk_forward or candidate)
    if args.dataset_only:
        cmd.append("--dataset-only")
    elif args.init_only:
        cmd.append("--init-only")
    elif args.experts_only:
        cmd.append("--experts-only")
    elif candidate:
        version_id = _train_version_id(folder, "candidate", "candidate")
        cmd += ["--candidate", "--version-id", version_id]
    elif args.walk_forward:
        cmd.append("--walk-forward")
        if args.step_days is not None:
            cmd += ["--step-days", str(args.step_days)]
        if args.mode is not None:
            cmd += ["--mode", args.mode]
        if getattr(args, "include_multitask", False):
            cmd.append("--include-multitask")
        if getattr(args, "include_sequence", False):
            cmd.append("--include-sequence")
        if getattr(args, "metrics", None) is not None:
            cmd += ["--metrics", args.metrics]
        resume_run_id = getattr(args, "resume_run_id", None)
        if folder is not None:
            # train.py writes the walk-forward's id here before its first window; a resumed run continues that run's windows
            id_file = folder / "walk_forward_run_id"
            if resume_run_id is None and id_file.exists():
                resume_run_id = id_file.read_text(encoding="utf-8").strip() or None
            cmd += ["--run-id-file", str(id_file)]
        if resume_run_id is not None:
            cmd += ["--resume-run-id", resume_run_id]
    if profile != "standard" and not args.init_only:
        cmd += ["--memory-profile", profile]
    if not args.init_only and not args.dataset_only:
        cmd += compute
        if getattr(args, "window_jobs", None) is not None and args.walk_forward:
            cmd += ["--window-jobs", str(args.window_jobs)]

    returncode = _train_step(folder, "train_py", lambda: _run_with_env(cmd, compute_environment))
    if returncode == 0 and candidate:
        print(f"aq train --candidate: trained into ml/versions/{version_id}/ (the active ml/ is untouched).")
    if returncode != 0 or not bare_run:
        return returncode

    # Each of these installs straight into active ml/ the same way its own
    # --gating-only/--multitask-only/--sequence-only flag does - a bare
    # `aq train` genuinely trains baseline + experts + gating + multitask +
    # sequence, not just the first two. Stops at the first failure rather
    # than silently continuing with a partially-updated active model.
    for stage_name, stage_fn in (("gating", gating), ("multitask", multitask), ("sequence", sequence)):
        returncode = _train_step(folder, stage_name, stage_fn)
        if returncode != 0:
            print(f"aq train: stopped after {stage_name} training failed (exit {returncode}).", file=sys.stderr)
            return returncode
    return 0


def _train_gating_only(version_id: str | None = None, memory_profile: str = "standard", compute: Sequence[str] = (), env: Mapping[str, str] | None = None) -> int:
    """`aq train --gating-only`: trains the learned gating blend
    (train_gating.py) and installs it straight into active ml/, mirroring
    what `train.py --experts-only` already does for the expert models.

    train_gating.py always writes to ml/versions/<version_id>/ (same
    versioned-candidate convention every other trainer in this project
    uses), so this generates a throwaway version-id, runs the trainer,
    then copies the 3 resulting artifacts into active ml/ - the same
    manual promotion-simulation step already documented for verifying this
    trainer, skipping the full retraining/validate/backtest/commit/promote
    pipeline since this is an ad-hoc, user-triggered run, not a scheduled
    candidate. `version_id` and `memory_profile` (V6.6.10) come from a recorded `aq train` run; `compute` and `env` (V6.7.3) the compute options."""
    version_id = version_id or f"gating-only-{uuid.uuid4()}"
    returncode = _run_with_env([sys.executable, "train_gating.py", "--version-id", version_id, *_profile_flag(memory_profile), *compute], env)
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = ("gating_model.json", "gating_feature_schema.json", "gating_training_metrics.json")
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --gating-only: train_gating.py exited 0 but skipped writing artifacts "
            "(likely insufficient validation/backtest rows) - active ml/ left unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --gating-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _train_multitask_only(
    seed: int | None = None, ranking_objective: str | None = None, version_id: str | None = None, memory_profile: str = "standard",
    compute: Sequence[str] = (), env: Mapping[str, str] | None = None,
) -> int:
    """`aq train --multitask-only`: trains the joint direction+magnitude+
    volatility model (train_multitask.py) and installs it straight into
    active ml/ - identical shape to _train_gating_only() above, including
    the throwaway version-id / manual promotion-simulation / "skipped must
    never look like failed" handling.

    seed/ranking_objective (V5.1 Phase 3, item 1) - passed straight
    through to train_multitask.py's own --seed/--ranking-objective flags
    when provided, the `aq`-level entry point for the seed-ensembling/
    ranking-objective-A/B workflow that previously required calling the
    script directly."""
    version_id = version_id or f"multitask-only-{uuid.uuid4()}"
    cmd = [sys.executable, "train_multitask.py", "--version-id", version_id, *_profile_flag(memory_profile), *compute]
    if seed is not None:
        cmd += ["--seed", str(seed)]
    if ranking_objective is not None:
        cmd += ["--ranking-objective", ranking_objective]
    returncode = _run_with_env(cmd, env)
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = ("multitask_model.json", "multitask_feature_schema.json", "multitask_training_metrics.json")
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --multitask-only: train_multitask.py exited 0 but skipped writing artifacts "
            "(likely insufficient train/validation/backtest rows) - active ml/ left unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --multitask-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _train_sequence_only(
    seed: int | None = None, ranking_objective: str | None = None, version_id: str | None = None, memory_profile: str = "standard",
    resume: bool = False, compute: Sequence[str] = (), env: Mapping[str, str] | None = None,
) -> int:
    """`aq train --sequence-only`: trains the Phase 2 causal-TCN sequence
    encoder (train_sequence.py) and installs it straight into active ml/ -
    identical shape to _train_multitask_only()/_train_gating_only() above.

    seed/ranking_objective - see _train_multitask_only()'s identical
    docstring. `resume` (V6.6.10, a resumed `aq train` run): continue from the version's per-epoch checkpoint (the low profile keeps one)."""
    version_id = version_id or f"sequence-only-{uuid.uuid4()}"
    cmd = [sys.executable, "train_sequence.py", "--version-id", version_id, *_profile_flag(memory_profile), *(["--resume"] if resume else []), *compute]
    if seed is not None:
        cmd += ["--seed", str(seed)]
    if ranking_objective is not None:
        cmd += ["--ranking-objective", ranking_objective]
    returncode = _run_with_env(cmd, env)
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = ("sequence_model.json", "sequence_feature_schema.json", "sequence_training_metrics.json")
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --sequence-only: train_sequence.py exited 0 but skipped writing artifacts "
            "(likely insufficient train/validation/backtest rows) - active ml/ left unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --sequence-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _train_topology_only() -> int:
    """`aq train --topology-only`: trains the learned topology overlay
    (train_topology.py) and installs it straight into active ml/ -
    identical shape to _train_multitask_only()/_train_gating_only()/
    _train_sequence_only() above.

    Different data source and a real prerequisite the other three
    trainers don't have: train_topology.py fits over realized trading
    outcomes pulled from Postgres (AETHER_POSTGRES_DSN env var, read by
    train_topology.py itself - no DSN plumbing needed here), and needs
    at least phase_v2.topology_learning.training.min_training_events
    (default 500) usable events from a lookback_days (default 90) window.
    That data only accumulates from runs with the full stack (Postgres +
    the audit worker) up - on a fresh checkout, or before Postgres has
    been running long enough, this is expected to hit the "skipped"
    branch below, not the "artifacts written" one. development/
    Problems.md #56 has the full offset-scale story this trainer feeds."""
    version_id = f"topology-only-{uuid.uuid4()}"
    returncode = _run([sys.executable, "train_topology.py", "--version-id", version_id])
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = ("topology_model.json", "topology_feature_schema.json", "topology_training_metrics.json")
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --topology-only: train_topology.py exited 0 but skipped writing artifacts "
            "(fewer than min_training_events realized-outcome events in the lookback window - needs "
            "Postgres up and the audit worker running long enough to accumulate them) - active ml/ left "
            "unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --topology-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _train_strategy_selector_only() -> int:
    """`aq train --strategy-selector-only`: trains the learned multi-leg
    strategy-selector model (train_strategy_selector.py, V4.7,
    development/Problems.md #29's own framing) and installs it straight
    into active ml/ - identical shape to _train_topology_only()/
    _train_multitask_only()/_train_gating_only()/_train_sequence_only()
    above.

    Different, and much harder to satisfy, prerequisite than any of the
    other four: train_strategy_selector.py fits over
    "option_strategy_outcome" experience events (Postgres,
    AETHER_POSTGRES_DSN env var), which only main.py::
    _emit_option_strategy_outcome_if_pending() can ever emit - and that
    only fires for a multi-leg OPTION position that was actually opened
    AND closed. Unlike train_topology.py (dormant only until enough
    Postgres VOLUME accumulates from an already-running system), this
    trainer has NO data source at all until real option positions
    actually trade - confirmed during scoping research that every options
    code path in this repo is still IB-unverified with zero option assets
    in the live universe. Expect the "skipped" branch below on every run
    in this environment, indefinitely - see train_strategy_selector.py's
    own module docstring for the full story."""
    version_id = f"strategy-selector-only-{uuid.uuid4()}"
    returncode = _run([sys.executable, "train_strategy_selector.py", "--version-id", version_id])
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = (
        "strategy_selector_model.json",
        "strategy_selector_feature_schema.json",
        "strategy_selector_training_metrics.json",
    )
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --strategy-selector-only: train_strategy_selector.py exited 0 but skipped writing "
            "artifacts (no option_strategy_outcome events yet - needs real option positions to have actually "
            "traded and closed) - active ml/ left unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --strategy-selector-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _train_rl_sizing_only() -> int:
    """`aq train --rl-sizing-only`: trains the offline contextual-bandit
    sizing overlay (train_rl_sizing.py, development/Problems.md #71) and
    installs it straight into active ml/ - identical shape to
    _train_topology_only()/_train_strategy_selector_only() above.

    Different, but much more tractable, prerequisite than either of those
    two: train_rl_sizing.py reads ml/datasets/{validation,backtest}_dataset.csv
    - NOT Postgres, NOT real option trades - so this can run any time a
    normal `python train.py` has already produced a multitask model and
    the standard dataset files. Requires phase1.features.input_set to
    already include Component D's 3 alt-data feature names (a retrain
    with those in the schema) - see train_rl_sizing.py's own module
    docstring for the full honest framing (full-information contextual
    bandit, NOT off-policy RL) and risk/rl_sizing.py for the abandon
    criteria this feature should be judged against before ever being
    enabled by default."""
    version_id = f"rl-sizing-only-{uuid.uuid4()}"
    returncode = _run([sys.executable, "train_rl_sizing.py", "--version-id", version_id])
    if returncode != 0:
        return returncode

    version_dir = ROOT_DIR / "ml" / "versions" / version_id
    artifact_names = ("rl_sizing_model.json", "rl_sizing_feature_schema.json", "rl_sizing_training_metrics.json")
    if any(not (version_dir / name).exists() for name in artifact_names):
        print(
            "aq train --rl-sizing-only: train_rl_sizing.py exited 0 but skipped writing artifacts "
            "(fewer than min_training_rows usable rows, or the multitask model/dataset files are missing) - "
            "active ml/ left unchanged.",
            file=sys.stderr,
        )
        return 0

    ml_dir = ROOT_DIR / "ml"
    for name in artifact_names:
        shutil.copy2(version_dir / name, ml_dir / name)
    print(f"aq train --rl-sizing-only: copied {', '.join(artifact_names)} into active ml/.")
    return 0


def _sync_doc_facts_best_effort() -> None:
    """A full `aq test` also refreshes the numbers the docs quote; a scratch README under test leaves the real docs alone."""
    if README_PATH != ROOT_DIR / "README.md":
        return
    try:
        import docs_facts

        docs_facts.sync_docs(docs_facts.tracked_docs(ROOT_DIR), docs_facts.compute_facts(ROOT_DIR), blocks=docs_facts.compute_blocks(ROOT_DIR))
    except Exception as error:
        print(f"warning: docs facts not refreshed ({error})", file=sys.stderr)


def _run_captured(cmd: list[str], cwd: Path = ROOT_DIR) -> tuple[int, str]:
    """Like _run(), but also captures combined stdout+stderr while still
    streaming it live to the terminal - used only by cmd_test, which needs
    the captured text afterward to parse the real pass/fail count for the
    README badge. Kept as its own function, separate from _run() (every
    other subprocess-wrapping command's single choke point - see this
    module's test file docstring), specifically so tests can mock this one
    choke point without silently falling through to a real subprocess call
    the way mocking only `_run` would (that exact gap previously let
    `aq test`'s own test recursively spawn a real, full pytest run on every
    invocation of the suite)."""
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    output_lines = []
    for line in process.stdout:
        print(line, end="")
        output_lines.append(line)
    process.wait()
    return process.returncode, "".join(output_lines)


# Subsystem -> tests/*.py filenames, used only when the user passes one or
# more --<subsystem> flags to filter the run. Not required to be exhaustive
# (the default, flag-less `aq test` just runs tests/ directly - marker-based
# exclusion, not this mapping, is what makes that complete) but kept
# reasonably complete so the flags are actually useful for "test every
# subsystem" one at a time. test_lean_backtest_ml_coverage.py is
# deliberately absent from every bucket - it's gated by the lean_backtest
# marker (see --lean/--full below), never by a subsystem flag.
#
# Hand-maintained, not derived from the filesystem - real drift found and
# fixed once already (~14 files, including a whole missing "audit" bucket,
# had silently fallen off every group). tests/test_aq_cli.py::
# test_subsystem_test_files_maps_every_real_test_file_to_exactly_one_bucket()
# now locks in "every real test file (except the one deliberate exclusion
# above) is in exactly one bucket" so a new test file missing from every
# bucket fails CI instead of quietly working only via the flag-less
# default run.
_SUBSYSTEM_TEST_FILES: dict[str, list[str]] = {
    "cli": [
        # V6.7.1: the developer and testing commands
        "test_aq_devtools.py", "test_aq_testtools.py",
        # V6.6.10: `aq models`
        "test_aq_models_cli.py",
        "test_aq_cli.py", "test_generate_backtest_report.py", "test_generate_evaluation_report.py", "test_readme_research.py", "test_topology_sizing_research.py", "test_ml_manifest.py",
        "test_lean_config_render.py", "test_dockerignore_secrets.py", "test_secret_scan.py",
        "test_profile_inference.py", "test_profile_subsystems.py", "test_lean_runtime_imports.py",
        "test_order_events_audit.py",
        # V5.4.7 - json_safety.py + the CLI help-surface/README-sync guards.
        "test_json_safety.py", "test_cli_help_surface.py",
        # V6.6.5
        "test_hello_world.py", "test_lite_install.py",
        # V6.6.5
        "test_notebooks.py",
        # V6.6.5
        "test_aq_accounts_cli.py",
    ],
    "lab": [
        # V6.7.1: the model lab, its datasets and features, and its commands
        "test_feature_registry.py", "test_lab_dataset.py", "test_spec.py", "test_run_registry.py", "test_report_html.py", "test_model_templates.py",
        "test_objectives.py", "test_trainer.py", "test_run_evaluation.py", "test_sweep.py", "test_explain.py", "test_model_export.py", "test_data_explore.py",
        "test_architectures.py", "test_losses.py", "test_training_utils.py", "test_aq_lab_cli.py", "test_moe_heads.py",
    ],
    "audit": [
        # V6.6.7: each module's own test file
        "test_redis_queue.py",
        "test_hash_chain.py", "test_audit_queue.py", "test_postgres_audit.py",
        "test_audit_postgres_worker.py", "test_audit_status_export.py",
    ],
    "risk": [
        "test_risk_controls.py", "test_asset_class_router.py", "test_futures_risk.py",
        "test_forex_risk.py",
        "test_order_gate.py", "test_position_sizing.py", "test_backtest_gate.py",
        "test_validation_gate.py", "test_manual_override.py", "test_rl_sizing.py",
        # V5.1 Phase 6 (production safety) - risk/kill_switch.py,
        # execution/reconciliation.py (grouped here, not a dedicated
        # "execution" bucket, alongside every other production-safety
        # risk mechanism in this list).
        "test_kill_switch.py", "test_v664_mutation_safety.py", "test_reconciliation.py",
        # V6.6.5
        "test_kelly.py", "test_vol_target.py",
    ],
    "portfolio": [
        # V6.6.7: each module's own test file
        "test_book_construction.py", "test_hrp_allocation.py", "test_book_optimizer.py", "test_v669_fixes.py", "test_model_book.py",
        "test_portfolio_book_construction.py", "test_options_strategy.py", "test_cash_sweep.py",
        "test_target_weights.py", "test_financing.py", "test_premia_signals.py", "test_daily_target_weights.py",
        "test_options_strategy_multileg.py", "test_options_arbitrage_detector.py",
        "test_options_margin_sizing.py",
        "test_options_greeks.py", "test_simulated_portfolio.py", "test_options_assignment_risk.py",
        # V5.1 Phase 1 (development/Problems.md #73) - portfolio/rank_signal.py.
        "test_rank_signal.py", "test_direction_overlay.py",
        # V5.3.5 (development/Problems.md #102) - portfolio/rolling_ic_gate.py.
        "test_rolling_ic_gate.py",
        # V5.5.0 (Problems.md #128) - portfolio/legacy_sleeve.py.
        "test_legacy_sleeve.py",
        # V5.7.0 - portfolio/forex_sleeve.py.
        "test_forex_sleeve.py",
        # V5.8.0 - portfolio/sleeve_guard.py, portfolio/class_sleeve.py.
        "test_sleeve_guard.py", "test_class_sleeve.py",
        # V6.4.4 - portfolio/trend_sleeve.py.
        "test_trend_sleeve.py",
        # V6.6.1 - portfolio/signal_construction.py, portfolio/generation_blend.py.
        "test_signal_construction.py", "test_generation_blend.py",
        # V6.6.5
        "test_neutrality.py",
    ],
    "features": [
        # V6.6.7: each module's own test file
        "test_training_splits.py", "test_wide_panel.py",
        "test_bond_features.py", "test_derivatives_macro_features.py", "test_macro_features.py",
        "test_technical_indicators.py", "test_train_bond_features.py",
        "test_train_derivatives_macro_features.py", "test_train_macro_features.py",
        "test_train_asset_class_context_features.py", "test_train_cross_sectional_features.py",
        "test_train_indicators.py", "test_alt_data_features.py", "test_train_alt_data_features.py",
        # V5.6.0 (Problems.md #135) - features/cross_asset_timing.py.
        "test_cross_asset_timing.py", "test_fx_carry.py", "test_overlap_vs_sharpe_analysis.py", "test_v560_fixes.py", "test_compare_training_variants.py", "test_make_variant_configs.py", "test_train_forex_fill_forward.py",
        # V5.1 Phase 2 (item 8 / F2) - features/cross_asset_sensitivity.py.
        "test_cross_asset_sensitivity.py", "test_train_cross_asset_sensitivity.py",
        # V5.8.0 - features/fx_signals.py.
        "test_fx_signals.py",
        # V6.4.4 - features/cross_sectional_inputs.py (ranked model inputs).
        "test_cross_sectional_inputs.py",
        # V6.4.3 - features/cross_sectional_norm.py, features/asof_beta_labels.py.
        "test_cross_sectional_norm.py", "test_asof_beta_labels.py",
    ],
    "data-pipeline": [
        # V6.6.7: each module's own test file
        "test_bar_synthesis.py", "test_cftc_cot.py", "test_edgar_facts.py", "test_factor_library.py", "test_finra_short_volume.py", "test_sec_form345.py", "test_v2_manifest.py",
        "test_sp500_membership.py", "test_binance_archive.py", "test_wide_info.py", "test_net_retry.py",
        "test_alt_data_v650.py", "test_build_pre2013_root.py", "test_fetch.py", "test_ib_backfill.py", "test_fred_backfill.py", "test_yfinance_backfill.py",
        "test_dividend_backfill.py", "test_factor_file_backfill.py", "test_filing_text.py",
        "test_refresh_lean_interest_rate.py",
        # V5.8.0 - data_pipeline/data_audit.py.
        "test_data_audit.py",
        # V6.0.0 - scripts/refresh_universe_availability.py.
        "test_refresh_universe_availability.py",
        # V6.6.5
        "test_public_candles.py",
    ],
    "webui": [
        "test_neural_network_state.py", "test_assets_status.py", "test_status_export.py",
        "test_rank_ic_monitor.py", "test_observation_metrics.py", "test_strategy_catalog.py",
        "test_api_server.py",
        "test_topology_state.py",
        # V6.6.5
        "test_dashboard_demo.py",
        # V6.6.5
        "test_auth.py", "test_auth_io.py", "test_api_auth.py",
    ],
    "ml": [
        # V6.6.7: each module's own test file
        "test_gating.py",
        "test_train_cross_sectional.py",
        # V6.0.0 - extra-horizon (rank_60d) targets and heads.
        "test_v600_extra_horizon.py",
        "test_build_holdout_dataset.py", "test_splice_holdout_dataset.py", "test_holdout_report.py", "test_v610_model_ensemble.py",
        "test_v620_model_inputs.py",
        "test_compare_datasets.py", "test_model_candidate_research.py", "test_build_legacy_probability.py",
        "test_as_live_levers.py",
        "test_expert_models.py", "test_expert_datasets.py", "test_gating_network.py", "test_train_gating.py",
        "test_train_compute.py", "test_walk_forward_jobs.py", "test_train_multitask.py", "test_train_multitask_architecture.py", "test_train_sequence.py",
        "test_train_sequence_architecture.py", "test_train_pipeline.py", "test_train_ranking_validation.py",
        "test_train_walk_forward_windows.py", "test_train_topology.py", "test_learned_topology.py",
        "test_exported_model.py", "test_market_topology.py", "test_market_regime.py", "test_regime_model_input.py",
        # V6.6.8 (#380): the C++ kernel, run under ASan/UBSan by CI's cpp-sanitizers job (skips where it is not built)
        "test_cpp_inference_kernel.py",
        "test_market_analyzer.py", "test_market_liquidity.py",
        "test_train_strategy_selector.py", "test_strategy_selector_inference.py",
        "test_parallel_inference.py", "test_train_threshold_and_early_stop.py",
        "test_train_select_model_context_columns.py", "test_train_rl_sizing.py",
        # V5.1 Phase 2 (item 5 of the roadmap) - train.py::build_residual_rank_targets().
        "test_train_residual_rank_targets.py",
        # V5.7.0 - label purge, scaler reuse, holdout config, FX carry column, rank groups, trading eligibility.
        "test_v570_training_fixes.py",
        # V5.8.0 - training-pipeline round file.
        "test_v580_training_fixes.py",
        # V5.1 Phase 3 (items 1, 10, 11) - cross-sectional batching, ranking
        # losses, optimizer/schedule/SWA/smoothing helpers.
        "test_train_cross_sectional_batching.py", "test_train_ranking_loss.py", "test_train_optimizer_and_swa.py",
        # V5.1 Phase 4 (item 4) - multi-model walk-forward subprocess/net-
        # performance-simulation helpers.
        "test_walk_forward_multimodel.py",
        # V5.2.8 (Problems.md #94) - train.py::compute_gate_friendliness_weight_by_date().
        "test_train_gate_friendliness.py",
    ],
    "retraining": [
        # V6.6.7: each module's own test file
        "test_artifacts.py", "test_orchestrator.py", "test_planning.py", "test_postgres_registry.py", "test_worker.py",
        "test_retraining_artifacts.py", "test_retraining_orchestrator.py", "test_retraining_planning.py",
        "test_retraining_postgres_registry.py", "test_retraining_worker.py", "test_trigger_worker.py",
        "test_triggers.py", "test_vault_client.py", "test_vault_commands.py", "test_vault_contract.py", "test_vault_record.py", "test_lean_backtest.py",
        "test_v2_pipeline_manifest.py", "test_run_queue.py",
        # V5.1 Phase 6 (production safety) - retraining/auto_rollback.py.
        "test_auto_rollback.py",
        # V6.6.9
        "test_artifact_pins.py",
        # V6.6.10: training on a small machine (lazy windows, profiles, the memory probe) and its CI proof
        "test_slicing.py", "test_lowmem_proof.py",
        # V6.7.3: compute options (device, precision, threads, compile, resident data)
        "test_compute.py", "test_dataset_cache.py", "test_file_lock.py", "test_parallel.py", "test_retraining_package.py", "test_train_bench.py", "test_aq_machine.py",
        # V6.6.10: resumable runs (the run folder, `aq train --resume`, `--list-runs`, `aq pipeline run --resume`)
        "test_run_resume.py", "test_aq_train_resume.py",
        # V6.6.10: the example models anyone can install (the catalog and its build)
        "test_model_catalog.py", "test_build_example_models.py",
    ],
    "notifications": ["test_telegram_alerts.py", "test_telegram_client.py", "test_telegram_worker.py", "test_postgres_telegram.py"],
    "storage": ["test_postgres_triggers.py", "test_postgres_worker.py", "test_config_cache.py", "test_runtime_config_io.py", "test_experience_queue.py"],
    "live": [
        "test_live_credentials.py", "test_live_credentials_io.py", "test_paper_readiness.py",
        "test_paper_readiness_io.py", "test_paper_readiness_report.py", "test_paper_readiness_scheduler.py",
        # V5.5.0 - main.py's order-path methods against a minimal Lean stub (the first unit coverage
        # main.py has ever had - tests/test_main_wiring.py's own docstring says what it does NOT prove).
        "test_main_wiring.py", "test_main_on_data_target_weights.py", "test_main_ensure_ready_smoke.py",
        # V6.6.5
        "test_cost_models.py",
        # V6.6.5
        "test_secrets.py", "test_secrets_io.py", "test_secrets_property.py",
        # V6.6.5
        "test_accounts.py", "test_accounts_io.py", "test_field_test.py", "test_main_accounts.py",
        # V6.6.5
        "test_accounts_parity.py",
        # V6.6.5
        "test_live_readiness.py", "test_live_readiness_io.py", "test_backup_postgres.py",
    ],
    "evaluation": [
        # V6.6.10: the multi-asset push's rules and verdicts, its stage driver
        "test_multi_asset_round.py", "test_v6610_research.py", "test_alpha_behaviour.py",
        "test_stack_round.py", "test_stack_diagnostics.py", "test_v672_research.py", "test_v672_install.py",
        "test_pipeline.py", "test_project_template.py", "test_model_cycle_row.py",
        # V6.6.9: the model book's research, its stages and the chunked dataset reader
        "test_model_book_research.py", "test_model_book_round.py", "test_dataset_io.py",
        # V6.6.7: each module's own test file
        "test_audit_runners.py", "test_benchmark_comparison.py", "test_factor_neutralization_check.py", "test_tranche_book.py", "test_wide_context.py",
        # V6.6.1 - the third round's tools, and generations that hand over.
        "test_model_audit.py", "test_walk_forward_linear.py", "test_research_round.py", "test_alpha_decay.py", "test_generation_registry.py", "test_v664_mutation_ledgers.py", "test_generation_ledger.py",
        "test_glide_calibration.py", "test_cycle_daily.py", "test_research_cycle.py", "test_cycle_retrain.py", "test_aq_cycle_cli.py", "test_cycle_lean.py",
        "test_v660_fixes.py", "test_power_analysis.py", "test_research_cells.py", "test_wide_signals.py", "test_v660_research.py", "test_v660_round2.py",
        "test_target_weights_engine.py", "test_trial_ledger.py", "test_premia_research.py", "test_v650_lean.py", "test_v650_scripts.py",
        # V6.4.3 - the research and audit tools.
        "test_research_harness.py", "test_pbo.py", "test_factor_spanning.py", "test_overfit_diagnostics.py",
        "test_leakage_audit.py", "test_research_probes.py", "test_sim_lean_calibration.py", "test_trial_registry.py",
        # V6.4.4 - the trend sleeve simulator and the alpha proof.
        "test_trend_sleeve_backtest.py", "test_alpha_proof.py", "test_gate_replica_audit.py", "test_forward_ledger.py",
        # V6.6.4 - a fourth round: crypto and filing signals, the late-session fix, property tests, the re-pin.
        "test_v664_late_session.py", "test_crypto_signals.py", "test_filing_signals.py", "test_v664_crypto_gbm.py", "test_v664_write_rounds.py", "test_v664_sanity.py",
        "test_v664_properties.py", "test_v664_eos_repin.py", "test_round_builders.py", "test_v664_register_observers.py", "test_k09_decide.py",
        "test_research_runners.py",
        "test_rank_book_simulator.py", "test_book_neutrality.py", "test_cost_model.py",
        "test_model_predictions.py", "test_evaluation_state.py", "test_sector_map.py",
        # V5.1 Phase 5 (item 9) - evaluation/ablation.py.
        "test_ablation.py",
        # V5.1 (Problems.md) - evaluation/rank_signal_calibration.py.
        "test_rank_signal_calibration.py",
        # V5.2.6 (Problems.md) - evaluation/confidence_threshold_calibration.py.
        "test_confidence_threshold_calibration.py",
        # V5.2.8 (Problems.md #94) - evaluation/kill_switch_replay.py.
        "test_kill_switch_replay.py",
        # V5.3.1 (Problems.md #34/#96) - evaluation/limit_fill_simulator.py.
        "test_limit_fill_simulator.py",
        # V5.3.5 (Problems.md #102) - evaluation/rank_ic_core.py,
        # evaluation/rolling_ic_gate_calibration.py, evaluation/
        # rolling_ic_gate_replay.py.
        "test_rank_ic_core.py", "test_rolling_ic_gate_calibration.py", "test_rolling_ic_gate_replay.py",
        # V5.3.5.3 (Problems.md #91/#100) - evaluation/feature_reconciliation.py.
        "test_feature_reconciliation.py",
        "test_feature_parity.py",
        "test_promotion_gate_era_rule.py",
        "test_impact_model.py",
        "test_v543_new_features.py",
        "test_bar_synthesis_parity.py",
        "test_rollback_hardening.py",
        "test_rl_sizing_v541.py",
        "test_monte_carlo.py",
        # V5.4.4 - evaluation/public_benchmarks.py (SP500 + 60-40 public
        # baselines) and the HRP live-book-sizing integration tests.
        "test_public_benchmarks.py",
        "test_hrp_book_sizing.py",
        # V5.4.7 - full-system bug-hunt round file (#120-#125).
        "test_v547_bug_hunt.py",
        # V5.5.0 - offline/live execution parity round (#127-#129): the
        # round file plus one file per new module.
        "test_v550_parity_fixes.py",
        "test_v550_backtest_findings.py",
        "test_backtest_audit.py",
        # V6.0.0 - Lean run attribution (evaluation/lean_attribution.py).
        "test_lean_attribution.py",
        # V6.0.0 - simulator execution parity (cadence, next-open fills, resize / cooldown / trailing stop, replay).
        "test_v600_simulator_parity.py", "test_v610_simulator_parity.py", "test_v610_research.py", "test_prepare_v610_candidates.py",
        "test_v600_forex_parity.py", "test_v610_forex_holidays.py",
        "test_v600_late_bar_cross_asset.py",
        "test_v600_sensitivity_vector.py",
        "test_v600_across_symbols.py",
        "test_v600_config_decisions.py", "test_v610_config_decisions.py", "test_v620_config_decisions.py",
        "test_lean_calibration.py",
        # V6.2.0 - Lean's statistics reproduced exactly (risk-free file, day count, counterfactual returns).
        "test_lean_statistics.py",
        # V6.3.0 - the README's Backtest Statistics (evaluation/backtest_statistics.py, evaluation/lean_report.py).
        "test_backtest_statistics.py", "test_lean_benchmarks.py", "test_lean_report.py", "test_readme_statistics.py", "test_build_trial_registry.py",
        "test_v620_cash_sweep_parity.py",
        "test_v620_dedupe.py", "test_v620_tranche_book.py", "test_v620_research.py",
        # V6.3.0 - the R-KILL / R-STAGGER2 clauses and the release-band parity round.
        "test_v630_research.py", "test_v630_round.py",
        # V6.4.0 - Lean book-call probabilities, the paper protocol, calibration, engaged-day skill, the crypto bootstrap.
        "test_classification_parity.py", "test_paper_protocol.py", "test_probability_calibration.py",
        "test_engaged_day_skill.py", "test_trade_bootstrap.py", "test_v640_round.py", "test_data_append_guard.py", "test_v640_research.py", "test_codespace_session_v640.py",
        "test_codespace_session_v644.py", "test_freeze_run_config.py", "test_lean_verdict.py",
        "test_book_variant_research.py",
        "test_crypto_fee_research.py",
        "test_forex_keep_or_drop.py",
        "test_live_parity.py",
        "test_volatility_threshold_calibration.py",
        "test_performance_probe.py",
        # V5.7.0 - incremental rolling-IC state (evaluation/rolling_ic_series.py).
        "test_rolling_ic_series.py",
        # V5.7.0 - kill switch / member sizing / HRP / per-name impact in the offline simulator.
        "test_v570_live_mechanisms.py",
        # V5.7.0 - evaluation/fill_price_audit.py (aq evaluate --audit-fills).
        "test_fill_price_audit.py",
        # V5.8.0 - audit tools (class IC, gate, heads, feature quality) and the release's parity round file.
        "test_class_ic_audit.py", "test_gate_audit.py", "test_head_audit.py", "test_feature_quality_audit.py",
        "test_ml_cleanup.py",
        "test_class_sleeve_research.py",
        "test_v580_live_parity.py",
        # V6.6.5
        "test_backtest_api.py", "test_overfitting.py", "test_signal_tools.py",
    ],
    # V5.5.0 - repo-level guards about the repo itself (CI workflow shape, the
    # `aq test --ruff` flag, packaging lists, docs links, CI helper scripts),
    # split out of the `evaluation` catch-all they used to be hidden in so a
    # failure in one of them names its own bucket in CI's subsystem matrix.
    # V6.4.3 - the Lean 4 differential cases (formal/) and the proof findings' round file.
    "formal": [
        "test_formal_cases_drift.py", "test_formal_differential_order_gate.py", "test_formal_differential_hash_chain.py",
        "test_formal_differential_book_neutrality.py", "test_formal_differential_book_construction.py",
        "test_formal_differential_risk_controls.py", "test_formal_differential_kill_switch.py",
        "test_formal_differential_position_sizing.py", "test_formal_differential_cost_model.py",
        "test_formal_differential_reconciliation.py", "test_formal_differential_sleeve_guard.py",
        "test_formal_differential_json_safety.py", "test_v643_formal_findings.py", "test_formal_differential_generation_blend.py", "test_formal_differential_generation_glide.py",
        "test_formal_differential_admission.py", "test_formal_differential_session_resolve.py", "test_formal_differential_holdout_once.py", "test_check_axioms.py", "test_formal_no_sorry.py", "test_verification_matrix.py",
        "test_formal_inventory.py",
        # V6.6.10: the new specs' differential tests
        "test_formal_differential_no_trade_band.py", "test_formal_differential_paper_loss_guard.py", "test_formal_differential_multi_asset_rules.py",
        "test_formal_differential_stack_rules.py", "test_formal_differential_stack_diagnostics.py",
        "test_formal_differential_window_index.py", "test_formal_differential_kelly.py", "test_formal_differential_inverse_vol_share.py",
        "test_formal_differential_sharpe_clauses.py", "test_formal_differential_book_guards.py",
        # V6.6.5
        "test_formal_differential_account_overrides.py", "test_formal_differential_authorize.py",
        # V6.6.7 (#368-#376): ten more specs
        "test_formal_differential_rl_sizing.py", "test_formal_differential_drawdown_guard.py", "test_formal_differential_backtest_gate.py", "test_formal_differential_auto_rollback.py", "test_formal_differential_premia_caps.py",
        "test_formal_differential_rebalance.py", "test_formal_differential_cash_sweep.py", "test_formal_differential_dynamic_targets.py", "test_formal_differential_forex_cap.py", "test_formal_differential_vol_target.py",
        "test_formal_differential_model_book_guard.py",
    ],
    "meta": [
        "test_ci_workflows.py", "test_aq_test_ruff_flag.py", "test_packaging_modules.py", "test_docs_links.py", "test_docs_facts.py",
        # V6.4.3 - the aether_quant library's public surface and quickstart.
        "test_aether_quant_api.py", "test_aether_quant_quickstart.py", "test_aether_quant_coverage.py", "test_install_hooks.py", "test_module_has_test.py", "test_mutation_check.py",
        # V6.6.7 (#361, #363): the Scorecard guards (hash locks, pins) and the fuzz targets
        "test_scorecard_pins.py", "test_lock_requirements.py", "test_requirement_locks.py", "test_fuzz_targets.py", "test_fuzz_runner.py",
        "test_aq_cli_coverage_changed.py", "test_coverage_misses.py", "test_scripts_readme.py",
        "test_ci_scripts.py", "test_codespace_lean_scripts.py", "test_lean_smoke_scripts.py", "test_v644_fixes.py", "test_readme_freshness.py",
        # V6.6.5
        "test_public_docstrings.py",
        # V6.6.5
        "test_docs_site.py",
        # V6.6.5
        "test_licensing.py",
        # V6.6.6
        "test_test_badge.py", "test_coverage_scope.py", "test_notebook_sources.py", "test_cpp_inference_ext_setup.py",
        # V6.6.8 (#379)
        "test_ruff_config.py",
    ],
    # V6.6.6 (#359): one test file per script under scripts/, so `aq test --coverage` reaches every tracked line
    "scripts": [
        "test_v669_book.py", "test_model_book_decide.py", "test_check_artifact_pins.py",
        "test_render_lean_credentials.py", "test_exception_scope.py", "test_main_option_order.py",
        "test_coinbase_listing_dates.py", "test_fetch_cash_sweep_data.py", "test_gate_sweep_score_stage.py", "test_gate_value_compare.py",
        "test_promotion_gate_null_gate_scheme.py", "test_script_entry_points.py", "test_v643_rcal4.py", "test_v643_sector_cap_frequency.py",
        "test_new_pc_setup_script.py", "test_v650_install.py", "test_v650_write_rules.py", "test_v660_build_panel.py", "test_v660_crypto_splices.py", "test_v660_rescore_v650.py",
        "test_v660_sanity.py", "test_v660_verdict.py", "test_v660_write_rules.py", "test_v661_glide.py", "test_v661_model_audit.py",
        "test_v661_replay_check.py", "test_v661_sanity.py", "test_v661_write_round3.py", "test_v664_drop_eos.py", "test_v664_table_smoke.py",
        "test_active_baseline.py", "test_build_crypto_wide_root.py", "test_build_docs.py", "test_build_hello_sample.py", "test_build_wide_root.py",
        "test_coverage_badge.py", "test_cycle_decide.py", "test_extend_frozen_weights.py", "test_field_test_services.py",
        "test_forex_sleeve_research.py", "test_gate_research.py", "test_library_gate.py",
        "test_make_live_plumbing_config.py", "test_make_option_main_config.py", "test_predict_sweep_bt1.py", "test_profile_main_tick.py",
        "test_promotion_gate_null_calibration.py", "test_run_lean_cli_windows.py", "test_sleeve_alpha_check.py", "test_v643_microbench.py",
        "test_v644_make_configs.py", "test_v644_rcal5.py", "test_v650_ml_scores.py", "test_v660_venue_coverage.py", "test_v660_venue_study.py",
        "test_type_completeness.py", "test_v666_coverage_risk.py",
        "test_v666_coverage_experience.py", "test_v666_coverage_library.py", "test_v666_coverage_monitoring.py",
        "test_v666_coverage_notifications.py", "test_v666_coverage_performance.py", "test_v666_coverage_topology.py",
        "test_v666_coverage_workers.py",
        "test_aq_cli_evaluate_audits.py", "test_aq_cli_evaluate_book.py", "test_aq_cli_evaluate_calibrations.py", "test_aq_cli_evaluate_lean.py",
        "test_aq_cli_evaluate_reconcile_book.py", "test_aq_cli_evaluate_reconcile_features.py", "test_aq_cli_evaluate_runs.py",
        "test_v666_coverage_features.py",
        "test_aq_cli_commands.py", "test_aq_cli_cycle.py",
        "test_aq_cli_verify.py",
        "test_aq_cli_last_branches.py",
        "test_research_round_stages.py", "test_retraining_orchestrator_stages.py",
        "test_retraining_remaining.py",
        "test_module_entry_points.py", "test_yfinance_backfill_more.py",
        "test_dividend_factor_backfill_more.py", "test_edgar_facts_more.py", "test_fred_backfill_more.py",
        "test_data_pipeline_small_more.py",
        "test_options_margin_sizing_more.py", "test_options_strategy_selectors.py",
        "test_portfolio_gaps_more.py",
        "test_portfolio_guards_more.py",
        "test_lean_attribution_more.py", "test_paper_readiness_more.py",
        "test_backtest_statistics_more.py",
        "test_alpha_proof_more.py",
        "test_audit_runners_more.py",
        "test_evaluation_small_more.py",
        "test_run_flows_more.py",
        "test_readme_research_more.py",
        "test_evaluation_tail_more.py", "test_features_tail_more.py",
        "test_exported_model_fallbacks.py",
        "test_parallel_inference_more.py",
        "test_execution_tail_more.py",
        "test_train_cross_sectional_more.py", "test_train_topology_more.py",
        "test_v640_research_runtime.py",
        "test_v643_research_runtime.py", "test_v644_research_runtime.py",
        "test_v610_research_runtime.py", "test_v620_research_runtime.py", "test_v630_research_runtime.py",
        "test_v660_research_runtime.py",
        "test_v650_research_runtime.py",
        "test_v660_round2_runtime.py",
        "test_v650_lean_runtime.py",
        "test_v650_amendment2_runtime.py",
        "test_v650_instrument_runtime.py",
        "test_v660_lean_runtime.py",
        "test_cycle_lean_runtime.py",
        "test_lean_calibration_runtime.py",
        "test_profile_inference_runtime.py",
        "test_lean_smoke_runtime.py",
        "test_field_test_runtime.py",
        "test_main_option_scenarios_runtime.py",
        "test_feature_parity_audit_runtime.py",
        "test_build_filing_signals_runtime.py",
        "test_gate_sweep_runtime.py",
        "test_build_wide_info_runtime.py",
        "test_wheel_smoke_runtime.py",
        "test_v664_eos_repin_runtime.py",
        "test_data_append_refresh_runtime.py",
        "test_book_variant_research_runtime.py",
        "test_as_live_levers_runtime.py",
        "test_class_sleeve_research_runtime.py",
        "test_crypto_fee_research_runtime.py",
        "test_prepare_v610_candidates_runtime.py",
        "test_model_candidate_research_runtime.py",
        "test_crypto_graduation_research_runtime.py",
        "test_build_notebooks_runtime.py",
        "test_build_legacy_probability_runtime.py",
        "test_topology_sizing_research_runtime.py",
        "test_build_holdout_data_runtime.py", "test_build_holdout_dataset_runtime.py",
        "test_holdout_report_runtime.py", "test_k09_decide_runtime.py",
        "test_forex_keep_or_drop_runtime.py",
        "test_rl_sizing_research_runtime.py", "test_select_feature_subset_runtime.py",
        "test_compare_training_variants_runtime.py",
        "test_v664_register_observers_runtime.py",
        "test_main_world_book.py", "test_main_model_book_mode.py", "test_main_world_config.py", "test_main_world_more.py", "test_main_world_options.py", "test_main_world_risk.py",
        "test_main_world_setup.py", "test_main_world_signals.py", "test_main_world_target_weights.py",
        "test_main_world_bars.py", "test_main_world_options_more.py",
        "test_main_world_tail.py",
        "test_main_world_last.py",
        "test_main_world_final.py",
        "test_main_world_residue.py",
        "test_main_world_closing.py",
        "test_train_mains_runtime.py", "test_train_rl_sizing_runtime.py",
        "test_train_pipeline_runtime.py", "test_train_runtime_gaps_a.py",
        "test_train_runtime_gaps_b.py",
        "test_coverage_tails_a.py", "test_coverage_tails_b.py",
        "test_rank_book_legacy_step.py",
        "test_target_weights_engine_tails.py",
        "test_live_parity_tails.py",
        "test_premia_research_context.py",
        "test_wide_context_cells.py",
        "test_coverage_tails_c.py",
        "test_ci_divergence_fixes.py",
    ],
}


_CHANGED_COVERAGE_LIMIT = 40  # more changed modules than this is a phase: run the full `aq test --coverage`


def _changed_python_files(run=subprocess.run) -> list[str]:
    """Tracked .py files outside tests/ that differ from HEAD, plus new ones git would commit (V6.6.7, #367)."""
    def lines(command: list[str]) -> list[str]:
        return [line.strip() for line in run(command, cwd=ROOT_DIR, capture_output=True, text=True, check=False).stdout.splitlines() if line.strip()]

    found = lines(["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD", "--", "*.py"])
    found += lines(["git", "ls-files", "--others", "--exclude-standard", "--", "*.py"])
    return sorted({path.replace("\\", "/") for path in found if not path.replace("\\", "/").startswith("tests/")})


def _changed_test_files(run=subprocess.run) -> list[str]:
    def lines(command: list[str]) -> list[str]:
        return [line.strip() for line in run(command, cwd=ROOT_DIR, capture_output=True, text=True, check=False).stdout.splitlines() if line.strip()]

    found = lines(["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD", "--", "tests/test_*.py"])
    found += lines(["git", "ls-files", "--others", "--exclude-standard", "--", "tests/test_*.py"])
    return sorted({Path(path).name for path in found})


def _module_needles(path: str) -> list[str]:
    """What a test that exercises `path` names: its dotted module, its file path, or (for a script) its stem."""
    posix = path.replace("\\", "/")
    stem = posix[:-3] if posix.endswith(".py") else posix
    needles = [stem.replace("/", "."), posix]
    if posix.startswith("scripts/") or "/" not in posix:
        needles.append(f'"{Path(stem).name}"')
        needles.append(Path(stem).name)
    return needles


_LEAN_BACKTEST_TEST_FILE = "test_lean_backtest_ml_coverage.py"


def _tests_for_changed(changed: list[str], registered: set[str], grep) -> list[str]:
    """Registered test files that name a changed module. `grep(needle)` returns the test file names containing it. A test
    that names a changed module but is in no group is an error: an unregistered test never runs in its subsystem. The real
    Lean run is the one file deliberately in no group (it runs only under --lean), so it is neither chosen nor an error."""
    chosen: set[str] = set()
    unregistered: set[str] = set()
    for path in changed:
        for needle in _module_needles(path):
            for name in grep(needle):
                if name != _LEAN_BACKTEST_TEST_FILE:
                    (chosen if name in registered else unregistered).add(name)
    if unregistered:
        raise SystemExit(f"test files outside _SUBSYSTEM_TEST_FILES: {sorted(unregistered)} (register them in aq_cli.py)")
    return sorted(chosen)


def _git_grep_tests(needle: str, run=subprocess.run) -> list[str]:
    result = run(["git", "grep", "-l", "-F", "--untracked", needle, "--", "tests/test_*.py"], cwd=ROOT_DIR, capture_output=True, text=True, check=False)
    return [Path(line.strip()).name for line in result.stdout.splitlines() if line.strip()]


COVERAGE_DIR = "coverage-report"  # V6.6.10: every coverage output in one folder (pyproject's [tool.coverage.*] point here too)


def _coverage_json_covers(json_path: Path, changed: list[str]) -> bool:
    """True when a coverage.json written after every changed file shows each of them with no missing line."""
    if not json_path.exists():
        return False
    stamp = json_path.stat().st_mtime
    if any((ROOT_DIR / path).exists() and (ROOT_DIR / path).stat().st_mtime > stamp for path in changed):
        return False
    try:
        files = {name.replace("\\", "/"): report for name, report in json.loads(json_path.read_text(encoding="utf-8")).get("files", {}).items()}
    except (OSError, ValueError):
        return False
    return all(path in files and not files[path].get("missing_lines") for path in changed)


def _run_changed_coverage(*, run=subprocess.run, grep=None, runner=None) -> int:
    """`aq test --coverage --changed` (V6.6.7, #367): the fast gate before a commit. The tests that name each changed module
    run under coverage, and every changed file must reach 100%. A fresh full run's coverage.json that already shows them
    covered passes at once; more than `_CHANGED_COVERAGE_LIMIT` changed modules is a phase, so the full gate is asked for."""
    changed = _changed_python_files(run)
    if not changed:
        print("coverage --changed: no changed module")
        return 0
    if _coverage_json_covers(ROOT_DIR / COVERAGE_DIR / "coverage.json", changed):
        print(f"coverage --changed: coverage.json is newer than the {len(changed)} changed file(s) and shows them at 100%")
        return 0
    if len(changed) > _CHANGED_COVERAGE_LIMIT:
        print(f"coverage --changed: {len(changed)} changed modules, too many for the fast gate: run `aq test --coverage`")
        return 1
    registered = {name for names in _SUBSYSTEM_TEST_FILES.values() for name in names}
    tests = sorted(set(_tests_for_changed(changed, registered, grep or (lambda needle: _git_grep_tests(needle, run)))) | (set(_changed_test_files(run)) & registered))
    if not tests:
        print(f"coverage --changed: no test names {changed}: write one (AGENTS.md 'Coverage: 100% after every commit')")
        return 1
    data = ROOT_DIR / COVERAGE_DIR / ".coverage.changed"
    data.parent.mkdir(parents=True, exist_ok=True)
    data.unlink(missing_ok=True)
    env = {**os.environ, "COVERAGE_FILE": str(data)}
    execute = runner or (lambda cmd: run(cmd, cwd=ROOT_DIR, env=env, check=False).returncode)
    print(f"coverage --changed: {len(changed)} module(s), {len(tests)} test file(s)", flush=True)
    worst = execute([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not lean_backtest",
                     "--cov", "--cov-report=", "--cov-fail-under=0", *[f"tests/{name}" for name in tests]])
    report = execute([sys.executable, "-m", "coverage", "report", f"--data-file={data}", "--show-missing", "--fail-under=100",
                      f"--include={','.join(changed)}"])
    return worst or report


def _run_coverage(args: argparse.Namespace) -> int:
    """`aq test --coverage`: one pytest process per registered group, each appending to `.coverage` (a group's own total is
    partial, so its gate is off), then `coverage report` and `coverage json` over the combined data."""
    if getattr(args, "changed", False):
        return _run_changed_coverage()
    data = Path(os.environ.get("COVERAGE_FILE") or ROOT_DIR / COVERAGE_DIR / ".coverage")
    data.parent.mkdir(parents=True, exist_ok=True)
    data.unlink(missing_ok=True)
    chosen = [name for name in _SUBSYSTEM_TEST_FILES if getattr(args, name.replace("-", "_"), False)]
    worst = 0
    for name in chosen or list(_SUBSYSTEM_TEST_FILES):
        print(f"== coverage: {name}", flush=True)
        files = [f"tests/{file}" for file in dict.fromkeys(_SUBSYSTEM_TEST_FILES[name])]
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not lean_backtest",
               "--cov", "--cov-append", "--cov-report=", "--cov-fail-under=0", *(["-n", str(args.workers)] if getattr(args, "workers", None) else []), *files]
        worst = max(worst, _run(cmd))
    report = _run([sys.executable, "-m", "coverage", "report", "--show-missing", "--skip-covered"])
    _run([sys.executable, "-m", "coverage", "json", "-q", "-o", str(data.with_name("coverage.json"))])
    return worst or report


TEST_COMPANIONS = {"group": ("paths",), "target": ("paths",), "watch": ("impacted", "paths")}


def cmd_test(args: argparse.Namespace) -> int:
    """Runs pytest with live-streamed output (same UX as a plain
    subprocess.run), while also capturing it so a full run that passed can
    sync the docs' facts afterward (the test badge is CI's, V6.6.6).

    Default (no flags): excludes tests/test_lean_backtest_ml_coverage.py's
    lean_backtest-marked tests - a real `lean backtest .` run there takes
    over an hour wall-clock, and this repo's own .venv happens to have a
    real Lean CLI installed, so that file's skipif alone never actually
    skipped it. --lean/--full opts back in. --parallel adds pytest-xdist's
    -n auto (off by default - multiple workers each importing torch is a
    real OOM risk on memory-constrained dev machines). One or more
    --<subsystem> flags restrict the run to _SUBSYSTEM_TEST_FILES'
    filenames for those subsystems instead of the whole tree.

    V5.3.10 - --ruff: runs `ruff check .` BEFORE pytest so a lint failure
    fails fast without paying the full suite's wall-clock first (mirrors
    ci.yml's python-lint job; single source of truth for the invocation)."""
    if getattr(args, "ruff", False):
        import subprocess as _sp

        ruff_exit = _sp.run(["ruff", "check", "."], check=False).returncode
        if ruff_exit != 0:
            print(f"ruff check failed (exit {ruff_exit}) - fix lint findings before running the suite.")
            return ruff_exit

    import aq_testtools

    paths = list(getattr(args, "paths", None) or [])
    if paths and paths[0] in aq_testtools.TEST_VERBS:
        return aq_testtools.run_verb(args)
    problems = companion_errors(args, TEST_COMPANIONS)
    if problems:
        print("aq test: " + "; ".join(problems), file=sys.stderr)
        return 2
    if getattr(args, "list_groups", False):
        rows = {name: len(files) for name, files in _SUBSYSTEM_TEST_FILES.items()}
        print(json.dumps(rows, indent=2) if getattr(args, "json", False) else "\n".join(f"--{name:<14} {count} test files" for name, count in rows.items()))
        return 0
    if getattr(args, "workers", None) is not None and args.workers < 1:
        print("aq test: --workers must be 1 or more", file=sys.stderr)
        return 2
    if getattr(args, "light_hypothesis", False):
        os.environ["HYPOTHESIS_PROFILE"] = "light"
    if getattr(args, "coverage", False):
        return _run_coverage(args)
    extra = [*(["-k", args.k] if getattr(args, "k", None) else []), *(["--lf"] if getattr(args, "lf", False) else [])]
    if getattr(args, "repeat", None):
        return aq_testtools.run_repeat(args, extra)
    if getattr(args, "impacted", False):
        impacted = aq_testtools.impacted_tests()
        if not impacted and not getattr(args, "watch", False):
            print("aq test --impacted: no test names a changed module")
            return 0
        paths = [f"tests/{name}" for name in impacted]

    cmd = [sys.executable, "-m", "pytest", "--color=yes", "--durations=15", f"--junitxml={ROOT_DIR / aq_testtools.JUNIT_LAST}", *extra]

    subsystem_files: list[str] = []
    for name in _SUBSYSTEM_TEST_FILES:
        if getattr(args, name.replace("-", "_"), False):
            subsystem_files.extend(_SUBSYSTEM_TEST_FILES[name])
    is_filtered_run = bool(subsystem_files)

    if paths:
        cmd.extend(paths)
        is_filtered_run = True
    elif is_filtered_run:
        cmd.extend(f"tests/{name}" for name in dict.fromkeys(subsystem_files))
    else:
        cmd.append("tests/")

    if getattr(args, "lean", False) or getattr(args, "full", False):
        if is_filtered_run:
            cmd.append("tests/test_lean_backtest_ml_coverage.py")
    else:
        cmd.extend(["-m", "not lean_backtest"])

    if getattr(args, "workers", None) is not None:
        cmd.extend(["-n", str(args.workers)])
    elif getattr(args, "parallel", False):
        cmd.extend(["-n", "auto"])
    if getattr(args, "dry_run", False):
        print(" ".join(cmd))
        return 0
    (ROOT_DIR / aq_testtools.JUNIT_LAST).parent.mkdir(parents=True, exist_ok=True)
    if getattr(args, "watch", False):
        def once() -> int:
            current = cmd
            if getattr(args, "impacted", False):
                tests = [f"tests/{name}" for name in aq_testtools.impacted_tests()]
                if not tests:
                    print("nothing impacted yet; waiting for a change")
                    return 0
                current = [part for part in cmd if not part.startswith("tests/")] + tests
            return _run(current)

        return aq_testtools.watch(once)

    exit_code, output = _run_captured(cmd)

    captured = _ANSI_ESCAPE_PATTERN.sub("", output)
    # only a full, unfiltered run syncs the docs: the test badge itself is CI's (scripts/test_badge.py, pages.yml)
    if re.search(r"\d+ passed", captured) and not is_filtered_run:
        _sync_doc_facts_best_effort()

    return exit_code


def cmd_backtest(args: argparse.Namespace) -> int:
    lean_binary = _find_quantconnect_lean_binary()
    if lean_binary is None:
        print("error: QuantConnect Lean CLI not found (checked .venv and PATH).", file=sys.stderr)
        return 1
    # The default is a small local derivative of the pinned official image.
    # It contains redis in the image itself, so Lean CLI does not need to
    # create and Windows-bind-mount a generated requirements.txt file.
    # --image remains an escape hatch for deliberately selecting another
    # engine image without editing this file.
    engine_image = args.image or LOCAL_LEAN_ENGINE_IMAGE
    lean_command = [lean_binary, "backtest", ".", "--image", engine_image]
    frozen_dir = ML_DIR / "evaluation" / "run_configs"
    pending = frozen_dir / "_pending.json"
    if getattr(args, "dry_run", False):  # before the image check: a dry run builds and touches nothing
        print(" ".join(lean_command))
        print(f"config frozen to {pending} and renamed to <run>.json; publishing {'off' if getattr(args, 'no_publish', False) else 'on (README, reports)'}")
        return 0
    if not args.image and not _ensure_local_lean_engine_image():
        return 1
    frozen_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(CONFIG_PATH, pending)
    before = _lean_run_names()
    # Lean CLI creates config/startup files with tempfile.mkdtemp(). On some
    # Windows Docker Desktop installations those Python-created directories
    # are not readable by Docker, while ordinary host files are. Run through
    # the project wrapper so every generated temp directory receives
    # Docker-readable inherited permissions before the container is created.
    windows_wrapper = ROOT_DIR / "scripts" / "run_lean_cli_windows.py"
    if sys.platform == "win32" and windows_wrapper.is_file():
        lean_command = [sys.executable, str(windows_wrapper), *lean_command[1:]]
    exit_code = _run(lean_command)
    created = sorted(_lean_run_names() - before)  # not _resolve_lean_run_dir: it prefers the README pin to the new run
    after = ROOT_DIR / "backtests" / created[-1] if created else None
    if after is not None:
        pending.replace(frozen_dir / f"{after.name}.json")
        print(f"froze this run's config: {frozen_dir / (after.name + '.json')}")
    if getattr(args, "no_publish", False):
        print("--no-publish: the README, the charts and the evaluation reports were left as they were; "
              f"aq evaluate --lean-report --backtest-dir {after.name if after else '<run>'} writes them when wanted")
        return exit_code
    # Attempt the README update regardless of exit_code, NOT only on == 0.
    # On a resource-constrained machine Lean's Python-interpreter teardown
    # can exceed its own hardcoded 10-second shutdown-isolator budget and
    # make `lean backtest` return a NON-zero exit code even though the
    # backtest itself fully completed and wrote valid results - a cosmetic
    # "PythonInitializer.Shutdown() ... Operation timed out" error that
    # fires AFTER statistics are already saved (see development/Problems.md).
    # update_readme_from_latest_backtest() self-guards: it only ever picks a
    # backtest folder whose result JSON has BOTH non-empty statistics and a
    # non-empty equity curve, so calling it after a genuinely-failed run
    # (e.g. an init-timeout that produced no statistics) is a safe no-op.
    # Decoupling the README update from Lean's flaky shutdown-phase exit
    # code is the robust fix - the exit code is still returned to the caller.
    try:
        from generate_backtest_report import update_readme_from_latest_backtest

        if update_readme_from_latest_backtest():
            print("Updated README.md's Backtest Statistics overview.")
    except Exception as error:
        print(f"warning: failed to update README.md's backtest results ({error})", file=sys.stderr)
    # Also refreshes Other Metrics (Lean-vs-offline comparison) with this
    # backtest's fresh Sharpe, rather than leaving it stale until the next
    # `aq evaluate` run - same self-guarding, never-fail contract as above.
    _refresh_readme_evaluation_sections()
    # V6.3.0 - every run-folder tool and the Backtest Statistics for the new run (`aq evaluate --lean-report`).
    try:
        run_dir = _resolve_lean_run_dir(argparse.Namespace(backtest_dir=None))
        if run_dir is not None:
            report_args = build_parser().parse_args(["evaluate", "--lean-report"])
            _run_lean_report(report_args, json.loads(CONFIG_PATH.read_text(encoding="utf-8")), run_dir, pin=False)
    except Exception as error:
        print(f"warning: the Lean report failed ({error})", file=sys.stderr)
    if exit_code != 0:
        print(
            "note: `lean backtest` returned a non-zero exit code. If the run reached the end date and "
            "statistics were written, this is most likely the benign Python-shutdown timeout on a "
            "resource-constrained machine (development/Problems.md) - the README was still updated from "
            "the completed results above. Check the backtest log if unsure the run actually finished.",
            file=sys.stderr,
        )
    return exit_code


def _lean_run_names() -> set[str]:
    """The run folders under backtests/ (Lean names each run by its start time)."""
    root = ROOT_DIR / "backtests"
    return {path.name for path in root.iterdir() if path.is_dir()} if root.is_dir() else set()


def _run_config_for(run_dir: Path, config: dict) -> dict:
    """The config a Lean run ran with (its frozen copy), else `config`, saying so: an old run's own caps and classes may differ."""
    from evaluation.lean_attribution import run_config_path

    snapshot = run_config_path(run_dir, ROOT_DIR)
    if snapshot is None:
        print(f"note: no frozen config for {run_dir.name}; using the current config.json", file=sys.stderr)
        return config
    return json.loads(snapshot.read_text(encoding="utf-8"))


# One flag per scripts/profile_subsystems.py subsystem - same
# established loop-generated-flags convention as _SUBSYSTEM_TEST_FILES
# above (`aq test --cli --risk` etc.), applied to `aq profile` instead of
# `aq test`. Values aren't used (dispatch is by attribute presence, same
# as cmd_test()) - a plain tuple would do, kept as a dict of Nones so the
# iteration pattern below reads identically to _SUBSYSTEM_TEST_FILES's.
_PROFILE_SUBSYSTEM_FLAGS: dict[str, None] = {
    "regime": None, "topology": None, "topology-cached": None, "learned-topology": None, "liquidity": None,
    "gating": None, "analyzer": None, "indicators": None, "options": None,
}


def cmd_profile(args: argparse.Namespace) -> int:
    """Wraps scripts/profile_inference.py (default) - the cProfile+wall-
    clock harness for main.py's per-bar inference hot path (see
    development/Problems.md for what it found: weight-array/batched-stack
    caching, expert-loop batching, and _conv1d_causal vectorization,
    -89.2% total profiled cost) - or, when any --<subsystem> flag is set,
    scripts/profile_subsystems.py instead (regime/topology/topology-cached/
    liquidity/gating/analyzer/indicators/options - everything else main.py
    calls per bar that inference profiling never covered; --topology-cached
    exercises development/Problems.md#36's correlation-stability cache
    against slowly-drifting synthetic data, since --topology's fully
    independent per-iteration returns can never show that cache's
    benefit; --options exercises risk/asset_class_router.py::
    route_multi_leg_option_sizing() end-to-end, V4.9 Priority 7). Same
    subprocess-wrapper convention every other non-`trade-lock`/`fetch`
    command follows (_run(), not an in-process import).

    --batched/--no-gc/--bucket-report/--parallel/--pool-workers/
    --symbols-per-bar only have meaning for the inference path (no batched
    variant, GC-isolation/bucketing diagnostic, or process-pool benchmark
    exists for these pure subsystem functions) - combining any of them
    with a subsystem flag is a user error, rejected loudly rather than
    silently ignored. --parallel (V4.9 Priority 6) runs a real
    ProcessPoolExecutor benchmark of inference/parallel_inference.py's
    run_symbol_inference() against a sequential baseline, answering that
    module's own never-measured IPC/pickling break-even warning."""
    subsystem_flags = [name for name in _PROFILE_SUBSYSTEM_FLAGS if getattr(args, name.replace("-", "_"), False)]
    inference_only_flags = args.batched or args.no_gc or args.bucket_report or args.parallel
    if subsystem_flags and inference_only_flags:
        print(
            "error: --batched/--no-gc/--bucket-report/--parallel only apply to inference profiling, not --<subsystem> flags",
            file=sys.stderr,
        )
        return 1

    if subsystem_flags:
        cmd = [sys.executable, "scripts/profile_subsystems.py"]
        if args.iterations is not None:
            cmd.extend(["--iterations", str(args.iterations)])
        cmd.extend(["--sort", args.sort])
        cmd.extend(f"--{name}" for name in subsystem_flags)
        return _run(cmd)

    cmd = [sys.executable, "scripts/profile_inference.py"]
    if args.iterations is not None:
        cmd.extend(["--iterations", str(args.iterations)])
    cmd.extend(["--sort", args.sort])
    if args.batched:
        cmd.append("--batched")
    if args.no_gc:
        cmd.append("--no-gc")
    if args.bucket_report:
        cmd.append("--bucket-report")
    if args.parallel:
        cmd.append("--parallel")
    if args.pool_workers is not None:
        cmd.extend(["--pool-workers", str(args.pool_workers)])
    if args.symbols_per_bar is not None:
        cmd.extend(["--symbols-per-bar", str(args.symbols_per_bar)])
    return _run(cmd)


def _result_ids(folder: Path) -> list[str]:
    """The result JSONs of a Lean run folder (those with statistics), by id."""
    ids = []
    for candidate in sorted(folder.glob("*.json")):
        if candidate.stem.isdigit():
            ids.append(candidate.stem)
    return ids


def cmd_report(args: argparse.Namespace) -> int:
    backtests = ROOT_DIR / "backtests"
    if not args.backtest_dir:
        folders = sorted((path for path in backtests.iterdir() if path.is_dir()), key=lambda folder: folder.stat().st_mtime, reverse=True)[:10] if backtests.is_dir() else []
        if not folders:
            print("no Lean runs in backtests/")
            return 1
        for folder in folders:
            print(f"{folder.name}  result ids: {', '.join(_result_ids(folder)) or '-'}")
        print("aq report RUN [RESULT_ID]")
        return 0
    if not args.result_id:
        ids = _result_ids(backtests / args.backtest_dir)
        if len(ids) != 1:
            print(f"aq report: {args.backtest_dir} holds {len(ids)} results ({', '.join(ids) or 'none'}): give RESULT_ID", file=sys.stderr)
            return 2
        args.result_id = ids[0]
    lean_binary = _find_quantconnect_lean_binary()
    if lean_binary is None:
        print("error: QuantConnect Lean CLI not found (checked .venv and PATH).", file=sys.stderr)
        return 1
    backtest_dir = ROOT_DIR / "backtests" / args.backtest_dir
    return _run(
        [
            lean_binary,
            "report",
            "--backtest-results",
            str(backtest_dir / f"{args.result_id}.json"),
            "--report-destination",
            str(backtest_dir / "report.html"),
            "--overwrite",
        ]
    )


def cmd_research(args: argparse.Namespace) -> int:
    """`aq research` (V6.4.3): IC, non-overlapping and HAC t-stats, bootstrap CI, era stability and decay of any signal on
    the validation and backtest splits (evaluation/research_harness.py)."""
    from evaluation.research_runners import run_signal_report

    horizons = tuple(int(value) for value in str(args.horizons).split(",") if value.strip())
    import pandas as pd

    from evaluation.signal_tools import validate_signal_frame

    problems = validate_signal_frame(pd.read_csv(args.signal, dtype={"date": str, "ticker": str})) if Path(args.signal).exists() else {"errors": []}
    if problems["errors"]:
        print("aq research: the signal file has errors:\n" + "\n".join(f"  {line}" for line in problems["errors"]), file=sys.stderr)
        return 1
    report = run_signal_report(Path(args.signal), args.dataset, horizons=horizons)
    out = Path(args.out) if args.out else ML_DIR / "evaluation" / "signal_report.json"
    _write_evaluation_json(out, report)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, default=str))
        return 0
    for split, entry in report["splits"].items():
        for horizon in horizons:
            row = entry.get(f"h{horizon}")
            if row and row["num_dates"]:
                print(f"{split:10s} h{horizon:<3d} IC {row['mean_ic']:+.4f}  t {row['t']:.2f}  non-overlap t {row['nonoverlap_t']:.2f}  "
                      f"HAC t {row['hac_t']:.2f}  CI {row['ci95']}")
    print(f"wrote {out}")
    return 0


def _cycle_research(args: argparse.Namespace) -> int:
    """`aq cycle research <stage>`: one stage of a pre-registered round (evaluation/research_round.py). Selection reads free cells only."""
    from evaluation import research_round as rounds

    stage = args.stage
    if stage == "rules":
        payload = json.loads(Path(args.draft).read_text(encoding="utf-8"))
        print(rounds.write_rules(payload, Path(args.round)))
        return 0
    spec = rounds.load_round(Path(args.round), root=ROOT_DIR)
    score_dir = spec.out_dir / "scores"
    holdout_ledger = ROOT_DIR / rounds.HOLDOUT_LEDGER
    if stage in ("score", "placebo"):
        cell = rounds._load_selection_cell(spec, ROOT_DIR)
        if stage == "score":
            rounds.stage_score(spec, cell=cell, score_dir=score_dir, only=tuple(args.only or ()), force=args.force, emit=lambda line: print(line, flush=True))
        else:
            rounds.stage_placebo(spec, cell=cell, score_dir=score_dir, draws=args.draws, force=args.force, emit=lambda line: print(line, flush=True))
        return 0
    if stage == "gate":
        print(json.dumps(rounds.stage_gate(spec), indent=1))
    elif stage == "pbo":
        print(json.dumps(rounds.stage_pbo(spec, root=ROOT_DIR), indent=1))
    elif stage == "report":
        print(json.dumps({key: value for key, value in rounds.stage_report(spec, alpha_fn=_round_alpha_fn()).items() if key != "trials"}, indent=1))
    elif stage == "freeze":
        if not args.trial:
            print("freeze needs --trial", file=sys.stderr)
            return 2
        path, digest = rounds.stage_freeze(spec, {"trial": args.trial}, holdout_ledger=holdout_ledger)
        print(f"{path} {digest}")
    elif stage == "hold":
        if not args.trial or not args.digest:
            print("hold needs --trial and --digest", file=sys.stderr)
            return 2
        import datetime as _datetime

        created = _datetime.datetime.now(_datetime.timezone.utc).replace(microsecond=0).isoformat()
        verdict = rounds.stage_hold(
            spec, args.trial, root=ROOT_DIR, freeze_path=spec.out_dir / f"freeze_{args.trial}.json", digest=args.digest, holdout_ledger=holdout_ledger,
            created_at=created, score_dir=score_dir, alpha_fn=_round_alpha_fn(),
        )
        print(json.dumps(verdict, indent=1, default=str))
    return 0


def _round_alpha_fn():
    """Alpha of a sleeve's daily series against SPY, AGG and BTC on the wide root, on a session basis."""
    from evaluation.alpha_proof import alpha_regression, benchmark_daily_returns, to_sessions

    assets = {"phase1": {"universe": {"assets": [
        {"ticker": "SPY", "security_type": "equity", "data_path": "data/equity/usa/daily/spy.zip"},
        {"ticker": "AGG", "security_type": "equity", "data_path": "data/equity/usa/daily/agg.zip"},
        {"ticker": "BTCUSD", "security_type": "crypto", "data_path": "data/crypto/coinbase/daily/btcusd_trade.zip"},
    ]}}}

    def alpha(series):
        bench = benchmark_daily_returns(ROOT_DIR, assets, ("SPY", "AGG", "BTCUSD"), start=str(series.index.min()), end=str(series.index.max()), data_dir="data_wide", required=False)
        return alpha_regression(to_sessions(series, bench.index), bench)

    return alpha


def _generations_dir() -> Path:
    return ML_DIR / "generations"


def _cycle_ledger_rows(args: argparse.Namespace) -> list[dict]:
    """The generations' ledger from `--ledger-file`, or from the branch the scheduled Action writes. No branch yet reads as empty."""
    from evaluation.forward_ledger import read_ledger

    if getattr(args, "ledger_file", None):
        return read_ledger(Path(args.ledger_file))
    fetched = subprocess.run(["git", "fetch", "--quiet", "origin", "forward-ledger:forward-ledger"], cwd=ROOT_DIR, capture_output=True, text=True, encoding="utf-8", check=False)
    if fetched.returncode != 0:
        print("warning: could not fetch origin/forward-ledger: reading the local branch, which may be old", file=sys.stderr)
    result = subprocess.run(["git", "show", "forward-ledger:forward/generations.jsonl"], cwd=ROOT_DIR, capture_output=True, text=True, encoding="utf-8", check=False)
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else []


def _cycle_status(args: argparse.Namespace, *, write: bool = True) -> dict:
    from dataclasses import asdict

    from evaluation.generation_ledger import judge_generations
    from evaluation.generation_registry import load_registry
    from evaluation.research_cycle import due_actions, read_json_or, sessions_since_retrain, status_view

    registry = load_registry(_generations_dir() / "registry.json")
    policy = read_json_or(_generations_dir() / "policy.json", {})
    rows = _cycle_ledger_rows(args)
    judged = judge_generations(rows)
    entries = {name: asdict(entry) for name, entry in registry.items()}
    session = rows[-1]["payload"].get("session") if rows else None
    keys = _broker_keys_present()
    sessions = sorted({row["payload"].get("session") for row in rows if row["payload"].get("session")})
    behind = 0
    if session:
        import datetime as _datetime

        import numpy as np

        behind = int(np.busday_count(session, _datetime.datetime.now(_datetime.timezone.utc).date().isoformat()))
    actions = due_actions(
        entries, judged, session=session, sessions_behind=behind, sessions_since_retrain=sessions_since_retrain(ML_DIR / "cycle", sessions), broker_keys=keys, record_started=bool(rows),
        policy_enabled=bool(policy.get("enabled")), model_age_days=_installed_model_age_days(),
    )
    view = status_view(entries, judged, actions, session=session, policy=policy)
    if write:
        (_generations_dir() / "status.json").write_text(json.dumps(view, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return view


def _installed_model_age_days() -> float | None:
    """Days since the installed sequence model was written (the age `main.py` checks against the kill switch's limit), or None with no model."""
    import time as _time

    path = ML_DIR / "sequence_model.json"
    return max(0.0, (_time.time() - path.stat().st_mtime) / 86400.0) if path.exists() else None


def _cycle_promote(args: argparse.Namespace) -> int:
    """A change of stage, by rule. It refuses anything R-ADMIT1 doesn't allow, and it never touches a broker setting or a live flag."""
    from dataclasses import replace

    from evaluation.generation_ledger import evidence_for, generation_state, judge_generations, rows_for
    from evaluation.generation_registry import append_lifecycle, lifecycle_is_intact, load_registry, next_stage, save_registry

    registry_path = _generations_dir() / "registry.json"
    registry = load_registry(registry_path)
    if args.generation not in registry:
        print(f"{args.generation} is not in the registry", file=sys.stderr)
        return 2
    generation = registry[args.generation]
    rows = _cycle_ledger_rows(args)
    judged = judge_generations(rows)
    if judged["chain_valid"] is False:
        print("the generations' chain is broken: no stage moves on it", file=sys.stderr)
        return 1
    mine = rows_for(rows, args.generation)
    state = generation_state(generation, mine)
    returns = {row["session"]: float(row["session_return"]) for row in mine if row.get("status") == "ok" and row.get("session_return") is not None}
    allocations = judged.get("latest_allocation") or {}
    shares = allocations.get("shares") or {}
    others = {name: value for name, value in shares.items() if name != args.generation}
    incumbent = max(others, key=lambda name: others[name]) if others else None
    theirs = {row["session"]: float(row["session_return"]) for row in rows_for(rows, incumbent) if row.get("status") == "ok" and row.get("session_return") is not None} if incumbent else None
    evidence = evidence_for(generation, (judged.get("generations") or {}).get(args.generation, {}), incumbent_returns=theirs, own_returns=returns, holdouts_spent=(_generations_dir() / "holdout_ledger.jsonl").exists(), state=state)
    allowed = next_stage(generation, evidence)
    full_book = args.to == "active" and generation.stage == "ramping" and float(shares.get(args.generation, 0.0)) >= 1.0
    # A generation with no capital left may retire by hand: that takes risk off.
    retiring = args.to == "retired" and generation.stage in ("active", "fading", "winding_down", "ramping")
    if args.to != allowed and not full_book and not retiring:
        print(f"refused: {args.generation} is {generation.stage}, and the rule allows {allowed}, not {args.to}", file=sys.stderr)
        return 2
    import datetime as _datetime

    created = _datetime.datetime.now(_datetime.timezone.utc).replace(microsecond=0).isoformat()
    registry[args.generation] = replace(generation, stage=args.to)
    save_registry(registry_path, registry)
    lifecycle = _generations_dir() / "lifecycle.jsonl"
    append_lifecycle(lifecycle, event="stage", payload={"generation": args.generation, "from": generation.stage, "to": args.to, "share": float(shares.get(args.generation, 0.0))}, created_at=created)
    print(f"{args.generation}: {generation.stage} -> {args.to}; lifecycle intact: {lifecycle_is_intact(lifecycle)[0]}")
    return 0


def _cycle_schedule(args: argparse.Namespace) -> int:
    """Renders the weekly job. `install` registers it only on a machine that passes the RAM preflight, and never in a dry run."""
    from evaluation.research_cycle import install_command, ram_preflight, render_schedule

    platform = args.platform or ("windows" if sys.platform == "win32" else "linux")
    text = render_schedule(platform, repo=ROOT_DIR, host=args.host)
    print(text)
    if args.schedule_command == "show" or args.dry_run:
        return 0
    preflight = ram_preflight(args.host)
    if not preflight["ok"]:
        print(f"refusing to schedule a retrain here: {preflight['reason']}", file=sys.stderr)
        return 2
    task = ML_DIR / "cycle" / ("schedule.xml" if platform == "windows" else "schedule.cron")
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(text, encoding="utf-16" if platform == "windows" else "utf-8", newline="\n")
    return subprocess.run(install_command(platform, task_file=task), cwd=ROOT_DIR, check=False).returncode


def _cycle_retrain(args: argparse.Namespace) -> int:
    command = [sys.executable, str(ROOT_DIR / "scripts" / "cycle_retrain.py"), *(["--host", args.host] if args.host else [])]
    device = [*compute_lib.given_argv(args), *(["--jobs", str(args.jobs)] if getattr(args, "jobs", None) is not None else [])]
    if getattr(args, "estimate", False):
        overlay = ["--config-overlay", args.config_overlay] if getattr(args, "config_overlay", None) else []
        return subprocess.run([*command, "--estimate", *overlay, *(["--jobs", str(args.jobs)] if getattr(args, "jobs", None) is not None else [])], cwd=ROOT_DIR, check=False).returncode
    if getattr(args, "list_runs", False):
        return subprocess.run([*command, "--list-runs"], cwd=ROOT_DIR, check=False).returncode
    if getattr(args, "verify", None):
        return subprocess.run([*command, "--verify", args.verify], cwd=ROOT_DIR, check=False).returncode
    if getattr(args, "resume", None):
        # V6.6.10: the run folder holds its own settings (resume.json), so nothing else is needed
        return subprocess.run([*command, "--resume", *([] if args.resume == "latest" else [args.resume]), *device], cwd=ROOT_DIR, check=False).returncode
    if not args.host:
        print("name a --host (local or codespace), or --resume a stopped run", file=sys.stderr)
        return 2
    if args.if_due:
        view = _cycle_status(args, write=False)
        if not any(str(item.get("action", "")).startswith("aq cycle retrain") for item in view["due"]):
            print("no retrain due")
            return 0
    if args.procedure:
        command += ["--procedure", args.procedure]
    elif not args.smoke:
        print("name a --procedure, or run --smoke", file=sys.stderr)
        return 2
    if args.smoke:
        command.append("--smoke")
    if args.dry_run:
        command.append("--dry-run")
    # V6.6.10: these were dropped on the way to the script
    if getattr(args, "memory_profile", "standard") != "standard":
        command += ["--memory-profile", args.memory_profile]
    if getattr(args, "min_ram_gb", None) is not None:
        command += ["--min-ram-gb", str(args.min_ram_gb)]
    if getattr(args, "score_end", None):
        command += ["--score-end", args.score_end]
    if getattr(args, "run_id", None):
        command += ["--run-id", args.run_id]
    if getattr(args, "config_overlay", None):
        command += ["--config-overlay", args.config_overlay]
    command += device
    return subprocess.run(command, cwd=ROOT_DIR, check=False).returncode


def cmd_cycle(args: argparse.Namespace) -> int:
    """`aq cycle`: the research cycle, research round to retirement of a generation."""
    command = args.cycle_command
    if command == "research":
        return _cycle_research(args)
    if command == "status":
        view = _cycle_status(args)
        print(json.dumps(view, indent=1, default=str))  # the view is JSON either way; --json is accepted for the rubric's read convention
        return 0 if view["chain_valid"] is not False else 1
    if command == "daily":
        extra = ["--dry-run"] if args.dry_run else []
        ledger = args.ledger_file or str(ML_DIR / "cycle" / "generations.jsonl")
        return subprocess.run([sys.executable, str(ROOT_DIR / "scripts" / "cycle_daily.py"), "--ledger", ledger, *extra], cwd=ROOT_DIR, check=False).returncode
    if command == "decide":
        return subprocess.run(
            [sys.executable, str(ROOT_DIR / "scripts" / "cycle_decide.py"), "--generation", args.generation, "--weights", args.weights, "--ledger", args.ledger_file, "--session", args.session], cwd=ROOT_DIR, check=False,
        ).returncode
    if command == "retrain":
        return _cycle_retrain(args)
    if command == "promote":
        return _cycle_promote(args)
    if command == "schedule":
        return _cycle_schedule(args)
    raise SystemExit(f"unknown cycle command {command}")


def _formal_sorry_hits() -> list[str]:
    hits = []
    for path in sorted((FORMAL_DIR / "AetherFormal").glob("*.lean")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\b(sorry|admit)\b", line):
                hits.append(f"{path.relative_to(ROOT_DIR)}:{number}")
    return hits


def cmd_prove(args: argparse.Namespace) -> int:
    """`aq prove` (V6.4.3): builds the Lean 4 proofs in formal/ (Mathlib comes from its cache: `lake exe cache get`) and,
    with --regen-cases, rewrites aether_quant/_formal_cases/, the inputs and Lean-computed outputs that
    tests/test_formal_differential_*.py run the Python functions against. --check-sorry only scans the specs for an
    unfinished proof and needs no Lean install."""
    if getattr(args, "list", False):
        specs = sorted(path.stem for path in (FORMAL_DIR / "AetherFormal").glob("*.lean"))
        print(json.dumps(specs) if getattr(args, "json", False) else "\n".join(specs))
        return 0
    if args.check_sorry:
        hits = _formal_sorry_hits()
        if getattr(args, "json", False):
            print(json.dumps({"unfinished": hits}))
            return 1 if hits else 0
        for hit in hits:
            print(f"unfinished proof: {hit}")
        print(f"{len(hits)} sorry/admit in formal/AetherFormal/")
        return 1 if hits else 0
    lake = shutil.which("lake")
    if lake is None:
        print("lake not found: install elan (https://github.com/leanprover/elan), then `lake exe cache get` in formal/",
              file=sys.stderr)
        return 2
    target = f"AetherFormal.{args.module}" if args.module else "AetherFormal"
    exit_code = _run([lake, "build", target], cwd=FORMAL_DIR)
    if exit_code or not args.regen_cases:
        return exit_code
    # interpreted, so no Mathlib C code has to be compiled for an executable
    exit_code = _run([lake, "env", "lean", "--run", "AetherFormal/GenCases.lean", str(FORMAL_CASES_DIR)], cwd=FORMAL_DIR)
    if exit_code:
        return exit_code
    from aether_quant.formal import spec_sha256

    for path in sorted(FORMAL_CASES_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["spec_sha256"] = spec_sha256(FORMAL_DIR, data["spec_files"])
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")  # LF on Windows too: package data ships byte-identical
    print(f"regenerated {len(list(FORMAL_CASES_DIR.glob('*.json')))} case files in {FORMAL_CASES_DIR.relative_to(ROOT_DIR)}")
    return 0


def cmd_api(args: argparse.Namespace) -> int:
    host, port = getattr(args, "host", "127.0.0.1"), getattr(args, "port", 8001)
    if getattr(args, "check", False):
        import urllib.error

        try:
            with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=5) as response:
                print(f"api at {host}:{port}: {response.status} {response.read(200).decode('utf-8', 'replace')}")
                return 0 if response.status < 400 else 1
        except (urllib.error.URLError, OSError) as error:
            print(f"api at {host}:{port} is not answering: {error}", file=sys.stderr)
            return 1
    return _run([sys.executable, "-m", "uvicorn", "monitoring.api_server:app", "--host", host, "--port", str(port), *(["--reload"] if getattr(args, "reload", True) else [])])


DASHBOARD_IMAGE = "ghcr.io/leon1706-lol/aether-quant-dashboard:latest"


def dashboard_docker_command(*, image: str, port: int, data: str | None) -> list[str]:
    """`docker run` for the dashboard image: demo data by default, or a mounted tree (a real run's visualization/ and ml/)."""
    command = ["docker", "run", "--rm", "-p", f"127.0.0.1:{int(port)}:8000"]
    if data:
        command += ["-v", f"{Path(data).resolve()}:/app/data:ro", "-e", "AQ_DASHBOARD_ROOT=/app/data", "-e", "AQ_DASHBOARD_DEMO=0"]
    return command + [image]


def cmd_webui(args: argparse.Namespace) -> int:
    if getattr(args, "docker", False):
        image = args.image
        if args.build:
            image = "aether-quant-dashboard:latest"
            code = _run(["docker", "build", "--target", "dashboard", "-t", image, "."])
            if code:
                return code
        print(f"dashboard on http://localhost:{args.port} ({'demo data' if not args.data else args.data}); Ctrl+C stops it")
        if getattr(args, "open", False):
            import webbrowser

            webbrowser.open(f"http://localhost:{args.port}")
        return _run(dashboard_docker_command(image=image, port=args.port, data=args.data))
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    if getattr(args, "open", False):
        import webbrowser

        webbrowser.open(f"http://localhost:{args.port}")
    return _run([npm, "run", "dev", "--", "--port", str(getattr(args, "port", 8080))], cwd=WEBUI_DIR)


def _docker(command: list[str], args: argparse.Namespace) -> int:
    if getattr(args, "dry_run", False):
        print(" ".join(command))
        return 0
    if shutil.which("docker") is None:
        print("aq docker: docker is not installed or not on PATH", file=sys.stderr)
        return 1
    if not _docker_running():
        print("aq docker: Docker is not running: start Docker Desktop (or the docker daemon), then retry", file=sys.stderr)
        return 1
    return _run(command)


def _docker_running() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def cmd_docker_up(args: argparse.Namespace) -> int:
    if args.all:
        # "engine" is the one consolidated build (aether-quant-engine) that
        # backs the app AND every worker below - see docker-compose.yml's
        # own comment on the `engine` service and requirements/README.md.
        services = [
            "redis",
            "postgres",
            "engine",
            "experience-worker",
            "audit-worker",
            "performance-trigger-worker",
            "retraining-worker",
            "telegram-worker",
        ]
        return _docker(["docker", "compose", "up", "-d", *services], args)
    if args.lean:
        return _docker(["docker", "compose", "--profile", "lean", "up", "-d"], args)
    return _docker(["docker", "compose", "up", "-d", "redis", "postgres"], args)


def cmd_docker_build(args: argparse.Namespace) -> int:
    return _docker(["docker", "compose", "build", *(["--no-cache"] if getattr(args, "no_cache", False) else []), "engine"], args)


def cmd_docker_down(args: argparse.Namespace) -> int:
    return _docker(["docker", "compose", "down"], args)


def cmd_docker_ps(args: argparse.Namespace) -> int:
    return _docker(["docker", "compose", "ps"], args)


def cmd_docker_logs(args: argparse.Namespace) -> int:
    return _docker(["docker", "compose", "logs", "--tail", str(args.tail), *(["-f"] if args.follow else []), *([args.service] if args.service else [])], args)


def cmd_render_lean_config(args: argparse.Namespace) -> int:
    """Render the gitignored lean.live.json from .env.live / AETHER_* env vars.
    The tracked lean.json stays all-empty; live/paper deploy uses the rendered
    file via `--lean-config`. See execution/lean_config_render.py."""
    from execution.lean_config_render import build_render_environment, write_rendered_config

    account = getattr(args, "account", None) or None
    base = Path(args.base) if args.base else LEAN_JSON_PATH
    default_out = "lean.live.json" if not account or account == "default" else f"lean.live.{account}.json"
    out = Path(args.out) if args.out else ROOT_DIR / default_out
    env_file = Path(args.env_file) if args.env_file else ROOT_DIR / ".env.live"

    try:
        filled = write_rendered_config(base, out, build_render_environment(env_file=env_file, account_id=account), account_id=account)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Credential-load audit event (development/Problems.md #42) - field
    # NAMES only, matching the print statement below. A short-lived local
    # AuditQueue (this is a one-shot CLI invocation, not a long-running
    # process like main.py's) - never blocks/raises on a Redis hiccup.
    try:
        from audit import CREDENTIAL_LOAD, AuditQueue, build_audit_event

        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
        audit_config = config.get("phase_v2", {}).get("audit_log", {})
        AuditQueue(
            enabled=bool(audit_config.get("enabled", True)),
            stream_name=str(audit_config.get("redis_stream", "aether:audit")),
        ).push(build_audit_event(CREDENTIAL_LOAD, {"loaded_fields": filled}, actor="cli"))
    except Exception:
        pass

    if filled:
        # Field NAMES only - never the secret values.
        print(f"Rendered {out} with {len(filled)} field(s): {', '.join(filled)}")
    else:
        print(
            f"Rendered {out}, but NO secret fields were populated - check that "
            f"{env_file} exists and its AETHER_* values are set."
        )
    from execution.lean_config_render import validate_live_crypto_route

    try:
        route_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    except (OSError, ValueError):
        route_config = {}
    for warning in validate_live_crypto_route(route_config, filled):
        print(f"WARNING: {warning}", file=sys.stderr)
    print(f"Deploy against it with Lean's  --lean-config {out}")
    return 0


def _accounts_or_error():
    from execution.accounts_io import load_accounts

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    return load_accounts(ROOT_DIR, config.get("phase_v2", {}))


def cmd_users(args: argparse.Namespace) -> int:
    """`aq users add|list|remove` (V6.6.5, #350): dashboard and API users. A token is printed once and stored only as a hash."""
    from monitoring.auth import Role, make_user, new_token
    from monitoring.auth_io import load_users, save_users, users_file

    try:
        users = list(load_users())
    except ValueError as exc:
        print(f"error: {users_file()} is invalid: {exc}", file=sys.stderr)
        return 1
    if args.users_command == "list" and getattr(args, "json", False):
        print(json.dumps([{"name": user.name, "role": user.role.name.lower(), "accounts": list(user.accounts)} for user in users], indent=2))
        return 0
    if args.users_command == "rotate":
        match = next((user for user in users if user.name == args.name), None)
        if match is None:
            print(f"no user {args.name}", file=sys.stderr)
            return 1
        import aq_devtools

        if not aq_devtools.confirm(f"issue {args.name} a new token and revoke the old one?", assume_yes=getattr(args, "yes", False)):
            return 2
        token = new_token()
        users = [make_user(user.name, user.role, token, accounts=list(user.accounts)) if user.name == args.name else user for user in users]
        save_users(tuple(users))
        print(f"rotated {args.name}'s token; the old one no longer works")
        print(f"token (shown once, store it now): {token}")
        return 0
    if args.users_command == "list":
        if not users:
            print(f"no users ({users_file()}): the API reads are open and nothing can write")
        for user in users:
            print(f"{user.name:<24} {user.role.name.lower():<9} accounts {','.join(user.accounts)}")
        return 0
    if args.users_command == "remove":
        kept = [user for user in users if user.name != args.name]
        if len(kept) == len(users):
            print(f"no user {args.name}", file=sys.stderr)
            return 1
        import aq_devtools

        if not aq_devtools.confirm(f"remove {args.name} and revoke their token?", assume_yes=getattr(args, "yes", False)):
            return 2
        save_users(tuple(kept))
        print(f"removed {args.name}; their token no longer works")
        return 0
    if any(user.name == args.name for user in users):
        print(f"user {args.name} exists; remove it first to issue a new token", file=sys.stderr)
        return 1
    try:
        role = Role.parse(args.role)
        token = new_token()
        accounts = [item.strip() for item in (args.accounts or "*").split(",") if item.strip()]
        users.append(make_user(args.name, role, token, accounts=accounts))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    path = save_users(tuple(users))
    print(f"added {args.name} ({role.name.lower()}, accounts {','.join(accounts)}) to {path}")
    print(f"token (shown once, store it now): {token}")
    print("the API now requires a bearer token on every /api route but /api/health")
    return 0


def cmd_live_readiness(args: argparse.Namespace) -> int:
    """`aq live-readiness` (V6.6.5, #352): the paper-to-live scorecard, measured. Exit 1 unless every check passes."""
    from execution.live_readiness import render_markdown
    from execution.live_readiness_io import readiness_scorecard, write_scorecard

    paper_check = None
    if args.paper_check:
        try:
            paper_check = json.loads(Path(args.paper_check).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: cannot read {args.paper_check}: {exc}", file=sys.stderr)
            return 2
    scorecard = readiness_scorecard(ROOT_DIR, args.account or None, paper_check=paper_check)
    if args.markdown:
        print(render_markdown(scorecard))
    else:
        doc = scorecard.to_dict()
        print(f"{'READY' if scorecard.ready else 'NOT READY'} for live capital (account {scorecard.account}): "
              f"{doc['counts']['pass']} pass, {doc['counts']['fail']} fail, {doc['counts']['unknown']} unknown (unknown counts as fail)")
        for metric in scorecard.metrics:
            print(f"  [{metric.status:^7}] {metric.group:<10} {metric.label}: {metric.value if metric.value is not None else '-'} (needs {metric.threshold})")
    if not args.no_write:
        path = write_scorecard(ROOT_DIR, scorecard)
        print(f"wrote {path.relative_to(ROOT_DIR).as_posix()}")
    if args.docs:
        from execution.live_readiness_io import write_docs_block

        target = ROOT_DIR / "docs" / "live" / "paper-to-live.md"
        print(f"{'updated' if write_docs_block(target, render_markdown(scorecard)) else 'no AQ:READINESS markers in'} {target.relative_to(ROOT_DIR).as_posix()}")
    if args.json:
        from json_safety import atomic_write_json

        atomic_write_json(Path(args.json), scorecard.to_dict(), indent=2)
    return 0 if scorecard.ready else 1


def cmd_accounts(args: argparse.Namespace) -> int:
    """`aq accounts list|validate|status` (V6.6.5, #349)."""
    try:
        accounts = _accounts_or_error()
    except ValueError as exc:
        print(f"accounts.json is invalid: {exc}", file=sys.stderr)
        return 1
    if args.accounts_command == "validate":
        if getattr(args, "print_json", False):
            print(json.dumps({"valid": True, "accounts": [account.id for account in accounts]}))
            return 0
        print(f"accounts.json valid: {len(accounts)} account(s) ({', '.join(account.id for account in accounts)}); every override tightens the config")
        return 0
    if args.accounts_command == "list":
        if getattr(args, "print_json", False):
            print(json.dumps([{"id": account.id, "broker": account.broker, "environment": account.lean_environment, "mode": account.mode,
                               "description": account.description} for account in accounts], indent=2))
            return 0
        for account in accounts:
            print(f"{account.id:<16} {account.broker:<20} {account.lean_environment:<24} mode {account.mode or '(config)':<12} {account.description}")
        return 0
    from execution.accounts_io import account_status_rows

    rows = account_status_rows(ROOT_DIR, accounts)
    for row in rows:
        missing = f" missing {', '.join(row['secrets_missing'])}" if row["secrets_missing"] else ""
        print(f"{row['id']:<16} {row['broker']:<20} secrets {row['secrets']}{missing}; state {row['state']}; reconciliation breach {row['reconciliation_breach']}")
    if args.json:
        from json_safety import atomic_write_json

        atomic_write_json(Path(args.json), {"accounts": rows}, indent=2)
    return 0


def live_container_name(account) -> str:
    return "aether-quant-lean-live" if account.is_default else f"aether-quant-lean-live-{account.id}"


def live_compose_commands(account, *, lean_config: str) -> tuple[list[list[str]], dict[str, str]]:
    """The commands `aq live up` runs and the environment it runs them with (pure, for the tests)."""
    name = live_container_name(account)
    env = {"LEAN_LIVE_ENVIRONMENT": account.lean_environment, "LEAN_LIVE_CONFIG": lean_config, "AQ_ACCOUNT": "" if account.is_default else account.id}
    commands = [
        ["docker", "compose", "--profile", "lean-live", "run", "-d", "--name", name, "-e", f"AQ_ACCOUNT={env['AQ_ACCOUNT']}", "lean-live"],
        ["docker", "update", "--restart", "unless-stopped", name],
    ]
    return commands, env


def _status_of_container(name: str) -> tuple[int, str]:
    """(exit code, state) of one container: running, exited, or not found."""
    try:
        result = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", name], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 1, "unknown (docker not found)"
    return (0, result.stdout.strip()) if result.returncode == 0 else (1, "not found")


def cmd_live(args: argparse.Namespace) -> int:
    """`aq live up|down --account <id>` (V6.6.5, #349): one Lean live deployment per account, never with a looser config."""
    from execution.accounts import resolve_account

    try:
        account = resolve_account(_accounts_or_error(), args.account)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    name = live_container_name(account)
    if args.live_command == "status":
        code, out = _status_of_container(name)
        print(json.dumps({"account": account.id, "container": name, "state": out}) if getattr(args, "json", False) else f"account {account.id}: container {name} {out}")
        return code
    if args.live_command == "down":
        if args.dry_run:
            print(f"  docker rm -f {name}")
            return 0
        return _run(["docker", "rm", "-f", name])
    rendered = "lean.live.json" if account.is_default else f"lean.live.{account.id}.json"
    lean_config = rendered if (ROOT_DIR / rendered).exists() else "lean.json"
    if account.broker != "paper" and lean_config == "lean.json":
        suffix = "" if account.is_default else f" --account {account.id}"
        print(f"error: {rendered} is missing; run `aq render-lean-config{suffix}` first", file=sys.stderr)
        return 1
    commands, env = live_compose_commands(account, lean_config=lean_config)
    print(f"account {account.id}: {account.broker} via {account.lean_environment}, config {lean_config}, container {name}")
    if args.dry_run:
        for command in commands:
            print("  " + " ".join(command))
        return 0
    if account.lean_environment != "live-paper":
        import aq_devtools

        if not aq_devtools.confirm(f"start LIVE trading for account {account.id} ({account.broker}, real money)?", assume_yes=getattr(args, "yes", False)):
            return 2
    child_env = {**os.environ, **env}
    for command in commands:
        code = subprocess.run(command, cwd=ROOT_DIR, env=child_env, check=False).returncode
        if code:
            return code
    return 0


def cmd_secrets(args: argparse.Namespace) -> int:
    """`aq secrets status|set|delete` (V6.6.5, #348): where each credential comes from, never its value."""
    from execution.secrets import SECRET_NAMES
    from execution.secrets_io import all_secret_status, keyring_delete, keyring_set

    account = args.account or None
    if args.secrets_command == "status":
        rows = all_secret_status(account)
        width = max(len(row["name"]) for row in rows)
        print(f"secrets for account {account or 'default'} (values are never shown)")
        for row in rows:
            where = row["where"] or "-"
            flag = "stored safely" if row["stored_safely"] else ("plain environment variable" if row["resolved"] else "not set")
            print(f"  {str(row['name']).ljust(width)}  {'yes' if row['resolved'] else 'no '}  {flag:<26} {where}")
        if args.json:
            from json_safety import atomic_write_json

            atomic_write_json(Path(args.json), {"account": account or "default", "secrets": rows}, indent=2)
        return 0
    name = str(args.name).upper()
    if name not in SECRET_NAMES:
        print(f"unknown secret {name}; known: {', '.join(SECRET_NAMES)}", file=sys.stderr)
        return 2
    if args.secrets_command == "set":
        import getpass

        value = getpass.getpass(f"{name} for account {account or 'default'} (input hidden): ")
        if not value:
            print("nothing entered; nothing stored", file=sys.stderr)
            return 1
        try:
            keyring_set(name, value, account)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"stored {name} in the OS keyring (service aether-quant)")
        return 0
    import aq_devtools

    if not aq_devtools.confirm(f"delete {name} for account {account or 'default'} from the OS keyring?", assume_yes=getattr(args, "yes", False)):
        return 2
    removed = keyring_delete(name, account)
    print(f"{'removed' if removed else 'nothing stored for'} {name}")
    return 0


def cmd_secrets_check(args: argparse.Namespace) -> int:
    """Fail (non-zero) if secrets are about to be committed: a populated
    secret field in the tracked lean.json, or a tracked real `.env` file.
    Backs .githooks/pre-commit. Pure detection lives in
    execution/secret_scan.py."""
    from execution.secret_scan import find_populated_secret_fields, is_tracked_env_secret

    problems: list[str] = []

    if LEAN_JSON_PATH.exists():
        try:
            lean_config = json.loads(LEAN_JSON_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"Error reading lean.json: {exc}", file=sys.stderr)
            return 1
        populated = find_populated_secret_fields(lean_config)
        if populated:
            problems.append(
                "lean.json has populated secret field(s) that must not be committed "
                f"(render them into gitignored lean.live.json instead): {', '.join(populated)}"
            )

    # Ask git which files are tracked; flag any real .env among them. Degrades
    # gracefully (skips this check) outside a git repo or without git on PATH.
    try:
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=str(ROOT_DIR), capture_output=True, text=True, check=False
        )
        if tracked.returncode == 0:
            for path in tracked.stdout.splitlines():
                if is_tracked_env_secret(path):
                    problems.append(f"tracked secret file must not be committed: {path}")
    except (OSError, FileNotFoundError):
        pass

    if getattr(args, "json", False):
        print(json.dumps({"passed": not problems, "problems": problems}, indent=2))
        return 1 if problems else 0
    if problems:
        print("aq secrets-check FAILED:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    print("aq secrets-check passed: no committed secrets detected.")
    return 0


def cmd_audit_log(args: argparse.Namespace) -> int:
    """Query the tamper-evident audit log (development/Problems.md #42) -
    order placement, credential loads, live-mode transitions. Requires
    AETHER_POSTGRES_DSN (same var every other Postgres-backed `aq` command
    uses) - the audit-worker service must have drained at least one batch
    from Redis into Postgres for anything to show up here (see
    docker-compose.yml's audit-worker service / `python -m audit.postgres_worker`)."""
    import psycopg

    from audit import fetch_all_events_ordered, fetch_recent_events, verify_chain

    dsn = _lazy("secret_env")("POSTGRES_DSN", "")
    if not dsn:
        print("error: AETHER_POSTGRES_DSN is not set.", file=sys.stderr)
        return 1

    try:
        conn = psycopg.connect(dsn, autocommit=False)
    except Exception as exc:
        print(f"error: could not connect to Postgres: {exc}", file=sys.stderr)
        return 1

    try:
        if args.verify:
            rows = fetch_all_events_ordered(conn)
            valid, broken_index = verify_chain(rows)
            if not rows:
                print("aq audit-log --verify: table is empty — trivially valid.")
                return 0
            if valid:
                print(f"aq audit-log --verify: chain intact across {len(rows)} entries.")
                return 0
            broken_row = rows[broken_index]
            print(
                f"aq audit-log --verify: CHAIN BROKEN at entry {broken_index} "
                f"(event_id={broken_row['event_id']}, event_type={broken_row['event_type']}, "
                f"created_at={broken_row['created_at']}) — tampering or data loss detected.",
                file=sys.stderr,
            )
            return 1

        since = None
        if args.since:
            from datetime import datetime as _datetime
            from datetime import timezone as _timezone

            since = _datetime.fromisoformat(args.since).replace(tzinfo=_timezone.utc)
        rows = fetch_recent_events(conn, event_type=args.event_type, since=since, limit=args.limit)
        if getattr(args, "until", None):
            rows = [row for row in rows if str(row["created_at"])[:10] <= args.until]
        if getattr(args, "export", None):
            with Path(args.export).open("w", encoding="utf-8", newline="\n") as handle:
                for row in rows:
                    handle.write(json.dumps(row, default=str) + "\n")
            print(f"wrote {len(rows)} entries to {args.export}")
            return 0
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if not rows:
            print("aq audit-log: no matching entries.")
            return 0
        for row in rows:
            print(f"{row['created_at']}  {row['event_type']:<20} {row['actor']:<8} {json.dumps(row['payload'])}")
        return 0
    finally:
        conn.close()


RETRAIN_STAGES = ("plan", "train", "train_topology", "train_gating", "train_multitask", "train_sequence", "train_strategy_selector", "validate", "backtest",
                  "commit", "promote", "rollback", "status", "auto-rollback")


def cmd_retrain(args: argparse.Namespace) -> int:
    command = [sys.executable, "-m", "retraining.orchestrator", args.stage, *args.retrain_args]
    if getattr(args, "dry_run", False):
        print(" ".join(command))
        return 0
    return _run(command)


# Phase 4.8 - whole-universe bulk-backfill scripts, each its own standalone
# argparse/__main__ module with a PLURAL filter (--tickers/--series nargs="*",
# --apply) - genuinely different from cmd_fetch()'s single-ticker/ad-hoc IB
# tool below, which does NOT wire to or overlap with any of these three.
# None of them was reachable via `aq` before this - purely a discoverability
# wrapper, zero new backfill logic (each script's own main()/argparse is
# unchanged and still works standalone via `python -m data_pipeline.<module>`).
_BACKFILL_MODULE_BY_TARGET: dict[str, str] = {
    "dividends": "data_pipeline.dividend_backfill",
    "fred": "data_pipeline.fred_backfill",
    "yfinance": "data_pipeline.yfinance_backfill",
}


def cmd_backfill(args: argparse.Namespace) -> int:
    return _run([sys.executable, "-m", _BACKFILL_MODULE_BY_TARGET[args.target], *args.backfill_args])


def cmd_paper_readiness(args: argparse.Namespace) -> int:
    if getattr(args, "json", False):
        from execution.paper_readiness_report import build_paper_readiness_view

        dsn = _lazy("secret_env")("POSTGRES_DSN", "")
        if not dsn:
            print("aq paper-readiness: AETHER_POSTGRES_DSN is not set (the checks read the trading history in Postgres)", file=sys.stderr)
            return 1
        import psycopg

        conn = psycopg.connect(dsn, autocommit=False)
        try:
            view = build_paper_readiness_view(conn, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        finally:
            conn.close()
        print(json.dumps(view, indent=2, default=str))
        return 0 if view.get("ready", False) else 1
    return _run([sys.executable, "-m", "execution.paper_readiness_report"])


def cmd_clean(args: argparse.Namespace) -> int:
    """`aq clean ml|coverage|caches|build`: list (and with --apply, delete) regenerable files. Never backtests/, data/ or the
    active models."""
    import shutil

    import aq_devtools

    if getattr(args, "target", "ml") != "ml":
        finder = {"coverage": aq_devtools.coverage_paths, "caches": aq_devtools.cache_paths, "build": aq_devtools.build_paths}[args.target]
        return aq_devtools.clean_paths(finder(ROOT_DIR), apply=args.apply, assume_yes=getattr(args, "yes", False), as_json=args.json, root=ROOT_DIR)
    from evaluation.ml_cleanup import plan_ml_cleanup

    plan = plan_ml_cleanup(
        ML_DIR, keep_versions=args.keep_versions, keep_backups=args.keep_backups,
        strip_walk_forward_datasets=args.strip_walk_forward_datasets,
    )
    gigabytes = plan["total_bytes"] / 1e9
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"ml/ cleanup plan: {len(plan['items'])} items, {gigabytes:.2f} GB; protected {len(plan['protected'])} paths; "
              f"active version ids {plan['active_version_ids']}")
        for item in sorted(plan["items"], key=lambda entry: -entry["bytes"])[:40]:
            print(f"  {item['bytes'] / 1e6:10.1f} MB  {item['kind']:<20} {item['path']}  ({item['reason']})")
    if not args.apply:
        if not args.json:
            print("dry run: nothing deleted (pass --apply to delete the items above)")
        return 0
    if not aq_devtools.confirm(f"delete {len(plan['items'])} ml/ items ({gigabytes:.2f} GB)?", assume_yes=getattr(args, "yes", False)):
        return 2
    for item in plan["items"]:
        path = Path(item["path"])
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_file():
            path.unlink(missing_ok=True)
    print(f"deleted {len(plan['items'])} items ({gigabytes:.2f} GB)")
    return 0


def _override_target(args: argparse.Namespace) -> Path:
    """config.json for the default account; state/accounts/<id>/overrides.json for a named one (V6.6.5, #349)."""
    account_id = getattr(args, "account", None)
    if not account_id or account_id == "default":
        return CONFIG_PATH
    from execution.accounts import override_path, resolve_account

    target = override_path(ROOT_DIR, resolve_account(_accounts_or_error(), account_id))
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text("{}", encoding="utf-8")
    return target


def _audit_override(switch: str, value: object, target: Path) -> None:
    """A manual safety override is a live-mode transition: recorded in the audit log when Redis is there, never blocking."""
    try:
        from audit import LIVE_MODE_TRANSITION, AuditQueue, build_audit_event

        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
        audit_config = config.get("phase_v2", {}).get("audit_log", {})
        AuditQueue(enabled=bool(audit_config.get("enabled", True)), stream_name=str(audit_config.get("redis_stream", "aether:audit"))).push(
            build_audit_event(LIVE_MODE_TRANSITION, {"event": "manual_override", "switch": switch, "value": value, "target": target.name}, actor="cli"))
    except Exception:  # the audit log is best effort here; the override itself is what the operator asked for
        pass


_LOOSENING = {("trade_lock", False), ("trade_lock", None), ("kill_switch", False), ("kill_switch", None)}


def _override_change(args: argparse.Namespace, switch: str, value: object, current: object, target: Path, write) -> int:
    """Shared by trade-lock and kill-switch: --dry-run prints old -> new; loosening a safety switch asks first."""
    if getattr(args, "dry_run", False):
        print(f"{switch} override: {current} -> {value} in {target.name} (dry run)")
        return 0
    if (switch, value) in _LOOSENING:
        import aq_devtools

        if not aq_devtools.confirm(f"loosen the {switch.replace('_', ' ')} ({current} -> {value})?", assume_yes=getattr(args, "yes", False)):
            return 2
    write(value, target)
    _audit_override(switch, value, target)
    return 0


def cmd_trade_lock(args: argparse.Namespace) -> int:
    target = _override_target(args)
    current = _lazy("read_manual_trade_lock_override")(target)
    if getattr(args, "status", False) and getattr(args, "json", False):
        print(json.dumps({"trade_lock_override": current, "target": str(target)}))
        return 0
    if not getattr(args, "status", False):
        value = True if args.on else False if args.off else None
        code = _override_change(args, "trade_lock", value, current, target, _lazy("write_manual_trade_lock_override"))
        if code or getattr(args, "dry_run", False):
            return code
        print({True: "Trade lock override: ON (trading forced paused).", False: "Trade lock override: OFF (trading forced resumed, even past a sticky total-drawdown lock).",
               None: "Trade lock override: AUTO (back to today's default automatic behavior)."}[value])
        return 0
    label = {True: "ON (forced paused)", False: "OFF (forced resumed)", None: "AUTO (automatic behavior)"}[current]
    print(f"Trade lock override: {label}")
    return 0


def _cmd_kill_switch_history(args: argparse.Namespace) -> int:
    """Queries the SAME tamper-evident audit log as `aq audit-log`
    (development/Problems.md #42), filtering for kill-switch trips. main.py's
    Phase 6 wiring pushes a trip as a LIVE_MODE_TRANSITION event with
    payload {"event": "kill_switch_tripped", ...} - LIVE_MODE_TRANSITION is
    reused rather than registering a new EVENT_TYPES entry (audit/redis_queue.py
    fixes that tuple; build_audit_event() raises ValueError on anything else)."""
    import psycopg

    from audit import LIVE_MODE_TRANSITION, fetch_recent_events

    dsn = _lazy("secret_env")("POSTGRES_DSN", "")
    if not dsn:
        print("error: AETHER_POSTGRES_DSN is not set.", file=sys.stderr)
        return 1

    try:
        conn = psycopg.connect(dsn, autocommit=False)
    except Exception as exc:
        print(f"error: could not connect to Postgres: {exc}", file=sys.stderr)
        return 1

    try:
        rows = fetch_recent_events(conn, event_type=LIVE_MODE_TRANSITION, limit=args.limit)
        trip_rows = [row for row in rows if row["payload"].get("event") == "kill_switch_tripped"]
        if not trip_rows:
            print("aq kill-switch --history: no kill-switch trips recorded.")
            return 0
        for row in trip_rows:
            print(f"{row['created_at']}  {json.dumps(row['payload'])}")
        return 0
    finally:
        conn.close()


def cmd_kill_switch(args: argparse.Namespace) -> int:
    target = _override_target(args)
    if args.history:
        return _cmd_kill_switch_history(args)
    current = _lazy("read_kill_switch_manual_override")(target)
    if getattr(args, "status", False) and getattr(args, "json", False):
        print(json.dumps({"kill_switch_override": current, "target": str(target)}))
        return 0
    if not getattr(args, "status", False):
        value = True if args.arm else False if args.disarm else None
        code = _override_change(args, "kill_switch", value, current, target, _lazy("write_kill_switch_manual_override"))
        if code or getattr(args, "dry_run", False):
            return code
        print({True: "Kill switch override: ARMED (forced evaluation active, even if phase_v2.risk.kill_switch.enabled is false).",
               False: "Kill switch override: DISARMED (forced off, even if phase_v2.risk.kill_switch.enabled is true).",
               None: "Kill switch override: AUTO (defers to phase_v2.risk.kill_switch.enabled)."}[value])
        return 0
    label = {True: "ARMED (forced on)", False: "DISARMED (forced off)", None: "AUTO (defers to config)"}[current]
    print(f"Kill switch override: {label}")
    return 0


class ConfigPathError(Exception):
    """Raised by _get_config_value/_set_config_value for a bad dotted path."""


def _get_config_value(config: dict, dotted_path: str) -> object:
    node = config
    walked: list[str] = []
    for segment in dotted_path.split("."):
        walked.append(segment)
        if not isinstance(node, dict) or segment not in node:
            raise ConfigPathError(f"no such config key: {'.'.join(walked)!r}")
        node = node[segment]
    return node


def _coerce_config_value(raw: str) -> object:
    """JSON-first parsing so true/false/123/0.5/[...]/{...} all become their
    real type automatically; anything that isn't valid JSON on its own
    (e.g. a bare word) is kept as a plain string."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _set_config_value(config: dict, dotted_path: str, raw_value: str) -> tuple[object, object, bool]:
    """Mutates `config` in place. Returns (old_value, new_value, type_changed) -
    deliberately does not refuse to overwrite a list/dict: the caller wants
    full read/write access to every key, not just scalars. Safety instead
    comes from always reporting old -> new (and a type-change warning) to
    the caller, plus the automatic config.json.bak snapshot cmd_config()
    writes before every set."""
    *parents, leaf = dotted_path.split(".")
    node = config
    for segment in parents:
        if not isinstance(node, dict) or segment not in node:
            raise ConfigPathError(f"no such config key: {dotted_path!r}")
        node = node[segment]
    if not isinstance(node, dict) or leaf not in node:
        raise ConfigPathError(f"no such config key: {dotted_path!r}")
    old_value = node[leaf]
    new_value = _coerce_config_value(raw_value)
    node[leaf] = new_value
    return old_value, new_value, type(old_value) is not type(new_value)


def _iter_leaf_paths(node: object, prefix: str = "") -> Iterator[str]:
    """Recursively yields every dot-joined leaf path under `node`. A "leaf"
    is any non-dict value (or an empty dict) - list-valued keys show up as
    one leaf, never expanded per-element."""
    if isinstance(node, dict) and node:
        for key, value in node.items():
            yield from _iter_leaf_paths(value, f"{prefix}.{key}" if prefix else key)
    else:
        yield prefix


def _reject_duplicates(pairs: list[tuple[str, object]]) -> dict:
    keys = [key for key, _ in pairs]
    duplicated = sorted({key for key in keys if keys.count(key) > 1})
    if duplicated:
        raise ValueError(f"duplicate key(s) {duplicated}")
    return dict(pairs)


def _validate_json_config(json_path: Path, args: argparse.Namespace) -> int:
    """Parse with duplicate keys refused and NaN/inf refused, and for config.json load it through main.py's own readers."""
    problems: list[str] = []
    text = json_path.read_text(encoding="utf-8")
    try:
        json.loads(text, object_pairs_hook=_reject_duplicates, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(f"{name} is not valid JSON")))
    except ValueError as error:
        problems.append(str(error))
    if not problems and json_path == CONFIG_PATH:
        config = json.loads(text)
        for section in ("phase1", "phase_v2"):
            if not isinstance(config.get(section), dict):
                problems.append(f"{section} is missing or not an object")
        if not problems:
            from inference.exported_model import resolve_model_ensemble_config
            from portfolio.legacy_sleeve import resolve_legacy_signal_params

            for label, reader in (("model ensemble", lambda: resolve_model_ensemble_config(config)), ("legacy signal", lambda: resolve_legacy_signal_params(config, 0.5))):
                try:
                    reader()
                except (KeyError, TypeError, ValueError) as error:
                    problems.append(f"{label}: {type(error).__name__}: {error}")
    if getattr(args, "json", False):
        print(json.dumps({"file": json_path.name, "valid": not problems, "problems": problems}, indent=2))
    else:
        print(f"{json_path.name}: valid" if not problems else f"{json_path.name}: " + "; ".join(problems))
    return 1 if problems else 0


def _dispatch_json_config_command(args: argparse.Namespace, json_path: Path, command_attr: str) -> int:
    """Shared dispatch for `aq config`/`aq lean` - both are the same
    dump/get/set/keys tool over a single flat JSON file, just pointed at a
    different path. See cmd_config()/cmd_lean()."""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    command = getattr(args, command_attr, None)

    try:
        if command is None:
            print(json.dumps(data, indent=2))
            return 0

        if command == "get":
            value = _get_config_value(data, args.dotted_path)
            if getattr(args, "json", False):
                print(json.dumps(value, indent=2))
            else:
                print(value if isinstance(value, str) else json.dumps(value, indent=2))
            return 0

        if command == "keys":
            root = _get_config_value(data, args.dotted_prefix) if args.dotted_prefix else data
            paths = list(_iter_leaf_paths(root, args.dotted_prefix or ""))
            print(json.dumps(paths, indent=2) if getattr(args, "json", False) else "\n".join(paths))
            return 0

        if command == "diff":
            import aq_devtools

            return aq_devtools.cmd_json_diff(json_path, args)

        if command == "validate":
            return _validate_json_config(json_path, args)

        if command == "set":
            if json_path == LEAN_JSON_PATH:
                from execution.secret_scan import is_secret_field

                if is_secret_field(args.dotted_path.split(".")[-1]) and str(args.value).strip():
                    print(f"error: {args.dotted_path} is a secret: lean.json stays empty (store it with `aq secrets set`, then `aq render-lean-config`)", file=sys.stderr)
                    return 1
            preview = copy.deepcopy(data)
            old_value, new_value, type_changed = _set_config_value(preview, args.dotted_path, args.value)
            if type_changed and old_value is not None and not getattr(args, "force", False):
                print(f"error: {args.dotted_path} would change type from {type(old_value).__name__} to {type(new_value).__name__} "
                      f"({old_value!r} -> {new_value!r}); pass --force if that is meant", file=sys.stderr)
                return 1
            if getattr(args, "dry_run", False):
                print(f"{args.dotted_path}: {old_value!r} -> {new_value!r} (dry run)")
                return 0
            shutil.copy2(json_path, json_path.with_suffix(".json.bak"))
            data = preview
            json_path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
            print(f"{args.dotted_path}: {old_value!r} -> {new_value!r}")
            if type_changed:
                print(
                    f"WARNING: type changed from {type(old_value).__name__} to {type(new_value).__name__} "
                    f"for {args.dotted_path}",
                    file=sys.stderr,
                )
            if json_path == CONFIG_PATH and args.dotted_path == "phase_v2.inference_parallelism.enabled" and new_value:
                print(
                    "WARNING: phase_v2.inference_parallelism.enabled=true - development/Problems.md #65 "
                    "measured this ProcessPoolExecutor pool as dramatically slower than sequential on "
                    "Windows' spawn start method (never measured on Linux/fork). main.py will also log "
                    "this at startup on Windows if the pool actually starts.",
                    file=sys.stderr,
                )
            return 0

        if command == "preset":
            return _dispatch_config_preset_command(args, data, json_path)
    except ConfigPathError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    return 1


def _dispatch_config_preset_command(args: argparse.Namespace, data: dict, json_path: Path) -> int:
    """`aq config preset` (V5.1 Phase 1) - list/show/apply a named
    dotted-key-override block from phase_v2.presets. Reuses
    _get_config_value()/_set_config_value() so backup/type-coercion/old->new
    printing are IDENTICAL to a manual `aq config set` per key - a preset
    is just several `set` calls applied together, never a separate write
    path. Only registered under `config` (not `lean` - presets are a
    config.json-only concept)."""
    presets_root = data.get("phase_v2", {}).get("presets", {})
    preset_names = sorted(name for name in presets_root if name != "active")

    if args.preset_list:
        active = presets_root.get("active")
        for name in preset_names:
            print(f"{name}{' (active)' if name == active else ''}")
        return 0

    if args.preset_show:
        preset_values = presets_root.get(args.preset_show)
        if preset_values is None:
            print(f"error: no such preset {args.preset_show!r} - available: {preset_names}", file=sys.stderr)
            return 1
        print(json.dumps(preset_values, indent=2))
        return 0

    if args.preset_apply:
        preset_values = presets_root.get(args.preset_apply)
        if preset_values is None:
            print(f"error: no such preset {args.preset_apply!r} - available: {preset_names}", file=sys.stderr)
            return 1

        # Validate every dotted path resolves BEFORE writing anything -
        # apply the whole preset or none. A partial apply that failed
        # halfway through would leave config.json in a mixed state no
        # preset actually describes.
        for dotted_path in preset_values:
            _get_config_value(data, dotted_path)

        if args.preset_dry_run:
            for dotted_path, new_value in preset_values.items():
                old_value = _get_config_value(data, dotted_path)
                print(f"{dotted_path}: {old_value!r} -> {new_value!r} (dry run)")
            return 0

        shutil.copy2(json_path, json_path.with_suffix(".json.bak"))
        for dotted_path, new_value in preset_values.items():
            old_value, applied_value, type_changed = _set_config_value(data, dotted_path, json.dumps(new_value))
            print(f"{dotted_path}: {old_value!r} -> {applied_value!r}")
            if type_changed:
                print(f"WARNING: type changed for {dotted_path}", file=sys.stderr)
        if "active" in presets_root:
            _set_config_value(data, "phase_v2.presets.active", json.dumps(args.preset_apply))
        json_path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
        return 0

    # No flag given - print the whole presets block, same "bare command
    # dumps everything" convention as `aq config` itself.
    print(json.dumps(presets_root, indent=2))
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    return _dispatch_json_config_command(args, CONFIG_PATH, "config_command")


def cmd_lean(args: argparse.Namespace) -> int:
    return _dispatch_json_config_command(args, LEAN_JSON_PATH, "lean_command")

    return 1


def cmd_fetch(args: argparse.Namespace) -> int:
    ib = None
    fetch_fn = None
    extra_metadata = None
    if args.asset_class in IB_ASSET_CLASSES:
        if args.expiry is None:
            print(f"error: --expiry is required for asset_class={args.asset_class!r}", file=sys.stderr)
            return 1
        if args.asset_class == "options" and (args.strike is None or args.right is None):
            print("error: --strike and --right are required for asset_class='options'", file=sys.stderr)
            return 1

        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        lean_config = json.loads(LEAN_JSON_PATH.read_text(encoding="utf-8"))
        try:
            ib = _lazy("connect_ib")(config, lean_config)
        except _lazy("IBNotConfiguredError") as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

        family_ticker = args.family_ticker or args.ticker.upper()
        if args.asset_class == "futures":
            contract_spec = _lazy("load_futures_contract_specs")().get(args.ticker.upper(), {})
            fetch_fn = lambda symbol, start, end: _lazy("fetch_future_historical_bars")(  # noqa: E731
                ib, symbol, contract_spec, start, end, contract_month=args.contract_month
            )
            extra_metadata = {"family_ticker": family_ticker}
            if args.contract_month:
                extra_metadata["contract_month"] = args.contract_month
        else:
            fetch_fn = lambda symbol, start, end: _lazy("fetch_option_historical_bars")(  # noqa: E731
                ib, symbol, args.expiry, args.strike, args.right, start, end
            )
            extra_metadata = {
                "family_ticker": family_ticker,
                "strike": args.strike,
                "expiry": args.expiry,
                "right": args.right,
            }

    try:
        fetch_kwargs = {"fetch_fn": fetch_fn} if fetch_fn is not None else {}
        report = _lazy("fetch_adhoc_asset")(
            args.asset_class, args.ticker, args.start, args.end, apply=args.apply,
            extra_metadata=extra_metadata, **fetch_kwargs,
        )
    finally:
        if ib is not None:
            _lazy("disconnect_ib")(ib)

    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, default=str))
        return 1 if report["action"] == "no_data_returned" else 0
    label = "APPLY" if args.apply else "DRY RUN"
    print(f"{label} — {report['ticker']} ({report['yahoo_symbol']}): {report['action']}, rows_fetched={report['rows_fetched']}")
    if report["suggested_available_from"]:
        print(f"    date range fetched: {report['suggested_available_from']} .. {report['suggested_available_to']}")
    print(f"    data_path: {report['data_path']}")

    if report["config_status"] == "added":
        print(f"    config.json: added a new {report['ticker']} asset block to phase1.universe.assets[]")
    elif report["config_status"] == "already_exists":
        print(
            f"    config.json: {report['ticker']} is already configured - left untouched. "
            "Use data_pipeline/yfinance_backfill.py to extend an existing asset's date range instead."
        )

    if not args.apply:
        print("\nDry run only — nothing was written. Re-run with --apply to write the zip file and update config.json.")
    elif report["action"] == "written":
        print("\nReady to prepare training: run `python train.py --dataset-only` to confirm this ticker's asset quality, then `python train.py` when ready.")

    return 1 if report["action"] == "no_data_returned" else 0


def _broker_keys_present() -> bool:
    """Both venues' keys are on hand: in the rendered `lean.live.json` or a stored secret (file, Docker secret, env, keyring).
    The tracked lean.json stays empty by design (`aq secrets-check`), so it is never the only place looked (V6.6.5, #348)."""
    from evaluation.research_cycle import read_json_or
    from execution.secrets_io import load_secret

    rendered = read_json_or(ROOT_DIR / "lean.live.json", {})
    ib = str(rendered.get("ib-account") or "").strip() or load_secret("IB_ACCOUNT").value is not None
    coinbase = str(rendered.get("coinbase-api-key") or "").strip() or load_secret("COINBASE_API_KEY").value is not None
    return bool(ib) and bool(coinbase)


def cmd_ib(_args: argparse.Namespace) -> int:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    lean_config = json.loads(LEAN_JSON_PATH.read_text(encoding="utf-8"))
    rendered = ROOT_DIR / "lean.live.json"
    if rendered.exists():  # the secret-bearing render (`aq render-lean-config`) overlays the empty template
        try:
            lean_config = {**lean_config, **json.loads(rendered.read_text(encoding="utf-8"))}
        except (OSError, ValueError):
            pass
    status = _lazy("ib_readiness_status")(config, lean_config)
    if getattr(_args, "json", False):
        result = {"status": status}
        if status not in ("disabled", "enabled_but_lean_credentials_missing"):
            reachable, detail = _lazy("attempt_connection")(config, lean_config)
            result.update(reachable=reachable, detail=detail)
        print(json.dumps(result, indent=2))
        return 0 if status == "disabled" or result.get("reachable") else 1

    if status == "disabled":
        print("IB: disabled (phase_v2.ib.enabled is false)")
        print("    Enable with: aq config set phase_v2.ib.enabled true")
        return 0

    if status == "enabled_but_lean_credentials_missing":
        print("IB: enabled in config.json, but no IB credentials are rendered (lean.live.json)")
        print("    Store them with: aq secrets set IB_ACCOUNT  (and IB_USER_NAME, IB_PASSWORD), then aq render-lean-config")
        print("    The tracked lean.json stays empty: aq secrets-check fails a commit that fills it.")
        return 1

    reachable, detail = _lazy("attempt_connection")(config, lean_config)
    if reachable:
        print(f"IB: {detail} (connected to {config['phase_v2']['ib'].get('host')}:{config['phase_v2']['ib'].get('port')})")
        return 0

    print(f"IB: enabled and credentialed, but not reachable — {detail}")
    print("    Check that TWS or IB Gateway is running and logged in on the configured host/port.")
    return 1


def cmd_assets(_args: argparse.Namespace) -> int:
    """`aq assets status`: one command reporting full multi-asset-class
    readiness at a glance - IB, the futures_risk/options_risk feature
    flags, how many futures contract specs are loaded, how much of the
    FRED yield-curve cache is populated, and how many futures/options
    assets are actually configured in config.json's universe. Read-only
    reporting only - basic enable/disable of any of these already works
    today via the generic
    `aq config set phase_v2.{ib,futures_risk,options_risk}.enabled true|false`
    (_dispatch_json_config_command), same as cmd_ib's own "Enable with"
    hint.

    The actual report is built by monitoring/assets_status.py::
    build_assets_status() - shared with the webui's `/api/assets-status`
    endpoint so the readiness logic is defined exactly once."""
    from monitoring.assets_status import build_assets_status

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    lean_config = json.loads(LEAN_JSON_PATH.read_text(encoding="utf-8"))
    report = build_assets_status(config, lean_config)
    if getattr(_args, "json", False):
        print(json.dumps(report, indent=2, default=str))
        return 0

    print(f"IB: {report['ib_status']}")
    print(f"futures_risk.enabled: {report['futures_risk_enabled']}")
    print(f"options_risk.enabled: {report['options_risk_enabled']}")
    tickers = ", ".join(report["futures_contract_specs_tickers"]) or "none"
    print(f"Futures contract specs loaded: {report['futures_contract_specs_loaded']} ({tickers})")
    most_recent = report["fred_cache_most_recent_date"] or "never populated"
    print(f"FRED cache: {report['fred_cache_series_count']} series populated, most recent date: {most_recent}")
    print(f"Configured futures assets: {report['configured_futures_assets']}")
    print(f"Configured options assets: {report['configured_options_assets']}")
    # V5.1 Phase 2, Step 2.5 - development/Problems.md: derivatives macro
    # features are computed every dataset build, but deliberately left out
    # of phase1.features.input_set (constant 0.0 with no futures/options
    # contract subscribed - see build_dataset_manifest()'s
    # computed_but_unused_features list for the code-enforced version of
    # this same fact).
    derivatives_in_input_set = config.get("phase1", {}).get("features", {}).get("derivatives_in_input_set", False)
    status = "in input_set" if derivatives_in_input_set else "computed, NOT in input_set"
    print(
        "Derivatives macro features (futures_term_structure_slope, options_put_call_ratio, "
        f"options_implied_vol_skew): {status} - needs a futures/options contract subscribed "
        "(IB-gated) to carry real signal; flip phase1.features.derivatives_in_input_set "
        "once one is."
    )

    return 0


def _apply_preset_in_memory(config: dict, preset: dict) -> dict:
    """Applies a phase_v2.presets.<name> dotted-key overlay to an IN-MEMORY
    deep copy of `config` only - `aq evaluate --preset` must never write
    config.json (that is `aq config preset --apply`'s job, a separate
    command). Reuses _set_config_value()'s own dotted-path resolution -
    json.dumps() round-trips each already-typed preset value through the
    same string-coercion path `aq config set` uses, so both entry points
    share one implementation and can never silently disagree on how a
    dotted path resolves."""
    overlaid = copy.deepcopy(config)
    for dotted_path, value in preset.items():
        _set_config_value(overlaid, dotted_path, json.dumps(value))
    return overlaid


def _write_evaluation_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def _refresh_readme_evaluation_sections() -> None:
    """Best-effort call to generate_evaluation_report.py after any `aq
    evaluate` flag that could have changed what's on ml/evaluation/ or
    ml/versions/walk-forward-*/ - mirrors cmd_backtest()'s own "a report-
    generation bug must never fail the real command" contract. Lazily
    imported for the same reason as this function's pandas/torch imports
    above: every other `aq` subcommand's startup must stay unaffected."""
    try:
        from generate_evaluation_report import update_readme_evaluation_sections

        update_readme_evaluation_sections()
    except Exception as exc:
        print(f"warning: README evaluation-section refresh failed: {exc}", file=sys.stderr)


def _run_lean_report(args: argparse.Namespace, config: dict, run_dir: Path, *, pin: bool) -> int:
    """`aq evaluate --lean-report`: evaluation/lean_report.py's steps against one run, each through cmd_evaluate on a copy
    of `args`; a failing step is reported and the rest still run. Returns 1 when any step failed."""
    from evaluation.lean_report import lean_report_steps

    if pin:
        try:
            from generate_backtest_report import update_readme_from_latest_backtest

            update_readme_from_latest_backtest(backtest_dir=run_dir)
        except Exception as exc:
            print(f"warning: Lean headline refresh failed: {exc}", file=sys.stderr)
    failed = []
    for label, overrides in lean_report_steps(config):
        step_args = argparse.Namespace(**vars(args))
        for key, value in overrides.items():
            setattr(step_args, key, value)
        step_args.backtest_dir = str(run_dir)
        print(f"--- {label} ({run_dir.name})")
        try:
            exit_code = cmd_evaluate(step_args)
        except Exception as exc:
            print(f"warning: {label} failed: {exc}", file=sys.stderr)
            exit_code = 1
        if exit_code:
            failed.append(label)
    print(f"Lean report for {run_dir.name}: {len(failed)} step(s) failed{': ' + ', '.join(failed) if failed else ''}")
    return 1 if failed else 0


def _phase_deflation_inputs() -> dict | None:
    """N and the trial variance from the ledgers, once V6.6.0's selection has candidates. Before then the registry's cross-window
    spread stands, as `alpha_proof.period_report` documents. N is the project's own (`project_deflation_inputs`, every ledger of
    `trial_ledger.PROJECT_LEDGERS`): a hand-kept list here had missed V6.7.2's (#439)."""
    from evaluation.trial_ledger import project_deflation_inputs, read_ledger

    evaluation = ML_DIR / "evaluation"
    current = read_ledger(evaluation / "v660" / "trial_ledger.jsonl")
    if not (evaluation / "trial_registry.json").exists() or not any(entry["role"] == "candidate" for entry in current):
        return None
    return project_deflation_inputs(evaluation, window="v660_selection")


def _forward_ledger_rows(args: argparse.Namespace) -> list[dict]:
    """The ledger from `--ledger-file`, or from the branch the scheduled Action writes."""
    if getattr(args, "ledger_file", None):
        from evaluation.forward_ledger import read_ledger

        return read_ledger(Path(args.ledger_file))
    branch = getattr(args, "ledger_branch", None) or "forward-ledger"
    subprocess.run(["git", "fetch", "--quiet", "origin", f"{branch}:{branch}"], cwd=ROOT_DIR, check=False)
    shown = subprocess.run(["git", "show", f"{branch}:forward/ledger.jsonl"], cwd=ROOT_DIR, capture_output=True, text=True, encoding="utf-8", check=False)
    if shown.returncode != 0:
        return []
    return [json.loads(line) for line in shown.stdout.splitlines() if line.strip()]


def _resolve_lean_run_dir(args: argparse.Namespace) -> Path | None:
    """`--backtest-dir`, else the README pin, else the newest finished Lean run: the same run for every Lean-reading flag."""
    from generate_backtest_report import resolve_lean_run_dir

    return resolve_lean_run_dir(getattr(args, "backtest_dir", None), ROOT_DIR / "backtests")


def _blend_raw_scores_for_dataset(dataset, config: dict, sequence_window_default: int, ml_dir: Path | None = None):
    """The live path's rank score for every dataset row: the config-driven,
    promotion-gate-aware head blend (portfolio/rank_signal.py), NOT the
    single hard-coded head the idealized `--rank-book` run scores with.
    Mirrors the block --calibrate-book-spread / --replay-rolling-ic-gate
    each carry inline (this file's established duplication convention);
    new callers use this one. Returns (raw_scores, policy). `ml_dir` (V6.0.0)
    scores the models of another directory, e.g. a candidate's
    ml/versions/<id>, without installing them."""
    from evaluation import compute_blended_raw_scores, predict_heads

    ml_dir = Path(ml_dir) if ml_dir is not None else ML_DIR
    from portfolio.rank_signal import resolve_rank_signal_policy

    training_metrics_by_model: dict[str, dict | None] = {}
    for model_name, metrics_filename in (
        ("sequence", "sequence_training_metrics.json"),
        ("multitask", "multitask_training_metrics.json"),
    ):
        metrics_path = ml_dir / metrics_filename
        training_metrics_by_model[model_name] = (
            json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
        )
    policy = resolve_rank_signal_policy(training_metrics_by_model, config)
    active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

    from evaluation.model_predictions import predict_heads_ensemble
    from inference.exported_model import load_ensemble_member_exports, resolve_model_ensemble_config

    ensemble = resolve_model_ensemble_config(config)
    predictions_by_model_head: dict[str, dict[str, object]] = {}
    for model_kind_for_head in policy["model_priority"]:
        model_filename, schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
        model_path = ml_dir / model_filename
        schema_path = ml_dir / schema_filename
        if not model_path.exists() or not schema_path.exists():
            continue  # best-effort - a missing model falls through to the next model_priority entry
        feature_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        # V6.4.4: ranked inputs (phase1.features.cross_sectional_inputs) feed the multitask model only, as in main.py.
        model_frame = dataset
        if model_kind_for_head == "multitask":
            from features.cross_sectional_inputs import apply_cross_sectional_inputs

            model_frame = apply_cross_sectional_inputs(dataset, config, feature_schema["model_input_names"])
        # V6.1.0: a seed ensemble (phase_v2.model_ensemble) replaces the single export, exactly as main.py loads it.
        members = (
            load_ensemble_member_exports(ml_dir / ensemble[f"{model_kind_for_head}_dir"]) if ensemble["enabled"] else []
        )
        predict_kwargs = dict(
            model_kind=model_kind_for_head,
            sequence_feature_schema=feature_schema if model_kind_for_head == "sequence" else None,
            configured_window_size=int(sequence_window_default),
            batched=True,  # V5.8.0: chunked batched interpreters (same values to ~1e-15, bounded memory, far faster)
        )
        if members:
            predictions_by_model_head[model_kind_for_head] = predict_heads_ensemble(
                model_frame, members, feature_schema["model_input_names"], list(active_heads), **predict_kwargs
            )
        else:
            model_export = json.loads(model_path.read_text(encoding="utf-8"))
            predictions_by_model_head[model_kind_for_head] = predict_heads(
                model_frame, model_export, feature_schema["model_input_names"], list(active_heads), **predict_kwargs
            )
    return compute_blended_raw_scores(dataset, predictions_by_model_head, policy), policy


def _universe_asset_metadata(config: dict) -> tuple[dict[str, str], dict[str, bool]]:
    """({ticker: asset_class}, {ticker: trading_eligible}) - the per-symbol
    fields main.py hands the book. asset_class falls back to security_type
    exactly as main.py does (bond ETFs are security_type equity,
    asset_class bond); eligibility comes from the dataset manifest and is
    False for every asset class whose trading is disabled in the config."""
    from risk.asset_class_router import book_candidate_trading_eligible

    asset_class_by_ticker = {
        asset["ticker"]: str(asset.get("asset_class") or asset.get("security_type"))
        for asset in config.get("phase1", {}).get("universe", {}).get("assets", [])
    }
    manifest_path = ML_DIR / "dataset_manifest.json"
    trading_eligible_by_ticker: dict[str, bool] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        trading_eligible_by_ticker = {
            ticker: bool(quality.get("trading_eligible", False))
            for ticker, quality in (manifest.get("asset_quality") or {}).items()
        }
    phase_v2 = config.get("phase_v2", {})
    class_flags = [bool(phase_v2.get(key, {}).get("enabled", False)) for key in ("futures_risk", "options_risk", "forex_risk")]
    # V5.8.0 - a class governed by an enabled sleeve (forex with forex trading on, bond) takes no main-book slot,
    # exactly as main.py::_sleeve_class_for_asset() keeps it out of the live candidates.
    sleeve_classes = set()
    if phase_v2.get("forex_sleeve", {}).get("enabled", False) and phase_v2.get("forex_risk", {}).get("enabled", False):
        sleeve_classes.add("forex")
    if phase_v2.get("bond_sleeve", {}).get("enabled", False):
        sleeve_classes.add("bond")
    from portfolio.book_construction import crypto_core_only_settings, crypto_graduate_excluded

    core_only, core_names = crypto_core_only_settings(phase_v2.get("class_weight_caps"))
    for asset in config.get("phase1", {}).get("universe", {}).get("assets", []):
        ticker = asset["ticker"]
        trading_eligible_by_ticker[ticker] = book_candidate_trading_eligible(
            trading_eligible_by_ticker.get(ticker, True), asset_class_by_ticker[ticker], *class_flags
        ) and asset_class_by_ticker[ticker] not in sleeve_classes and not crypto_graduate_excluded(
            ticker, asset_class_by_ticker[ticker], core_only, core_names
        )
    return asset_class_by_ticker, trading_eligible_by_ticker


def _default_book_history_path(diagnostics_config: dict) -> Path:
    """The book-history file the reconcile tools read by default: the newest per-run file when
    `phase_v2.diagnostics.book_history.per_run_files` produced any (V5.7.0), else the cumulative `output_path`."""
    cumulative = ROOT_DIR / diagnostics_config.get("output_path", "visualization/book_history.jsonl")
    per_run_dir = cumulative.with_suffix("")
    newest = sorted(per_run_dir.glob("*.jsonl")) if per_run_dir.is_dir() else []
    chosen = newest[-1] if newest else cumulative
    note = _book_history_note(chosen)
    if note:
        print(note, file=sys.stderr)
    return chosen


def _book_history_note(chosen: Path) -> str | None:
    """#418: a target-weights run writes no book history, so after one the newest file belongs to an older member-book run.
    Says so when the latest Lean run's frozen config (or, without one, config.json) is a target-weights run."""
    from evaluation.backtest_audit import member_book_runs

    run_dir = _resolve_lean_run_dir(argparse.Namespace(backtest_dir=None))
    frozen = ML_DIR / "evaluation" / "run_configs" / f"{run_dir.name}.json" if run_dir is not None else None
    source = frozen if frozen is not None and frozen.exists() else CONFIG_PATH
    try:
        config = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if member_book_runs(config):
        return f"book history: {chosen.name}"
    latest = run_dir.name if run_dir is not None else "the latest run"
    return (f"book history: {chosen.name} is an older member-book run's; {latest} traded target weights ({source.name}) and wrote no book history"
            " (pass --book-history-path to choose)")


def _core_quality_tickers() -> frozenset[str]:
    """Tickers the dataset manifest tags quality_tier == "core" (main.py gives core crypto the zero-volume fallback)."""
    manifest_path = ML_DIR / "dataset_manifest.json"
    if not manifest_path.exists():
        return frozenset()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return frozenset(
        ticker for ticker, quality in (manifest.get("asset_quality") or {}).items() if quality.get("quality_tier") == "core"
    )


def _read_dataset_rows(
    path: Path,
    *,
    columns: list[str] | None = None,
    ticker: str | None = None,
    only_training_eligible: bool = False,
    chunksize: int = 50_000,
):
    """Returns a pandas DataFrame. Chunked read of a dataset CSV that keeps only the requested columns / one ticker's rows /
    training-eligible rows - the full 250-column frame is ~330 MB resident and the reconciliation
    tools only ever need a sliver of it (the 4 GB dev PC kills them otherwise)."""
    import pandas as pd

    wanted = None if columns is None else set(columns)
    usecols = None if wanted is None else (lambda name: name in wanted)
    parts = []
    for chunk in pd.read_csv(path, usecols=usecols, chunksize=chunksize):
        if ticker is not None and "ticker" in chunk.columns:
            chunk = chunk[chunk["ticker"] == ticker]
        if only_training_eligible and "training_eligible" in chunk.columns:
            chunk = chunk[chunk["training_eligible"]]
        parts.append(chunk)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def _reconciliation_dataset_columns() -> list[str]:
    """date/ticker/eligibility plus every model input of the sequence and multitask schemas."""
    columns = {"date", "ticker", "training_eligible"}
    for _model_filename, schema_filename in _EVALUATE_MODEL_ARTIFACTS.values():
        schema_path = ML_DIR / schema_filename
        if schema_path.exists():
            columns.update(json.loads(schema_path.read_text(encoding="utf-8")).get("model_input_names", []))
    return sorted(columns)


_EVALUATE_MODEL_ARTIFACTS = {
    "sequence": ("sequence_model.json", "sequence_feature_schema.json"),
    "multitask": ("multitask_model.json", "multitask_feature_schema.json"),
}


def _print_v580_audit_summary(flag: str, audit: dict) -> None:
    """One short human summary per V5.8.0 audit (the JSON holds everything)."""
    if flag == "ic_by_class":
        print(f"Class IC audit ({audit['split']}, {audit['rows']} rows):")
        for target, decomposition in audit["heads"].items():
            pooled, between = decomposition["pooled"], decomposition["between"]
            print(f"  {target}: pooled={pooled['mean_ic']} (t {pooled['hac_t']:.2f})  between-class={between['mean_ic']}  "
                  f"class share of pooled={decomposition['class_share_of_pooled']}")
            for kind, stats in decomposition["within"].items():
                print(f"    within {kind}: {stats['mean_ic']} (t {stats['hac_t']:.2f}, {stats['num_dates']} dates)")
    elif flag == "audit_gates":
        print(f"Gate audit ({audit['split']}): {audit['num_vetoed']}/{audit['num_decisions']} dates vetoed "
              f"(share {audit['veto_share']}), false vetoes {audit['num_false_vetoes']} "
              f"({audit['false_veto_share_of_vetoes']}), resolved-gate veto share {audit['resolved_gate_veto_share']}")
        print(f"  state vs resolved trailing IC: corr={audit['state_vs_resolved_correlation']} "
              f"gap={audit['state_minus_resolved_mean_gap']}; mean forward IC all={audit['mean_forward_ic_all']} "
              f"vetoed={audit['mean_forward_ic_vetoed']}")
    elif flag == "audit_data":
        print(f"Data audit ({audit['data_root']}): {audit['num_assets']} assets, flagged {len(audit['flagged'])}: {audit['flagged']}")
        for ticker in audit["flagged"]:
            print(f"  {ticker}: {audit['assets'][ticker].get('problems')}")
    elif flag == "audit_heads":
        print(f"Head audit: {audit['num_passed']}/{audit['num_components']} components pass")
        for row in audit["rows"]:
            mark = "PASS" if row["passed"] else "FAIL"
            path = " [live path]" if row["in_decision_path"] else ""
            print(f"  {mark} {row['component']}: {row['metric']} = {row['value']}{path}")
        print(f"  failing in the live path: {audit['failing_in_decision_path'] or 'none'}")
        policy = audit.get("rank_signal_policy") or {}
        if policy.get("demotion_fallback"):
            print(f"  WARNING rank signal: every decision head failed its gate {policy.get('failed_heads')}; "
                  f"live trades the configured blend {policy.get('heads')}")
    else:
        flags = audit["flags"]
        print(f"Feature audit: {len(audit['features'])} features; ticker-ID suspects {flags['ticker_id_suspects']}")
        for kind, names in flags["constant_for_class"].items():
            print(f"  constant for {kind}: {names}")
        print(f"  IC sign unstable across splits: {len(flags['ic_sign_unstable'])}")


EVALUATE_COMPANIONS = {
    "symbol": ("reconcile_features",), "book_history_path": ("reconcile_book_history", "reconcile_features", "audit_backtest", "lean_report"), "replay_hysteresis": ("reconcile_book_history",),
    "reconcile_run_index": ("reconcile_book_history", "reconcile_features"), "reconcile_all_runs": ("reconcile_book_history", "reconcile_features"), "hysteresis_survives_veto": ("replay_hysteresis",),
    "variants": ("ablation",), "run_id": ("walk_forward_summary",), "limit_fill_offset_sweep": ("simulate_limit_fills",),
    "period": ("audit_backtest", "lean_report", "attribute_lean"), "max_open_sessions": ("audit_backtest", "lean_report"),
    "interest_rate_file": ("lean_stats", "lean_report"), "trading_days": ("lean_stats", "lean_report"), "reference_dir": ("paper_check",),
    "trial_returns": ("pbo",), "signal": ("factor_spanning",), "calibration_file": ("calibrate_sim_lean",), "permutation": ("audit_features",),
    "data_root": ("audit_data",), "ledger_branch": ("forward_ledger",), "ledger_file": ("forward_ledger",),
}
EVALUATE_GROUPS = (
    ("Rank book", ("--rank-book", "--capacity", "--stress", "--all", "--as-live", "--preset", "--account", "--model", "--head", "--split", "--dataset")),
    ("Calibration", ("--calibrate-edge", "--calibrate-book-spread", "--calibrate-confidence-threshold", "--calibrate-rolling-ic-floor", "--calibrate-volatility-threshold")),
    ("Monte Carlo", ("--monte-carlo", "--mc-runs", "--mc-block-size", "--mc-seed", "--mc-method")),
    ("Lean run tools", ("--lean-report", "--lean-stats", "--lean-monte-carlo", "--attribute-lean", "--audit-backtest", "--audit-fills", "--alpha-proof", "--backtest-stats",
                        "--paper-check", "--classification-parity", "--backtest-dir")),
    ("Audits", ("--audit-gates", "--audit-data", "--audit-heads", "--audit-leakage", "--audit-features", "--ic-by-class", "--overfit-report", "--classification", "--factor-exposure")),
    ("Research", ("--pbo", "--factor-spanning", "--calibrate-sim-lean", "--benchmarks", "--ablation", "--walk-forward-summary", "--forward-ledger")),
    ("Reconcile and replay", ("--reconcile-features", "--reconcile-book-history", "--replay-kill-switch", "--replay-rolling-ic-gate", "--simulate-limit-fills")),
)


def cmd_evaluate(args: argparse.Namespace) -> int:
    """`aq evaluate`: offline, cost-aware evaluation of the cross-sectional
    rank book (V5.1 Phase 0, development/Problems.md) - turns "how good is
    this rank prediction" into "what would this have earned net of fees",
    the question nothing else in this codebase answers
    (train.py::compute_strategy_metrics() simulates a long-only
    1-day-direction strategy gross of costs, not the rank book, not net of
    cost). Runs every dataset row through inference/exported_model.py (the
    SAME torch-free interpreter main.py's live decision path uses) and
    evaluation/rank_book_simulator.py's simulate_rank_book() (which itself
    reuses portfolio/book_construction.py's build_rank_based_book() and
    portfolio/book_neutrality.py's apply_book_neutrality()) - so every
    number this prints is the offline mirror of live behavior, not a
    separately re-derived approximation.

    Heavy imports (pandas/numpy/evaluation/inference) are deliberately
    LAZY, inside this function body, not at module top - the same
    convention cmd_assets() already follows for monitoring.assets_status -
    so every other `aq` subcommand's startup stays exactly as fast as
    before this command existed.
    """
    if getattr(args, "list", False):
        for title, flags in EVALUATE_GROUPS:
            print(f"{title}: {' '.join(flags)}")
        return 0
    problems = companion_errors(args, EVALUATE_COMPANIONS)
    if problems:
        print("aq evaluate: " + "; ".join(problems), file=sys.stderr)
        return 2
    import pandas as pd

    from evaluation import capacity_curve, predict_head, predict_heads, simulate_rank_book, stress_test_costs
    from execution.cost_model import commission_bps_by_ticker
    from features import load_sector_mapping

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if getattr(args, "account", None):
        from execution.accounts_io import load_account_config

        # V6.6.5 (#349): the account's tightened limits, through the same apply_risk_overrides main.py runs
        config = load_account_config(config, args.account, ROOT_DIR)

    if getattr(args, "preset", None):
        presets = config.get("phase_v2", {}).get("presets", {})
        preset = presets.get(args.preset)
        if preset is None:
            available = sorted(name for name in presets if name != "active")
            print(f"error: unknown preset {args.preset!r} - available: {available or 'none configured yet'}", file=sys.stderr)
            return 1
        config = _apply_preset_in_memory(config, preset)

    # V6.3.0 - `aq evaluate --lean-report`: every run-folder tool for one Lean run, then the README (`aq backtest` runs it).
    if getattr(args, "lean_report", False):
        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH.", file=sys.stderr)
            return 1
        return _run_lean_report(args, config, run_dir, pin=bool(getattr(args, "backtest_dir", None)))

    # V6.3.0 - `aq evaluate --backtest-stats`: the README's Backtest Statistics for one Lean run; no dataset, no model.
    if getattr(args, "forward_ledger", False):
        import datetime as _datetime

        import numpy as np

        from evaluation.forward_ledger import judge_ledger

        ledger_rows = _forward_ledger_rows(args)
        today = _datetime.datetime.now(_datetime.timezone.utc).date()
        last_session = max((row["payload"]["session"] for row in ledger_rows), default=None)
        weekdays = [str(day) for day in np.arange(np.datetime64(last_session, "D") + np.timedelta64(1, "D"), np.datetime64(today, "D") + np.timedelta64(1, "D"), dtype="datetime64[D]") if np.is_busday(day)] if last_session else []
        report = judge_ledger(ledger_rows, today_sessions=weekdays)
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["chain_valid"] else 1

    if getattr(args, "alpha_proof", False):
        from evaluation.alpha_proof import alpha_proof_report
        from evaluation.backtest_statistics import load_trial_sharpes

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH or run `aq backtest` first.", file=sys.stderr)
            return 1
        report = alpha_proof_report(run_dir, config, ROOT_DIR,
                                    trial_sharpes=load_trial_sharpes(ML_DIR / "evaluation" / "trial_registry.json"),
                                    deflation=_phase_deflation_inputs(), data_dir=getattr(args, "data_dir", None) or "data")
        from datetime import datetime, timezone

        report["computed_at"] = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        out_path = ML_DIR / "evaluation" / "alpha_proof.json"
        _write_evaluation_json(out_path, report)
        _write_evaluation_json(ML_DIR / "evaluation" / f"alpha_proof_{run_dir.name}.json", report)
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            print(f"Alpha proof: {run_dir.name}")
            for name, period in (report.get("periods") or {}).items():
                alpha = period.get("alpha") or {}
                print(f"  {name:9s} n={period.get('n', 0):4d} Sharpe={period.get('sharpe')} CI={period.get('sharpe_ci95')} "
                      f"alpha/yr={alpha.get('alpha_annual')} t={alpha.get('t_hac')} DSR={period.get('dsr')}")
            verdict = report.get("r_alpha1") or {}
            print(f"  R-ALPHA1: {verdict.get('verdict')} {verdict.get('failed') or ''}")
            print(f"  Wrote {out_path}")
        return 0

    if getattr(args, "backtest_stats", False):
        from evaluation.backtest_statistics import compute_for_run_dir

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH or run `aq backtest` first.", file=sys.stderr)
            return 1
        try:
            stats = compute_for_run_dir(run_dir, config, ROOT_DIR)
        except FileNotFoundError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        from datetime import datetime, timezone

        stats["computed_at"] = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        out_path = ML_DIR / "evaluation" / "backtest_statistics.json"
        _write_evaluation_json(out_path, stats)
        if args.json:
            print(json.dumps(stats, indent=2, default=str))
        else:
            print(f"Backtest statistics: {run_dir.name} ({stats.get('status')})")
            for section, rows in (stats.get("sections") or {}).items():
                if isinstance(rows, list) and rows and "metric" in rows[0]:
                    first = rows[0]
                    print(f"  {section}: {len(rows)} rows (e.g. {first['metric']}: {first.get('portfolio')})")
            print(f"  Wrote {out_path}")
        _refresh_readme_evaluation_sections()
        return 0

    # V6.4.0 (R-L11) - `aq evaluate --classification-parity`: Lean's logged book-call probabilities vs the offline head.
    if getattr(args, "classification_parity", False):
        from evaluation.classification_parity import classification_parity_for_run_dir

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH.", file=sys.stderr)
            return 1
        result = classification_parity_for_run_dir(run_dir, config, ROOT_DIR, dataset_path=getattr(args, "dataset", None))
        result["run"] = run_dir.name
        _write_evaluation_json(ML_DIR / "evaluation" / "classification_parity.json", result)
        if result.get("status") != "ok":
            print(f"Classification parity ({run_dir.name}): {result.get('status')} - {result.get('reason') or 'nothing to compare'}")
            return 0
        deltas = result["deltas"]
        print(f"Classification parity ({run_dir.name}, {result['model']} {result['head']}): matched {result['n_matched']} of "
              f"{result['n_calls']} calls; accuracy delta {deltas['accuracy']:+.4f}, neg log-loss delta {deltas['neg_log_loss']:+.4f}, "
              f"median |dp| {deltas['median_abs_probability_gap']:.5f}; within tolerance: {result['within_tolerance']}")
        return 0 if result["within_tolerance"] in (True, None) else 1

    # V6.4.0 (L12) - `aq evaluate --paper-check`: the paper-period checklist against the reference run's bands.
    if getattr(args, "paper_check", False):
        from evaluation.paper_protocol import band_check, paper_metrics_for_run_dir, reference_bands
        from generate_backtest_report import resolve_lean_run_dir

        run_dir = _resolve_lean_run_dir(args)
        reference_dir = resolve_lean_run_dir(getattr(args, "reference_dir", None), ROOT_DIR / "backtests")
        if run_dir is None or reference_dir is None or not run_dir.exists() or not reference_dir.exists():
            print("error: pass --backtest-dir PATH (the run to check); --reference-dir defaults to the README pin.", file=sys.stderr)
            return 1
        reference_config_path = None
        try:
            from evaluation.lean_attribution import run_config_path

            reference_config_path = run_config_path(reference_dir, ROOT_DIR)
        except Exception:
            pass
        reference_config = json.loads(reference_config_path.read_text(encoding="utf-8")) if reference_config_path else config
        run = paper_metrics_for_run_dir(run_dir, config, ROOT_DIR, start=getattr(args, "start", None), end=getattr(args, "end", None))
        reference = paper_metrics_for_run_dir(reference_dir, reference_config, ROOT_DIR)
        bands = reference_bands(reference["table"], reference["rebalances"], reference["slippage_by_date"])
        verdict = band_check(run["metrics"], bands)
        payload = {"run": run_dir.name, "reference": reference_dir.name, "window": [getattr(args, "start", None), getattr(args, "end", None)],
                   "metrics": run["metrics"], "bands": bands, "verdict": verdict,
                   "note": "a tool dry run unless the run is a paper period of the frozen config"}
        _write_evaluation_json(ML_DIR / "evaluation" / "paper_check.json", payload)
        print(f"Paper check {run_dir.name} against {reference_dir.name}: {run['metrics']['rebalances']} rebalances, "
              f"{run['metrics']['trading_days']} days; inside all bands: {verdict['inside']}"
              + (f" (outside: {', '.join(verdict['outside'])})" if verdict["outside"] else "")
              + ("" if verdict["minimum_met"] else f" - below the minimum of {verdict['minimum']}"))
        return 0

    # V5.5.0 (Problems.md #127/#128) - `aq evaluate --audit-backtest` audits
    # ONE finished Lean run folder at order level (exposure per asset class,
    # book-member vs non-member entries, duplicate/overlapping limit orders,
    # holding periods, fees, Sharpe with and without a risk-free rate, gate
    # vetoes, engine teardown). Early-return like the other log-vs-artifact
    # tools: no dataset, no model. Not included in --all.
    if getattr(args, "audit_backtest", False):
        from evaluation.backtest_audit import audit_backtest_run, load_backtest_run, load_book_history

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH or run `aq backtest` first.", file=sys.stderr)
            return 1
        try:
            run = load_backtest_run(run_dir)
        except FileNotFoundError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        book_history_path = Path(getattr(args, "book_history_path", None) or (ROOT_DIR / "visualization" / "book_history.jsonl"))
        # A limit order is cancelled after `unfilled_timeout_bars` equity sessions; one extra session is slack for a
        # holiday, which the weekday count cannot see.
        max_open_sessions = getattr(args, "max_open_sessions", None)
        if max_open_sessions is None:
            max_open_sessions = int(config.get("phase_v2", {}).get("limit_orders", {}).get("unfilled_timeout_bars", 3)) + 1
        periods = []
        for period_text in getattr(args, "period", None) or []:
            period_start, _, period_end = str(period_text).partition("..")
            if not (period_start and period_end):
                print(f"error: --period expects START..END (ISO dates), got {period_text!r}", file=sys.stderr)
                return 1
            periods.append((period_start, period_end))
        from evaluation.backtest_audit import class_by_ticker_from_config, member_book_runs
        class_by_ticker = class_by_ticker_from_config(config)
        run_config = _run_config_for(run_dir, config)
        audit = audit_backtest_run(
            run, load_book_history(book_history_path), book_run_index=getattr(args, "book_run_index", -1),
            max_open_sessions=max_open_sessions, class_by_ticker=class_by_ticker,
            periods=periods, member_book=member_book_runs(run_config),
        )
        audit["backtest_dir"] = str(run_dir)
        _write_evaluation_json(ML_DIR / "evaluation" / "backtest_audit.json", audit)
        if args.json:
            print(json.dumps(audit, indent=2, default=str))
        else:
            print(f"Backtest audit: {run_dir.name} (run {audit['run_id']}, {audit['window']['num_days']} days)")
            print(f"  Lean: {audit['lean_statistics']}")
            sharpe = audit["sharpe"]
            no_rf = sharpe["no_risk_free"]
            with_rf = sharpe["with_risk_free"]
            print(
                "  Sharpe from equity curve: "
                f"no risk-free={'n/a' if no_rf is None else f'{no_rf:.3f}'}, "
                f"risk-free {sharpe['risk_free_annual_assumed']:.0%}={'n/a' if with_rf is None else f'{with_rf:.3f}'}"
            )
            for name, stats in sorted(audit["exposure"].items()):
                print(f"  exposure {name}: mean={stats['mean']:.4f} peak={stats['peak']:.4f}")
            print(f"  entries by asset class: {audit['entries_by_asset_class']}")
            print(f"  P&L by entry bucket (gross, fees, net): {audit['pnl_by_entry_bucket']}")
            orders = audit["orders"]
            print(
                f"  overlapping same-symbol orders: {orders['num_overlapping_pairs']} "
                f"(limit: {orders['num_overlapping_limit_pairs']}); limit orders open > "
                f"{orders['max_open_sessions_threshold']} sessions: {orders['num_limit_orders_open_too_long']}"
            )
            print(f"  holding period histogram: {audit['holding_period_days']}")
            print(f"  P&L / fees: {audit['pnl_and_fees']}")
            book = audit["book"]
            if book.get("applicable", True):
                print(f"  book: {book['num_engaged']}/{book['num_rebalance_records']} rebalances engaged; vetoes {book['veto_reasons']}")
            else:
                print(f"  book: not applicable ({book['reason']})")
            print(f"  engine teardown: {audit['teardown']}")
            for period in audit.get("periods", []):
                net = period["net_return"]
                print(
                    f"  period {period['start']}..{period['end']}: net {'n/a' if net is None else f'{net:+.2%}'}, "
                    f"max drawdown {period['max_drawdown']:.2%}, Sharpe (no risk-free) {period['sharpe_no_risk_free']}, "
                    f"{period['closed_trades']} closed trades, P&L {period['realized_pnl_by_class']}"
                )
            print(f"  Wrote {ML_DIR / 'evaluation' / 'backtest_audit.json'}")
        _refresh_readme_evaluation_sections()  # the Lean-vs-offline block reads this file
        return 0

    # V6.0.0 - `aq evaluate --attribute-lean`: one Lean run's daily P&L rebuilt per ticker and component (main book,
    # legacy signal, sleeves, crypto core / graduates), reconciled with Lean's equity curve; no dataset, no model.
    # V6.2.0 - `aq evaluate --lean-stats`: Lean's printed Sharpe / Sortino / PSR next to the exact replica
    # (evaluation/lean_statistics.py) on the shipped and the older risk-free file, at 252 and 365 days a year.
    if getattr(args, "lean_stats", False):
        from evaluation.lean_statistics import statistics_table

        run_dir = _resolve_lean_run_dir(args)
        results = [path for path in run_dir.glob("*.json") if path.stem.isdigit()] if run_dir and run_dir.exists() else []
        if not results:
            print("error: no Lean result JSON found - pass --backtest-dir PATH.", file=sys.stderr)
            return 1
        rate_files = {"shipped rate file": ROOT_DIR / "data" / "alternative" / "interest-rate" / "usa" / "interest-rate.csv"}
        pre_v620 = ML_DIR / "evaluation" / "v620" / "interest-rate_pre_v620.csv"
        if pre_v620.exists():
            rate_files["pre-V6.2 rate file"] = pre_v620
        if getattr(args, "interest_rate_file", None):
            rate_files = {"--interest-rate-file": Path(args.interest_rate_file)}
        day_counts = (int(args.trading_days),) if getattr(args, "trading_days", None) else (252, 365)
        table = statistics_table(results[0], rate_files, day_counts)
        print(f"Lean statistics, {run_dir.name} (run used {table['run_trading_days_per_year']} days a year)")
        print(f"  Lean printed: {table['lean_printed']}")
        for label, row in table["replica"].items():
            print(f"  {label:28s} Sharpe {row['sharpe_ratio']:+.3f}  Sortino {row['sortino_ratio']:+.3f}  "
                  f"PSR {row['probabilistic_sharpe_ratio']:.3%}  annual {row['annual_return']:+.2%}  "
                  f"std {row['annual_standard_deviation']:.4f}  rf {row['risk_free_rate']:.4%}")
        out_path = ML_DIR / "evaluation" / f"lean_stats_{run_dir.name}.json"
        _write_evaluation_json(out_path, dict(table, run=run_dir.name))
        print(f"  Wrote {out_path}")
        return 0
    if getattr(args, "lean_monte_carlo", False):
        from evaluation.backtest_audit import configured_run_window, daily_equity_from_chart, load_backtest_run
        from evaluation.monte_carlo import run_monte_carlo

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH.", file=sys.stderr)
            return 1
        lean_result = load_backtest_run(run_dir)["result"]
        equity = daily_equity_from_chart(lean_result)
        configured_start, configured_end = configured_run_window(lean_result)
        returns = [after / before - 1.0 for (_, before), (_, after) in itertools.pairwise(equity) if before > 0]
        from evaluation.alpha_proof import measured_annualization

        mc = run_monte_carlo(
            returns, n_runs=int(getattr(args, "mc_runs", 1000)), block_size=int(getattr(args, "mc_block_size", 20)),
            seed=int(getattr(args, "mc_seed", 42)), method=str(getattr(args, "mc_method", "block")),
            periods_per_year=measured_annualization([day for day, _ in equity[1:]], fallback=365.0),
        )
        payload = {key: value for key, value in mc.items() if key != "runs_curves"}
        if mc.get("runs_curves") is not None:
            import numpy as np

            (ML_DIR / "evaluation").mkdir(parents=True, exist_ok=True)
            np.savez_compressed(ML_DIR / "evaluation" / "monte_carlo_lean_curves.npz", runs_curves=mc["runs_curves"])
        payload.update(source="lean", run=run_dir.name,
                       first_date=configured_start.date().isoformat() if configured_start else (equity[0][0] if equity else None),
                       last_date=configured_end.date().isoformat() if configured_end else (equity[-1][0] if equity else None),
                       num_daily_returns=len(returns),
                       observed_total_return_pct=round((equity[-1][1] / equity[0][1] - 1.0) * 100.0, 2) if equity else None)
        out_path = ML_DIR / "evaluation" / "monte_carlo_lean.json"
        _write_evaluation_json(out_path, payload)
        print(f"Lean Monte Carlo ({run_dir.name}, {len(returns)} daily returns): {payload.get('status')}")
        if payload.get("status") == "OK":
            print(f"  final return p5/p50/p95 {payload['final_return_pct']['p5']}% / {payload['final_return_pct']['p50']}% / "
                  f"{payload['final_return_pct']['p95']}%, Sharpe p50 {payload['sharpe']['p50']}, P(negative) {payload['prob_negative_return']}")
        print(f"  Wrote {out_path}")
        _refresh_readme_evaluation_sections()
        return 0
    if getattr(args, "attribute_lean", False):
        from evaluation.backtest_audit import load_backtest_run
        from evaluation.lean_attribution import attribute_run, find_book_history_for_run

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH.", file=sys.stderr)
            return 1
        history_path = Path(args.book_history_file) if getattr(args, "book_history_file", None) else find_book_history_for_run(
            run_dir, ROOT_DIR / "visualization" / "book_history"
        )
        if history_path is None or not history_path.exists():
            print("error: no per-run book history for this run - pass --book-history-file PATH.", file=sys.stderr)
            return 1
        history = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        run = load_backtest_run(run_dir)
        periods: list[tuple[str, str] | None] = [None]
        for period_text in getattr(args, "period", None) or []:
            period_start, _, period_end = str(period_text).partition("..")
            if not (period_start and period_end):
                print(f"error: --period expects START..END (ISO dates), got {period_text!r}", file=sys.stderr)
                return 1
            periods.append((period_start, period_end))
        # The run's own config decides its classes and core crypto names (an older run had other caps).
        from evaluation.lean_attribution import run_config_path

        snapshot = run_config_path(run_dir, ROOT_DIR) or ROOT_DIR / "config.json"
        run_config = _run_config_for(run_dir, config)
        reports = {}
        for period in periods:
            label = "whole_run" if period is None else f"{period[0]}..{period[1]}"
            reports[label] = attribute_run(run, history, run_config, ROOT_DIR, period=period)
            reconciliation = reports[label]["reconciliation"]
            print(f"{run_dir.name} {label}: rebuilt net {reconciliation['rebuilt_net_usd']:+.2f} vs Lean "
                  f"{reconciliation['lean_net_usd']:+.2f} USD (daily r {reconciliation['daily_change_correlation']})")
            for name, entry in reports[label]["components"].items():
                if entry["fills"] or entry["pnl"]:
                    print(f"  {name:16s} gross {entry['pnl']:+9.2f}  fees {entry['fee']:8.2f}  net {entry['net']:+9.2f}  fills {entry['fills']}")
        out_path = ML_DIR / "evaluation" / "lean_attribution.json"
        _write_evaluation_json(out_path, {"backtest_dir": str(run_dir), "book_history": str(history_path),
                                          "config": str(snapshot), "reports": reports})
        print(f"  Wrote {out_path}")
        _refresh_readme_evaluation_sections()
        return 0

    # V6.4.3 - the research / audit flags (evaluation/research_runners.py): each writes one JSON and returns.
    v643_flags = (
        ("audit_leakage", "leakage_audit.json"), ("overfit_report", "overfit_report.json"), ("pbo", "pbo.json"),
        ("factor_spanning", "factor_spanning.json"), ("calibrate_sim_lean", "sim_lean_gap.json"),
    )
    v643_requested = [(flag, filename) for flag, filename in v643_flags if getattr(args, flag, False)]
    if v643_requested:
        from evaluation import research_runners

        for flag, filename in v643_requested:
            if flag == "audit_leakage":
                report = research_runners.run_audit_leakage(getattr(args, "dataset", None))
            elif flag == "overfit_report":
                report = research_runners.run_overfit_report()
            elif flag == "pbo":
                report = research_runners.run_pbo(Path(args.trial_returns or ML_DIR / "evaluation" / "v643" / "trial_returns.parquet"))
            elif flag == "factor_spanning":
                if not getattr(args, "signal", None):
                    print("error: --factor-spanning needs --signal CSV (date,ticker,score)", file=sys.stderr)
                    return 1
                report = research_runners.run_factor_spanning(Path(args.signal), getattr(args, "dataset", None),
                                                              split=getattr(args, "split", None) or "backtest")
            else:
                if not getattr(args, "calibration_file", None):
                    print("error: --calibrate-sim-lean needs --calibration-file (a scripts/lean_calibration.py report)", file=sys.stderr)
                    return 1
                report = research_runners.run_sim_lean_gap(Path(args.calibration_file))
            _write_evaluation_json(ML_DIR / "evaluation" / filename, report)
            print(json.dumps(report, indent=2, default=str)[:4000] if args.json else f"{flag}: wrote {ML_DIR / 'evaluation' / filename}")
        return 0

    # V5.8.0 - the audit flags (evaluation/audit_runners.py): each writes one JSON and returns before any book run.
    v580_audits = (
        ("ic_by_class", "class_ic_audit.json"), ("audit_gates", "gate_audit.json"), ("audit_data", "data_audit.json"),
        ("audit_heads", "head_audit.json"), ("audit_features", "feature_quality_audit.json"),
    )
    requested = [(flag, filename) for flag, filename in v580_audits if getattr(args, flag, False)]
    if requested:
        from evaluation import audit_runners

        split = getattr(args, "split", None) or "backtest"
        dataset_arg = getattr(args, "dataset", None)
        for flag, filename in requested:
            if flag == "ic_by_class":
                audit = audit_runners.run_ic_by_class(config, split=split, dataset_path=dataset_arg)
            elif flag == "audit_gates":
                audit = audit_runners.run_audit_gates(config, split=split, dataset_path=dataset_arg)
            elif flag == "audit_data":
                audit = audit_runners.run_audit_data(config, data_root=Path(getattr(args, "data_root", None) or (ROOT_DIR / "data")))
            elif flag == "audit_heads":
                audit = audit_runners.run_audit_heads(config)
            else:
                audit = audit_runners.run_audit_features(config, dataset_path=dataset_arg, permutation=bool(getattr(args, "permutation", False)))
            _write_evaluation_json(ML_DIR / "evaluation" / filename, audit)
            if flag in ("ic_by_class", "audit_gates") and isinstance(audit.get("split"), str):
                _write_evaluation_json(ML_DIR / "evaluation" / f"{Path(filename).stem}_{audit['split']}.json", audit)
            if args.json:
                print(json.dumps({key: value for key, value in audit.items() if key != "rows"}, indent=2, default=str))
            else:
                _print_v580_audit_summary(flag, audit)
                print(f"  Wrote {ML_DIR / 'evaluation' / filename}")
        _refresh_readme_evaluation_sections()
        return 0

    # V5.7.0 - `aq evaluate --audit-fills`: every fill of one finished run against the dataset's open and against the
    # open in the Lean zip itself (separates execution cost from a dataset/price-source gap). No model.
    if getattr(args, "audit_fills", False):
        from evaluation.backtest_audit import load_backtest_run
        from evaluation.fill_price_audit import audit_fills

        run_dir = _resolve_lean_run_dir(args)
        if run_dir is None or not run_dir.exists():
            print("error: no backtest folder found - pass --backtest-dir PATH or run `aq backtest` first.", file=sys.stderr)
            return 1
        try:
            run = load_backtest_run(run_dir)
        except FileNotFoundError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        opens_dataset = Path(args.dataset) if getattr(args, "dataset", None) else ML_DIR / "datasets" / "full_dataset.csv"
        opens_frame = _read_dataset_rows(opens_dataset, columns=["ticker", "date", "open"])
        dataset_opens = {
            (str(ticker), str(date)[:10]): float(value)
            for ticker, date, value in zip(opens_frame["ticker"], opens_frame["date"], opens_frame["open"], strict=False)
        }
        audit = audit_fills(run, dataset_opens, ROOT_DIR / "data")
        audit["backtest_dir"] = str(run_dir)
        _write_evaluation_json(ML_DIR / "evaluation" / "fill_price_audit.json", audit)
        if args.json:
            print(json.dumps(audit, indent=2, default=str))
        else:
            print(f"Fill price audit: {run_dir.name} ({audit['num_fills']} fills)")
            for label, key in (("vs dataset open", "fill_vs_dataset_open"), ("vs Lean zip open", "fill_vs_zip_open")):
                print(f"  fills {label} (fills without a reference: {audit[key]['fills_without_reference']}):")
                for group, stats in audit[key]["groups"].items():
                    print(f"    {group}: {stats}")
            print(f"  dataset open vs zip open on traded dates: {audit['dataset_open_vs_zip_open_on_traded_dates']}")
            print(f"  Wrote {ML_DIR / 'evaluation' / 'fill_price_audit.json'}")
        _refresh_readme_evaluation_sections()
        return 0

    # V5.1 Phase 4 (item 4) - `aq evaluate --walk-forward-summary` reads an
    # already-written ml/versions/walk-forward-*/walk_forward_summary.json
    # (train.py::_run_walk_forward()'s output) rather than running anything
    # itself - a completely separate, lightweight code path from every
    # other --rank-book/--capacity/--stress/--calibrate-edge flag below,
    # so it returns early before any of that dataset/model loading.
    if getattr(args, "walk_forward_summary", False):
        versions_dir = ML_DIR / "versions"
        run_id = getattr(args, "run_id", None)
        if run_id:
            summary_path = versions_dir / run_id / "walk_forward_summary.json"
        else:
            candidates = sorted(versions_dir.glob("walk-forward-*/walk_forward_summary.json"), key=lambda p: p.stat().st_mtime)
            summary_path = candidates[-1] if candidates else None
        if summary_path is None or not summary_path.exists():
            print("error: no walk-forward summary found - run `aq train --walk-forward` first.", file=sys.stderr)
            return 1
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"Walk-forward summary ({summary_path.parent.name}): {summary.get('num_windows', 0)} windows")
            for name, stats in (summary.get("summary_by_metric") or {}).items():
                bootstrap = stats.get("cross_window_bootstrap", {})
                print(
                    f"  {name}: mean={bootstrap.get('mean_ic', 0.0):.4f} "
                    f"95% CI=[{bootstrap.get('lower_bound', 0.0):.4f}, {bootstrap.get('upper_bound', 0.0):.4f}]"
                )
            for name, stability in (summary.get("stability_by_metric") or {}).items():
                status = "stable" if stability.get("stable") else "UNSTABLE"
                print(
                    f"  {name} stability: {status} "
                    f"(sign_flip_fraction={stability.get('sign_flip_fraction', 0.0):.2f}, "
                    f"num_windows={stability.get('num_windows', 0)})"
                )
            net_performance_windows = summary.get("net_performance_by_window") or []
            if net_performance_windows:
                print(f"  net_performance: {len(net_performance_windows)} window(s) with a simulated book")
        _refresh_readme_evaluation_sections()
        return 0

    # V5.3.5.3 Workstream B (development/Problems.md #91/#100) -
    # `aq evaluate --reconcile-features --symbol XOM` diffs the RAW feature
    # values the live path logged for one symbol (the optional
    # "feature_snapshot" key on book_history.jsonl records, written when
    # phase_v2.diagnostics.book_history.include_feature_snapshot is on and
    # the symbol is in feature_snapshot_symbols' allowlist - see main.py's
    # write site) against the SAME (ticker, date) row of full_dataset.csv -
    # per-feature, not a single mismatch number: XOM is the one tracked
    # ticker whose live-vs-offline divergence never resolved across
    # #91/#97/#99/#100, and this is the tool that either names the exact
    # diverging feature(s) or rules the lead out cleanly.
    # Early-return, same precedent as --reconcile-book-history below, and
    # deliberately MUCH lighter: no model artifacts, no re-inference at all
    # - a pure log-vs-dataset diff. Not included in --all,
    # investigation-only like --replay-kill-switch.
    if getattr(args, "reconcile_features", False):
        from evaluation import segment_logged_records_by_run
        from evaluation.feature_reconciliation import (
            reconcile_feature_snapshot,
            summarize_feature_reconciliation,
        )

        target_symbol = str(getattr(args, "symbol", "") or "").strip().upper()
        if not target_symbol:
            print(
                "error: --reconcile-features requires --symbol <TICKER> "
                "(e.g. --symbol XOM).",
                file=sys.stderr,
            )
            return 1

        book_history_path_arg = getattr(args, "book_history_path", None)
        diagnostics_config = config.get("phase_v2", {}).get("diagnostics", {}).get("book_history", {})
        book_history_path = (
            Path(book_history_path_arg)
            if book_history_path_arg
            else _default_book_history_path(diagnostics_config)
        )
        if not book_history_path.exists():
            print(
                f"error: {book_history_path} not found - run a backtest with "
                "phase_v2.diagnostics.book_history.enabled=true first.",
                file=sys.stderr,
            )
            return 1

        logged_records: list[dict] = []
        with open(book_history_path, encoding="utf-8") as book_history_file:
            for line_number, raw_line in enumerate(book_history_file, start=1):
                stripped_line = raw_line.strip()
                if not stripped_line:
                    continue
                try:
                    logged_records.append(json.loads(stripped_line))
                except json.JSONDecodeError as error:
                    print(
                        f"warning: skipping malformed line {line_number} in {book_history_path}: {error}",
                        file=sys.stderr,
                    )
        if not logged_records:
            print(f"error: {book_history_path} contains no usable records.", file=sys.stderr)
            return 1

        # Same cumulative-log discipline as --reconcile-book-history
        # (#91/#97/#99): segment FIRST, default to the most recent run only.
        run_segments = segment_logged_records_by_run(logged_records)
        reconcile_all_runs = bool(getattr(args, "reconcile_all_runs", False))
        reconcile_run_index_arg = getattr(args, "reconcile_run_index", None)
        requested_indices = (
            list(range(len(run_segments)))
            if reconcile_all_runs
            else [reconcile_run_index_arg if reconcile_run_index_arg is not None else -1]
        )
        selected_run_indices: list[int] = []
        for raw_index in requested_indices:
            normalized_index = raw_index if raw_index >= 0 else raw_index + len(run_segments)
            if not (0 <= normalized_index < len(run_segments)):
                print(
                    f"error: --reconcile-run-index {raw_index} out of range - {len(run_segments)} run(s) "
                    f"detected in {book_history_path}.", file=sys.stderr,
                )
                return 1
            selected_run_indices.append(normalized_index)

        recon_dataset_path = Path(args.dataset) if getattr(args, "dataset", None) else ML_DIR / "datasets" / "full_dataset.csv"
        if not recon_dataset_path.exists():
            print(f"error: {recon_dataset_path} not found - run `aq train --dataset-only` first.", file=sys.stderr)
            return 1
        full_dataset = _read_dataset_rows(recon_dataset_path, ticker=target_symbol)
        dataset_has_ticker_column = "ticker" in full_dataset.columns
        rows_by_date_ticker: dict[tuple[str, str], dict] = {}
        if dataset_has_ticker_column:
            # (date, ticker) -> row dict, built vectorized - O(rows) once,
            # then O(1) lookups per logged snapshot below.
            rows_by_date_ticker = {
                (str(date), str(ticker)): row
                for (date, ticker), row in full_dataset.set_index(["date", "ticker"]).to_dict("index").items()
            }

        # Crypto and forex bars close after the equity tick, so the features live reads at tick D are the dataset's
        # PREVIOUS row (the same one-day lag the as-live simulator applies to LATE_BAR_ASSET_CLASSES).
        from evaluation.live_parity import (
            LATE_BAR_ASSET_CLASSES,
            forex_monday_payload_only,
            forex_tick_holds_fill_forward_bar,
            late_bar_offline_row,
            late_bar_same_row_prefixes,
        )

        target_asset_class = next(
            (
                str(asset.get("asset_class") or asset.get("security_type"))
                for asset in config.get("phase1", {}).get("universe", {}).get("assets", [])
                if str(asset.get("ticker", "")).upper() == str(target_symbol).upper()
            ),
            "",
        )
        lag_to_previous_row = target_asset_class in LATE_BAR_ASSET_CLASSES
        from features.cross_asset_timing import resolve_forex_lean_holidays

        forex_holidays = resolve_forex_lean_holidays(config, ROOT_DIR)
        previous_row_date: dict[str, str] = {}
        if lag_to_previous_row and dataset_has_ticker_column:
            ordered_dates = sorted({str(date) for date, ticker in rows_by_date_ticker if ticker == target_symbol})
            previous_row_date = dict(zip(ordered_dates[1:], ordered_dates[:-1], strict=False))
            print(f"  {target_symbol} is a {target_asset_class} symbol: own-price features at tick D are compared with the dataset's previous row, cross-asset ones with row D.")

        per_run_payloads = []
        total_compared_dates = 0
        for run_index in selected_run_indices:
            run_records = run_segments[run_index]
            records_with_snapshot = [
                record for record in run_records if isinstance(record.get("feature_snapshot"), dict)
            ]
            matching_snapshots = []
            snapshot_keys_seen: set[str] = set()
            num_missing_offline_rows = 0
            per_date_results = []
            for record in records_with_snapshot:
                snapshot_entry = record["feature_snapshot"].get(target_symbol)
                if snapshot_entry is None:
                    # Allowlist may cover several symbols; only this one's
                    # entries reconcile. Track near-miss keys for the error
                    # message so a ticker/symbol_key spelling mismatch is
                    # immediately visible instead of silently zero.
                    snapshot_keys_seen.update(str(key).upper() for key in record["feature_snapshot"])
                    continue
                if not isinstance(snapshot_entry, Mapping):
                    continue
                date_str = str(record.get("date", ""))
                lookup_date = previous_row_date.get(date_str, "") if lag_to_previous_row else date_str
                offline_row = rows_by_date_ticker.get((lookup_date, target_symbol)) if dataset_has_ticker_column else None
                if lag_to_previous_row and offline_row is not None:
                    same_row_prefixes = late_bar_same_row_prefixes(config)
                    offline_row = late_bar_offline_row(offline_row, rows_by_date_ticker.get((date_str, target_symbol)), same_row_prefixes)
                    if target_asset_class == "forex" and forex_tick_holds_fill_forward_bar(
                        date_str, previous_row_date.get(date_str), forex_holidays
                    ):
                        offline_row = forex_monday_payload_only(offline_row, same_row_prefixes)
                if offline_row is None:
                    num_missing_offline_rows += 1
                    continue
                per_date_results.append(reconcile_feature_snapshot(snapshot_entry, offline_row))
                matching_snapshots.append(date_str)

            summary = summarize_feature_reconciliation(per_date_results)
            total_compared_dates += len(per_date_results)
            run_dates = [record["date"] for record in run_records if record.get("date")]
            per_run_payloads.append({
                "run_metadata": {
                    "num_runs_detected": len(run_segments),
                    "selected_run_index": run_index,
                    "start_date": run_dates[0] if run_dates else None,
                    "end_date": run_dates[-1] if run_dates else None,
                    "num_records": len(run_records),
                    "num_records_scanned": len(records_with_snapshot),
                    "num_dates_reconciled": len(per_date_results),
                    "num_dates_missing_offline_row": num_missing_offline_rows,
                    "snapshot_symbol_keys_seen": sorted(snapshot_keys_seen),
                },
                "summary": summary,
                "per_date": [
                    {"date": date_str, **result}
                    for date_str, result in zip(matching_snapshots, per_date_results, strict=False)
                ],
            })

        payload = dict(per_run_payloads[-1]) if per_run_payloads else {}
        if len(per_run_payloads) > 1:
            payload["all_runs"] = per_run_payloads

        _write_evaluation_json(ML_DIR / "evaluation" / "feature_reconciliation.json", payload)
        _refresh_readme_evaluation_sections()

        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            last_meta = payload.get("run_metadata", {})
            print(
                f"Feature reconciliation for {target_symbol} ({book_history_path}): "
                f"{last_meta.get('num_records_scanned', 0)} record(s) carried a feature_snapshot, "
                f"{last_meta.get('num_dates_reconciled', 0)} reconciled against full_dataset.csv."
            )
            if last_meta.get("num_dates_missing_offline_row"):
                print(
                    f"  {last_meta['num_dates_missing_offline_row']} snapshot date(s) had no matching "
                    "(date, ticker) row in the dataset - skipped, not counted as divergences."
                )
            summary = payload.get("summary", {})
            if summary.get("num_dates", 0) == 0 or summary.get("num_dates_with_comparison", 0) == 0:
                keys_hint = ", ".join(last_meta.get("snapshot_symbol_keys_seen", [])[:10])
                print(
                    f"  NO comparable snapshots found for {target_symbol}. Either the diagnostic flags were "
                    "off during that run (set phase_v2.diagnostics.book_history.include_feature_snapshot=true "
                    f"+ add \"{target_symbol}\" to feature_snapshot_symbols, then re-run a backtest)"
                    + (f"; snapshot keys seen in the log: [{keys_hint}]" if keys_hint else "")
                    + ".",
                    file=sys.stderr,
                )
            else:
                print(
                    f"  compared={summary['num_features_compared_per_date']['mean']:.1f} features/date avg  "
                    f"divergent_dates={summary['dates_with_any_divergence']}/{summary['num_dates']}  "
                    f"total_divergences={summary['total_divergences']}"
                )
                top_offenders = summary.get("features_diverged_most_often", [])
                if top_offenders:
                    print("  Worst offenders by divergence count:")
                    for entry in top_offenders:
                        print(
                            f"    {entry['feature']}: diverged on {entry['diverged_count']} date(s) "
                            f"({entry['diverged_fraction']:.1%}), max_abs_delta={entry['max_abs_delta']:.6g}, "
                            f"mean_abs_delta={entry['mean_abs_delta']:.6g}"
                        )
                never_compared = summary.get("features_never_compared", [])
                if never_compared:
                    print(f"  Features present live but NEVER in the offline row: {never_compared}")
        return 0

    # V5.2.2 (development/Problems.md) - `aq evaluate --reconcile-book-history`
    # compares a real Lean backtest's actual per-date book selections
    # (logged via phase_v2.diagnostics.book_history, see main.py's write
    # site) against a fresh offline re-derivation of the same raw scores -
    # true ground truth instead of more indirect offline-vs-live hypothesis
    # testing. Early-return, same precedent as --walk-forward-summary above:
    # needs its own UNFILTERED-by-split dataset load, because a recorded
    # date's required lookback context can reach into rows from a different
    # split boundary (see select_context_date_range()'s own docstring for
    # why naively reusing the split-filtered dataset below would be wrong).
    if getattr(args, "reconcile_book_history", False):
        from evaluation import (
            compute_blended_raw_scores,
            reconcile_book_history_date,
            replay_book_history_reconciliation,
            segment_logged_records_by_run,
            select_context_date_range,
            summarize_book_history_reconciliation,
            summarize_book_member_diversion,
            summarize_universe_presence_by_symbol,
            summarize_universe_snapshot_by_security_type,
        )
        from portfolio.rank_signal import resolve_rank_signal_policy

        book_history_path_arg = getattr(args, "book_history_path", None)
        diagnostics_config = config.get("phase_v2", {}).get("diagnostics", {}).get("book_history", {})
        book_history_path = (
            Path(book_history_path_arg)
            if book_history_path_arg
            else _default_book_history_path(diagnostics_config)
        )
        if not book_history_path.exists():
            print(
                f"error: {book_history_path} not found - run a backtest with "
                "phase_v2.diagnostics.book_history.enabled=true first.",
                file=sys.stderr,
            )
            return 1

        logged_records: list[dict] = []
        with open(book_history_path, encoding="utf-8") as book_history_file:
            for line_number, raw_line in enumerate(book_history_file, start=1):
                stripped_line = raw_line.strip()
                if not stripped_line:
                    continue
                try:
                    logged_records.append(json.loads(stripped_line))
                except json.JSONDecodeError as error:
                    print(
                        f"warning: skipping malformed line {line_number} in {book_history_path}: {error}",
                        file=sys.stderr,
                    )

        if not logged_records:
            print(f"error: {book_history_path} contains no usable records.", file=sys.stderr)
            return 1

        # V5.3.2 (development/Problems.md #91/#97/#99) - book_history.jsonl
        # is a cumulative, NEVER-rotated log: every real backtest run's
        # records are appended to the same file forever. Reconciling
        # against it unsegmented (the pre-V5.3.2 behavior) silently merges
        # unrelated runs together - confirmed against the real file: 160 of
        # 174 unique dates recur across more than one run, one date in as
        # many as 8 - and a --replay-hysteresis walk carries held
        # allocations across a real run boundary as if it were one
        # continuous backtest. Segment FIRST; default to the MOST RECENT
        # run only, never a silent cross-run merge.
        run_segments = segment_logged_records_by_run(logged_records)

        reconcile_all_runs = bool(getattr(args, "reconcile_all_runs", False))
        reconcile_run_index_arg = getattr(args, "reconcile_run_index", None)
        requested_indices = (
            list(range(len(run_segments)))
            if reconcile_all_runs
            else [reconcile_run_index_arg if reconcile_run_index_arg is not None else -1]
        )
        selected_run_indices: list[int] = []
        for raw_index in requested_indices:
            normalized_index = raw_index if raw_index >= 0 else raw_index + len(run_segments)
            if not (0 <= normalized_index < len(run_segments)):
                print(
                    f"error: --reconcile-run-index {raw_index} out of range - {len(run_segments)} run(s) "
                    f"detected in {book_history_path}.", file=sys.stderr,
                )
                return 1
            selected_run_indices.append(normalized_index)

        run_metadata_by_index: dict[int, dict] = {}
        for i, run_records in enumerate(run_segments):
            run_dates = [record["date"] for record in run_records if record.get("date")]
            run_metadata_by_index[i] = {
                "num_runs_detected": len(run_segments),
                "selected_run_index": i,
                "start_date": run_dates[0] if run_dates else None,
                "end_date": run_dates[-1] if run_dates else None,
                "num_records": len(run_records),
            }

        recon_dataset_path = Path(args.dataset) if getattr(args, "dataset", None) else ML_DIR / "datasets" / "full_dataset.csv"
        if not recon_dataset_path.exists():
            print(f"error: {recon_dataset_path} not found - run `aq train --dataset-only` first.", file=sys.stderr)
            return 1
        full_dataset = _read_dataset_rows(
            recon_dataset_path, columns=_reconciliation_dataset_columns(), only_training_eligible=True
        )

        sequence_window_default = config.get("phase_v2", {}).get("sequence_model", {}).get("window_size", 30)
        training_metrics_by_model: dict[str, dict | None] = {}
        for model_name, metrics_filename in (
            ("sequence", "sequence_training_metrics.json"),
            ("multitask", "multitask_training_metrics.json"),
        ):
            metrics_path = ML_DIR / metrics_filename
            training_metrics_by_model[model_name] = (
                json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
            )
        policy = resolve_rank_signal_policy(training_metrics_by_model, config)
        active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

        # V5.3.2 (development/Problems.md #91/#97/#99) - the SAME symbol
        # order main.py's self.symbols uses (config.json's
        # phase1.universe.assets, in file order) - cross_sectional_rank_scores()/
        # _select_book_group() are both Python-stable sorts keyed only on
        # score, so an exact tie between two symbols resolves by dict
        # insertion order. Live builds its raw-scores dict in self.symbols
        # order; this reconciliation tool previously built it from a pandas
        # groupby (dataset row order) - a different, uncorrelated order -
        # so a tied pair near a top/bottom-N boundary could pick a
        # different winner offline than live with byte-identical scores.
        # Re-inserting in this canonical order before it ever reaches
        # cross_sectional_rank_scores() fixes that, with zero changes to
        # the live decision path itself.
        canonical_symbol_order = [
            str(asset.get("ticker")) for asset in config.get("phase1", {}).get("universe", {}).get("assets", [])
        ]

        book_config = config.get("phase_v2", {}).get("portfolio_book", {})
        strategy_mode = config.get("phase5", {}).get("backtest", {}).get("strategy_mode", "long_flat")
        book_top_n = int(book_config.get("top_n", 6))
        book_bottom_n = int(book_config.get("bottom_n", 6)) if strategy_mode == "long_short" else 0
        # V5.2.3 (development/Problems.md #91) - --replay-hysteresis
        # switches from independently reconciling each date (the
        # V5.2.2 default - can't tell a real divergence apart from
        # hysteresis correctly holding an incumbent) to a walk-forward
        # replay of offline's OWN selection history, carrying hysteresis
        # forward the same way main.py's live book does.
        replay_hysteresis = bool(getattr(args, "replay_hysteresis", False))
        hysteresis_rank_margin = float(book_config.get("hysteresis_rank_margin", 0.0))

        def _reconcile_one_run(run_records: list[dict]) -> dict:
            # V5.3.2: each run gets its OWN context date range/predictions -
            # previously computed once over the entire cumulative file's
            # date span even when only one small run was being reconciled.
            recorded_dates = sorted({record["date"] for record in run_records if record.get("date")})
            logged_records_by_date = {record["date"]: record for record in run_records if record.get("date")}

            recon_min_date, recon_max_date = select_context_date_range(
                full_dataset, recorded_dates, window_size=int(sequence_window_default)
            )
            context_dataset = full_dataset[
                (full_dataset["date"] >= recon_min_date) & (full_dataset["date"] <= recon_max_date)
            ].reset_index(drop=True)

            predictions_by_model_head: dict[str, dict[str, object]] = {}
            # Only the recorded dates are ever read below; the surrounding context rows exist solely to
            # fill sequence windows, so they are not predicted (peak memory ~ rows on recorded dates).
            recorded_row_mask = context_dataset["date"].isin(recorded_dates).to_numpy()
            for model_kind_for_head in policy["model_priority"]:
                recon_model_filename, recon_schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
                recon_model_path = ML_DIR / recon_model_filename
                recon_schema_path = ML_DIR / recon_schema_filename
                if not recon_model_path.exists() or not recon_schema_path.exists():
                    continue  # best-effort - same convention as --calibrate-book-spread above
                recon_model_export = json.loads(recon_model_path.read_text(encoding="utf-8"))
                recon_feature_schema = json.loads(recon_schema_path.read_text(encoding="utf-8"))
                recon_feature_names = recon_feature_schema["model_input_names"]
                head_predictions = predict_heads(
                    context_dataset, recon_model_export, recon_feature_names, list(active_heads),
                    model_kind=model_kind_for_head,
                    sequence_feature_schema=recon_feature_schema if model_kind_for_head == "sequence" else None,
                    configured_window_size=int(sequence_window_default),
                    row_mask=recorded_row_mask,
                )
                predictions_by_model_head[model_kind_for_head] = head_predictions

            context_dataset["raw_blended_score"] = compute_blended_raw_scores(
                context_dataset, predictions_by_model_head, policy
            )

            recorded_subset = context_dataset[context_dataset["date"].isin(recorded_dates)]
            raw_scores_by_date: dict[str, dict[str, float]] = {}
            # V5.8.0: the live main book ranks only its own pool (a class governed by an enabled sleeve, a disabled class
            # and an ineligible asset take no slot), so the replay must rank that pool and not all 104 tickers.
            _, pool_eligible_by_ticker = _universe_asset_metadata(config)
            for recon_date, group in recorded_subset.groupby("date", sort=True):
                scores_lookup = {
                    str(ticker): float(score)
                    for ticker, score in zip(group["ticker"], group["raw_blended_score"], strict=False)
                    if score is not None and not (isinstance(score, float) and pd.isna(score))
                    and pool_eligible_by_ticker.get(str(ticker), True)
                }
                ordered_scores = {
                    ticker: scores_lookup[ticker] for ticker in canonical_symbol_order if ticker in scores_lookup
                }
                ordered_scores.update({t: s for t, s in scores_lookup.items() if t not in ordered_scores})
                raw_scores_by_date[recon_date] = ordered_scores

            if replay_hysteresis:
                ordered_logged_records = [
                    logged_records_by_date[d] for d in recorded_dates if d in raw_scores_by_date
                ]
                per_date_results = replay_book_history_reconciliation(
                    ordered_logged_records, raw_scores_by_date,
                    top_n=book_top_n, bottom_n=book_bottom_n, hysteresis_rank_margin=hysteresis_rank_margin,
                    hysteresis_survives_veto=bool(getattr(args, "hysteresis_survives_veto", False)),
                )
            else:
                per_date_results = [
                    reconcile_book_history_date(
                        logged_records_by_date[recon_date], raw_scores_by_symbol,
                        top_n=book_top_n, bottom_n=book_bottom_n,
                    )
                    for recon_date, raw_scores_by_symbol in raw_scores_by_date.items()
                ]

            summary = summarize_book_history_reconciliation(per_date_results)
            # Cheap and always attempted (pure, reads straight off the log's
            # own "universe" keys - no re-inference) - degrades to
            # num_dates_with_universe_data=0 for a log written without
            # include_full_universe, never raises. V5.3.2: computed over
            # this RUN's own records only, not the whole cumulative file.
            universe_summary = summarize_universe_snapshot_by_security_type(run_records)
            # V5.2.6 (development/Problems.md) - same "cheap, always attempted,
            # degrades to zeros" contract as universe_summary above - reads
            # straight off the log's own optional "book_member_decisions" key.
            diversion_summary = summarize_book_member_diversion(run_records)
            # V5.3.1 (development/Problems.md #91/#97) - summarize_universe_presence_by_symbol()
            # does its own internal run-segmentation too, but since run_records
            # is already a single run here, it always reports exactly one.
            universe_presence_summary = summarize_universe_presence_by_symbol(run_records)
            return {
                "mode": "replay_hysteresis" if replay_hysteresis else "independent",
                "per_date": per_date_results,
                "summary": summary,
                "universe_summary": universe_summary,
                "diversion_summary": diversion_summary,
                "universe_presence_summary": universe_presence_summary,
            }

        if reconcile_all_runs:
            all_runs_payloads = []
            for i in selected_run_indices:
                run_payload = _reconcile_one_run(run_segments[i])
                run_payload["run_metadata"] = run_metadata_by_index[i]
                all_runs_payloads.append(run_payload)
            # Top-level default keys mirror the most-recent run (last in
            # selected_run_indices, since run_segments is chronological) -
            # --reconcile-all-runs is additive on top of the normal default
            # output, never a replacement for it.
            payload = dict(all_runs_payloads[-1])
            payload["all_runs"] = all_runs_payloads
        else:
            selected_index = selected_run_indices[0]
            payload = _reconcile_one_run(run_segments[selected_index])
            payload["run_metadata"] = run_metadata_by_index[selected_index]

        _write_evaluation_json(ML_DIR / "evaluation" / "book_history_reconciliation.json", payload)

        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            def _print_run_result(run_payload: dict, label: str) -> None:
                run_summary = run_payload["summary"]
                run_universe_summary = run_payload["universe_summary"]
                run_diversion_summary = run_payload["diversion_summary"]
                run_universe_presence_summary = run_payload["universe_presence_summary"]
                run_meta = run_payload["run_metadata"]
                print(f"{label}{run_meta['start_date']}..{run_meta['end_date']}, {run_summary['num_dates']} dates:")
                if run_summary.get("num_dates_live_vetoed"):
                    # V5.5.0: a vetoed live rebalance has no selection to compare - it is NOT 0% overlap.
                    print(
                        f"  live VETOED {run_summary['num_dates_live_vetoed']}/{run_summary['num_dates']} dates "
                        f"({run_summary['live_veto_reasons']}) - excluded from the match statistics below"
                    )
                print(
                    f"  exact_match={run_summary['num_dates_exact_match']}/{run_summary.get('num_dates_compared', run_summary['num_dates'])}  "
                    f"mean_overlap_fraction={run_summary['mean_overlap_fraction']}"
                )
                print(
                    f"  mean_raw_score_delta_abs={run_summary['mean_raw_score_delta_abs']}  "
                    f"mean_weight_delta_abs={run_summary['mean_weight_delta_abs']} "
                    f"({run_summary['num_dates_with_weight_logged']}/{run_summary['num_dates']} dates had a "
                    "logged weight)"
                )
                print(
                    f"  symbols_only_logged_total={run_summary['num_symbols_only_logged_total']}  "
                    f"symbols_only_offline_total={run_summary['num_symbols_only_offline_total']}"
                )
                if run_universe_summary["num_dates_with_universe_data"] > 0:
                    print(
                        f"  Universe snapshot ({run_universe_summary['num_dates_with_universe_data']}/"
                        f"{run_summary['num_dates']} dates carry full-universe data):"
                    )
                    for security_type, stats in sorted(run_universe_summary["by_security_type"].items()):
                        print(
                            f"    {security_type}: mean_raw_rank_score={stats['mean_raw_rank_score']}  "
                            f"feature_ready_rate={stats['feature_ready_rate']}  "
                            f"trading_eligible_rate={stats['trading_eligible_rate']} "
                            f"(n={stats['num_symbol_dates']})"
                        )
                if run_diversion_summary["num_records_with_decisions"] > 0:
                    print(
                        f"  Book-member diversion ({run_diversion_summary['num_records_with_decisions']}/"
                        f"{run_summary['num_dates']} dates carry decision data, "
                        f"{run_diversion_summary['total_book_member_dates']} book-member-dates total):"
                    )
                    for action, count in sorted(
                        run_diversion_summary["action_counts"].items(), key=lambda item: -item[1]
                    ):
                        print(f"    action={action}: {count}")
                    for reason, count in sorted(
                        run_diversion_summary["reason_counts"].items(), key=lambda item: -item[1]
                    ):
                        print(f"    reason={reason}: {count}")
                if run_universe_presence_summary["num_runs_detected"] > 0:
                    top_absent = sorted(
                        run_universe_presence_summary["runs"][0]["absence_rate_by_symbol"].items(),
                        key=lambda item: -item[1],
                    )[:10]
                    for symbol, absence_rate in top_absent:
                        if absence_rate > 0:
                            print(f"    {symbol}: absent from universe on {absence_rate:.1%} of this run's dates")

            print(
                f"Book-history reconciliation ({book_history_path}): "
                f"{payload['run_metadata']['num_runs_detected']} run(s) detected total "
                "(cumulative, never-rotated log)."
            )
            if replay_hysteresis:
                print(
                    "  NOTE: this reconciliation REPLAYS hysteresis (--replay-hysteresis) - offline's own "
                    "held allocations are carried forward date-by-date, the same way main.py's live book "
                    "does, WITHIN each run only (V5.3.2: never across a run boundary). The first reconciled "
                    "date of each run still starts from a COLD (empty) held-allocations state regardless of "
                    "the book's true earlier history, so early dates may show a colder-start mismatch than "
                    "mid-series dates."
                )
            else:
                print(
                    "  NOTE: this reconciliation replays NO hysteresis (previous_allocations=None) - a "
                    "mismatch can mean either a real divergence OR the live book correctly holding an "
                    "incumbent that day's natural ranking alone wouldn't pick. Read per-date role_mismatches "
                    "before concluding anything is actually wrong. Pass --replay-hysteresis for the "
                    "hysteresis-aware alternative."
                )
            if reconcile_all_runs:
                num_runs = len(payload["all_runs"])
                for position, run_payload in enumerate(payload["all_runs"]):
                    _print_run_result(run_payload, f"Run {position + 1}/{num_runs} (")
            else:
                _print_run_result(payload, "Reconciled run (")

        _refresh_readme_evaluation_sections()
        return 0

    ranking_config = config.get("phase1", {}).get("target", {}).get("ranking", {})
    net_perf_config = ranking_config.get("net_performance", {})
    if not net_perf_config:
        print("error: phase1.target.ranking.net_performance is not configured.", file=sys.stderr)
        return 1

    dataset_path = Path(args.dataset) if getattr(args, "dataset", None) else ML_DIR / "datasets" / "full_dataset.csv"
    if not dataset_path.exists():
        print(f"error: {dataset_path} not found - run `aq train --dataset-only` first.", file=sys.stderr)
        return 1

    model_kind = args.model or "sequence"
    head = args.head or "rank_20d"
    split = args.split or "backtest"

    model_filename, schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind]
    model_path = ML_DIR / model_filename
    schema_path = ML_DIR / schema_filename
    if not model_path.exists() or not schema_path.exists():
        print(f"error: {model_path} or {schema_path} not found - run `aq train` first.", file=sys.stderr)
        return 1

    model_export = json.loads(model_path.read_text(encoding="utf-8"))
    feature_schema = json.loads(schema_path.read_text(encoding="utf-8"))
    feature_names = feature_schema["model_input_names"]

    # a chunked read that keeps only this split's rows: the whole 825 MB file does not fit in the PC's memory (#389)
    from evaluation.dataset_io import read_dataset_rows

    dataset = read_dataset_rows(dataset_path, split=None if split == "all" else split)
    # The as-live book keeps EVERY row with features (observation-only names included): main.py's percentile
    # normalisation runs over all of them. The idealized runs keep the training-eligible subset as before.
    as_live_dataset = None
    if getattr(args, "as_live", False):
        as_live_dataset = dataset if split == "all" else dataset[dataset["split"] == split].reset_index(drop=True)
    if "training_eligible" in dataset.columns:
        dataset = dataset[dataset["training_eligible"]].reset_index(drop=True)
    if split != "all":
        dataset = dataset[dataset["split"] == split].reset_index(drop=True)
    if dataset.empty:
        print(f"error: no rows for split={split!r} after filtering - check `aq train` has run for this window.", file=sys.stderr)
        return 1

    sequence_window_default = config.get("phase_v2", {}).get("sequence_model", {}).get("window_size", 30)
    predictions = predict_head(
        dataset, model_export, feature_names, head,
        model_kind=model_kind,
        sequence_feature_schema=feature_schema if model_kind == "sequence" else None,
        configured_window_size=int(sequence_window_default),
    )
    dataset = dataset.copy()
    dataset["predicted_head"] = predictions

    # V6.3.0 - the Backtest Statistics' offline classification rows: the direction_20d head (a sigmoid probability)
    # against target_direction_20d at a 0.5 threshold, with the plain (unweighted) log-loss.
    if getattr(args, "classification", False) or args.all:
        import numpy as np

        from evaluation.backtest_statistics import classification_scores

        if "target_direction_20d" in dataset.columns:
            probability = predict_head(
                dataset, model_export, feature_names, "direction_20d", model_kind=model_kind,
                sequence_feature_schema=feature_schema if model_kind == "sequence" else None,
                configured_window_size=int(sequence_window_default),
            )
            labels = dataset["target_direction_20d"].to_numpy(dtype=float)
            usable = np.isfinite(probability) & np.isfinite(labels)
            scores = classification_scores(labels[usable].astype(int), (probability[usable] >= 0.5).astype(int), probability[usable])
            scores.update(model=model_kind, split=split, threshold=0.5, head="direction_20d")
            out_path = ML_DIR / "evaluation" / f"classification_scores_{model_kind}.json"
            _write_evaluation_json(out_path, scores)
            print(f"Classification ({model_kind} direction_20d, split={split}): n={scores['n']} accuracy={scores['accuracy']:.4f} "
                  f"F1={scores['f1']} neg log-loss={scores['neg_log_loss']}; wrote {out_path}")
        else:
            print("warning: the dataset has no target_direction_20d column - classification scores skipped.", file=sys.stderr)

    sector_by_ticker = load_sector_mapping(config)
    base_kwargs = dict(
        prediction_column="predicted_head",
        forward_return_column="target_return_1d",
        ticker_column="ticker",
        date_column="date",
        top_n=int(net_perf_config.get("top_n", 6)),
        bottom_n=int(net_perf_config.get("bottom_n", 6)),
        rebalance_every_bars=int(net_perf_config.get("rebalance_every_bars", 10)),
        cost_bps_per_side=float(net_perf_config.get("cost_bps_per_side", 5.0)),
        commission_bps=float(net_perf_config.get("commission_bps", 1.0)),
        gross_exposure=float(net_perf_config.get("gross_exposure", 1.0)),
        dollar_neutral=bool(net_perf_config.get("dollar_neutral", True)),
        sector_neutral=bool(net_perf_config.get("sector_neutral", True)),
        sector_by_ticker=sector_by_ticker,
        hysteresis_rank_margin=float(net_perf_config.get("hysteresis_rank_margin", 0.0)),
        max_weight_per_name=float(net_perf_config.get("max_weight_per_name", 0.12)),
        min_universe_size=int(ranking_config.get("min_universe_size", 20)),
        # V5.2.1 (development/Problems.md) - both no-op by default (0/0.0/0.0),
        # matching simulate_rank_book()'s own defaults exactly.
        entry_lag_bars=int(net_perf_config.get("entry_lag_bars", 0)),
        min_commission_usd=float(net_perf_config.get("min_commission_usd", 0.0)),
        assumed_portfolio_value_usd=float(net_perf_config.get("assumed_portfolio_value_usd", 0.0)),
        commission_bps_by_ticker=commission_bps_by_ticker(
            config.get("phase_v2", {}).get("costs", {}),
            {
                str(asset.get("ticker")): str(asset.get("security_type"))
                for asset in config.get("phase1", {}).get("universe", {}).get("assets", [])
            },
        )
        or None,
    )

    run_rank_book = bool(args.rank_book or args.all)
    # V5.3.8 - Monte Carlo layer rides on top of the base rank-book run's
    # daily net returns, so requesting it implicitly requests the sim.
    run_monte_carlo = bool(getattr(args, "monte_carlo", False) or args.all)
    if run_monte_carlo:
        run_rank_book = True
    # V5.4.4 - benchmark comparison: cheap (pure pandas over the dataset's
    # own close pivot, no model inference), so it rides in --all and the
    # README's benchmark section auto-refreshes on every full evaluate run.
    run_benchmarks = bool(getattr(args, "benchmarks", False) or args.all)
    run_capacity = bool(args.capacity or args.all)
    run_stress = bool(args.stress or args.all)
    run_calibrate = bool(args.calibrate_edge or args.all)
    # V5.1 Phase 5 (item 9) - deliberately NOT bundled into --all (whose
    # bundle is rank-book/capacity/stress/calibrate-edge + the V5.4.4
    # benchmarks) - ablation is a heavier, opt-in-only report.
    run_ablation_flag = bool(getattr(args, "ablation", False))
    # V5.1 (Problems.md) - also deliberately NOT bundled into --all, same
    # reasoning as --ablation: a heavier, two-model, opt-in-only report.
    run_calibrate_book_spread = bool(getattr(args, "calibrate_book_spread", False))
    # V5.2.6 (development/Problems.md) - same reasoning as
    # run_calibrate_book_spread immediately above: a heavier, opt-in-only
    # report, not bundled into --all.
    run_calibrate_confidence_threshold = bool(getattr(args, "calibrate_confidence_threshold", False))
    # V5.3.5 (development/Problems.md #102) - same reasoning as
    # run_calibrate_book_spread/run_calibrate_confidence_threshold above: a
    # heavier, opt-in-only report, not bundled into --all.
    run_calibrate_rolling_ic_floor = bool(getattr(args, "calibrate_rolling_ic_floor", False))
    # V5.2.8 (development/Problems.md #94) - same reasoning as --ablation/
    # --calibrate-book-spread above: a heavier, investigation-only report,
    # not bundled into --all.
    run_replay_kill_switch = bool(getattr(args, "replay_kill_switch", False))
    # V5.3.5 (development/Problems.md #102) - same reasoning as
    # --replay-kill-switch above: a heavier, investigation-only report,
    # not bundled into --all.
    run_replay_rolling_ic_gate = bool(getattr(args, "replay_rolling_ic_gate", False))
    # V5.3.1 (development/Problems.md #34/#96) - same reasoning as
    # --replay-kill-switch above: a heavier, investigation-only report,
    # not bundled into --all.
    run_simulate_limit_fills = bool(getattr(args, "simulate_limit_fills", False))
    # Bare `aq evaluate` with no flags at all defaults to --rank-book - the
    # single most useful number ("is the fee drag fixed"), matching every
    # other `aq` command's "sane default when no scope flag is given"
    # convention (e.g. `aq test` with no subsystem flags runs everything).
    # Every opt-in-only flag (not just the --all-bundled ones) must be
    # included here - Problems.md bug: --calibrate-book-spread alone used
    # to also silently run a whole extra --rank-book simulation because it
    # wasn't counted as "a flag was given".
    if not (
        run_rank_book or run_capacity or run_stress or run_calibrate or run_ablation_flag
        or run_calibrate_book_spread or run_calibrate_confidence_threshold or run_calibrate_rolling_ic_floor
        or run_replay_kill_switch or run_replay_rolling_ic_gate or run_simulate_limit_fills
        or run_monte_carlo or run_benchmarks
        or getattr(args, "as_live", False) or getattr(args, "factor_exposure", False)
        or getattr(args, "calibrate_volatility_threshold", False)
        or getattr(args, "classification", False)
    ):
        run_rank_book = True

    report: dict = {}
    evaluation_dir = ML_DIR / "evaluation"

    if run_rank_book:
        result = simulate_rank_book(dataset, **base_kwargs)
        report["rank_book"] = result.to_dict()
        _write_evaluation_json(evaluation_dir / "rank_book_simulation.json", report["rank_book"])
        # Additive, per-model copy alongside the unsuffixed "last run" file
        # above (untouched - monitoring/evaluation_state.py's webui feed
        # and existing tests depend on that exact fixed name) - lets a
        # multitask run and a sequence run coexist on disk instead of the
        # second silently clobbering the first, for callers (e.g.
        # generate_evaluation_report.py) that want to compare both models
        # at once rather than only "whichever ran last".
        _write_evaluation_json(evaluation_dir / f"rank_book_simulation_{model_kind}.json", report["rank_book"])
        if not args.json:
            print(f"Rank book ({model_kind}/{head}, split={split}, entry_lag_bars={base_kwargs['entry_lag_bars']}):")
            print(f"  gross_sharpe={result.gross_sharpe:.4f}  net_sharpe={result.net_sharpe:.4f}")
            print(f"  gross_total_return={result.gross_total_return:.4%}  net_total_return={result.net_total_return:.4%}")
            print(f"  net_max_drawdown={result.net_max_drawdown:.4%}")
            print(f"  annualized_turnover={result.annualized_turnover:.2f}x  cost_drag_annual_bps={result.cost_drag_annual_bps:.2f}")
            print(f"  num_rebalances={result.num_rebalances}  num_dates_used={result.num_dates_used}")
            print(f"  mean_names_long={result.mean_names_long:.2f}  mean_names_short={result.mean_names_short:.2f}")

        # V5.2.1 (development/Problems.md) - a Daily-resolution market
        # order decided off bar N's close fills at bar N+1's open, not
        # bar N's close; this simulator's own return accrual previously
        # had no way to model that. ALWAYS compute and show both
        # entry_lag_bars=0 (same-bar fill, what this simulator has always
        # assumed) and =1 (the honest, next-bar-fill "lag tax") here,
        # regardless of what net_perf_config.entry_lag_bars is configured
        # to - so the gap this investigation found is never silently
        # invisible again, whichever value base_kwargs happens to carry.
        lag_kwargs = dict(base_kwargs)
        lag_kwargs["entry_lag_bars"] = 1
        lagged_result = simulate_rank_book(dataset, **lag_kwargs)
        report["rank_book_entry_lag_1"] = lagged_result.to_dict()
        _write_evaluation_json(evaluation_dir / "rank_book_simulation_entry_lag_1.json", report["rank_book_entry_lag_1"])
        _write_evaluation_json(
            evaluation_dir / f"rank_book_simulation_entry_lag_1_{model_kind}.json", report["rank_book_entry_lag_1"]
        )
        if run_monte_carlo:
            # V5.3.8 - Monte Carlo layer: stationary-block bootstrap of this
            # base run's daily NET returns into n_runs alternative equity
            # histories. Pure core in evaluation/monte_carlo.py; heavy runs
            # matrix persisted as .npz next to the JSON (README renderer owns
            # the PNG), summary + avg/band curves go in the JSON.
            import numpy as _np_mc

            from evaluation.monte_carlo import run_monte_carlo

            mc = run_monte_carlo(
                result.per_date_net_return,
                n_runs=int(getattr(args, "mc_runs", 1000)),
                block_size=int(getattr(args, "mc_block_size", 20)),
                seed=int(getattr(args, "mc_seed", 42)),
                method=str(getattr(args, "mc_method", "block")),
            )
            mc_payload = {k: v for k, v in mc.items() if k != "runs_curves"}
            mc_payload["model_kind"] = model_kind
            mc_payload["head"] = head
            mc_payload["split"] = split
            _write_evaluation_json(evaluation_dir / "monte_carlo.json", mc_payload)
            if mc.get("runs_curves") is not None:
                _np_mc.savez_compressed(evaluation_dir / "monte_carlo_curves.npz", runs_curves=_np_mc.asarray(mc["runs_curves"]))
            if not args.json and mc.get("status") != "OK":
                print(f"Monte Carlo {mc.get('status')}")
            elif not args.json:
                fr = mc["final_return_pct"]
                md = mc["max_drawdown"]
                sh = mc["sharpe"]
                print(f"Monte Carlo ({mc['status']}): {mc['config']['n_runs']} runs "
                      f"(method={mc['config']['method']}, block={mc['config']['block_size']}, seed={mc['config']['seed']})")
                print(f"  final_return p5/p50/p95 = {fr['p5']}% / {fr['p50']}% / {fr['p95']}%  | P(neg)={mc['prob_negative_return']}")
                print(f"  sharpe p5/p95 = {sh['p5']} / {sh['p95']}  | maxDD p95 = {md['p95']}%")
        if not args.json:
            print("Rank book (entry_lag_bars=1, the 'lag tax' - see development/Problems.md):")
            print(f"  gross_sharpe={lagged_result.gross_sharpe:.4f}  net_sharpe={lagged_result.net_sharpe:.4f}")
            print(f"  delta_net_sharpe vs entry_lag_bars=0: {lagged_result.net_sharpe - result.net_sharpe:+.4f}")

    # V5.5.0 (Problems.md #128) - the as-live rank book: the SAME simulator
    # fed everything main.py actually does (blended head, percentile
    # hysteresis, spread + rolling-IC gates, hold-on-veto, confidence
    # weights, late-bar lag for forex/crypto, one-bar entry lag, age exit),
    # reported next to the idealized run so the gap is never invisible again.
    if getattr(args, "as_live", False):
        from evaluation.live_parity import (
            LATE_BAR_ASSET_CLASSES,
            build_as_live_kwargs,
            build_candidate_metadata,
            build_live_mechanisms,
            build_rank_groups,
            lag_predictions_for_tickers,
            load_live_venue_listing_dates,
            main_group_tickers,
            make_rolling_ic_gate_fn,
        )
        from portfolio.book_construction import resolve_class_weight_caps

        phase_v2_config = config.get("phase_v2", {})
        asset_class_by_ticker, trading_eligible_by_ticker = _universe_asset_metadata(config)
        rank_groups = build_rank_groups(config, asset_class_by_ticker)
        live_source = as_live_dataset if as_live_dataset is not None else dataset
        raw_scores, live_policy = _blend_raw_scores_for_dataset(live_source, config, int(sequence_window_default))
        live_frame = live_source.copy()
        live_frame["live_rank_score"] = raw_scores
        late_tickers = {
            ticker for ticker, asset_class in asset_class_by_ticker.items() if asset_class in LATE_BAR_ASSET_CLASSES
        }
        live_frame = lag_predictions_for_tickers(live_frame, prediction_column="live_rank_score", tickers=late_tickers)
        rolling_ic_gate_config = phase_v2_config.get("rolling_ic_gate", {})
        gate_fn = (
            make_rolling_ic_gate_fn(
                live_frame, raw_score_column="live_rank_score", gate_config=rolling_ic_gate_config,
                include_tickers=main_group_tickers(rank_groups, live_frame["ticker"].unique()),
                late_bar_tickers=late_tickers,
            )
            if rolling_ic_gate_config.get("enabled", False)
            else None
        )
        as_live_kwargs = build_as_live_kwargs(
            dict(base_kwargs, prediction_column="live_rank_score"),
            book_config=phase_v2_config.get("portfolio_book", {}),
            exits_config=phase_v2_config.get("exits", {}),
            max_position_weight=float(config.get("phase6", {}).get("risk", {}).get("max_position_weight", 0.25)),
            candidate_metadata=build_candidate_metadata(asset_class_by_ticker, trading_eligible_by_ticker),
            rolling_ic_gate_fn=gate_fn,
            topology_config=phase_v2_config.get("topology", {}),
            rank_group_by_ticker=rank_groups,
            venue_listing_dates=load_live_venue_listing_dates(config, ROOT_DIR),
            class_weight_caps=resolve_class_weight_caps(phase_v2_config.get("class_weight_caps")),
            **build_live_mechanisms(config, live_frame, core_crypto_tickers=_core_quality_tickers()),
        )
        as_live_result = simulate_rank_book(live_frame, **as_live_kwargs)
        idealized_result = result if run_rank_book else simulate_rank_book(dataset, **base_kwargs)
        as_live_report = {
            "as_live": as_live_result.to_dict(),
            "idealized_net_sharpe": idealized_result.net_sharpe,
            "idealized_net_total_return": idealized_result.net_total_return,
            "rank_signal_policy": {key: live_policy.get(key) for key in ("heads", "model_priority", "demoted")},
            "late_bar_asset_classes_lagged_one_day": sorted(LATE_BAR_ASSET_CLASSES),
            "legacy_sleeve": "excluded_zero_alpha",
            "notes": [
                "Sharpe here subtracts no risk-free rate; Lean's own Sharpe does (~1.1 points at 1.3% annual vol).",
                "The legacy probability-signal sleeve (phase_v2.legacy_sleeve) is not modeled: it is capped at "
                "max_gross_exposure and treated as zero-alpha.",
                "V5.7.0: member sizing (volatility/cost multipliers, book weight floor), the liquidity gate, the net-edge "
                "gate and the kill switch are modeled with main.py's own pure functions; the learned-topology "
                "multiplier and the predicted-volatility head are not (rolling volatility stands in).",
            ],
        }
        impact_config = dict(phase_v2_config.get("costs", {}).get("impact_model", {}))
        if impact_config:
            impact_config["enabled"] = True
            impact_result = simulate_rank_book(live_frame, **dict(as_live_kwargs, impact_model_config=impact_config))
            as_live_report["as_live_with_impact_model"] = impact_result.to_dict()
        report["rank_book_as_live"] = as_live_report
        as_live_report["split"] = split
        _write_evaluation_json(evaluation_dir / "rank_book_simulation_as_live.json", as_live_report)
        _write_evaluation_json(evaluation_dir / f"rank_book_simulation_as_live_{split}.json", as_live_report)
        if not args.json:
            print("Rank book AS-LIVE (blended head, live gates, hold-on-veto, confidence weights, 1-bar lag):")
            print(f"  idealized net_sharpe={idealized_result.net_sharpe:.4f}  ->  as-live net_sharpe={as_live_result.net_sharpe:.4f}")
            print(f"  as-live net_total_return={as_live_result.net_total_return:.4%}  net_max_drawdown={as_live_result.net_max_drawdown:.4%}")
            print(f"  as-live rebalances={as_live_result.num_rebalances} vetoed={as_live_result.num_vetoed_rebalances} {as_live_result.veto_reasons}")
            print(f"  mean_names_long={as_live_result.mean_names_long:.2f}  mean_names_short={as_live_result.mean_names_short:.2f}")
            if impact_config:
                print(f"  with Almgren impact model: net_sharpe={impact_result.net_sharpe:.4f}")

    # V5.5.0 (V5.4.3 follow-up) - how much of the book's return is market or
    # momentum exposure rather than ranking skill. Uses the base rank-book
    # run's per-date net returns.
    if getattr(args, "factor_exposure", False):
        from evaluation.benchmark_comparison import close_pivot_from_frame
        from evaluation.factor_neutralization_check import compute_book_factor_exposure

        factor_base_result = result if run_rank_book else simulate_rank_book(dataset, **base_kwargs)
        factor_report = compute_book_factor_exposure(
            factor_base_result.per_date, factor_base_result.per_date_net_return, close_pivot_from_frame(dataset)
        )
        report["factor_exposure"] = factor_report
        _write_evaluation_json(evaluation_dir / "factor_exposure.json", factor_report)
        if not args.json:
            if factor_report.get("status") == "OK":
                print(f"Factor exposure ({factor_report['n_obs']} dates, market={factor_report['market_ticker']}):")
                print(f"  total_sharpe={factor_report['total_sharpe']}  alpha_sharpe={factor_report['alpha_sharpe']}  R2={factor_report['r_squared']}")
                print(f"  loadings={factor_report['loadings']}  variance explained %={factor_report['factor_contribution_pct']}")
            else:
                print(f"Factor exposure SKIPPED: {factor_report.get('reason')}")

    # V5.5.0 (Problems.md #129) - per-asset-class elevated-volatility cutoff.
    if getattr(args, "calibrate_volatility_threshold", False):
        from evaluation.volatility_threshold_calibration import calibrate_elevated_volatility_thresholds
        from topology import ELEVATED_VOLATILITY_THRESHOLD

        asset_class_by_ticker_for_vol, _ = _universe_asset_metadata(config)
        volatility_report = calibrate_elevated_volatility_thresholds(
            dataset,
            asset_class_by_ticker_for_vol,
            percentile=float(getattr(args, "volatility_threshold_percentile", 0.80)),
            current_default=ELEVATED_VOLATILITY_THRESHOLD,
        )
        report["volatility_threshold_calibration"] = volatility_report
        _write_evaluation_json(evaluation_dir / "volatility_threshold_calibration.json", volatility_report)
        if not args.json:
            if volatility_report.get("status") == "OK":
                print("Elevated-volatility threshold calibration (annualized, topology's own 24-return statistic):")
                for asset_class, stats in sorted(volatility_report["by_asset_class"].items()):
                    print(f"  {asset_class}: {stats}")
                print(f"  Suggested phase_v2.topology.elevated_volatility_threshold = {json.dumps(volatility_report['suggested_config'])}")
            else:
                print(f"Volatility threshold calibration SKIPPED: {volatility_report.get('reason')}")

    # V5.4.4 - benchmark comparison over the SAME dataset window/split the
    # rank book just ran on (the `dataset` frame is already split-filtered
    # above, so the pivot - and every baseline number - is automatically
    # like-for-like with the rank book's own window). Pure pandas over the
    # dataset's own close columns; zero new data dependencies, zero model
    # inference. Missing close column or missing SPY/TLT degrades to
    # SKIPPED entries inside the report, never a crash.
    if run_benchmarks:
        from evaluation.benchmark_comparison import close_pivot_from_frame, run_all_baselines

        benchmark_close_pivot = close_pivot_from_frame(dataset)
        benchmark_report = run_all_baselines(benchmark_close_pivot)
        benchmark_report["model_kind"] = model_kind
        benchmark_report["head"] = head
        benchmark_report["split"] = split
        report["benchmarks"] = benchmark_report
        _write_evaluation_json(evaluation_dir / "benchmark_comparison.json", benchmark_report)
        if not args.json:
            print(f"Benchmarks (split={split}, {len(benchmark_close_pivot)} dates x {benchmark_close_pivot.shape[1]} tickers):")
            for baseline in benchmark_report["baselines"]:
                sharpe = baseline["net_sharpe"]
                sharpe_str = f"{sharpe:+.4f}" if sharpe is not None else "  n/a "
                print(f"  {baseline['strategy']:<14} net_sharpe={sharpe_str}  total_return={baseline['total_return_pct']}%  [{baseline.get('status', 'OK')}]")

    # V5.2.8 (development/Problems.md #94) - reuses --rank-book's own
    # `result` (per_date/per_date_net_return) when that flag was also
    # given, rather than recomputing simulate_rank_book() a second time;
    # computes it fresh (entry_lag_bars=0, the same default --rank-book
    # uses) when --replay-kill-switch is passed on its own.
    if run_replay_kill_switch:
        from evaluation.kill_switch_replay import (
            replay_kill_switch_over_dataset,
            summarize_kill_switch_replay,
        )

        kill_switch_replay_result = result if run_rank_book else simulate_rank_book(dataset, **base_kwargs)
        kill_switch_config = config.get("phase_v2", {}).get("risk", {}).get("kill_switch", {})
        phase6_risk = config.get("phase6", {}).get("risk", {})
        daily_portfolio_returns = dict(
            zip(kill_switch_replay_result.per_date, kill_switch_replay_result.per_date_net_return, strict=False)
        )
        replay_records = replay_kill_switch_over_dataset(
            kill_switch_replay_result.per_date,
            daily_portfolio_returns,
            kill_switch_config,
            max_daily_drawdown_pct=float(phase6_risk.get("max_daily_drawdown_pct", 0.03)),
            max_total_drawdown_pct=float(phase6_risk.get("max_total_drawdown_pct", 0.12)),
        )
        replay_summary = summarize_kill_switch_replay(replay_records)
        report["kill_switch_replay"] = {"summary": replay_summary, "per_date": replay_records}
        _write_evaluation_json(evaluation_dir / "kill_switch_replay.json", report["kill_switch_replay"])
        if not args.json:
            print(
                f"Kill-switch replay (APPROXIMATION - see development/Problems.md #94): "
                f"{replay_summary['trip_count']} trips across {replay_summary['total_dates']} dates, "
                f"{replay_summary['locked_days']} locked days ({replay_summary['locked_day_fraction']:.2%})"
            )

    # V5.3.1 (development/Problems.md #34/#96) - offline counterfactual:
    # "how often would a real limit order have filled" without needing a
    # live Lean run. Deliberately independent of --rank-book above - it
    # simulates a signal firing on every row, not just book-selected ones
    # (see evaluation/limit_fill_simulator.py's own docstring for why
    # that's a different, complementary question, not a replay of the
    # real order-events.json evidence).
    if run_simulate_limit_fills:
        from evaluation.limit_fill_simulator import simulate_limit_fills, sweep_limit_fill_offsets

        limit_orders_config = config.get("phase_v2", {}).get("limit_orders", {})
        timeout_bars = int(limit_orders_config.get("unfilled_timeout_bars", 3))
        offset_sweep_arg = getattr(args, "limit_fill_offset_sweep", None)
        if offset_sweep_arg:
            offsets = [float(value) for value in offset_sweep_arg.split(",")]
            limit_fill_result = sweep_limit_fill_offsets(dataset, unfilled_timeout_bars=timeout_bars, offset_multipliers=offsets)
        else:
            configured_offset = float(limit_orders_config.get("offset_multiplier", 1.0))
            limit_fill_result = simulate_limit_fills(dataset, unfilled_timeout_bars=timeout_bars, offset_multiplier=configured_offset)
        report["limit_fill_simulation"] = limit_fill_result
        _write_evaluation_json(evaluation_dir / "limit_fill_simulation.json", limit_fill_result)
        if not args.json:
            print(f"Limit-fill simulation (APPROXIMATION, unfilled_timeout_bars={timeout_bars}):")
            if offset_sweep_arg:
                for multiplier, result_for_multiplier in limit_fill_result.items():
                    overall = result_for_multiplier["overall"]
                    print(
                        f"  offset_multiplier={multiplier}: fill_rate={overall['fill_rate']:.2%} "
                        f"timeout_rate={overall['timeout_rate']:.2%} num_signals={overall['num_signals']}"
                    )
            else:
                overall = limit_fill_result["overall"]
                print(
                    f"  overall: fill_rate={overall['fill_rate']:.2%} timeout_rate={overall['timeout_rate']:.2%} "
                    f"num_signals={overall['num_signals']}"
                )
                for security_type, stats in sorted(limit_fill_result["by_asset_class"].items()):
                    print(f"  {security_type}: fill_rate={stats['fill_rate']:.2%} num_signals={stats['num_signals']}")

    if run_capacity:
        cap = capacity_curve(
            dataset,
            participation_cap=float(net_perf_config.get("capacity_participation_cap", 0.01)),
            base_kwargs=base_kwargs,
            top_n_sweep=[int(n) for n in net_perf_config.get("capacity_top_n_sweep", [3, 6, 10, 15])],
        )
        report["capacity"] = cap
        _write_evaluation_json(evaluation_dir / "capacity_report.json", cap)
        _write_evaluation_json(evaluation_dir / f"capacity_report_{model_kind}.json", cap)
        if not args.json:
            print(f"Capacity: ${cap['capacity_usd']:,.0f} (binding: {cap['binding_ticker']})")
            for row in cap["per_top_n"]:
                print(f"  top_n={row['top_n']}: net_sharpe={row['net_sharpe']:.4f}")

    if run_stress:
        stress = stress_test_costs(
            dataset, base_kwargs=base_kwargs,
            cost_multipliers=tuple(float(m) for m in net_perf_config.get("stress_cost_multipliers", [1.0, 2.0, 3.0])),
        )
        report["stress"] = stress
        _write_evaluation_json(evaluation_dir / "cost_stress_report.json", {"stress": stress})
        _write_evaluation_json(evaluation_dir / f"cost_stress_report_{model_kind}.json", {"stress": stress})
        if not args.json:
            print("Cost stress test:")
            for row in stress:
                print(f"  {row['cost_multiplier']}x: net_sharpe={row['net_sharpe']:.4f}  net_total_return={row['net_total_return']:.4%}")

    if run_calibrate:
        # A simple OLS slope-through-the-origin of forward return on
        # (rank - 0.5)*2 - matches execution/cost_model.py::expected_edge_bps()'s
        # own linear-in-rank-deviation model. That function documents its
        # edge_bps_per_rank_unit as the FULL predicted move over
        # phase_v2.costs.horizon_days (it then scales down by
        # holding_bars/horizon_days itself) - so the regression must use
        # the SAME horizon's forward return, not a fixed 1-day one, or the
        # calibrated number is off by roughly horizon_days/1 (a ~20x
        # understatement of edge at the default horizon_days=20, since a
        # 1-day slope was previously being treated as a 20-day move and
        # then halved again downstream).
        costs_config = config.get("phase_v2", {}).get("costs", {})
        horizon_days = int(costs_config.get("horizon_days", 20))
        forward_return_column = f"target_return_{horizon_days}d"
        if forward_return_column not in dataset.columns:
            print(
                f"warning: {forward_return_column!r} not in dataset (horizon_days={horizon_days}); "
                "falling back to target_return_1d - the calibrated value will then represent a "
                "1-day move, not the horizon_days move expected_edge_bps() assumes.",
                file=sys.stderr,
            )
            forward_return_column = "target_return_1d"
        rank_deviation = (dataset["predicted_head"] - 0.5) * 2.0
        forward_return = dataset[forward_return_column]
        valid = rank_deviation.notna() & forward_return.notna()
        x = rank_deviation[valid].to_numpy()
        y = forward_return[valid].to_numpy()
        denominator = float((x * x).sum()) if len(x) >= 2 else 0.0
        slope = float((x * y).sum() / denominator) if denominator > 0 else 0.0
        calibrated_edge_bps = slope * 10_000.0
        report["calibrated_edge_bps_per_rank_unit"] = calibrated_edge_bps
        report["calibrated_edge_forward_return_column"] = forward_return_column
        if not args.json:
            print(f"Calibrated edge_bps_per_rank_unit ({forward_return_column}): {calibrated_edge_bps:.4f}")
            print(f"  Apply with: aq config set phase_v2.costs.edge_bps_per_rank_unit {calibrated_edge_bps:.4f}")
            print("  Then enable the gate: aq config set phase_v2.costs.enabled true")

    if run_calibrate_book_spread:
        # V5.1 (development/Problems.md) - min_rank_confidence_spread was a
        # guessed constant (0.2) never checked against this codebase's
        # actual raw-score scale; evaluation/rank_book_simulator.py's own
        # book simulation hardcodes min_rank_confidence_spread=0.0 (see
        # that module's comment), so nothing ever exercised the real gate
        # before it shipped live. This mirrors --calibrate-edge's own
        # discipline: derive the number from data, don't guess it.
        from evaluation import calibrate_book_confidence_spread, compute_blended_raw_scores
        from evaluation.live_parity import build_candidate_metadata
        from portfolio.rank_signal import resolve_rank_signal_policy

        training_metrics_by_model: dict[str, dict | None] = {}
        for model_name, metrics_filename in (
            ("sequence", "sequence_training_metrics.json"),
            ("multitask", "multitask_training_metrics.json"),
        ):
            metrics_path = ML_DIR / metrics_filename
            training_metrics_by_model[model_name] = (
                json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
            )
        policy = resolve_rank_signal_policy(training_metrics_by_model, config)
        active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

        predictions_by_model_head: dict[str, dict[str, object]] = {}
        for model_kind_for_head in policy["model_priority"]:
            calib_model_filename, calib_schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
            calib_model_path = ML_DIR / calib_model_filename
            calib_schema_path = ML_DIR / calib_schema_filename
            if not calib_model_path.exists() or not calib_schema_path.exists():
                continue  # best-effort - a missing model just means its heads fall through to the next model_priority entry
            calib_model_export = json.loads(calib_model_path.read_text(encoding="utf-8"))
            calib_feature_schema = json.loads(calib_schema_path.read_text(encoding="utf-8"))
            calib_feature_names = calib_feature_schema["model_input_names"]
            head_predictions = predict_heads(
                dataset, calib_model_export, calib_feature_names, list(active_heads),
                model_kind=model_kind_for_head,
                sequence_feature_schema=calib_feature_schema if model_kind_for_head == "sequence" else None,
                configured_window_size=int(sequence_window_default),
            )
            predictions_by_model_head[model_kind_for_head] = head_predictions

        dataset["raw_blended_score"] = compute_blended_raw_scores(dataset, predictions_by_model_head, policy)

        book_config = config.get("phase_v2", {}).get("portfolio_book", {})
        strategy_mode = config.get("phase5", {}).get("backtest", {}).get("strategy_mode", "long_flat")
        book_top_n = int(book_config.get("top_n", 6))
        book_bottom_n = int(book_config.get("bottom_n", 6)) if strategy_mode == "long_short" else 0

        # V5.7.0: the pool live actually selects from (disabled asset classes and observation-only names are out),
        # on equity-session dates only.
        spread_asset_classes, spread_eligibility = _universe_asset_metadata(config)
        book_spread_result = calibrate_book_confidence_spread(
            dataset,
            raw_score_column="raw_blended_score",
            top_n=book_top_n,
            bottom_n=book_bottom_n,
            percentile=float(getattr(args, "book_spread_percentile", 0.10)),
            candidate_metadata_by_ticker=build_candidate_metadata(spread_asset_classes, spread_eligibility),
            session_asset_class="equity",
        )
        report["book_spread_calibration"] = book_spread_result
        _write_evaluation_json(evaluation_dir / "book_spread_calibration.json", book_spread_result)
        if not args.json:
            calibrated_spread = book_spread_result["calibrated_min_rank_confidence_spread"]
            distribution = book_spread_result["spread_distribution"]
            print(
                f"Calibrated min_rank_confidence_spread (p{book_spread_result['percentile']*100:.0f}, "
                f"{book_spread_result['num_dates_used']} dates used, "
                f"{book_spread_result['num_dates_skipped_thin_universe']} skipped thin-universe): "
                f"{calibrated_spread:.4f}"
            )
            print(
                f"  Distribution: min={distribution['min']}, p10={distribution['p10']}, "
                f"median={distribution['median']}, p75={distribution['p75']}, max={distribution['max']}"
            )
            print(f"  Apply with: aq config set phase_v2.portfolio_book.min_rank_confidence_spread {calibrated_spread:.4f}")
            print(
                "  NOTE: this recalibrates the gate's threshold to this model's real achievable dispersion - "
                "it does not certify the underlying rank heads are skillful. Check ml/*_training_metrics.json's "
                "quality_status before trusting the resulting book."
            )

    if run_calibrate_rolling_ic_floor:
        # V5.3.5 (development/Problems.md #102) - min_rolling_mean_ic was
        # about to be shipped as a guessed constant, the same
        # "guessed-then-calibrated" gap min_rank_confidence_spread had
        # (Problems.md #89) before --calibrate-book-spread fixed it.
        # Mirrors that tool's exact structure, including recomputing the
        # blended raw score fresh rather than reusing a value from a
        # different block - see run_calibrate_book_spread above for why
        # that duplication is this file's own established convention.
        from evaluation import compute_blended_raw_scores
        from evaluation.rolling_ic_gate_calibration import calibrate_rolling_ic_floor
        from portfolio.rank_signal import resolve_rank_signal_policy

        training_metrics_by_model: dict[str, dict | None] = {}
        for model_name, metrics_filename in (
            ("sequence", "sequence_training_metrics.json"),
            ("multitask", "multitask_training_metrics.json"),
        ):
            metrics_path = ML_DIR / metrics_filename
            training_metrics_by_model[model_name] = (
                json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
            )
        policy = resolve_rank_signal_policy(training_metrics_by_model, config)
        active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

        predictions_by_model_head: dict[str, dict[str, object]] = {}
        for model_kind_for_head in policy["model_priority"]:
            calib_model_filename, calib_schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
            calib_model_path = ML_DIR / calib_model_filename
            calib_schema_path = ML_DIR / calib_schema_filename
            if not calib_model_path.exists() or not calib_schema_path.exists():
                continue  # best-effort - a missing model just means its heads fall through to the next model_priority entry
            calib_model_export = json.loads(calib_model_path.read_text(encoding="utf-8"))
            calib_feature_schema = json.loads(calib_schema_path.read_text(encoding="utf-8"))
            calib_feature_names = calib_feature_schema["model_input_names"]
            head_predictions = predict_heads(
                dataset, calib_model_export, calib_feature_names, list(active_heads),
                model_kind=model_kind_for_head,
                sequence_feature_schema=calib_feature_schema if model_kind_for_head == "sequence" else None,
                configured_window_size=int(sequence_window_default),
            )
            predictions_by_model_head[model_kind_for_head] = head_predictions

        dataset["raw_blended_score"] = compute_blended_raw_scores(dataset, predictions_by_model_head, policy)

        rolling_ic_gate_config = config.get("phase_v2", {}).get("rolling_ic_gate", {})
        rolling_ic_result = calibrate_rolling_ic_floor(
            dataset,
            raw_score_column="raw_blended_score",
            horizon_days=int(rolling_ic_gate_config.get("horizon_days", 20)),
            rolling_window_days=int(rolling_ic_gate_config.get("rolling_window_days", 40)),
            percentile=float(getattr(args, "rolling_ic_floor_percentile", 0.10)),
            min_names_per_date=int(rolling_ic_gate_config.get("min_names_per_date", 10)),
        )
        report["rolling_ic_floor_calibration"] = rolling_ic_result
        _write_evaluation_json(evaluation_dir / "rolling_ic_floor_calibration.json", rolling_ic_result)
        if not args.json:
            calibrated_floor = rolling_ic_result["calibrated_min_rolling_mean_ic"]
            distribution = rolling_ic_result["rolling_ic_distribution"]
            print(
                f"Calibrated min_rolling_mean_ic (p{rolling_ic_result['percentile']*100:.0f}, "
                f"{rolling_ic_result['num_samples_used']} samples used, "
                f"{rolling_ic_result['num_samples_skipped_insufficient_history']} skipped insufficient-history): "
                f"{calibrated_floor:.4f}"
            )
            print(
                f"  Distribution: min={distribution['min']}, p10={distribution['p10']}, "
                f"median={distribution['median']}, p75={distribution['p75']}, max={distribution['max']}"
            )
            print(f"  Apply with: aq config set phase_v2.rolling_ic_gate.min_rolling_mean_ic {calibrated_floor:.4f}")
            print(
                "  NOTE: only sets the threshold - phase_v2.rolling_ic_gate.enabled still defaults to false. "
                "Check --replay-rolling-ic-gate's per-era breakdown before flipping it on live."
            )

    if run_replay_rolling_ic_gate:
        # V5.3.5 (development/Problems.md #102) - the critical pre-main.py
        # checkpoint: recomputes the blended raw score fresh (same
        # duplication convention as run_calibrate_rolling_ic_floor above),
        # then replays the gate day-by-day at the same rebalance cadence
        # phase_v2.portfolio_book.rebalance_every_bars uses live, and
        # reports engagement broken down by the three known bad eras.
        #
        # Always evaluated as ENABLED regardless of
        # phase_v2.rolling_ic_gate.enabled's live default (False) - this
        # is a "what would happen IF this were live" diagnostic, the same
        # relationship evaluation/kill_switch_replay.py's own replay has
        # to the live kill switch (which has no master on/off flag to
        # begin with). Everything else - crucially min_rolling_mean_ic -
        # is read from config as-is, so this reports honestly against
        # whatever floor is currently configured (the shipped -1e12
        # sentinel gives a trivial always-engaged result until
        # --calibrate-rolling-ic-floor's value has actually been applied
        # with `aq config set`).
        from evaluation import compute_blended_raw_scores
        from evaluation.rolling_ic_gate_replay import (
            replay_rolling_ic_gate_over_dataset,
            summarize_rolling_ic_gate_replay,
        )
        from portfolio.rank_signal import resolve_rank_signal_policy

        training_metrics_by_model: dict[str, dict | None] = {}
        for model_name, metrics_filename in (
            ("sequence", "sequence_training_metrics.json"),
            ("multitask", "multitask_training_metrics.json"),
        ):
            metrics_path = ML_DIR / metrics_filename
            training_metrics_by_model[model_name] = (
                json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
            )
        policy = resolve_rank_signal_policy(training_metrics_by_model, config)
        active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

        predictions_by_model_head: dict[str, dict[str, object]] = {}
        for model_kind_for_head in policy["model_priority"]:
            replay_model_filename, replay_schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
            replay_model_path = ML_DIR / replay_model_filename
            replay_schema_path = ML_DIR / replay_schema_filename
            if not replay_model_path.exists() or not replay_schema_path.exists():
                continue  # best-effort - a missing model just means its heads fall through to the next model_priority entry
            replay_model_export = json.loads(replay_model_path.read_text(encoding="utf-8"))
            replay_feature_schema = json.loads(replay_schema_path.read_text(encoding="utf-8"))
            replay_feature_names = replay_feature_schema["model_input_names"]
            head_predictions = predict_heads(
                dataset, replay_model_export, replay_feature_names, list(active_heads),
                model_kind=model_kind_for_head,
                sequence_feature_schema=replay_feature_schema if model_kind_for_head == "sequence" else None,
                configured_window_size=int(sequence_window_default),
            )
            predictions_by_model_head[model_kind_for_head] = head_predictions

        dataset["raw_blended_score"] = compute_blended_raw_scores(dataset, predictions_by_model_head, policy)

        rolling_ic_gate_config = dict(config.get("phase_v2", {}).get("rolling_ic_gate", {}))
        rolling_ic_gate_config["enabled"] = True
        rebalance_every_bars = int(config.get("phase_v2", {}).get("portfolio_book", {}).get("rebalance_every_bars", 10))
        rebalance_dates = sorted(dataset["date"].unique())[::max(1, rebalance_every_bars)]

        replay_records = replay_rolling_ic_gate_over_dataset(
            dataset,
            raw_score_column="raw_blended_score",
            rebalance_dates=rebalance_dates,
            horizon_days=int(rolling_ic_gate_config.get("horizon_days", 20)),
            rolling_window_days=int(rolling_ic_gate_config.get("rolling_window_days", 40)),
            gate_config=rolling_ic_gate_config,
            min_names_per_date=int(rolling_ic_gate_config.get("min_names_per_date", 10)),
        )
        replay_summary = summarize_rolling_ic_gate_replay(replay_records)
        report["rolling_ic_gate_replay"] = {"summary": replay_summary, "per_date": replay_records}
        _write_evaluation_json(evaluation_dir / "rolling_ic_gate_replay.json", report["rolling_ic_gate_replay"])
        if not args.json:
            overall = replay_summary["overall"]
            print(
                f"Rolling-IC gate replay (floor={rolling_ic_gate_config.get('min_rolling_mean_ic')}): "
                f"{overall['disengaged_days']}/{overall['total_dates']} rebalance dates disengaged "
                f"({overall['disengaged_day_fraction']:.2%})"
            )
            for era_name, era_stats in replay_summary["by_era"].items():
                fraction = era_stats["disengaged_day_fraction"]
                fraction_display = f"{fraction:.2%}" if fraction is not None else "n/a (no dates in era)"
                print(f"  {era_name}: {era_stats['disengaged_days']}/{era_stats['total_dates']} disengaged ({fraction_display})")

    if run_calibrate_confidence_threshold:
        # V5.2.6 (development/Problems.md) - min_confidence_to_trade was a
        # guessed constant (0.12), never checked against this codebase's
        # actual confidence-vs-forward-return relationship - the same
        # "guessed constant, never calibrated" problem
        # min_rank_confidence_spread had (Problems.md #89) before
        # --calibrate-book-spread fixed it. Mirrors that tool's exact
        # structure.
        from evaluation import calibrate_confidence_threshold, compute_blended_raw_scores
        from portfolio.rank_signal import resolve_rank_signal_policy

        training_metrics_by_model: dict[str, dict | None] = {}
        for model_name, metrics_filename in (
            ("sequence", "sequence_training_metrics.json"),
            ("multitask", "multitask_training_metrics.json"),
        ):
            metrics_path = ML_DIR / metrics_filename
            training_metrics_by_model[model_name] = (
                json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else None
            )
        policy = resolve_rank_signal_policy(training_metrics_by_model, config)
        active_heads = [head_name for head_name, weight in policy["heads"].items() if weight > 0.0]

        predictions_by_model_head: dict[str, dict[str, object]] = {}
        for model_kind_for_head in policy["model_priority"]:
            calib_model_filename, calib_schema_filename = _EVALUATE_MODEL_ARTIFACTS[model_kind_for_head]
            calib_model_path = ML_DIR / calib_model_filename
            calib_schema_path = ML_DIR / calib_schema_filename
            if not calib_model_path.exists() or not calib_schema_path.exists():
                continue  # best-effort - a missing model just means its heads fall through to the next model_priority entry
            calib_model_export = json.loads(calib_model_path.read_text(encoding="utf-8"))
            calib_feature_schema = json.loads(calib_schema_path.read_text(encoding="utf-8"))
            calib_feature_names = calib_feature_schema["model_input_names"]
            head_predictions = predict_heads(
                dataset, calib_model_export, calib_feature_names, list(active_heads),
                model_kind=model_kind_for_head,
                sequence_feature_schema=calib_feature_schema if model_kind_for_head == "sequence" else None,
                configured_window_size=int(sequence_window_default),
            )
            predictions_by_model_head[model_kind_for_head] = head_predictions

        dataset["raw_blended_score"] = compute_blended_raw_scores(dataset, predictions_by_model_head, policy)

        book_config = config.get("phase_v2", {}).get("portfolio_book", {})
        strategy_mode = config.get("phase5", {}).get("backtest", {}).get("strategy_mode", "long_flat")
        book_top_n = int(book_config.get("top_n", 6))
        book_bottom_n = int(book_config.get("bottom_n", 6)) if strategy_mode == "long_short" else 0

        confidence_forward_return_column = "target_return_20d"
        if confidence_forward_return_column not in dataset.columns:
            print(
                f"warning: {confidence_forward_return_column!r} not in dataset; falling back to "
                "target_return_1d - the calibrated value will then represent a 1-day move, not the "
                "20-day move predicted_rank_20d assumes.",
                file=sys.stderr,
            )
            confidence_forward_return_column = "target_return_1d"

        confidence_result = calibrate_confidence_threshold(
            dataset,
            raw_score_column="raw_blended_score",
            forward_return_column=confidence_forward_return_column,
            top_n=book_top_n,
            bottom_n=book_bottom_n,
            round_trip_cost_fraction=float(
                config.get("phase_v2", {}).get("liquidity", {}).get("max_round_trip_cost_fraction") or 0.001
            ),
            percentile=float(getattr(args, "confidence_threshold_percentile", 0.10)),
        )
        report["confidence_threshold_calibration"] = confidence_result
        _write_evaluation_json(evaluation_dir / "confidence_threshold_calibration.json", confidence_result)
        if not args.json:
            calibrated_general = confidence_result["calibrated_min_confidence_to_trade"]
            calibrated_book_selected = confidence_result["calibrated_min_confidence_to_trade_book_selected"]
            print(
                f"Calibrated min_confidence_to_trade (p{confidence_result['percentile']*100:.0f}, "
                f"{confidence_result['num_rows_used']} paying rows used, "
                f"{confidence_result['num_dates_skipped_thin_universe']} dates skipped thin-universe): "
                f"{calibrated_general:.4f}"
            )
            print(
                f"Calibrated min_confidence_to_trade_book_selected ({confidence_result['num_rows_used_book_selected']} "
                f"paying book-selected rows used): {calibrated_book_selected:.4f}"
            )
            print(f"  Apply with: aq config set phase6.risk.min_confidence_to_trade {calibrated_general:.4f}")
            print(
                "  Apply with: aq config set phase6.risk.min_confidence_to_trade_book_selected "
                f"{calibrated_book_selected:.4f}"
            )
            print(
                "  NOTE: this recalibrates the gate's threshold to this model's real achievable confidence "
                "among historically-paying trades - it does not certify the underlying rank heads are "
                "skillful. Check ml/*_training_metrics.json's quality_status before trusting the result."
            )

    if run_ablation_flag:
        from evaluation import run_ablation

        ablation_config = config.get("phase_v2", {}).get("evaluation", {}).get("ablation", {})
        requested_variants = (
            [name.strip() for name in args.variants.split(",") if name.strip()]
            if getattr(args, "variants", None)
            else list(ablation_config.get("variants", ["static_baseline", "no_neutrality", "no_hysteresis", "no_cost_model"]))
        )
        ablation_results = run_ablation(dataset, base_kwargs, requested_variants)
        report["ablation"] = ablation_results
        _write_evaluation_json(
            ROOT_DIR / ablation_config.get("report_path", "ml/evaluation/ablation_report.json"), ablation_results
        )
        if not args.json:
            print(f"Ablation ({model_kind}/{head}, split={split}):")
            for name, entry in ablation_results.items():
                if entry.get("status") in {"not_offline_measurable", "unknown_variant", "insufficient_windows"}:
                    print(f"  {name}: [{entry['status']}] {entry.get('reason', '')}")
                else:
                    print(f"  {name}: net_sharpe={entry['net_sharpe']:.4f}  delta_vs_static_baseline={entry['delta_vs_static_baseline']:+.4f}")

    if args.json:
        print(json.dumps(report, indent=2, default=str))

    _refresh_readme_evaluation_sections()
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """`aq verify` (V6.6.4): every way this project can be verified, in one table (evaluation/verification_matrix.py, development/verification.md)."""
    from evaluation import verification_matrix as matrix

    if args.write_doc:
        path = ROOT_DIR / "development" / "verification.md"
        text = path.read_text(encoding="utf-8")
        start, end = "<!-- AQ:VERIFICATION_START -->", "<!-- AQ:VERIFICATION_END -->"
        if start not in text or end not in text:
            print("development/verification.md has no AQ:VERIFICATION markers", file=sys.stderr)
            return 1
        head, rest = text.split(start, 1)
        _, tail = rest.split(end, 1)
        path.write_text(f"{head}{start}\n{matrix.markdown()}\n{end}{tail}", encoding="utf-8", newline="\n")
        print(f"wrote {path}")
        return 0
    if args.list or not (args.quick or args.record):
        print(matrix.markdown())
        return 0
    results = matrix.run_quick(ROOT_DIR)
    if getattr(args, "json", False):
        print(json.dumps(results, indent=2, default=str))
    if args.record:
        matrix.record(Path(args.record), results)
        print(f"recorded {args.record}")
    return 0 if all(item["exit"] == 0 for item in results) else 1


def cmd_docs_sync(args: argparse.Namespace) -> int:
    import docs_facts

    report = docs_facts.sync_docs(docs_facts.tracked_docs(ROOT_DIR), docs_facts.compute_facts(ROOT_DIR), check=args.check,
                                  blocks=docs_facts.compute_blocks(ROOT_DIR))
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return 1 if report["unknown"] or (args.check and report["changed"]) else 0
    for line in report["unknown"]:
        print(f"unknown fact - {line}", file=sys.stderr)
    for line in report["changed"]:
        print(f"{'stale' if args.check else 'updated'} - {line}")
    print(f"{len(report['changed'])} fact(s) {'stale' if args.check else 'updated'}, {len(report['unknown'])} unknown")
    return 1 if report["unknown"] or (args.check and report["changed"]) else 0


def cmd_models(args: argparse.Namespace, *, root: Path | None = None) -> int:
    """`aq models` (V6.6.10): the example models published with each release, installed into a local cache and scored with the numpy
    forward pass. The project's own trading models are not published."""
    import pandas as pd

    from retraining import model_catalog as catalog

    root = Path(root or catalog.DEFAULT_ROOT)
    command = args.models_command
    try:
        if command == "list":
            rows = [{**entry, "installed": (root / entry["name"]).is_dir()} for entry in catalog.catalog()]
            rows += [{"name": folder.name, "kind": "lab", "summary": "installed from a zip", "installed": True}
                     for folder in sorted(root.iterdir()) if folder.is_dir() and not folder.name.startswith(".") and folder.name not in catalog.EXAMPLES] if root.is_dir() else []
            if getattr(args, "json", False):
                print(json.dumps(rows, indent=2, default=str))
                return 0
            for entry in rows:
                state = "installed" if entry["installed"] else "not installed"
                print(f"{entry['name']:<22} {entry['kind']:<10} {state:<14} {entry['summary']}")
            return 0
        if command == "remove":
            folder = root / args.name
            if not folder.is_dir():
                print(f"aq models remove: {args.name} is not installed", file=sys.stderr)
                return 1
            if getattr(args, "dry_run", False):
                print(f"would remove {folder}")
                return 0
            shutil.rmtree(folder)
            print(f"removed {folder}")
            return 0
        if command == "install":
            if args.from_zip:
                folder = catalog.install_zip(Path(args.from_zip), name=args.name, root=root, allow_unlisted=True)
            else:
                folder = catalog.install(args.name, version=args.version, root=root)
            print(f"installed {args.name} into {folder}")
            return 0
        if command == "info":
            loaded = catalog.load(args.name, root=root)
            if getattr(args, "json", False):
                print(json.dumps({"name": loaded["name"], "kind": loaded["kind"], "inputs": loaded["schema"].get("model_input_names"), "card": loaded["card"]}, indent=2))
                return 0
            print(loaded["card"] or "(no model card)")
            return 0
        model = catalog.load(args.name, root=root)
        if args.csv:
            closes = pd.read_csv(args.csv, index_col=0)
            closes.index = closes.index.astype(str)
        else:
            from aether_quant.samples import load_sample_prices

            closes = load_sample_prices()
        scores = catalog.score(model, closes, head=args.head)
        if args.out:
            scores.to_csv(args.out, index=False, lineterminator="\n")
            print(f"{len(scores)} scores to {args.out}")
        else:
            last = scores[scores["date"] == scores["date"].max()].sort_values("score", ascending=False)
            print(last.to_string(index=False))
        return 0
    except (ValueError, FileNotFoundError, OSError) as error:
        print(f"aq models {command}: {error}", file=sys.stderr)
        return 1


def cmd_init(args: argparse.Namespace) -> int:
    """`aq init <dir>` (V6.6.10): a new signal project (signal, tests, pipeline, workflow) from the template in the wheel."""
    from evaluation.project_template import TEMPLATE, create_project, template_files

    target = Path(args.directory)
    if getattr(args, "dry_run", False):
        print(f"would write into {target}: " + ", ".join(sorted(template_files(TEMPLATE))))
        return 0
    if getattr(args, "force", False) and target.exists() and any(target.iterdir()):
        clashes = [relative for relative in template_files(TEMPLATE) if (target / relative).exists()]
        print(f"--force: overwriting {', '.join(clashes) or 'nothing'} in {target}")
        import tempfile

        with tempfile.TemporaryDirectory() as staging:
            written = create_project(Path(staging) / "project", name=args.name or target.resolve().name, version=_installed_version())
            for relative in written:
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(staging) / "project" / relative, destination)
        print(f"created {args.directory}: " + ", ".join(written))
        print(f"next: cd {args.directory} && pytest && aq pipeline run")
        return 0
    try:
        written = create_project(target, name=args.name, version=_installed_version())
    except FileExistsError as error:
        print(f"aq init: {error}", file=sys.stderr)
        return 1
    print(f"created {args.directory}: " + ", ".join(written))
    print(f"next: cd {args.directory} && pytest && aq pipeline run")
    return 0


def _installed_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("aether-quant")
    except PackageNotFoundError:
        return "0.0.0"


def cmd_pipeline(args: argparse.Namespace) -> int:
    """`aq pipeline run | status` (V6.6.10): data, signal, (train), evaluate, gate, report, resumable, in `runs/<id>/`."""
    import datetime as _datetime

    from evaluation import pipeline
    from retraining import run_resume

    config = Path(args.config) if args.config else (Path("pipeline.toml") if Path("pipeline.toml").exists() else None)
    runs = Path(args.runs_dir)
    if args.pipeline_command == "validate":
        try:
            spec = pipeline.load_pipeline(config)
        except (OSError, ValueError) as error:
            print(f"aq pipeline validate: {error}", file=sys.stderr)
            return 1
        print(json.dumps(spec, indent=2, default=str) if getattr(args, "json", False) else f"{config or 'the defaults'}: valid ({spec['pipeline']['name']}, signal {spec['pipeline']['signal']})")
        return 0
    if args.pipeline_command == "list":
        rows = [{"run": path.parent.name, "done": list(json.loads(path.read_text(encoding="utf-8"))["done"]), "stages": len(pipeline.STAGES)}
                for path in sorted(runs.glob("*/state.json"), key=lambda item: item.stat().st_mtime)]
        print(json.dumps(rows, indent=2) if args.json else "\n".join(f"{row['run']}: {len(row['done'])}/{row['stages']} stages" for row in rows) or "no pipeline runs yet: aq pipeline run")
        return 0
    if args.pipeline_command == "status":
        candidates = [runs / args.run_id] if args.run_id else sorted(runs.glob("*/state.json"), key=lambda path: path.stat().st_mtime)
        states = [path if path.name == "state.json" else path / "state.json" for path in candidates]
        if not states or not states[-1].exists():
            print("no pipeline run yet: aq pipeline run")
            return 1
        chosen = states if getattr(args, "all", False) else states[-1:]
        rows = [{"run": path.parent.name, "done": list(json.loads(path.read_text(encoding="utf-8"))["done"])} for path in chosen if path.exists()]
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
            return 0
        for row in rows:
            print(f"{row['run']}: " + ", ".join(f"{stage} done" for stage in row["done"]) + f" ({len(row['done'])}/{len(pipeline.STAGES)} stages)")
        return 0
    run_id = args.run_id
    if getattr(args, "resume", False) and not run_id:
        # V6.6.10: the newest run that has not reached its last stage, with the pipeline file it started with
        stopped = run_resume.find_resumable(runs, "", last_step=pipeline.STAGES[-1])
        if stopped is None:
            print("aq pipeline run --resume: no stopped run to continue", file=sys.stderr)
            return 1
        run_id = stopped.name
        recorded = (run_resume.read_json(stopped / run_resume.RECORD, {}) or {}).get("config")
        config = Path(recorded) if recorded and args.config is None else config
        print(f"resuming run {run_id}: done {', '.join(run_resume.done_steps(stopped)) or 'nothing yet'}")
    try:
        spec = pipeline.load_pipeline(config)
    except (OSError, ValueError) as error:
        print(f"aq pipeline: {error}", file=sys.stderr)
        return 1
    run_id = run_id or _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_dir = runs / run_id
    run_resume.start_record(run_dir, {"config": str(config.resolve()) if config is not None else None})
    print(f"pipeline {spec['pipeline']['name']} ({'defaults: the sample and 20-session momentum' if config is None else config}), run {run_id}")
    state = pipeline.run_stages(pipeline.STAGES, pipeline.pipeline_actions(spec, run_dir=run_dir), state_path=run_dir / "state.json")
    print((run_dir / "report.md").read_text(encoding="utf-8"))
    return 0 if all(verdict["passed"] for verdict in state["done"]["gate"]["result"].values()) else 3


def cmd_hello(args: argparse.Namespace) -> int:
    """`aq hello`: real daily bars, the shipped rule, a cost-aware backtest and a clean report, in one command (V6.6.5, #343)."""
    from data_pipeline.public_candles import DEFAULT_CACHE_DIR
    from evaluation.hello_world import load_closes, render_html, render_text, run_hello
    from json_safety import atomic_write_json, atomic_write_text

    start = args.start
    print("[1/4] Data: ", end="", flush=True)
    closes, source, notice = load_closes(offline=args.offline, start=start, end=args.end, cache_dir=None if args.no_cache else DEFAULT_CACHE_DIR)
    if notice:
        print(f"{notice} ", end="")
    print(f"{closes.shape[1]} coins, {closes.index.min()} to {closes.index.max()}, {source}")
    print("[2/4] Rule: t3_crypto_trend_blend_x_eos, the shipped book (trend votes over 20/60/120 sessions)")
    print("[3/4] Backtest: Coinbase taker fees and slippage, plus an 8-variant grid for the overfitting checks ...", flush=True)
    report = run_hello(closes, start=start, end=args.end or None, data_source=source)
    print("[4/4] Report")
    print()
    if args.json == "-":
        from json_safety import sanitize_json_finite

        print(json.dumps(sanitize_json_finite(report.to_dict()), indent=2, default=str))
        return 0
    print(render_text(report))
    if args.json:
        atomic_write_json(Path(args.json), report.to_dict(), indent=2)
        print(f"wrote {args.json}")
    if args.html:
        atomic_write_text(Path(args.html), render_html(report))
        print(f"wrote {args.html}")
    return 0


def _json_config_parsers(subparsers, file_name: str) -> None:
    get_parser = subparsers.add_parser("get", help=f"Print a {file_name} value")
    get_parser.add_argument("dotted_path")
    get_parser.add_argument("--json", action="store_true", help="Print the value as JSON")
    keys_parser = subparsers.add_parser("keys", help="List leaf key paths (optionally scoped to a prefix)")
    keys_parser.add_argument("dotted_prefix", nargs="?", default=None)
    keys_parser.add_argument("--json", action="store_true", help="Print the paths as a JSON list")
    set_parser = subparsers.add_parser("set", help=f"Set a {file_name} value (JSON-parsed, string fallback); a type change needs --force")
    set_parser.add_argument("dotted_path")
    set_parser.add_argument("value")
    set_parser.add_argument("--dry-run", action="store_true", help="Print old -> new, write nothing")
    set_parser.add_argument("--force", action="store_true", help="Allow the value to change type (bool to string, say)")
    diff_parser = subparsers.add_parser("diff", help=f"Leaf keys added, removed and changed against {file_name} at a git ref (rule 9 review)")
    diff_parser.add_argument("ref", nargs="?", default="HEAD", help="A commit or tag (default HEAD)")
    diff_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    validate_parser = subparsers.add_parser("validate", help="Duplicate keys, NaN or inf, and (config.json) the sections main.py reads")
    validate_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")


CLI_EXAMPLES: dict[str, tuple[str, ...]] = {
    "hello": ("aq hello --offline", "aq hello --html report.html", "aq hello --json - > report.json"),
    "models": ("aq models list", "aq models install example-crypto-mlp", "aq models score example-crypto-mlp --out scores.csv"),
    "models list": ("aq models list --json",), "models install": ("aq models install example-crypto-mlp", "aq models install my-model --from mylab/my-model.zip"),
    "models info": ("aq models info example-crypto-mlp",), "models score": ("aq models score example-crypto-mlp --csv closes.csv --out scores.csv",),
    "models remove": ("aq models remove my-model --dry-run",),
    "init": ("aq init my-signal", "aq init my-signal --name momentum --dry-run"),
    "pipeline": ("aq pipeline run", "aq pipeline status --all"), "pipeline run": ("aq pipeline run --config pipeline.toml", "aq pipeline run --resume"),
    "pipeline status": ("aq pipeline status --json",), "pipeline validate": ("aq pipeline validate --config pipeline.toml",), "pipeline list": ("aq pipeline list",),
    "train": (
        "aq train --dataset-only", "aq train --multitask-only --seed 7 --memory-profile low", "aq train --walk-forward --step-days 90",
        "aq train --multitask-only --device cuda --precision bf16 --memory-profile high", "aq train --resume",
    ),
    "test": ("aq test --impacted", "aq test tests/test_kelly.py -k cap", "aq test --risk --coverage", "aq test new risk/my_rule.py", "aq test --repeat 5 tests/test_x.py",
             "aq test --workers 8", "aq test --coverage --workers 8"),
    "backtest": ("aq backtest", "aq backtest --no-publish", "aq backtest --dry-run"),
    "profile": ("aq profile", "aq profile --batched --iterations 2000", "aq profile --topology"),
    "report": ("aq report", "aq report 2026-11-20_12-07-55"),
    "research": ("aq research --signal my_signal.csv", "aq research --signal my_signal.csv --horizons 5,20,60 --json"),
    "prove": ("aq prove --check-sorry", "aq prove --module BookNeutrality", "aq prove --list"),
    "cycle": ("aq cycle status", "aq cycle retrain --host local --memory-profile low"),
    "cycle research": ("aq cycle research rules --round rules.json --draft draft.json", "aq cycle research score --round rules.json"),
    "cycle status": ("aq cycle status --json",), "cycle daily": ("aq cycle daily --dry-run",),
    "cycle decide": ("aq cycle decide --generation g0007 --weights w.csv --ledger-file forward/decisions.jsonl --session 2026-11-20",),
    "cycle retrain": (
        "aq cycle retrain --host local --memory-profile low", "aq cycle retrain --estimate",
        "aq cycle retrain --host local --procedure stack --device cuda --precision bf16 --memory-profile high --jobs 2", "aq cycle retrain --resume",
    ),
    "cycle promote": ("aq cycle promote --generation g0007 --to shadow",), "cycle schedule": ("aq cycle schedule show", "aq cycle schedule install --dry-run"),
    "api": ("aq api", "aq api --port 8010 --no-reload", "aq api --check"), "webui": ("aq webui --open", "aq webui --docker --port 8080"),
    "docker": ("aq docker up", "aq docker ps", "aq docker logs redis --tail 50"), "docker up": ("aq docker up --all",), "docker build": ("aq docker build --no-cache",),
    "docker down": ("aq docker down",), "docker ps": ("aq docker ps",), "docker logs": ("aq docker logs audit-worker --follow",),
    "config": ("aq config get phase_v2.runtime.mode", "aq config diff HEAD~1", "aq config validate"),
    "config get": ("aq config get phase_v2.runtime.mode",), "config keys": ("aq config keys phase_v2.risk",),
    "config set": ("aq config set phase_v2.ib.enabled true --dry-run",), "config preset": ("aq config preset --list", "aq config preset --apply moderate --dry-run"),
    "config diff": ("aq config diff", "aq config diff v6.6.0 --json"), "config validate": ("aq config validate --json",),
    "lean": ("aq lean get environments", "aq lean diff"), "lean get": ("aq lean get data-folder",), "lean keys": ("aq lean keys",),
    "lean set": ("aq lean set data-folder data --dry-run",), "lean diff": ("aq lean diff HEAD~1",), "lean validate": ("aq lean validate",),
    "retrain": ("aq retrain status", "aq retrain --dry-run plan"), "backfill": ("aq backfill fred --series DGS10", "aq backfill yfinance --tickers AAPL MSFT --apply"),
    "paper-readiness": ("aq paper-readiness", "aq paper-readiness --json"),
    "clean": ("aq clean ml", "aq clean ml --apply --yes", "aq clean caches --apply"),
    "trade-lock": ("aq trade-lock --status", "aq trade-lock --on", "aq trade-lock --auto --yes"),
    "kill-switch": ("aq kill-switch --status --json", "aq kill-switch --arm", "aq kill-switch --history --limit 10"),
    "fetch": ("aq fetch stock --ticker AAPL --start 2020-01-01 --end 2024-12-31", "aq fetch crypto --ticker SOLUSD --start 2022-01-01 --end 2024-12-31 --apply"),
    "ib": ("aq ib status",), "ib status": ("aq ib status --json",), "assets": ("aq assets status",), "assets status": ("aq assets status --json",),
    "evaluate": ("aq evaluate --list", "aq evaluate --rank-book --json", "aq evaluate --lean-report --backtest-dir backtests/2026-11-20_12-07-55",
                 "aq evaluate --audit-leakage"),
    "render-lean-config": ("aq render-lean-config --dry-run", "aq render-lean-config --account ibkr1", "aq render-lean-config --check"),
    "users": ("aq users list", "aq users add ops --role operator"), "users add": ("aq users add viewer1 --role viewer --accounts default",),
    "users list": ("aq users list --json",), "users remove": ("aq users remove viewer1",), "users rotate": ("aq users rotate ops",),
    "live-readiness": ("aq live-readiness", "aq live-readiness --paper-check ml/evaluation/paper_check.json --markdown"),
    "accounts": ("aq accounts list", "aq accounts validate"), "accounts list": ("aq accounts list --json",), "accounts validate": ("aq accounts validate --json",),
    "accounts status": ("aq accounts status --json status.json",),
    "live": ("aq live status", "aq live up --account paper --dry-run"), "live up": ("aq live up --account paper", "aq live up --account ibkr1 --yes"),
    "live down": ("aq live down --account paper",), "live status": ("aq live status --account paper --json",),
    "secrets": ("aq secrets status", "aq secrets set IB_PASSWORD"), "secrets status": ("aq secrets status --json secrets.json",),
    "secrets set": ("aq secrets set COINBASE_API_SECRET",), "secrets delete": ("aq secrets delete COINBASE_API_SECRET",),
    "secrets-check": ("aq secrets-check", "aq secrets-check --json"),
    "audit-log": ("aq audit-log --verify", "aq audit-log --event-type order_placement --since 2026-11-01 --until 2026-11-20", "aq audit-log --export audit.jsonl"),
    "docs": ("aq docs sync", "aq docs build --strict", "aq docs links"), "docs sync": ("aq docs sync --check",), "docs build": ("aq docs build --strict",),
    "docs serve": ("aq docs serve --port 8000",), "docs cli": ("aq docs cli --check",), "docs links": ("aq docs links --external",),
    "verify": ("aq verify", "aq verify --quick", "aq verify --quick --record verify.json"),
}


def _finish_parsers(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()) -> None:
    """Examples and a description for every command (from CLI_EXAMPLES where the parser has none), and aq evaluate's flags in
    groups."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, child in action.choices.items():
            key = " ".join((*prefix, name))
            if child.description is None:
                child.description = next((choice.help for choice in action._choices_actions if choice.dest == name), None)
            if not child.epilog and key in CLI_EXAMPLES:
                child.epilog = "Examples:\n" + "\n".join(f"  {example}" for example in CLI_EXAMPLES[key])
                child.formatter_class = argparse.RawDescriptionHelpFormatter
            if key == "evaluate":
                _group_evaluate_help(child)
            _finish_parsers(child, (*prefix, name))


def _group_evaluate_help(parser: argparse.ArgumentParser) -> None:
    """Move aq evaluate's flags into titled groups for its --help (parsing is unchanged)."""
    by_option = {option: action for action in parser._actions for option in action.option_strings}
    placed: set[int] = set()
    inputs = ("--backtest-dir", "--period", "--reference-dir", "--start", "--end", "--interest-rate-file", "--trading-days", "--book-history-file",
              "--book-run-index", "--max-open-sessions", "--data-dir", "--data-root", "--trial-returns", "--signal", "--calibration-file", "--symbol",
              "--book-history-path", "--variants", "--run-id", "--ledger-branch", "--ledger-file", "--limit-fill-offset-sweep",
              "--book-spread-percentile", "--confidence-threshold-percentile", "--rolling-ic-floor-percentile", "--volatility-threshold-percentile",
              "--permutation", "--replay-hysteresis", "--hysteresis-survives-veto", "--reconcile-run-index", "--reconcile-all-runs")
    for title, flags in (*EVALUATE_GROUPS, ("Inputs and options of the tools above", inputs), ("Output", ("--json", "--list"))):
        group = parser.add_argument_group(title)
        for flag in flags:
            action = by_option.get(flag)
            if action is None or id(action) in placed:
                continue
            placed.add(id(action))
            for container in parser._action_groups:
                if action in container._group_actions and container is not group:
                    container._group_actions.remove(action)
            group._group_actions.append(action)


class _AqParser(argparse.ArgumentParser):
    """argparse with a suggestion when a command or choice is mistyped."""

    def error(self, message: str):
        match = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)", message)
        if match:
            choices = re.findall(r"'([^']*)'", match.group(2)) or [choice.strip() for choice in match.group(2).split(",")]
            close = difflib.get_close_matches(match.group(1), choices, n=3)
            if close:
                message += f"\ndid you mean: {', '.join(close)}?"
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _AqParser(
        prog="aq",
        description="Aether Quant: run the trading system, research signals and models, and maintain the project. Every command has --help with examples.",
        epilog="Examples:\n  aq hello --offline\n  aq doctor\n  aq help lab\n\nExit codes: 0 ok, 1 failure, 2 usage, 3 a gate failed or still running, 130 interrupted.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="store_true", help="Print the version and exit (aq version --json for details)")
    parser.add_argument("--debug", action="store_true", help="Show the full traceback of an unexpected error (or set AQ_DEBUG=1)")
    subparsers = parser.add_subparsers(dest="command", required=False, parser_class=_AqParser)

    hello_parser = subparsers.add_parser("hello", help="Start here: download data, run the shipped rule, print a clean report (no key, no Docker)")
    hello_parser.add_argument("--offline", action="store_true", help="Use the bundled sample instead of downloading")
    hello_parser.add_argument("--start", default="2022-01-01", help="First decision date (YYYY-MM-DD)")
    hello_parser.add_argument("--end", default=None, help="Last date (default: the last closed bar)")
    hello_parser.add_argument("--json", default=None, metavar="FILE", help="Also write the report as JSON (- prints only the JSON)")
    hello_parser.add_argument("--html", default=None, metavar="FILE", help="Also write a self-contained HTML page with the equity curve")
    hello_parser.add_argument("--no-cache", action="store_true", help="Download again instead of reading ~/.cache/aether-quant")
    hello_parser.set_defaults(func=cmd_hello)

    models_parser = subparsers.add_parser("models", help="Example models from each GitHub release: list, install, info, score (no torch; the project's own models are not published)")
    models_sub = models_parser.add_subparsers(dest="models_command", required=True)
    models_list = models_sub.add_parser("list", help="The example models and whether each is installed")
    models_list.add_argument("--json", action="store_true", help="Print JSON instead of text")
    models_remove = models_sub.add_parser("remove", help="Delete an installed model from the cache")
    models_remove.add_argument("name")
    models_remove.add_argument("--dry-run", action="store_true", help="Print what would be removed")
    models_install = models_sub.add_parser("install", help="Download an example from the release, check its sha256, unpack it into ~/.cache/aether-quant/models")
    models_install.add_argument("name")
    models_install.add_argument("--version", default=None, help="The release tag without its v (default: the latest release)")
    models_install.add_argument("--from", dest="from_zip", default=None, metavar="ZIP", help="Install a local zip instead (checked the same way, against its own manifest)")
    models_info = models_sub.add_parser("info", help="An installed example's model card")
    models_info.add_argument("name")
    models_info.add_argument("--json", action="store_true", help="Print JSON instead of text")
    models_score = models_sub.add_parser("score", help="Score a close table (dates x tickers CSV) with an installed example or a model folder")
    models_score.add_argument("name", help="An installed example, or a folder holding an exported model (your own ml/versions/<id>)")
    models_score.add_argument("--csv", default=None, help="Wide closes: a date column then one column per ticker (default: the bundled sample)")
    models_score.add_argument("--head", default="rank_20d", help="Which head to read (default rank_20d)")
    models_score.add_argument("--out", default=None, help="Write date,ticker,score here instead of printing the last date's scores")
    models_parser.set_defaults(func=cmd_models)

    init_parser = subparsers.add_parser("init", help="Start your own signal project: signal, tests, a pipeline with a gate, a GitHub workflow")
    init_parser.add_argument("directory", help="A new or empty folder")
    init_parser.add_argument("--name", default=None, help="The project's name (default: the folder's)")
    init_parser.add_argument("--force", action="store_true", help="Write into a folder that is not empty, overwriting the template's files")
    init_parser.add_argument("--dry-run", action="store_true", help="Print the files it would write")
    init_parser.set_defaults(func=cmd_init)

    pipeline_parser = subparsers.add_parser("pipeline", help="Data, signal, evaluate, gate, report in one resumable command (pipeline.toml, or the sample with defaults)")
    pipeline_sub = pipeline_parser.add_subparsers(dest="pipeline_command", required=True)
    for name, help_text in (("run", "Run (or resume) a pipeline"), ("status", "The stages a run has finished"), ("validate", "Read and check the pipeline file, run nothing"),
                            ("list", "Every run and how far it got")):
        command_parser = pipeline_sub.add_parser(name, help=help_text)
        command_parser.add_argument("--config", default=None, help="The pipeline file (default: ./pipeline.toml, else the defaults)")
        command_parser.add_argument("--run-id", default=None, help="Resume or read this run (default: a new one / the latest)")
        command_parser.add_argument("--runs-dir", default="runs", help="Where runs live (default: ./runs)")
        if name == "run":
            command_parser.add_argument("--resume", action="store_true", help="Continue the newest stopped run with its own pipeline file (its finished stages are kept)")
        else:
            command_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
        if name == "status":
            command_parser.add_argument("--all", action="store_true", help="Every run, not only the latest")
    pipeline_parser.set_defaults(func=cmd_pipeline)

    train_parser = subparsers.add_parser("train", help="Run the training pipeline (wraps python train.py)")
    train_group = train_parser.add_mutually_exclusive_group()
    train_group.add_argument("--dataset-only", action="store_true", help="Build dataset/scaler/manifest only")
    train_group.add_argument("--init-only", action="store_true", help="Refresh the data inventory only")
    train_group.add_argument("--experts-only", action="store_true", help="Train the 4 expert models only")
    train_group.add_argument(
        "--candidate", action="store_true",
        help="Train the baseline and experts into ml/versions/candidate-<uuid>/ without touching the active ml/ (wraps python train.py --candidate)",
    )
    train_group.add_argument(
        "--gating-only", action="store_true", help="Train the learned gating blend only (wraps python train_gating.py)"
    )
    train_group.add_argument(
        "--multitask-only",
        action="store_true",
        help="Train the joint direction+magnitude+volatility model only (wraps python train_multitask.py)",
    )
    train_group.add_argument(
        "--sequence-only",
        action="store_true",
        help="Train the Phase 2 causal-TCN sequence encoder only (wraps python train_sequence.py)",
    )
    train_group.add_argument(
        "--topology-only",
        action="store_true",
        help=(
            "Train the learned topology overlay only (wraps python train_topology.py). Needs Postgres up "
            "and enough accumulated realized-outcome events - see the command's own output if it skips."
        ),
    )
    train_group.add_argument(
        "--strategy-selector-only",
        action="store_true",
        help=(
            "Train the learned multi-leg strategy-selector model only (wraps python "
            "train_strategy_selector.py). Needs real "
            "option_strategy_outcome events (real option positions traded and closed) - expect this to "
            "skip indefinitely in this environment, see the command's own output."
        ),
    )
    train_group.add_argument(
        "--rl-sizing-only",
        action="store_true",
        help=(
            "Train the offline contextual-bandit sizing overlay only (wraps python train_rl_sizing.py). Reads ml/datasets/*.csv, NOT Postgres - needs a completed "
            "`aq train` and Component D's alt-data features in phase1.features.input_set."
        ),
    )
    train_group.add_argument(
        "--walk-forward",
        action="store_true",
        help=(
            "Run the dataset-build + training pipeline once per "
            "walk-forward window (wraps python train.py --walk-forward). Never touches active ml/ - "
            "diagnostic only, writes to ml/versions/<run-id>/window_<i>/."
        ),
    )
    train_parser.add_argument(
        "--step-days", type=int, default=None, help="Walk-forward step size in days (only with --walk-forward)."
    )
    train_parser.add_argument(
        "--mode",
        type=str,
        choices=("rolling", "expanding"),
        default=None,
        help="Walk-forward mode: rolling or expanding (only with --walk-forward).",
    )
    train_parser.add_argument(
        "--include-multitask",
        action="store_true",
        help="Force multitask training per walk-forward window on for this run (only with --walk-forward).",
    )
    train_parser.add_argument(
        "--include-sequence",
        action="store_true",
        help="Force sequence training per walk-forward window on for this run (only with --walk-forward).",
    )
    train_parser.add_argument(
        "--resume-run-id",
        type=str,
        default=None,
        help=(
            "Continue an interrupted walk-forward run (only with --walk-forward): windows already finished "
            "under ml/versions/<run-id>/window_<i>/window_result.json are loaded, not retrained."
        ),
    )
    train_parser.add_argument(
        "--metrics",
        type=str,
        default=None,
        help=(
            "Comma-separated tracked-metric names to restrict walk-forward tracking to for this run "
            "(only with --walk-forward)."
        ),
    )
    train_parser.add_argument(
        "--seed", type=int, default=None, help="Override config.json's seed (only with --multitask-only/--sequence-only)"
    )
    train_parser.add_argument(
        "--ranking-objective",
        type=str,
        default=None,
        choices=["mse", "soft_spearman", "listnet", "ic_pearson", "ls_sharpe", "class_balanced", "cost_aware"],
        help="Override config.json's ranking_loss.objective for this run only (only with --multitask-only/--sequence-only)",
    )
    train_parser.add_argument(
        "--memory-profile", choices=["standard", "low", "high"], default="standard",
        help="low: train on a small machine (4 GB), slower: float32 reads, lazy sequence windows, a per-epoch checkpoint; high: a workstation, data resident on the device and a dataset cache (passed to every trainer)",
    )
    train_parser.add_argument(
        "--window-jobs", type=int, default=None, metavar="N",
        help="With --walk-forward: run up to N windows' trainers at once (needs RAM for N jobs; the summary equals the sequential run's)",
    )
    compute_lib.add_compute_arguments(train_parser)
    train_parser.add_argument(
        "--resume", nargs="?", const="latest", default=None, metavar="RUN_ID",
        help=(
            "Continue a stopped `aq train` run with its own settings (the newest unfinished one, or RUN_ID): finished steps are skipped, "
            "a walk-forward continues its windows (a window reuses its dataset and baseline when they were written completely), "
            "the sequence trainer continues from its checkpoint"
        ),
    )
    train_parser.add_argument(
        "--list-runs", action="store_true", help="List the `aq train` and `aq cycle retrain` runs with their finished steps, and stop",
    )
    train_parser.add_argument("--dry-run", action="store_true", help="Print the mode and settings it would run with, and stop")
    train_parser.add_argument("--json", action="store_true", help="With --list-runs: print JSON")
    train_parser.add_argument("--queue", default=None, metavar="NAME", help="Append this training run to queue NAME instead of running it now (aq queue run NAME --detach)")
    train_parser.set_defaults(func=cmd_train)

    test_parser = subparsers.add_parser("test", help="Run the test suite (wraps pytest tests/), or a testing tool: new, where, slowest, clean-checkout, mutation, fuzz")
    test_parser.add_argument("paths", nargs="*", help="Test files or node ids to run, or a tool: new MODULE, where MODULE, slowest, clean-checkout, mutation, fuzz")
    test_parser.add_argument("-k", "--keyword", dest="k", default=None, metavar="EXPR", help="Only tests whose name matches EXPR (pytest -k)")
    test_parser.add_argument("--lf", action="store_true", help="Only the tests that failed last time (pytest --lf)")
    test_parser.add_argument("--impacted", action="store_true", help="Only the tests that name a module changed since HEAD, without coverage")
    test_parser.add_argument("--watch", action="store_true", help="With --impacted or paths: rerun on every save (Ctrl-C stops)")
    test_parser.add_argument("--repeat", type=int, default=None, metavar="N", help="Run the given tests N times and report the flaky ones (exit 3)")
    test_parser.add_argument("--light-hypothesis", action="store_true", help="Fewer hypothesis examples, no too_slow health check (a 4 GB machine)")
    test_parser.add_argument("--list-groups", action="store_true", help="Print the test groups and their sizes")
    test_parser.add_argument("--group", default=None, help="With new: the test group (default: from the module's folder)")
    test_parser.add_argument("--top", type=int, default=15, help="With slowest: how many (default 15)")
    test_parser.add_argument("--target", default=None, help="With fuzz: one fuzz target")
    test_parser.add_argument("--seconds", type=int, default=60, help="With fuzz: how long atheris runs (default 60)")
    test_parser.add_argument("--json", action="store_true", help="With where, slowest, --repeat or --list-groups: print JSON")
    test_parser.add_argument("--dry-run", action="store_true", help="Print the pytest command (or, with new, the files) and stop")
    test_parser.add_argument(
        "--lean", "--full", dest="lean", action="store_true",
        help="Include the real `lean backtest .` integration test (tests/test_lean_backtest_ml_coverage.py, over an hour wall-clock) - excluded by default; --full is the same flag",
    )
    test_parser.add_argument(
        "--parallel", action="store_true",
        help="Run via pytest-xdist (-n auto: a worker per logical core, each importing torch) - off by default; on a many-core machine --workers is safer",
    )
    test_parser.add_argument(
        "--workers", type=int, default=None, metavar="N",
        help="Run via pytest-xdist with N workers (each imports torch, about 1.5 GB: `aq doctor` prints a safe N), also under --coverage",
    )
    test_parser.add_argument(
        "--coverage", action="store_true",
        help="Every registered group (or the --<subsystem> groups given) in turn under coverage, appending, then the combined "
        "report of every tracked module; fails under pyproject's fail_under (100). One process at a time, for a small PC.",
    )
    test_parser.add_argument(
        "--changed", action="store_true",
        help="With --coverage, the fast gate before a commit: the tests that name each changed module (vs HEAD, new "
        "files included) run under coverage and every changed file must reach 100%%; a fresh full coverage.json that already "
        "shows them covered passes at once. AGENTS.md 'Coverage: 100%% after every commit'.",
    )
    test_parser.add_argument(
        "--ruff", action="store_true",
        help="Run `ruff check .` BEFORE pytest - a lint failure fails fast without paying the full suite's wall-clock first (mirrors ci.yml's python-lint job).",
    )
    for _subsystem_name in _SUBSYSTEM_TEST_FILES:
        test_parser.add_argument(
            f"--{_subsystem_name}",
            action="store_true",
            help=f"Run only the {_subsystem_name} subsystem's tests ({', '.join(_SUBSYSTEM_TEST_FILES[_subsystem_name][:2])}, ...)",
        )
    test_parser.set_defaults(func=cmd_test)

    backtest_parser = subparsers.add_parser("backtest", help="Run a Lean backtest (wraps lean backtest .)")
    backtest_parser.add_argument(
        "--image",
        default=None,
        help=f"Override the Lean engine Docker image (default: pinned {PINNED_LEAN_ENGINE_IMAGE}, "
        "never the mutable :latest tag - see PINNED_LEAN_ENGINE_IMAGE's comment in aq_cli.py)",
    )
    backtest_parser.add_argument("--no-publish", action="store_true", help="Leave the README, charts and evaluation reports alone (a research run)")
    backtest_parser.add_argument("--dry-run", action="store_true", help="Print the Lean command and where the config is frozen, and stop")
    backtest_parser.set_defaults(func=cmd_backtest)

    profile_parser = subparsers.add_parser(
        "profile",
        help="Profile the per-bar hot path (wraps scripts/profile_inference.py / scripts/profile_subsystems.py)",
    )
    # default=None (not 10_000/200) so cmd_profile() can tell "user didn't
    # pass --iterations" apart from "user explicitly passed the same
    # number" and let whichever script actually runs use ITS OWN default -
    # profile_inference.py's 10,000 (cheap ~5ms/call) and
    # profile_subsystems.py's 200 (build_market_topology() alone costs
    # ~500-600ms/call at this project's real universe size - 10,000 there
    # would take over an hour) are deliberately very different, and
    # hardcoding either one here would silently override the other.
    profile_parser.add_argument(
        "--iterations", type=int, default=None,
        help="Iterations to profile (default: 10000 for inference, 200 for --<subsystem> flags)",
    )
    profile_parser.add_argument("--sort", default="cumulative", help="pstats sort key (default: cumulative)")
    profile_parser.add_argument(
        "--batched", action="store_true",
        help="Use the batched expert-inference path (with its precomputed stack caches) instead of a per-expert loop",
    )
    profile_parser.add_argument(
        "--no-gc", action="store_true",
        help="Disable the GC around the profiled region, to isolate whether GC pauses drive tail latency (inference only)",
    )
    profile_parser.add_argument(
        "--bucket-report", action="store_true",
        help="Print a 10-bucket-by-iteration-index duration breakdown, to check for a warmup effect (inference only)",
    )
    profile_parser.add_argument(
        "--parallel", action="store_true",
        help="Run the ProcessPoolExecutor IPC-overhead benchmark against run_symbol_inference() (inference only)",
    )
    profile_parser.add_argument(
        "--pool-workers", type=int, default=None,
        help="Worker process count for --parallel (default: profile_inference.py's own default, 4)",
    )
    profile_parser.add_argument(
        "--symbols-per-bar", type=int, default=None,
        help="Symbols-per-bar grouping for --batched's sequence-batching comparison and --parallel's benchmark (default: profile_inference.py's own default, 74)",
    )
    for _profile_subsystem_name in _PROFILE_SUBSYSTEM_FLAGS:
        profile_parser.add_argument(
            f"--{_profile_subsystem_name}",
            action="store_true",
            help=f"Profile only the {_profile_subsystem_name} subsystem (scripts/profile_subsystems.py)",
        )
    profile_parser.set_defaults(func=cmd_profile)

    report_parser = subparsers.add_parser("report", help="Generate a Lean HTML report for a finished backtest")
    report_parser.add_argument("backtest_dir", nargs="?", default=None, help="Folder name under backtests/, e.g. 2026-07-04_13-06-51 (omit to list the newest runs)")
    report_parser.add_argument("result_id", nargs="?", default=None, help="Result JSON id, e.g. 1366365999 (default: the folder's only result)")
    report_parser.set_defaults(func=cmd_report)

    research_parser = subparsers.add_parser("research", help="Score any signal CSV (date,ticker,score) against the rank targets")
    research_parser.add_argument("--signal", required=True, help="CSV with date, ticker, score columns")
    research_parser.add_argument("--dataset", default=None, help="Dataset CSV (default: ml/datasets/full_dataset.csv)")
    research_parser.add_argument("--horizons", default="5,20", help="Comma list of rank-target horizons (default: 5,20)")
    research_parser.add_argument("--out", default=None, help="Report path (default: ml/evaluation/signal_report.json)")
    research_parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    research_parser.set_defaults(func=cmd_research)

    prove_parser = subparsers.add_parser("prove", help="Build the Lean 4 proofs in formal/ (needs elan + Mathlib cache)")
    prove_parser.add_argument("--module", default=None, help="Build one spec only, e.g. BookNeutrality (default: all)")
    prove_parser.add_argument("--regen-cases", action="store_true",
                              help="Also regenerate aether_quant/_formal_cases/ (the differential test inputs/outputs)")
    prove_parser.add_argument("--check-sorry", action="store_true",
                              help="Only scan formal/AetherFormal/*.lean for sorry/admit (no Lean needed)")
    prove_parser.add_argument("--list", action="store_true", help="List the specs and stop")
    prove_parser.add_argument("--json", action="store_true", help="With --list or --check-sorry: print JSON")
    prove_parser.set_defaults(func=cmd_prove)

    cycle_parser = subparsers.add_parser("cycle", help="The research cycle: rounds, generations, retraining, handover")
    cycle_subparsers = cycle_parser.add_subparsers(dest="cycle_command", required=True)
    cycle_research_parser = cycle_subparsers.add_parser("research", help="One stage of a pre-registered research round")
    cycle_research_parser.add_argument("stage", choices=["rules", "score", "placebo", "gate", "pbo", "freeze", "hold", "report"])
    cycle_research_parser.add_argument("--round", required=True, help="The round's rule file (written once, hash checked at every stage)")
    cycle_research_parser.add_argument("--draft", default=None, help="rules only: the JSON to write as the round's rule file")
    cycle_research_parser.add_argument("--only", nargs="*", default=None, help="score only: these trials")
    cycle_research_parser.add_argument("--draws", type=int, default=100, help="placebo only: draws per null (default: 100)")
    cycle_research_parser.add_argument("--force", action="store_true", help="Rescore a trial already scored")
    cycle_research_parser.add_argument("--trial", default=None, help="freeze / hold: the candidate")
    cycle_research_parser.add_argument("--digest", default=None, help="hold: the freeze's digest")
    cycle_status_parser = cycle_subparsers.add_parser("status", help="Generations, shares, decay, and what is due (writes ml/generations/status.json)")
    cycle_status_parser.add_argument("--ledger-file", default=None, help="Read this generations.jsonl instead of the forward-ledger branch")
    cycle_status_parser.add_argument("--json", action="store_true", help="Print the status as JSON (the default output is JSON too)")
    cycle_daily_parser = cycle_subparsers.add_parser("daily", help="Today's row for each generation, and the allocation (the scheduled Action's job)")
    cycle_daily_parser.add_argument("--ledger-file", default=None, help="The generations.jsonl to append to (default: ml/cycle/generations.jsonl)")
    cycle_daily_parser.add_argument("--dry-run", action="store_true", help="Compute on a temporary copy of the ledger")
    cycle_decide_parser = cycle_subparsers.add_parser("decide", help="A host's dated decision for a generation that can't decide on a bare runner")
    cycle_decide_parser.add_argument("--generation", required=True)
    cycle_decide_parser.add_argument("--weights", required=True, help="CSV of ticker,weight")
    cycle_decide_parser.add_argument("--ledger-file", required=True, help="forward/decisions.jsonl in a worktree of the branch")
    cycle_decide_parser.add_argument("--session", required=True)
    cycle_retrain_parser = cycle_subparsers.add_parser("retrain", help="Retrain on this machine or the training Codespace, resumable (RAM preflight; --smoke proves the plumbing anywhere)")
    cycle_retrain_parser.add_argument("--host", choices=["local", "codespace"], default=None, help="Required, except with --resume or --estimate")
    cycle_retrain_parser.add_argument("--procedure", default=None, help="A procedure in scripts/cycle_retrain.py: k06, k07, or stack (the model stack: multitask, sequence, gating and the walk-forward)")
    cycle_retrain_parser.add_argument("--smoke", action="store_true", help="Every stage on a tiny synthetic panel")
    cycle_retrain_parser.add_argument("--dry-run", action="store_true", help="Print the stages and the preflight, and stop")
    cycle_retrain_parser.add_argument("--if-due", action="store_true", help="Do nothing unless `aq cycle status` says a retrain is due")
    cycle_retrain_parser.add_argument("--memory-profile", choices=["standard", "low", "high"], default="standard",
                                      help="low: train the stack on a 4 GB machine (lazy sequence windows, chunked float32 reads, per-epoch checkpoints); slower. high: a workstation (resident data, dataset cache)")
    cycle_retrain_parser.add_argument("--min-ram-gb", type=float, default=None, help="Override the profile's minimum RAM (standard 14, low 3.5, high 16)")
    cycle_retrain_parser.add_argument("--score-end", default=None, help="A stack run: the last date of the walk-forward scores")
    cycle_retrain_parser.add_argument("--estimate", action="store_true", help="Print each memory profile's estimated peak for the active dataset, and stop")
    cycle_retrain_parser.add_argument("--resume", nargs="?", const="latest", default=None, metavar="RUN_ID",
                                      help="Continue a stopped retrain with its own settings (the newest unfinished one, or RUN_ID): finished stages are skipped, the walk-forward and the sequence trainer continue where they stopped")
    cycle_retrain_parser.add_argument("--list-runs", action="store_true", help="List the retrain and `aq train` runs with their finished stages, and stop")
    cycle_retrain_parser.add_argument("--queue", default=None, metavar="NAME", help="Append this retrain to queue NAME instead of running it now (aq queue run NAME --detach)")
    cycle_retrain_parser.add_argument("--run-id", default=None, help="Name the run (its folder is ml/cycle/retrain_<RUN_ID>); a new id by default")
    cycle_retrain_parser.add_argument("--config-overlay", default=None, metavar="PATH",
                                      help="A stack run: a JSON merge patch on config.json; every trainer and the walk-forward train the merged config")
    cycle_retrain_parser.add_argument("--verify", default=None, metavar="RUN_ID",
                                      help="List the walk-forward windows of a stack run with a failed or missing trainer, and stop (exit 1 if any)")
    cycle_retrain_parser.add_argument("--jobs", type=int, default=None, metavar="N",
                                      help="A stack run: train up to N walk-forward windows at once (needs RAM for N jobs; --estimate prints the total)")
    compute_lib.add_compute_arguments(cycle_retrain_parser)
    cycle_retrain_parser.add_argument("--ledger-file", default=None, help=argparse.SUPPRESS)
    cycle_promote_parser = cycle_subparsers.add_parser("promote", help="Change a generation's stage, by rule R-ADMIT1 (never touches broker settings)")
    cycle_promote_parser.add_argument("--generation", required=True)
    cycle_promote_parser.add_argument("--to", required=True, choices=["shadow", "ramping", "active", "fading", "winding_down", "retired", "rejected"])
    cycle_promote_parser.add_argument("--ledger-file", default=None, help="Read this generations.jsonl instead of the forward-ledger branch")
    cycle_schedule_parser = cycle_subparsers.add_parser("schedule", help="Show or install a weekly retrain-if-due job on a machine with the RAM")
    cycle_schedule_parser.add_argument("schedule_command", choices=["show", "install"])
    cycle_schedule_parser.add_argument("--platform", choices=["windows", "linux"], default=None)
    cycle_schedule_parser.add_argument("--host", choices=["local", "codespace"], default="local")
    cycle_schedule_parser.add_argument("--dry-run", action="store_true", help="install: print the job and register nothing")
    cycle_parser.set_defaults(func=cmd_cycle)

    api_parser = subparsers.add_parser("api", help="Start the FastAPI monitoring server (default 127.0.0.1:8001), or check one is answering")
    api_parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    api_parser.add_argument("--port", type=int, default=8001, help="Port (default 8001)")
    api_parser.add_argument("--no-reload", dest="reload", action="store_false", help="Do not restart on code changes")
    api_parser.add_argument("--check", action="store_true", help="GET /health on a running server (exit 1 if it does not answer)")
    api_parser.set_defaults(func=cmd_api)

    webui_parser = subparsers.add_parser("webui", help="Start the webui dev server (npm run dev), or the dashboard image with --docker")
    webui_parser.add_argument("--docker", action="store_true", help="Run the dashboard image (demo data unless --data) instead of the dev server")
    webui_parser.add_argument("--build", action="store_true", help="With --docker: build the image from this checkout first")
    webui_parser.add_argument("--image", default=DASHBOARD_IMAGE, help="With --docker: the image to run")
    webui_parser.add_argument("--port", type=int, default=8080, help="The port (default 8080), for the dev server and --docker")
    webui_parser.add_argument("--open", action="store_true", help="Open the browser on it")
    webui_parser.add_argument("--data", default=None, metavar="DIR", help="With --docker: serve this tree (visualization/, ml/) instead of the demo")
    webui_parser.set_defaults(func=cmd_webui)

    docker_parser = subparsers.add_parser("docker", help="Docker Compose shortcuts")
    docker_subparsers = docker_parser.add_subparsers(dest="docker_command", required=True)

    docker_up_parser = docker_subparsers.add_parser("up", help="Start infra services")
    docker_up_group = docker_up_parser.add_mutually_exclusive_group()
    docker_up_group.add_argument("--lean", action="store_true", help="Start via the lean Compose profile")
    docker_up_group.add_argument("--all", action="store_true", help="Start the full stack, including all workers")
    docker_up_parser.add_argument("--dry-run", action="store_true", help="Print the docker command")
    docker_up_parser.set_defaults(func=cmd_docker_up)

    docker_build_parser = docker_subparsers.add_parser(
        "build", help="Rebuild the consolidated aether-quant-engine image (app + every worker)"
    )
    docker_build_parser.add_argument("--no-cache", action="store_true", help="Build every layer again")
    docker_build_parser.add_argument("--dry-run", action="store_true", help="Print the docker command")
    docker_build_parser.set_defaults(func=cmd_docker_build)
    docker_down_parser = docker_subparsers.add_parser("down", help="Stop and remove the Compose services")
    docker_down_parser.add_argument("--dry-run", action="store_true", help="Print the docker command")
    docker_down_parser.set_defaults(func=cmd_docker_down)
    docker_ps_parser = docker_subparsers.add_parser("ps", help="The Compose services and their state")
    docker_ps_parser.add_argument("--dry-run", action="store_true", help="Print the docker command")
    docker_ps_parser.set_defaults(func=cmd_docker_ps)
    docker_logs_parser = docker_subparsers.add_parser("logs", help="A service's recent logs (all services without one)")
    docker_logs_parser.add_argument("service", nargs="?", default=None)
    docker_logs_parser.add_argument("--tail", type=int, default=100, help="Lines per service (default 100)")
    docker_logs_parser.add_argument("--follow", action="store_true", help="Keep printing new lines")
    docker_logs_parser.add_argument("--dry-run", action="store_true", help="Print the docker command")
    docker_logs_parser.set_defaults(func=cmd_docker_logs)

    config_parser = subparsers.add_parser("config", help="Show or edit config.json")
    config_parser.set_defaults(func=cmd_config)
    config_subparsers = config_parser.add_subparsers(dest="config_command")

    _json_config_parsers(config_subparsers, "config.json")

    config_preset_parser = config_subparsers.add_parser(
        "preset", help="List/show/apply a named config preset (phase_v2.presets)"
    )
    config_preset_group = config_preset_parser.add_mutually_exclusive_group()
    config_preset_group.add_argument("--list", dest="preset_list", action="store_true", help="List available presets")
    config_preset_group.add_argument("--show", dest="preset_show", metavar="NAME", help="Print one preset's overrides")
    config_preset_group.add_argument(
        "--apply", dest="preset_apply", metavar="NAME", help="Apply one preset's overrides to config.json"
    )
    config_preset_parser.add_argument(
        "--dry-run", dest="preset_dry_run", action="store_true", help="With --apply: print old -> new, write nothing"
    )

    lean_parser = subparsers.add_parser("lean", help="Show or edit lean.json (same shape as `aq config`)")
    lean_parser.set_defaults(func=cmd_lean)
    lean_subparsers = lean_parser.add_subparsers(dest="lean_command")

    _json_config_parsers(lean_subparsers, "lean.json")

    retrain_parser = subparsers.add_parser(
        "retrain", help="Low-level orchestrator stage (python -m retraining.orchestrator STAGE); for a whole retrain use `aq cycle retrain`"
    )
    retrain_parser.add_argument("--dry-run", action="store_true", help="Print the orchestrator command")
    retrain_parser.add_argument(
        "stage",
        choices=[
            "plan",
            "train",
            "train_topology",
            "train_gating",
            "train_multitask",
            "train_sequence",
            "train_strategy_selector",
            "validate",
            "backtest",
            "commit",
            "promote",
            "rollback",
            "status",
            "auto-rollback",
        ],
    )
    retrain_parser.add_argument("retrain_args", nargs=argparse.REMAINDER, help="Passed through verbatim, e.g. --version-id <uuid>")
    retrain_parser.set_defaults(func=cmd_retrain)

    backfill_parser = subparsers.add_parser(
        "backfill",
        help=(
            "Whole-universe bulk backfills (python -m data_pipeline.<target>_backfill); each is a dry run unless given --apply. "
            "For one ad-hoc ticker, use aq fetch."
        ),
    )
    backfill_parser.add_argument("target", choices=sorted(_BACKFILL_MODULE_BY_TARGET))
    backfill_parser.add_argument(
        "backfill_args",
        nargs=argparse.REMAINDER,
        help="Passed through verbatim, e.g. --apply --tickers AAPL MSFT (dividends/yfinance), or --series DGS10 (fred)",
    )
    backfill_parser.set_defaults(func=cmd_backfill)

    paper_readiness_parser = subparsers.add_parser(
        "paper-readiness", help="Is the system ready to run on paper (Postgres trading history, broker config)? live-readiness is the later paper-to-live scorecard"
    )
    paper_readiness_parser.add_argument("--json", action="store_true", help="Print the checks as JSON")
    paper_readiness_parser.set_defaults(func=cmd_paper_readiness)

    clean_parser = subparsers.add_parser(
        "clean", help="List (dry run by default) and delete regenerable ml/ artifacts: old candidate versions, "
        "older backups, walk-forward window datasets",
    )
    clean_parser.add_argument("target", choices=["ml", "coverage", "caches", "build"], help="ml: old versions and backups; coverage: coverage-report/; caches: __pycache__ and tool caches; build: build/ and dist/")
    clean_parser.add_argument("--yes", action="store_true", help="With --apply: confirm without a prompt")
    clean_parser.add_argument("--keep-versions", type=int, default=5, help="newest N ml/versions directories to keep (default 5)")
    clean_parser.add_argument("--keep-backups", type=int, default=1, help="newest N ml/_backup_* directories to keep (default 1)")
    clean_parser.add_argument(
        "--strip-walk-forward-datasets", action="store_true",
        help="also list the regenerable window_*/full_dataset.csv etc. inside kept walk-forward runs",
    )
    clean_parser.add_argument("--apply", action="store_true", help="delete the listed items (default: dry run)")
    clean_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    clean_parser.set_defaults(func=cmd_clean)

    trade_lock_parser = subparsers.add_parser(
        "trade-lock", help="Manually override the sticky total-drawdown trade lock"
    )
    trade_lock_group = trade_lock_parser.add_mutually_exclusive_group(required=True)
    trade_lock_group.add_argument("--on", action="store_true", help="Force trading paused")
    trade_lock_group.add_argument("--off", action="store_true", help="Force trading resumed")
    trade_lock_group.add_argument("--auto", action="store_true", help="Return to fully automatic behavior")
    trade_lock_group.add_argument("--status", dest="status", action="store_true", help="Print the current override state")
    trade_lock_parser.add_argument("--account", default=None, help="A named account's override (state/accounts/<id>/overrides.json) instead of config.json")
    trade_lock_parser.add_argument("--yes", action="store_true", help="Confirm loosening the lock without a prompt")
    trade_lock_parser.add_argument("--dry-run", action="store_true", help="Print old -> new and change nothing")
    trade_lock_parser.add_argument("--json", action="store_true", help="With --status: print JSON")
    trade_lock_parser.set_defaults(func=cmd_trade_lock)

    kill_switch_parser = subparsers.add_parser(
        "kill-switch", help="Manually override / inspect the automated production kill switch"
    )
    kill_switch_group = kill_switch_parser.add_mutually_exclusive_group(required=True)
    kill_switch_group.add_argument("--arm", action="store_true", help="Force kill-switch evaluation on")
    kill_switch_group.add_argument("--disarm", action="store_true", help="Force kill-switch evaluation off")
    kill_switch_group.add_argument("--auto", action="store_true", help="Defer to phase_v2.risk.kill_switch.enabled")
    kill_switch_group.add_argument("--status", dest="status", action="store_true", help="Print the current override state")
    kill_switch_group.add_argument("--history", action="store_true", help="List recorded kill-switch trips from the audit log")
    kill_switch_parser.add_argument("--limit", type=int, default=50, help="Max --history rows (default 50)")
    kill_switch_parser.add_argument("--account", default=None, help="A named account's override (state/accounts/<id>/overrides.json) instead of config.json")
    kill_switch_parser.add_argument("--yes", action="store_true", help="Confirm disarming without a prompt")
    kill_switch_parser.add_argument("--dry-run", action="store_true", help="Print old -> new and change nothing")
    kill_switch_parser.add_argument("--json", action="store_true", help="With --status: print JSON")
    kill_switch_parser.set_defaults(func=cmd_kill_switch)

    fetch_parser = subparsers.add_parser(
        "fetch",
        help=(
            "Ad-hoc fetch of historical OHLCV from Yahoo Finance for a ticker not yet in config.json. "
            "For a whole-universe bulk refresh instead (dividends/FRED series/Yahoo gaps), see `aq backfill`."
        ),
    )
    fetch_parser.add_argument(
        "asset_class", choices=list(_FETCH_ASSET_CLASSES), help="Asset class (picks the Lean data_path/market convention)"
    )
    fetch_parser.add_argument("--ticker", required=True, help="Internal ticker, e.g. AAPL or BTCUSD")
    fetch_parser.add_argument("--start", required=True, type=_iso_date, help="Start date, ISO 8601 YYYY-MM-DD")
    fetch_parser.add_argument("--end", required=True, type=_iso_date, help="End date, ISO 8601 YYYY-MM-DD")
    fetch_parser.add_argument(
        "--apply", action="store_true", help="Actually write the zip file and update config.json (default: dry run, report only)"
    )
    fetch_parser.add_argument(
        "--expiry", default=None, help="Contract expiry, YYYY-MM-DD (required for asset_class futures/options; requires IB, see 'aq ib status')"
    )
    fetch_parser.add_argument("--strike", type=float, default=None, help="Strike price (required for asset_class options)")
    fetch_parser.add_argument("--right", choices=["call", "put"], default=None, help="Option right (required for asset_class options)")
    fetch_parser.add_argument(
        "--contract-month", default=None,
        help="Futures only: YYYYMM - fetch a specific dated contract instead of the continuous front-month "
        "(e.g. for building real historical term structure with a second, later --contract-month fetch under "
        "the same --family-ticker)",
    )
    fetch_parser.add_argument(
        "--family-ticker", default=None,
        help="Groups multiple fetched contracts under one root for offline training's derivatives-macro features "
        "(train.py::build_derivatives_macro_features_by_date()) - e.g. two futures/options fetches sharing "
        "--family-ticker ES. Defaults to --ticker itself (a single, ungrouped contract).",
    )
    fetch_parser.add_argument("--json", action="store_true", help="Print the fetch report as JSON")
    fetch_parser.set_defaults(func=cmd_fetch)

    ib_parser = subparsers.add_parser("ib", help="Check Interactive Brokers configuration/connectivity")
    ib_subparsers = ib_parser.add_subparsers(dest="ib_command", required=True)
    ib_status_parser = ib_subparsers.add_parser("status", help="Report disabled / credentials-missing / reachable")
    ib_status_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    ib_parser.set_defaults(func=cmd_ib)

    assets_parser = subparsers.add_parser("assets", help="Report multi-asset-class (futures/options/FRED) readiness")
    assets_subparsers = assets_parser.add_subparsers(dest="assets_command", required=True)
    assets_status_parser = assets_subparsers.add_parser("status", help="Report IB/futures/options/FRED readiness at a glance")
    assets_status_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    assets_parser.set_defaults(func=cmd_assets)

    evaluate_parser = subparsers.add_parser(
        "evaluate",
        help="Offline, cost-aware evaluation of the cross-sectional rank book - net Sharpe/turnover/"
        "capacity/cost-stress from the active model + dataset, without a Lean backtest",
    )
    evaluate_parser.add_argument("--rank-book", action="store_true", help="Simulate the rank book net of costs")
    evaluate_parser.add_argument("--account", default=None, help="Evaluate with one account's tightened limits (accounts.json), as its deployment runs")
    evaluate_parser.add_argument("--capacity", action="store_true", help="Breadth (top_n sweep) + capacity estimate")
    evaluate_parser.add_argument("--stress", action="store_true", help="Re-run at 1x/2x/3x the configured cost")
    evaluate_parser.add_argument(
        "--calibrate-edge", action="store_true",
        help="Print an edge_bps_per_rank_unit calibrated from this split's realized rank-vs-return relationship",
    )
    evaluate_parser.add_argument("--all", action="store_true", help="Run --rank-book, --capacity, --stress, --calibrate-edge, --benchmarks, --monte-carlo and --classification together")
    evaluate_parser.add_argument(
        "--walk-forward-summary", action="store_true",
        help="Print an already-written ml/versions/walk-forward-*/walk_forward_summary.json - "
        "never runs training itself; run `aq train --walk-forward` first.",
    )
    evaluate_parser.add_argument(
        "--run-id", default=None,
        help="Specific walk-forward run-id to read with --walk-forward-summary (default: the most recent run).",
    )
    evaluate_parser.add_argument(
        "--ablation", action="store_true",
        help="Run the adaptive-machinery ablation harness - runtime-only mechanisms "
        "(gating, topology sizing, the net-edge gate, ...) honestly report not_offline_measurable "
        "rather than a fabricated number. Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--variants", default=None,
        help="Comma-separated ablation variant names to run with --ablation (default: "
        "phase_v2.evaluation.ablation.variants from config.json).",
    )
    evaluate_parser.add_argument(
        "--calibrate-book-spread", action="store_true",
        help="Print a min_rank_confidence_spread calibrated from this split's actual raw-score dispersion "
        "(the same resolved rank-signal blend and book top_n/bottom_n main.py uses live). Not included in "
        "--all - loads both models' predictions, a heavier run like --ablation.",
    )
    evaluate_parser.add_argument(
        "--book-spread-percentile", type=float, default=0.10,
        help="Percentile (0-1) of the per-date confidence-spread distribution to use as the calibrated "
        "floor with --calibrate-book-spread (default: 0.10).",
    )
    evaluate_parser.add_argument(
        "--calibrate-confidence-threshold", action="store_true",
        help="Print a min_confidence_to_trade (and, when book-selection data is available, a separate "
        "min_confidence_to_trade_book_selected) calibrated from this split's real confidence-vs-forward-"
        "return relationship, mirroring --calibrate-book-spread's discipline. Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--confidence-threshold-percentile", type=float, default=0.10,
        help="Percentile (0-1) of the paying-trade confidence distribution to use as the calibrated floor "
        "with --calibrate-confidence-threshold (default: 0.10).",
    )
    evaluate_parser.add_argument(
        "--calibrate-rolling-ic-floor", action="store_true",
        help="Print a phase_v2.rolling_ic_gate.min_rolling_mean_ic "
        "calibrated from this split's real walk-forward rolling trailing-IC distribution (portfolio/"
        "rolling_ic_gate.py's own aggregation, no-lookahead - see evaluation/rolling_ic_gate_calibration.py's "
        "docstring), mirroring --calibrate-book-spread's discipline. Not included in --all - loads both "
        "models' predictions, a heavier run like --ablation.",
    )
    evaluate_parser.add_argument(
        "--rolling-ic-floor-percentile", type=float, default=0.10,
        help="Percentile (0-1) of the rolling-IC distribution to use as the calibrated floor with "
        "--calibrate-rolling-ic-floor (default: 0.10).",
    )
    evaluate_parser.add_argument(
        "--reconcile-features", action="store_true",
        help="Diff ONE symbol's logged live "
        "feature values (book_history.jsonl's optional 'feature_snapshot' key, written when "
        "phase_v2.diagnostics.book_history.include_feature_snapshot is on and the symbol is in "
        "feature_snapshot_symbols) against full_dataset.csv's same (ticker, date) row - per-feature "
        "deltas, worst offenders first. Requires --symbol. Not included in --all - investigation-only.",
    )
    evaluate_parser.add_argument(
        "--symbol", default=None,
        help="Ticker to reconcile with --reconcile-features (e.g. --symbol XOM). Matched "
        "case-insensitively against each record's feature_snapshot keys.",
    )
    evaluate_parser.add_argument(
        "--reconcile-book-history", action="store_true",
        help="Compare a real Lean backtest's logged book selections "
        "(phase_v2.diagnostics.book_history) against a fresh offline re-derivation of the same raw "
        "scores on those same dates - true ground truth for diagnosing offline-vs-live divergence. "
        "Not included in --all - loads both models' predictions like --calibrate-book-spread.",
    )
    evaluate_parser.add_argument(
        "--book-history-path", default=None,
        help="Path to the book_history.jsonl log to reconcile with --reconcile-book-history "
        "(default: phase_v2.diagnostics.book_history.output_path from config.json).",
    )
    evaluate_parser.add_argument(
        "--replay-hysteresis", action="store_true",
        help="With --reconcile-book-history, replay offline's own hysteresis-aware selection "
        "walk-forward across the log's dates (carrying held allocations forward, same as main.py's live "
        "book) instead of reconciling each date independently - tells a real divergence apart from the "
        "live book correctly holding an incumbent a from-scratch reselection wouldn't naturally pick.",
    )
    reconcile_run_group = evaluate_parser.add_mutually_exclusive_group()
    reconcile_run_group.add_argument(
        "--reconcile-run-index", type=int, default=None,
        help="With --reconcile-book-history, reconcile only the run at this 0-indexed position "
        "within the log's own run-segmented history (negative indices count from the end, -1 == most "
        "recent - the default). book_history.jsonl is a cumulative, never-rotated log - every historical "
        "real backtest's records are appended forever - so reconciling without this flag defaults to the "
        "LATEST run only, never a silent cross-run merge.",
    )
    reconcile_run_group.add_argument(
        "--reconcile-all-runs", action="store_true",
        help="With --reconcile-book-history, reconcile EVERY run segment independently (each its "
        "own held-allocations/summary, never merged across a run boundary) instead of just the most "
        "recent - for investigating an older run's own numbers, not for combining them into one figure.",
    )
    evaluate_parser.add_argument(
        "--replay-kill-switch", action="store_true",
        help="Day-by-day OFFLINE replay of the kill-switch + sticky trade-lock state machine "
        "(evaluation/kill_switch_replay.py) against the rank book's own simulated return series - an "
        "explicitly approximate estimate of how much of the run would have been locked out, without "
        "needing a real Lean backtest. Not included in --all - investigation-only (an approximation: no intraday fills).",
    )
    evaluate_parser.add_argument(
        "--replay-rolling-ic-gate", action="store_true",
        help="Day-by-day, no-lookahead OFFLINE replay of "
        "portfolio/rolling_ic_gate.py's engagement decision (evaluation/rolling_ic_gate_replay.py) at "
        "phase_v2.net_performance's rebalance cadence, with a per-era breakdown against the three known "
        "bad eras this round's research found - the critical pre-main.py checkpoint before flipping "
        "phase_v2.rolling_ic_gate.enabled live. Not included in --all - investigation-only.",
    )
    evaluate_parser.add_argument(
        "--simulate-limit-fills", action="store_true",
        help="Offline counterfactual (evaluation/limit_fill_simulator.py) estimating how often a "
        "real limit order would fill vs. time out, using the existing dataset's own high/low bars and "
        "phase_v2.limit_orders' pricing/timeout config - without needing a real Lean backtest. Not "
        "included in --all - investigation-only (an estimate from daily high/low bars).",
    )
    evaluate_parser.add_argument(
        "--limit-fill-offset-sweep", default=None,
        help="Comma-separated offset_multiplier values to sweep with --simulate-limit-fills (default: a "
        "single run at the configured phase_v2.limit_orders.offset_multiplier).",
    )
    evaluate_parser.add_argument(
        "--monte-carlo", action="store_true",
        help="Monte Carlo simulation testing layer (evaluation/monte_carlo.py) - stationary-block "
        "bootstraps the base rank-book run's daily net returns into --mc-runs alternative equity histories, "
        "writing ml/evaluation/monte_carlo.json + monte_carlo_curves.npz and refreshing the README's Monte "
        "Carlo section (curves chart + red average line + foldable deep stats). Requires/implies the base "
        "--rank-book simulation. Included in --all.",
    )
    evaluate_parser.add_argument("--mc-runs", type=int, default=1000,
                                 help="Number of Monte Carlo resampled equity runs (default: 1000).")
    evaluate_parser.add_argument("--mc-block-size", type=int, default=20,
                                 help="Stationary block bootstrap block length in days (default: 20).")
    evaluate_parser.add_argument("--mc-seed", type=int, default=42,
                                 help="RNG seed - pinned by default so the README stays stable unless results change.")
    evaluate_parser.add_argument("--mc-method", choices=["block", "iid"], default="block",
                                 help="Resampling method (default: block = stationary block bootstrap).")
    evaluate_parser.add_argument(
        "--benchmarks", action="store_true",
        help="Benchmark comparison (evaluation/benchmark_comparison.py + "
        "evaluation/public_benchmarks.py) - runs the momentum/mean-reversion/random-entry strategy "
        "baselines AND the SP500 buy-and-hold + daily-rebalanced 60/40 SPY-TLT public baselines over "
        "the SAME dataset window/split as the rank book, writing ml/evaluation/benchmark_comparison.json "
        "and refreshing the README's Benchmark Comparison section. Included in --all.",
    )
    evaluate_parser.add_argument(
        "--hysteresis-survives-veto", action="store_true",
        help="With --reconcile-book-history --replay-hysteresis, keep offline's hysteresis anchor across a "
        "date live VETOED. Default resets it, which replays logs from the older live code (where a veto wiped live's "
        "memory); pass this flag for a newer run's log (the last formed book survives a veto).",
    )
    evaluate_parser.add_argument(
        "--as-live", action="store_true",
        help="Also run the rank book AS-LIVE (evaluation/live_parity.py) - the blended rank head, "
        "percentile hysteresis, the live confidence-spread and rolling-IC gates, hold-on-veto, confidence-weighted "
        "sizing, one-day-stale forex/crypto features, a one-bar entry lag and the max-holding age exit - and report "
        "it next to the idealized run (ml/evaluation/rank_book_simulation_as_live.json), with and without the "
        "Almgren impact model. Opt-in, not included in --all.",
    )
    evaluate_parser.add_argument(
        "--audit-backtest", action="store_true",
        help="Order-level audit of one finished Lean backtest folder (exposure per asset class, book-member "
        "vs non-member entries, overlapping limit orders, holding periods, fees, Sharpe with and without a "
        "risk-free rate, gate vetoes, engine-log teardown) -> ml/evaluation/backtest_audit.json. Needs no dataset "
        "or model. Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--backtest-dir", default=None,
        help="With --audit-backtest or --audit-fills, the backtests/<timestamp> folder to audit (default: the newest).",
    )
    evaluate_parser.add_argument(
        "--period", action="append", default=None, metavar="START..END",
        help="With --audit-backtest, also summarise this sub-period (ISO dates, repeatable): return, drawdown, Sharpe, "
        "closed trades and realized P&L per class - BT2 spans the backtest split and the holdout and is judged on each.",
    )
    evaluate_parser.add_argument(
        "--attribute-lean", action="store_true",
        help="One finished Lean run's daily P&L rebuilt per ticker from its order events and the data zips' closes, "
        "split into main book / legacy signal / bond and forex sleeves / crypto core and graduates, fees per route, and "
        "reconciled with Lean's equity curve (--backtest-dir, --period, --book-history-file) -> "
        "ml/evaluation/lean_attribution.json. Needs no dataset or model.",
    )
    evaluate_parser.add_argument(
        "--lean-monte-carlo", action="store_true",
        help="Block-bootstrap a finished Lean run's own daily equity returns (--backtest-dir, --mc-runs, "
        "--mc-block-size, --mc-seed) -> ml/evaluation/monte_carlo_lean.json; the README Monte Carlo block shows it next to "
        "the offline book. Needs no dataset or model.",
    )
    evaluate_parser.add_argument(
        "--lean-stats", action="store_true",
        help="A finished Lean run's printed Sharpe / Sortino / PSR next to an exact replica of Lean's formulas on the "
        "shipped and the older risk-free file, at 252 and 365 days a year (--backtest-dir, --interest-rate-file, "
        "--trading-days) -> ml/evaluation/lean_stats_<run>.json. Needs no dataset or model.",
    )
    evaluate_parser.add_argument(
        "--forward-ledger", action="store_true",
        help="Verify the forward ledger's hash chain and judge each frozen candidate (sessions, Sharpe, alpha t, what this many "
        "sessions can show), read from the branch the scheduled Action writes (--ledger-branch) or a file (--ledger-file). Exit 1 on a broken chain.",
    )
    evaluate_parser.add_argument("--ledger-branch", default=None, help="the forward ledger's branch (default forward-ledger)")
    evaluate_parser.add_argument("--ledger-file", default=None, help="read the forward ledger from this file instead of its branch")
    evaluate_parser.add_argument(
        "--data-dir", default=None,
        help="The Lean run's data root for --alpha-proof (data_wide, data_crypto_wide; default data): closes read from any other root come back empty.",
    )
    evaluate_parser.add_argument(
        "--alpha-proof", action="store_true",
        help="Proof of alpha for one finished Lean run (--backtest-dir, default the README pin or the newest run): "
        "the strategy without its T-bill sweep, per period (full / backtest / holdout / the fresh weeks after 2026-10-16) - "
        "Sharpe with a bootstrap 95%% interval, alpha against SPY / AGG / BTC with a Newey-West t, PSR and the deflated "
        "Sharpe over the trial registry - and the descriptive R-ALPHA1 verdict -> ml/evaluation/alpha_proof.json.",
    )
    evaluate_parser.add_argument(
        "--backtest-stats", action="store_true",
        help="The README's Backtest Statistics for one finished Lean run (--backtest-dir, default the README pin or "
        "the newest run): general characteristics, performance, runs and drawdowns, implementation shortfall, efficiency "
        "(PSR, deflated Sharpe), classification scores and per-class attribution, for the portfolio and the strategy without "
        "its T-bill sweep -> ml/evaluation/backtest_statistics.json. Needs no dataset or model.",
    )
    evaluate_parser.add_argument(
        "--lean-report", action="store_true",
        help="Every run-folder tool for one finished Lean run in order (--lean-stats, --lean-monte-carlo, "
        "--audit-backtest with the config's backtest and holdout periods, --attribute-lean, --audit-fills, --backtest-stats), "
        "then the README. With --backtest-dir it also pins the README to that run. `aq backtest` runs it automatically.",
    )
    evaluate_parser.add_argument(
        "--classification", action="store_true",
        help="Accuracy / precision / recall / F1 / negative log-loss of the --model's direction_20d head on --split "
        "-> ml/evaluation/classification_scores_<model>.json (the Backtest Statistics' offline rows). Included in --all.",
    )
    evaluate_parser.add_argument(
        "--classification-parity", action="store_true",
        help="A Lean run's logged book-call probabilities (diagnostics.book_history.include_probabilities) "
        "against the same direction_20d head scored offline on the same rows, to a pre-registered tolerance "
        "(--backtest-dir, --dataset) -> ml/evaluation/classification_parity.json. Needs the dataset and the model.",
    )
    evaluate_parser.add_argument(
        "--paper-check", action="store_true",
        help="The paper-period checklist (veto rate, exposure, fills, slippage, fees, strategy vs sweep P&L, "
        "turnover) of --backtest-dir (a paper or Lean run folder, optionally --start/--end) against the bands of the "
        "contiguous 6-rebalance windows of --reference-dir (default: the README pin) -> ml/evaluation/paper_check.json.",
    )
    evaluate_parser.add_argument("--reference-dir", default=None, help="With --paper-check, the reference Lean run (default: the README pin).")
    evaluate_parser.add_argument("--start", default=None, help="With --paper-check, first date (YYYY-MM-DD) of the window to check.")
    evaluate_parser.add_argument("--end", default=None, help="With --paper-check, last date (YYYY-MM-DD) of the window to check.")
    evaluate_parser.add_argument(
        "--interest-rate-file", default=None,
        help="With --lean-stats, price the run on this risk-free file only (Lean's interest-rate.csv format).",
    )
    evaluate_parser.add_argument(
        "--trading-days", type=int, default=None,
        help="With --lean-stats, annualise with this many days a year only (default: both 252 and 365).",
    )
    evaluate_parser.add_argument(
        "--book-history-file", default=None,
        help="With --attribute-lean, the run's per-run book history (default: the visualization/book_history/*.jsonl "
        "that started closest to the run folder's timestamp).",
    )
    evaluate_parser.add_argument(
        "--audit-fills", action="store_true",
        help="Every fill of one finished Lean backtest against the dataset's open and the Lean zip's own open, per "
        "asset class and order type, plus the dataset-vs-zip gap on the traded dates -> ml/evaluation/fill_price_audit.json. "
        "Needs no model. Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--book-run-index", type=int, default=-1,
        help="With --audit-backtest: which run of the cumulative book_history.jsonl belongs to --backtest-dir "
        "(-1 = the latest run, -2 = the one before it, ...). Older runs audited at the default pair the wrong book.",
    )
    evaluate_parser.add_argument(
        "--max-open-sessions", type=int, default=None,
        help="With --audit-backtest, flag limit orders open longer than this many weekday sessions "
        "(default: phase_v2.limit_orders.unfilled_timeout_bars + 1; the timeout is counted in equity bars, so calendar "
        "days over a weekend made correct cancellations look stale).",
    )
    evaluate_parser.add_argument(
        "--factor-exposure", action="store_true",
        help="Regress the rank book's daily net returns on SPY and a momentum factor (R2, loadings, "
        "alpha Sharpe) -> ml/evaluation/factor_exposure.json. Opt-in, not included in --all.",
    )
    evaluate_parser.add_argument(
        "--calibrate-volatility-threshold", action="store_true",
        help="Per-asset-class percentile of realized annualized volatility, with a suggested "
        "phase_v2.topology.elevated_volatility_threshold (crypto sits structurally above the global 0.45 cutoff). "
        "Opt-in, not included in --all.",
    )
    evaluate_parser.add_argument(
        "--volatility-threshold-percentile", type=float, default=0.80,
        help="With --calibrate-volatility-threshold, the percentile used as the cutoff (default: 0.80).",
    )
    evaluate_parser.add_argument(
        "--ic-by-class", action="store_true",
        help="Within- vs between-asset-class rank IC of the live blended score on --split "
        "(-> ml/evaluation/class_ic_audit.json). Needs the model and dataset. Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--audit-gates", action="store_true",
        help="The rolling-IC gate's own reading vs the fully resolved IC on every date of --split, false-veto "
        "share and lag (-> ml/evaluation/gate_audit.json). Not included in --all.",
    )
    evaluate_parser.add_argument(
        "--audit-data", action="store_true",
        help="Audit every universe zip (coverage, gaps, suspicious moves, OHLC sanity, quote coverage, factor "
        "files) and write a size+SHA-256 manifest of the data root (-> ml/evaluation/data_audit.json). No model.",
    )
    evaluate_parser.add_argument(
        "--data-root", default=None, help="With --audit-data, the Lean data root to audit (default: data).",
    )
    evaluate_parser.add_argument(
        "--audit-heads", action="store_true",
        help="Every model head and submodel against its own promotion gate, marking what the live path reads "
        "(-> ml/evaluation/head_audit.json). Reads only ml/*_training_metrics.json.",
    )
    evaluate_parser.add_argument(
        "--audit-leakage", action="store_true",
        help="Label/feature leakage audit - tail NaN, label shuffle, single-feature IC, asset-identity prior "
        "(-> ml/evaluation/leakage_audit.json).",
    )
    evaluate_parser.add_argument(
        "--overfit-report", action="store_true",
        help="Train / validation / backtest rank IC per head and the gap (-> ml/evaluation/overfit_report.json).",
    )
    evaluate_parser.add_argument(
        "--pbo", action="store_true",
        help="Probability of backtest overfitting (CSCV) over a trials' daily-returns table (-> ml/evaluation/pbo.json).",
    )
    evaluate_parser.add_argument(
        "--trial-returns", default=None,
        help="With --pbo, a parquet/csv of daily returns, one column per trial (default: ml/evaluation/v643/trial_returns.parquet).",
    )
    evaluate_parser.add_argument(
        "--factor-spanning", action="store_true",
        help="Regress a signal's long/short return on five factor baselines; needs --signal "
        "(-> ml/evaluation/factor_spanning.json).",
    )
    evaluate_parser.add_argument(
        "--signal", default=None, help="With --factor-spanning, a CSV of date,ticker,score.",
    )
    evaluate_parser.add_argument(
        "--calibrate-sim-lean", action="store_true",
        help="Decompose the offline-vs-Lean gap of a scripts/lean_calibration.py report rung by rung; needs "
        "--calibration-file (-> ml/evaluation/sim_lean_gap.json).",
    )
    evaluate_parser.add_argument(
        "--calibration-file", default=None, help="With --calibrate-sim-lean, the lean_calibration.py JSON report.",
    )
    evaluate_parser.add_argument(
        "--audit-features", action="store_true",
        help="Model-input feature quality - ticker-ID suspects, class-constant features, per-split IC sign "
        "(-> ml/evaluation/feature_quality_audit.json).",
    )
    evaluate_parser.add_argument(
        "--permutation", action="store_true",
        help="With --audit-features, also the multitask model's validation IC drop per shuffled feature (slow).",
    )
    evaluate_parser.add_argument(
        "--dataset", default=None,
        help="With --ic-by-class / --audit-gates / --audit-features / --reconcile-features / --reconcile-book-history "
        " (also --audit-fills and the rank-book runs), a dataset CSV other than ml/datasets/full_dataset.csv, which "
        "holds all four splits (train / validation / backtest / holdout).",
    )
    evaluate_parser.add_argument("--model", choices=["sequence", "multitask"], default=None, help="Default: sequence")
    evaluate_parser.add_argument("--head", default=None, help="Model head to evaluate, e.g. rank_20d/rank_5d (default: rank_20d)")
    evaluate_parser.add_argument("--split", default=None, help="Dataset split to evaluate: train/validation/backtest/all (default: backtest)")
    evaluate_parser.add_argument(
        "--preset", default=None,
        help="Overlay phase_v2.presets.<name> in memory only (never writes config.json) - see `aq config preset --list`",
    )
    evaluate_parser.add_argument("--json", action="store_true", help="Print the full report as JSON instead of a summary")
    evaluate_parser.add_argument("--list", action="store_true", help="List the tool groups and their flags, and stop")
    evaluate_parser.set_defaults(func=cmd_evaluate)

    render_lean_parser = subparsers.add_parser(
        "render-lean-config",
        help="Render gitignored lean.live.json from .env.live / AETHER_* env vars (secrets for live/paper)",
    )
    render_lean_parser.add_argument("--base", default=None, help="Empty tracked template (default: lean.json)")
    render_lean_parser.add_argument("--out", default=None, help="Rendered secret-bearing output (default: lean.live.json)")
    render_lean_parser.add_argument("--env-file", dest="env_file", default=None, help="Secrets file (default: .env.live)")
    render_lean_parser.add_argument("--account", default=None, help="Render one account's secrets (AETHER_<ACCOUNT>_*) into lean.live.<account>.json")
    render_lean_parser.add_argument("--dry-run", action="store_true", help="Print the field names that would be filled (never values), write nothing")
    render_lean_parser.add_argument("--check", action="store_true", help="Exit 1 when the rendered file is missing or differs from what the secrets give")
    render_lean_parser.set_defaults(func=cmd_render_lean_config)

    users_parser = subparsers.add_parser("users", help="Dashboard and API users: viewer, operator (may lock an account), admin (may unlock)")
    users_subparsers = users_parser.add_subparsers(dest="users_command", required=True)
    users_add_parser = users_subparsers.add_parser("add", help="Add a user and print their token once")
    users_add_parser.add_argument("name")
    users_add_parser.add_argument("--role", default="viewer", help="viewer, operator or admin")
    users_add_parser.add_argument("--accounts", default="*", help="Comma-separated account ids this user may act on (default: all)")
    users_list_parser = users_subparsers.add_parser("list", help="Every user, role and account scope (no tokens)")
    users_list_parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    users_rotate_parser = users_subparsers.add_parser("rotate", help="Issue a user a new token (printed once); the old one stops working")
    users_rotate_parser.add_argument("name")
    users_rotate_parser.add_argument("--yes", action="store_true", help="Confirm without a prompt (needed without a terminal)")
    users_remove_parser = users_subparsers.add_parser("remove", help="Remove a user (revokes their token)")
    users_remove_parser.add_argument("name")
    users_remove_parser.add_argument("--yes", action="store_true", help="Confirm without a prompt (needed without a terminal)")
    users_parser.set_defaults(func=cmd_users)

    live_readiness_parser = subparsers.add_parser("live-readiness", help="The paper-to-live scorecard: every condition for live capital, measured (exit 1 unless ready)")
    live_readiness_parser.add_argument("--account", default=None, help="Score one account (accounts.json); default: the default account")
    live_readiness_parser.add_argument("--paper-check", default=None, metavar="FILE", help="`aq evaluate --paper-check`'s JSON report, for the paper metrics")
    live_readiness_parser.add_argument("--markdown", action="store_true", help="Print the scorecard as a Markdown table")
    live_readiness_parser.add_argument("--json", default=None, metavar="FILE", help="Also write the scorecard here")
    live_readiness_parser.add_argument("--no-write", action="store_true", help="Do not write visualization/grafana/live_readiness.json")
    live_readiness_parser.add_argument("--docs", action="store_true", help="Also write the scorecard into docs/live/paper-to-live.md's generated block")
    live_readiness_parser.set_defaults(func=cmd_live_readiness)

    accounts_parser = subparsers.add_parser("accounts", help="The account registry (accounts.json): list, validate, status of each deployment")
    accounts_subparsers = accounts_parser.add_subparsers(dest="accounts_command", required=True)
    accounts_list_parser = accounts_subparsers.add_parser("list", help="Every account and its broker, environment and mode")
    accounts_list_parser.add_argument("--json", dest="print_json", action="store_true", help="Print JSON instead of text")
    accounts_validate_parser = accounts_subparsers.add_parser("validate", help="Parse accounts.json against config.json: ids, brokers, overrides that only tighten")
    accounts_validate_parser.add_argument("--json", dest="print_json", action="store_true", help="Print JSON instead of text")
    accounts_status_parser = accounts_subparsers.add_parser("status", help="Each account's secrets (resolved or not) and last state")
    accounts_status_parser.add_argument("--json", default=None, metavar="FILE", help="Also write the rows")
    accounts_parser.set_defaults(func=cmd_accounts)

    live_parser = subparsers.add_parser("live", help="Start or stop one account's Lean live deployment (docker compose lean-live)")
    live_subparsers = live_parser.add_subparsers(dest="live_command", required=True)
    for _live_name, _live_help in (("up", "Start the account's live/paper deployment"), ("down", "Stop and remove it"), ("status", "Whether the account's container runs")):
        _live_sub = live_subparsers.add_parser(_live_name, help=_live_help)
        _live_sub.add_argument("--account", default="", help="The account id (default: the default account)")
        if _live_name == "status":
            _live_sub.add_argument("--json", action="store_true", help="Print JSON instead of text")
            continue
        _live_sub.add_argument("--dry-run", action="store_true", help="Print the commands instead of running them")
        if _live_name == "up":
            _live_sub.add_argument("--yes", action="store_true", help="Confirm a live (real-money) start without a prompt")
    live_parser.set_defaults(func=cmd_live)

    secrets_parser = subparsers.add_parser("secrets", help="Where each credential comes from (file, Docker secret, env, keyring), and keyring storage; never prints a value")
    secrets_parser.add_argument("--account", default=None, help="One account's secrets (AETHER_<ACCOUNT>_*); default: the default account")
    secrets_subparsers = secrets_parser.add_subparsers(dest="secrets_command", required=True)
    secrets_status_parser = secrets_subparsers.add_parser("status", help="Each known secret: resolved or not, and from where")
    secrets_status_parser.add_argument("--json", default=None, metavar="FILE", help="Also write the status (names and sources only)")
    secrets_set_parser = secrets_subparsers.add_parser("set", help="Store a secret in the OS keyring (prompted, never echoed)")
    secrets_set_parser.add_argument("name", help="e.g. IB_PASSWORD, COINBASE_API_SECRET")
    secrets_delete_parser = secrets_subparsers.add_parser("delete", help="Remove a secret from the OS keyring")
    secrets_delete_parser.add_argument("name")
    secrets_delete_parser.add_argument("--yes", action="store_true", help="Confirm without a prompt (needed without a terminal)")
    secrets_parser.set_defaults(func=cmd_secrets)

    secrets_check_parser = subparsers.add_parser(
        "secrets-check",
        help="Fail if a populated secret field in lean.json or a tracked .env is about to be committed (backs the pre-commit hook)",
    )
    secrets_check_parser.add_argument("--json", action="store_true", help="Print the findings as JSON (field names only, never values)")
    secrets_check_parser.set_defaults(func=cmd_secrets_check)

    audit_log_parser = subparsers.add_parser(
        "audit-log",
        help="Query the tamper-evident audit log (order placement, credential loads, live-mode transitions)",
    )
    audit_log_parser.add_argument("--event-type", dest="event_type", default=None,
                                   choices=["order_placement", "credential_load", "live_mode_transition"],
                                   help="Filter to one event type (default: all)")
    audit_log_parser.add_argument("--since", default=None, type=_iso_date, help="Only entries after this date, ISO 8601 YYYY-MM-DD")
    audit_log_parser.add_argument("--limit", type=int, default=100, help="Max entries to show (default: 100)")
    audit_log_parser.add_argument("--verify", action="store_true", help="Walk the whole hash chain and report the first break, if any")
    audit_log_parser.add_argument("--until", default=None, type=_iso_date, help="Only entries on or before this date, ISO 8601 YYYY-MM-DD")
    audit_log_parser.add_argument("--export", default=None, metavar="FILE", help="Write the matching entries as JSON lines")
    audit_log_parser.add_argument("--json", action="store_true", help="Print the entries as JSON")
    audit_log_parser.set_defaults(func=cmd_audit_log)

    docs_parser = subparsers.add_parser("docs", help="Keep the numbers quoted in the docs true")
    docs_subparsers = docs_parser.add_subparsers(dest="docs_command", required=True)
    docs_sync_parser = docs_subparsers.add_parser("sync", help="Rewrite every <!--fact:key--> value and generated AQ block from its source")
    docs_sync_parser.add_argument("--check", action="store_true", help="Change nothing; exit 1 if a value is stale")
    docs_sync_parser.add_argument("--json", action="store_true", help="Print the stale and unknown keys as JSON")
    docs_sync_parser.set_defaults(func=cmd_docs_sync)
    import aq_devtools as _devtools

    docs_build_parser = docs_subparsers.add_parser("build", help="Build the documentation site (scripts/build_docs.py, then mkdocs build)")
    docs_build_parser.add_argument("--strict", action="store_true", help="Fail on any warning, as CI's docs job does")
    docs_build_parser.set_defaults(func=_devtools.cmd_docs_extra)
    docs_serve_parser = docs_subparsers.add_parser("serve", help="Serve the site locally with live reload")
    docs_serve_parser.add_argument("--port", type=int, default=8000, help="Port (default 8000)")
    docs_serve_parser.set_defaults(func=_devtools.cmd_docs_extra)
    docs_cli_parser = docs_subparsers.add_parser("cli", help="Regenerate docs/reference/cli.md from the parser")
    docs_cli_parser.add_argument("--check", action="store_true", help="Change nothing; exit 1 if the page is stale")
    docs_cli_parser.set_defaults(func=_devtools.cmd_docs_extra)
    docs_links_parser = docs_subparsers.add_parser("links", help="Every relative link and anchor in the docs resolves (exit 1 on a broken one)")
    docs_links_parser.add_argument("--external", action="store_true", help="Also check http(s) links (network)")
    docs_links_parser.add_argument("--json", action="store_true", help="Print the broken links as JSON")
    docs_links_parser.set_defaults(func=_devtools.cmd_docs_extra)

    verify_parser = subparsers.add_parser("verify", help="Every way to verify the project: the table, and the checks a small machine can run")
    verify_parser.add_argument("--list", action="store_true", help="Print the table of verification surfaces (default)")
    verify_parser.add_argument("--quick", action="store_true", help="Run the checks that fit a 4 GB machine: ruff, doc facts, the library gate, the sorry scan, secrets, the guard tests")
    verify_parser.add_argument("--record", default=None, metavar="FILE", help="Run --quick and write the results as JSON")
    verify_parser.add_argument("--write-doc", action="store_true", help="Regenerate the table in development/verification.md")
    verify_parser.add_argument("--json", action="store_true", help="With --quick: print the results as JSON")
    verify_parser.set_defaults(func=cmd_verify)

    import aq_devtools
    import aq_lab_cli
    import aq_machine
    import aq_testtools

    aq_devtools.register(subparsers)
    aq_testtools.register(subparsers)
    aq_lab_cli.register(subparsers)
    aq_machine.register(subparsers)
    _finish_parsers(parser)
    return parser


def run_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """The command's exit code; Ctrl-C is 130, and an unexpected error is one line (the traceback with --debug or AQ_DEBUG=1)."""
    if getattr(args, "version", False) and not getattr(args, "command", None):
        import aq_devtools

        print(aq_devtools._render_version(aq_devtools.version_info()).splitlines()[0])
        return 0
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("aq: interrupted", file=sys.stderr)
        return 130
    except Exception as error:  # the top of the CLI: every command's unexpected failure ends here as one line
        if getattr(args, "debug", False) or os.environ.get("AQ_DEBUG"):
            raise
        print(f"aq {args.command}: {type(error).__name__}: {error} (rerun with --debug for the traceback)", file=sys.stderr)
        return 1


def _safe_streams() -> None:
    """A Windows console in cp1252 cannot print the status marks (✓, 🟢); replace what it cannot encode instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):  # a replaced stream (pytest's capture) has no reconfigure
            pass


def main(argv: list[str] | None = None) -> None:
    _safe_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "queue", None):  # V6.7.2: `--queue NAME` queues the command instead of running it (`aq queue`)
        import aq_devtools

        sys.exit(aq_devtools.queue_from_argv(args.queue, list(sys.argv[1:] if argv is None else argv)))
    exit_code = run_command(args, parser)
    if sys.stderr.isatty() and not getattr(args, "json", False):
        check_for_update()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
