"""Offline trainer for the Phase 2 sequence-encoder multitask model:
direction + return magnitude + volatility + longer-horizon direction
(5d/20d) + cross-sectional rank (5d/20d) predicted from a causal TCN trunk
over a rolling window of bars, instead of Phase 1's flat-MLP trunk
(AetherNetMultiTaskHorizons/train_multitask.py) collapsing each bar into
one row.

This is the "genuinely new temporal structure" step the original root-
cause investigation called out as still missing after Phase 1 shipped
(direction+magnitude+volatility prediction, but still zero temporal
structure in the trunk itself). See train.py::AetherNetSequenceMultiTask's
docstring for why a causal TCN was chosen over a Transformer encoder block
for this first real sequence model (interpreter support for attention -
inference/exported_model.py::_multihead_attention() - already exists and
is tested, just not wired to a trained export yet).

Same convention as train_multitask.py: reads the already-built active
dataset (ml/datasets/full_dataset.csv) and feature_schema.json's
model_input_names, needs no new feature engineering - train.py::
build_sequence_tensor_dataset() only windows over the same model_input
vector the flat multitask model already consumes, using each row's own
trailing history within its ticker. Shares train.py's horizon-head
machinery (HORIZON_HEAD_SPECS/resolve_horizon_head_config()/
compute_combined_multitask_loss()/find_optimal_masked_threshold()) with
train_multitask.py - both trainers' Horizons model variants expose
identically-named heads, so the loss/threshold/config logic is
genuinely shared, not duplicated (see train.py's docstrings for why this
codebase's usual "new sibling function" convention doesn't apply here).

Usage:
    python train_sequence.py --version-id <uuid> [--config-path config.json] [--dataset-path ml/datasets/full_dataset.csv]

Writes ml/versions/<version_id>/sequence_model.json, sequence_feature_schema.json
and sequence_training_metrics.json. Exits 0 (not an error) when there isn't
enough data yet - "skipped" must never look like "failed" to the caller,
mirroring train_multitask.py/train_gating.py/train_topology.py.
"""

from __future__ import annotations

import argparse
import copy
import functools
import gc
import json
import logging
import os
import random
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn as nn

from lab.training_utils import EarlyStopMonitor, SwaController, auxiliary_loss, optimizer_step
from performance_probe import install_sigterm_witness
from retraining.compute import (
    Amp,
    add_compute_arguments,
    apply_compute,
    compute_record,
    load_checkpoint,
    maybe_compile,
    options_from_args,
    place,
    restore_rng_snapshot,
    rng_snapshot,
    to_cpu,
    with_profile,
)
from retraining.dataset_cache import read_dataset
from retraining.slicing import PROFILES, gather_windows, gather_windows_torch, log_peak, memory_profile, read_csv_float32, sequence_window_index
from train import (
    CONTEXT_OBJECTIVES,
    HORIZON_HEAD_SPECS,
    RANKING_OBJECTIVES,
    AetherNetSequenceMultiTaskHorizons,
    add_rank_label_noise,
    assess_net_performance_quality,
    assess_ranking_quality_from_predictions,
    assess_regression_quality,
    build_cross_sectional_date_batches,
    build_date_group_ids,
    build_lr_scheduler,
    build_optimizer,
    build_sequence_tensor_dataset,
    compute_binary_metrics,
    compute_combined_multitask_loss,
    compute_gate_friendliness_weight_by_date,
    compute_masked_binary_metrics,
    compute_masked_regression_metrics,
    compute_purged_cv_rank_ic_diagnostic,
    compute_rank_ic,
    compute_regression_metrics,
    export_sequence_multitask_horizons_architecture,
    export_state_dict,
    find_optimal_masked_threshold,
    find_optimal_threshold,
    is_new_best_epoch,
    load_sector_mapping,
    resolve_horizon_head_config,
    row_context_targets,
    run_net_performance_simulation,
    set_seed,
)

LOGGER = logging.getLogger("aether_quant.train_sequence")
ROOT = Path(__file__).resolve().parent
ML_DIR = ROOT / "ml"
CONFIG_PATH = ROOT / "config.json"
DATASET_PATH = ML_DIR / "datasets" / "full_dataset.csv"
FEATURE_SCHEMA_PATH = ML_DIR / "feature_schema.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Aether Quant Phase 2 sequence-encoder trainer")
    parser.add_argument("--version-id", type=str, required=True, help="Candidate model_version_id (UUID)")
    parser.add_argument("--config-path", type=str, default=str(CONFIG_PATH))
    parser.add_argument("--dataset-path", type=str, default=str(DATASET_PATH))
    # V5.1 Phase 4 (item 4) - see train_multitask.py::parse_args()'s
    # identical flag docstring: needed by train.py::_run_walk_forward()'s
    # per-window subprocess calls, which have their own schema that does
    # not match the active ml/feature_schema.json. Defaults to the module
    # constant - a no-op for every existing caller.
    parser.add_argument("--feature-schema-path", type=str, default=str(FEATURE_SCHEMA_PATH))
    # Stage 4 of the rank-pivot roadmap (development/Problems.md#43) - see
    # train_multitask.py::parse_args()'s identical flag for the full
    # seed-ensembling workflow (train once per seed, combine backtest
    # rank_20d predictions afterward with
    # train.py::aggregate_seed_ensemble_rank_ic()).
    parser.add_argument("--seed", type=int, default=None, help="Override config.json's seed for this run (seed-ensembling)")
    # V5.1 Phase 3 (item 1) - one-run A/B override without editing
    # config.json, same precedent as --seed immediately above and
    # train_multitask.py's identical flag. None (default) leaves
    # training_config["ranking_loss"]["objective"] unchanged.
    parser.add_argument(
        "--ranking-objective",
        type=str,
        default=None,
        choices=list(RANKING_OBJECTIVES),
        help="Override config.json's ranking_loss.objective for this run only (A/B testing; V6.6.10 adds R-LOSS1's ic_pearson, ls_sharpe, class_balanced, cost_aware)",
    )
    # V6.6.10: `low` gathers each batch's windows from one row matrix instead of a dense per-split array, evaluates in
    # smaller chunks and checkpoints every epoch, so the stack trains on a 4 GB machine. `standard` is unchanged.
    parser.add_argument("--memory-profile", choices=sorted(PROFILES), default="standard", help="standard (default) or low: train on a small machine")
    parser.add_argument("--resume", action="store_true", help="continue from the version's checkpoint.pt (the low profile writes one per epoch)")
    parser.add_argument("--log-peak-memory", type=str, default=None, help="append this run's peak memory to this JSONL file")
    add_compute_arguments(parser)
    return parser.parse_args()


def load_sequence_training_config(config_path: Path = CONFIG_PATH) -> dict:
    with Path(config_path).open("r", encoding="utf-8") as f:
        config = json.load(f)
    return config.get("phase_v2", {}).get("retraining", {}).get("sequence_training", {})


def sequence_candidate_output_paths(version_id: str) -> dict[str, Path]:
    """Own local helper mirroring train_multitask.py's
    multitask_candidate_output_paths() - kept independent since the two
    write disjoint filenames."""
    version_dir = ML_DIR / "versions" / version_id
    return {
        "version_dir": version_dir,
        "sequence_model": version_dir / "sequence_model.json",
        "sequence_feature_schema": version_dir / "sequence_feature_schema.json",
        "sequence_training_metrics": version_dir / "sequence_training_metrics.json",
    }


def read_dataset_compact(path: Path, chunk_rows: int = 40_000) -> pd.DataFrame:
    """pd.read_csv() as float32 (V5.8.0): the V5.8.0 dataset has 280k rows x 251 float64 columns (~560 MB, twice that while
    pandas parses and again for the filtered copy), which with the sequence windows pushed the 8 GB Codespace into the
    kernel's memory-pressure SIGTERM. The model path converts every feature and target to float32 anyway; dates, tickers
    and the boolean flags keep their types."""
    return read_csv_float32(path, chunk_rows=chunk_rows)


def rng_state(generator: torch.Generator | None, device: str = "cpu") -> dict:
    """Every random stream a training epoch draws from, so a resumed run continues the interrupted one's draws. A GPU run adds its CUDA generators."""
    state = {
        "torch": torch.get_rng_state(), "numpy": np.random.get_state(), "python": random.getstate(),
        "generator": generator.get_state() if generator is not None else None,
    }
    cuda = rng_snapshot(device)
    return state if cuda is None else {**state, "cuda": cuda}


def restore_rng_state(state: dict, generator: torch.Generator | None, device: str = "cpu") -> None:
    torch.set_rng_state(state["torch"])
    np.random.set_state(state["numpy"])
    random.setstate(state["python"])
    if generator is not None and state["generator"] is not None:
        generator.set_state(state["generator"])
    restore_rng_snapshot(state.get("cuda"), device)


def save_checkpoint(path: Path, state: dict) -> None:
    """Writes the checkpoint beside its final name and renames it into place: an interrupted save never leaves a torn file to resume from."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".pt.partial")
    torch.save(state, partial)
    os.replace(partial, path)


class LazySequenceWindows:
    """One split's sequence windows, gathered when indexed (V6.6.10, the low memory profile). `windows[rows]` is the float32 tensor
    the dense split tensor holds at those rows (retraining/slicing.py proves the gather equal to build_sequence_tensor_dataset), so
    the training loop, `forward_in_batches` and the metrics index it exactly as they index a tensor."""

    def __init__(self, matrix: np.ndarray, index: np.ndarray):
        self.matrix = matrix
        self.index = index

    def __len__(self) -> int:
        return len(self.index)

    def __getitem__(self, key) -> torch.Tensor:
        if isinstance(key, torch.Tensor):
            key = key.cpu().numpy()
        return torch.from_numpy(gather_windows(self.matrix, self.index[key]))

    def to(self, device) -> LazySequenceWindows | DeviceSequenceWindows:
        """The windows on `device`: the same object for the CPU, else one matrix and index on the device that gathers windows there."""
        if str(device) == "cpu":
            return self
        return DeviceSequenceWindows(_device_matrix(self.matrix, device), torch.from_numpy(self.index).to(device))


_DEVICE_MATRICES: dict[tuple[int, str], tuple[np.ndarray, torch.Tensor]] = {}


def _device_matrix(matrix: np.ndarray, device) -> torch.Tensor:
    """One upload of a row matrix per device: the train, validation and backtest windows all gather from it."""
    key = (id(matrix), str(device))
    cached = _DEVICE_MATRICES.get(key)
    if cached is None or cached[0] is not matrix:
        cached = _DEVICE_MATRICES[key] = (matrix, torch.from_numpy(np.ascontiguousarray(matrix, dtype=np.float32)).to(device))
    return cached[1]


class DeviceSequenceWindows:
    """`LazySequenceWindows` with its row matrix and window index on a compute device (resident data): `windows[rows]` is the same
    float32 tensor, gathered there (`retraining.slicing.gather_windows_torch`), so no window crosses the PCIe bus per batch."""

    def __init__(self, matrix: torch.Tensor, index: torch.Tensor):
        self.matrix = matrix
        self.index = index

    def __len__(self) -> int:
        return len(self.index)

    def __getitem__(self, key) -> torch.Tensor:
        if isinstance(key, np.ndarray):
            key = torch.from_numpy(key)
        if isinstance(key, torch.Tensor):
            key = key.to(self.index.device)
        return gather_windows_torch(self.matrix, self.index[key])

    def to(self, device) -> LazySequenceWindows | DeviceSequenceWindows:
        if str(device) == "cpu":
            return self.cpu()
        return DeviceSequenceWindows(self.matrix.to(device), self.index.to(device))

    def cpu(self) -> LazySequenceWindows:
        return LazySequenceWindows(self.matrix.cpu().numpy(), self.index.cpu().numpy())


def _split_sequence_tensors(
    dataset: pd.DataFrame, sequences: np.ndarray | None, split_name: str, *, feature_names: list[str] | None = None,
    window_size: int | None = None, matrix: np.ndarray | None = None, context: bool = False,
) -> tuple[torch.Tensor | LazySequenceWindows, dict[str, torch.Tensor], pd.Series]:
    """Returns (features, targets, dates) for one split - targets is a dict
    keyed by head name, same shape as train_multitask.py::frame_to_multitask_tensors()'s
    return, so compute_sequence_multitask_metrics() below can share its
    structure with train_multitask.py's compute_multitask_metrics().

    V5.8.0: with `sequences=None` the split's windows are built directly (build_sequence_tensor_dataset(row_mask=...))
    and wrapped without a copy, so the full-dataset array and its two copies never exist at once."""
    mask = (dataset["split"] == split_name).to_numpy()
    if matrix is not None:
        features = LazySequenceWindows(matrix, sequence_window_index(dataset["ticker"].to_numpy(), window_size, row_mask=mask))
    else:
        if sequences is None:
            split_sequences = build_sequence_tensor_dataset(dataset, feature_names, window_size, row_mask=mask)
        else:
            split_sequences = sequences[mask]
        features = torch.from_numpy(np.ascontiguousarray(split_sequences, dtype=np.float32))
    split_frame = dataset[mask]
    targets = {
        "direction": torch.tensor(split_frame["target_direction"].to_numpy(dtype=np.float32), dtype=torch.float32),
        "magnitude": torch.tensor(split_frame["target_return_1d"].to_numpy(dtype=np.float32), dtype=torch.float32),
        "volatility": torch.tensor(
            split_frame["target_volatility_next_day"].to_numpy(dtype=np.float32), dtype=torch.float32
        ),
    }
    for head_name, (column, _kind, _stride) in HORIZON_HEAD_SPECS.items():
        targets[head_name] = torch.tensor(split_frame[column].to_numpy(dtype=np.float32), dtype=torch.float32)
    if context:
        targets.update(row_context_targets(dataset, np.flatnonzero(mask)))
    return features, targets, split_frame["date"]


FORWARD_BATCH_ROWS = 4096


def forward_in_batches(model: nn.Module, features: torch.Tensor, batch_rows: int | None = None) -> dict[str, torch.Tensor]:
    """model(features) for a whole split without materialising the whole split's activations (V5.8.0). The final
    evaluation ran the 170k-row train tensor through the causal-conv stack in one call - several GB of intermediate
    activations on top of the 3 GB already resident, which the 8 GB Codespace answered with SIGTERM at the end of every
    attempt. The model is in eval mode there (no dropout, per-row layernorm), so chunking is exact up to float
    summation order. Returns the same {head: tensor} dict, rows in the original order."""
    batch_rows = int(batch_rows or FORWARD_BATCH_ROWS)
    with torch.no_grad():
        if len(features) <= batch_rows:
            return model(features[0 : len(features)])  # a slice: a tensor's own view, or a lazy split's gathered windows
        pieces: dict[str, list[torch.Tensor]] = {}
        for start in range(0, len(features), batch_rows):
            for head, value in model(features[start : start + batch_rows]).items():
                pieces.setdefault(head, []).append(value)
    return {head: torch.cat(values, dim=0) for head, values in pieces.items()}


def compute_sequence_multitask_metrics(
    model: AetherNetSequenceMultiTaskHorizons,
    features: torch.Tensor,
    targets: dict[str, torch.Tensor],
    dates: pd.Series,
    direction_criterion: nn.Module,
    threshold: float,
    head_thresholds: dict[str, float],
    horizon_head_config: dict,
    ranking_promotion_config: dict | None = None,
    net_performance_context: dict | None = None,
) -> dict:
    """net_performance_context - see train_multitask.py::compute_multitask_metrics()'s
    identical docstring (V5.1 Phase 4, items 7/12)."""
    model.eval()
    outputs = forward_in_batches(model, features)
    metrics = {
        "direction": compute_binary_metrics(outputs["direction"], targets["direction"], direction_criterion, threshold),
        "magnitude": compute_regression_metrics(outputs["magnitude"], targets["magnitude"]),
        "volatility": compute_regression_metrics(outputs["volatility"], targets["volatility"]),
    }
    for head_name, (_column, kind, stride) in HORIZON_HEAD_SPECS.items():
        if not horizon_head_config[head_name].get("enabled", True):
            metrics[head_name] = None
            continue
        if kind == "binary":
            metrics[head_name] = compute_masked_binary_metrics(
                outputs[head_name], targets[head_name], direction_criterion, head_thresholds.get(head_name, 0.5)
            )
        else:
            metrics[head_name] = compute_masked_regression_metrics(outputs[head_name], targets[head_name])
            metrics[f"{head_name}_ic"] = compute_rank_ic(outputs[head_name], targets[head_name], dates)
            metrics[f"{head_name}_ic_non_overlapping"] = compute_rank_ic(
                outputs[head_name], targets[head_name], dates, non_overlapping_stride=stride
            )
            # Phase 2 of the 5/10 -> 9/10 roadmap: the code-enforced
            # promotion-gate verdict (purged/embargoed CV validation rigor,
            # bootstrap CI, cross-era stability), only computed for the
            # BACKTEST split (ranking_promotion_config passed only by that
            # call site below) - never on train/validation, matching how
            # assess_regression_quality() above only ever gates on backtest
            # RMSE/MAE.
            if ranking_promotion_config is not None:
                mask = ~torch.isnan(targets[head_name])
                dates_masked = np.asarray(dates)[mask.detach().cpu().numpy()]
                metrics[f"{head_name}_ranking_quality"] = assess_ranking_quality_from_predictions(
                    outputs[head_name][mask],
                    targets[head_name][mask],
                    dates_masked,
                    non_overlapping_stride=stride,
                    config=ranking_promotion_config,
                )
            if net_performance_context is not None and net_performance_context.get("head") == head_name:
                raw_frame = net_performance_context["raw_frame"].copy()
                raw_frame["_predicted_head"] = outputs[head_name].detach().cpu().numpy()
                net_performance_result = run_net_performance_simulation(
                    raw_frame, "_predicted_head",
                    net_performance_context["net_performance_config"],
                    net_performance_context["sector_by_ticker"],
                    net_performance_context.get("full_config"),
                )
                if net_performance_result is not None:
                    metrics[f"{head_name}_net_performance"] = assess_net_performance_quality(
                        net_performance_result["simulation"],
                        net_performance_result["capacity"],
                        net_performance_result["stress"],
                        net_performance_context["full_config"],
                    )
    return metrics


def main() -> int:
    install_sigterm_witness(LOGGER)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args()
    profile = memory_profile(args.memory_profile)

    try:
        training_config = load_sequence_training_config(Path(args.config_path))
        # Phase 2 of the 5/10 -> 9/10 roadmap: assess_ranking_quality_from_predictions()
        # needs phase1.target.ranking.promotion_gate, which lives in the
        # FULL config.json, not the narrow sequence_training sub-dict
        # load_sequence_training_config() returns - see that function's
        # docstring for why the promotion gate deliberately isn't
        # duplicated per-model.
        full_config = json.loads(Path(args.config_path).read_text(encoding="utf-8"))
        if not bool(training_config.get("enabled", True)):
            LOGGER.info("train_sequence: disabled via config - skipping.")
            return 0
        compute_options = with_profile(options_from_args(args), profile)
        device_name = apply_compute(compute_options)  # a GPU that is not there fails here, before the dataset is read

        min_train_rows = int(training_config.get("min_train_rows", 200))
        min_validation_rows = int(training_config.get("min_validation_rows", 30))
        min_backtest_rows = int(training_config.get("min_backtest_rows", 30))
        window_size = int(training_config.get("window_size", 30))
        channels = list(training_config.get("channels", [32, 32]))
        kernel_size = int(training_config.get("kernel_size", 3))
        dropout = float(training_config.get("dropout", 0.15))
        _learning_rate = float(training_config.get("learning_rate", 0.0007))
        _weight_decay = float(training_config.get("weight_decay", 0.0001))
        batch_size = int(training_config.get("batch_size", 64))
        max_epochs = int(training_config.get("epochs", 60))
        patience = int(training_config.get("patience", 10))
        decision_threshold = float(training_config.get("decision_threshold", 0.5))
        threshold_metric = str(training_config.get("optimize_threshold_metric", "mcc"))
        threshold_min = float(training_config.get("threshold_search_min", 0.35))
        threshold_max = float(training_config.get("threshold_search_max", 0.65))
        threshold_steps = int(training_config.get("threshold_search_steps", 61))
        magnitude_loss_weight = float(training_config.get("magnitude_loss_weight", 1.0))
        volatility_loss_weight = float(training_config.get("volatility_loss_weight", 1.0))
        # Stage 4 of the rank-pivot roadmap - see
        # compute_combined_multitask_loss()'s docstring for why this
        # defaults to 1.0 (fully backward-compatible) but config.json sets
        # it low for this trainer specifically: the primary "direction" head
        # is a near-noise 1-day objective main.py never reads (it collapsed
        # to a constant during training - positive_rate 0.0002).
        direction_loss_weight = float(training_config.get("direction_loss_weight", 1.0))
        # Stage 4 of the rank-pivot roadmap - see
        # compute_horizon_consistency_loss()'s docstring. Defaults to 0.0
        # (fully backward-compatible - a zero weight adds zero gradient);
        # config.json sets this to a small positive value for this trainer.
        consistency_loss_weight = float(training_config.get("consistency_loss_weight", 0.0))
        horizon_head_config = resolve_horizon_head_config(training_config)
        # --seed (if passed) wins over config.json for this invocation only -
        # see parse_args()'s docstring for the seed-ensembling workflow.
        seed = int(args.seed) if args.seed is not None else int(training_config.get("seed", 42))
        # V5.1 Phase 3 (item 10) - "none" is the FUNCTION default on
        # AetherNetSequenceMultiTaskHorizons.__init__ (byte-identical to
        # today's no-normalization trunk) - see that class's docstring.
        normalization = str(training_config.get("normalization", "none"))

        # V5.1 Phase 3 (items 1, 10, 11) - see train_multitask.py's
        # identical block for the full rationale; every default here
        # reproduces today's training run byte-for-byte.
        batch_mode = str(training_config.get("batch_mode", "random"))
        cross_sectional_batch_dates = int(training_config.get("cross_sectional_batch_dates", 4))
        min_cross_sectional_group_size = int(training_config.get("min_cross_sectional_group_size", 20))
        ranking_loss_config = training_config.get("ranking_loss") if batch_mode == "cross_sectional" else None
        if ranking_loss_config is not None and args.ranking_objective is not None:
            ranking_loss_config = {**ranking_loss_config, "objective": args.ranking_objective}
        # V5.2.8 (development/Problems.md #94) - see train_multitask.py's
        # identical block for the full rationale.
        gate_aware_ranking_weights_enabled = (
            ranking_loss_config is not None
            and bool(training_config.get("gate_aware_ranking_weights", {}).get("enabled", False))
        )
        risk_off_override_min_severity = float(
            full_config.get("phase_v2", {}).get("regime_detection", {}).get("risk_off_override_min_severity") or 0.0
        )
        early_stop_head = str(training_config.get("early_stop_head", "rank_20d"))
        early_stop_smoothing_epochs = int(training_config.get("early_stop_smoothing_epochs", 1))
        label_noise_std = float(training_config.get("label_noise_std", 0.0))

        feature_schema_path = Path(args.feature_schema_path)
        if not feature_schema_path.exists():
            LOGGER.info("train_sequence: missing feature schema at %s - skipping.", feature_schema_path)
            return 0
        with feature_schema_path.open("r", encoding="utf-8") as f:
            feature_schema = json.load(f)
        feature_names = list(feature_schema["model_input_names"])

        dataset_path = Path(args.dataset_path)
        if not dataset_path.exists():
            LOGGER.info("train_sequence: dataset not found at %s - skipping.", dataset_path)
            return 0
        if compute_options.dataset_cache:
            dataset = read_dataset(dataset_path, chunk_rows=profile.read_chunk_rows, float32=True, cache=True)
        else:
            dataset = read_dataset_compact(dataset_path, chunk_rows=profile.read_chunk_rows)

        required_columns = set(feature_names) | {
            "target_direction",
            "target_return_1d",
            "target_volatility_next_day",
            "split",
            "ticker",
            "date",
        }
        missing_columns = required_columns - set(dataset.columns)
        if missing_columns:
            LOGGER.info("train_sequence: dataset missing columns %s - skipping.", sorted(missing_columns))
            return 0
        # Horizon target columns are NOT required the way the core 3 are -
        # an older dataset built before Phase 3/4 shipped simply won't have
        # them, in which case every horizon head trains on an all-NaN
        # column (masked loss/metrics degrade to a true no-op), same
        # graceful backward-compatibility contract as train_multitask.py.
        for head_name, (column, _kind, _stride) in HORIZON_HEAD_SPECS.items():
            if column not in dataset.columns:
                dataset[column] = np.nan
                horizon_head_config[head_name] = {**horizon_head_config[head_name], "enabled": False}
                LOGGER.info("train_sequence: dataset missing %s - disabling %s head.", column, head_name)

        eligible = dataset
        if "training_eligible" in dataset.columns:
            eligible = dataset[dataset["training_eligible"]].reset_index(drop=True)
        else:
            eligible = dataset.reset_index(drop=True)
        del dataset  # V5.8.0: the unfiltered frame is not needed again (280k rows x 251 columns)
        gc.collect()

        train_rows = int((eligible["split"] == "train").sum())
        validation_rows = int((eligible["split"] == "validation").sum())
        backtest_rows = int((eligible["split"] == "backtest").sum())
        if train_rows < min_train_rows or validation_rows < min_validation_rows or backtest_rows < min_backtest_rows:
            LOGGER.info(
                "train_sequence: only %d train / %d validation / %d backtest rows "
                "(need >= %d / %d / %d) - skipping, not writing artifacts.",
                train_rows,
                validation_rows,
                backtest_rows,
                min_train_rows,
                min_validation_rows,
                min_backtest_rows,
            )
            return 0

        set_seed(seed)
        label_noise_generator = torch.Generator().manual_seed(seed + 7919) if label_noise_std > 0.0 else None
        device = torch.device(device_name)

        LOGGER.info("train_sequence: building (rows=%d, window=%d, features=%d) sequence tensor...", len(eligible), window_size, len(feature_names))
        sequences = None  # V5.8.0: each split builds its own windows (no full-dataset array, no copies)
        split_kwargs = {"feature_names": feature_names, "window_size": window_size}
        if profile.lazy_windows:
            split_kwargs["matrix"] = eligible[feature_names].to_numpy(dtype=np.float32)
        if ranking_loss_config is not None and ranking_loss_config.get("objective") in CONTEXT_OBJECTIVES:
            split_kwargs["context"] = True

        train_features, train_targets, train_dates = _split_sequence_tensors(eligible, sequences, "train", **split_kwargs)
        validation_features, validation_targets, validation_dates = _split_sequence_tensors(
            eligible, sequences, "validation", **split_kwargs
        )
        validation_features = validation_features.to(device)
        validation_targets = {name: tensor.to(device) for name, tensor in validation_targets.items()}
        backtest_features, backtest_targets, backtest_dates = _split_sequence_tensors(
            eligible, sequences, "backtest", **split_kwargs
        )
        backtest_features = backtest_features.to(device)
        backtest_targets = {name: tensor.to(device) for name, tensor in backtest_targets.items()}
        # V5.1 Phase 5 (Problems.md #83) - `sequences` (the full-dataset
        # dense (rows, window, features) array, easily 1GB+ on a large
        # walk-forward window) is not needed again once all three splits
        # are sliced out of it above. It was previously kept alive by
        # Python's own reference tracking all the way through the entire
        # training loop, because backtest extraction used to happen ~250
        # lines later, right before backtest evaluation - meaning it sat
        # resident in memory for the full multi-minute training run for no
        # reason, on a Codespace machine type with no swap. Freeing it here
        # (plus train.py::_run_walk_forward()'s matching fix for its own
        # per-window `dataset`) is what let a previously-OOM-killed 130,738
        # row window succeed on retry.
        del sequences
        gc.collect()
        # resident data feeds the cross-sectional batches (indexed per batch); a random-batch DataLoader keeps its tensors on the CPU
        data_options = compute_options if batch_mode == "cross_sectional" else replace(compute_options, resident=False)
        if data_options.resident and device_name != "cpu":
            train_features = train_features.to(device)
            train_targets = place(train_targets, data_options, device_name)

        target_names_sorted = sorted(train_targets)
        if batch_mode == "cross_sectional":
            train_loader = None
        elif profile.lazy_windows:
            # the same shuffle a TensorDataset loader draws (one RandomSampler over len rows), as row indices into the lazy split
            train_loader = torch.utils.data.DataLoader(range(len(train_features)), batch_size=batch_size, shuffle=True)
        else:
            train_loader = torch.utils.data.DataLoader(
                torch.utils.data.TensorDataset(
                    train_features,
                    *[train_targets[name] for name in target_names_sorted],
                ),
                batch_size=batch_size,
                shuffle=True,
            )
        train_dates_array = train_dates.to_numpy() if hasattr(train_dates, "to_numpy") else np.asarray(train_dates)
        train_date_group_ids = build_date_group_ids(train_dates_array) if ranking_loss_config is not None else None
        # V5.2.8 (development/Problems.md #94) - see train_multitask.py's
        # identical block for the full rationale. `eligible` (not
        # train_features/train_dates, which are already sequence-tensor
        # shaped) still carries the per-row topology/regime columns this
        # needs - filtered the same way _split_sequence_tensors() itself
        # filters by split internally.
        if gate_aware_ranking_weights_enabled:
            weight_by_date = compute_gate_friendliness_weight_by_date(
                eligible[eligible["split"] == "train"], risk_off_override_min_severity
            )
            train_date_weights = torch.as_tensor(
                [weight_by_date.get(str(date), 1.0) for date in train_dates_array], dtype=torch.float32
            )
        else:
            train_date_weights = None
        validation_date_group_ids = (
            torch.as_tensor(build_date_group_ids(np.asarray(validation_dates)), dtype=torch.int64, device=device)
            if ranking_loss_config is not None
            else None
        )

        model = AetherNetSequenceMultiTaskHorizons(
            input_dim=len(feature_names),
            channels=channels,
            kernel_size=kernel_size,
            dropout=dropout,
            normalization=normalization,
            residual=bool(training_config.get("residual", False)),
            moe=training_config.get("moe"),
            feature_names=feature_names,
        ).to(device)

        # V5.1 Phase 3 (item 11) - "adam" is build_optimizer()'s own
        # FUNCTION default (byte-identical to the plain torch.optim.Adam
        # call this replaces, when training_config has no "optimizer" key).
        optimizer = build_optimizer(model, training_config)
        scheduler = build_lr_scheduler(optimizer, training_config, max_epochs)
        swa = SwaController(training_config, max_epochs)
        train_split_frame = eligible[eligible["split"] == "train"]
        positive_count = max(float(train_split_frame["target_direction"].sum()), 1.0)
        negative_count = max(float(len(train_split_frame) - train_split_frame["target_direction"].sum()), 1.0)
        pos_weight = torch.tensor(negative_count / positive_count, dtype=torch.float32, device=device)
        direction_criterion = nn.BCEWithLogitsLoss(pos_weight=pos_weight)
        amp = Amp(compute_options, device_name, optimizer)
        forward_module, compile_status = maybe_compile(
            model, compute_options, sample_inputs=(train_features[0:8].to(device),) if compute_options.compile != "off" else ()
        )

        best_state = None
        best_epoch = 0
        best_validation_metric = float("-inf")
        epochs_without_improvement = 0
        history: list[dict] = []
        min_best_epoch = int(training_config.get("min_best_epoch", 3))
        # Stage 4 of the rank-pivot roadmap (development/Problems.md#43): the
        # comment this replaces documented an EARLIER attempt at fixing this
        # same untrained-init bug by monitoring direction balanced-accuracy
        # instead of loss - that measurably IMPROVED direction MCC but
        # DEGRADED this exact model's own rank_20d backtest signal
        # (non-overlapping t-stat 2.90 -> 2.21, confirmed by direct
        # comparison). This model's actual downstream consumer is
        # main.py's portfolio_book (predicted_rank_20d), not the direction
        # head at all - monitoring validation rank_20d mean IC directly is a
        # third, previously-untried option (not a repeat of the balanced-
        # accuracy regression above), so it's config-gated
        # (early_stop_metric) rather than a silent hardcoded switch: revert
        # to the previous "validation_loss" behavior in one config edit if a
        # future comparison shows the same kind of regression. Falls back to
        # "validation_loss" automatically if the rank_20d head itself is
        # disabled/missing - monitoring an IC that doesn't exist is not a
        # valid choice regardless of what this key says.
        # See train_multitask.py's identical block for the full rationale
        # on early_stop_head/early_stop_smoothing_epochs.
        monitor = EarlyStopMonitor(training_config, HORIZON_HEAD_SPECS, horizon_head_config, compute_rank_ic)
        early_stop_metric, monitor_rank_ic = monitor.metric, monitor.active

        checkpoint_path = sequence_candidate_output_paths(args.version_id)["version_dir"] / "checkpoint.pt" if profile.checkpoint_every else None
        start_epoch, stopped = 1, False
        if args.resume and checkpoint_path is not None and checkpoint_path.exists():
            saved = load_checkpoint(checkpoint_path)
            model.load_state_dict(saved["model"])
            optimizer.load_state_dict(saved["optimizer"])
            if scheduler is not None and saved["scheduler"] is not None:
                scheduler.load_state_dict(saved["scheduler"])
            best_state, best_epoch, best_validation_metric = saved["best_state"], saved["best_epoch"], saved["best_validation_metric"]
            epochs_without_improvement, history = saved["epochs_without_improvement"], saved["history"]
            swa.restore(saved)
            monitor.daily_rows = list(saved.get("epoch_daily_ic") or [])
            restore_rng_state(saved["rng"], label_noise_generator, device_name)
            start_epoch, stopped = int(saved["epoch"]) + 1, bool(saved["stopped"])
            LOGGER.info("train_sequence: resumed from %s after epoch %d", checkpoint_path, start_epoch - 1)

        def batch_loss(features, targets, group_ids, date_weights):
            outputs = amp.forward(forward_module, features)
            loss = compute_combined_multitask_loss(
                outputs,
                targets,
                direction_criterion,
                magnitude_loss_weight,
                volatility_loss_weight,
                horizon_head_config,
                direction_loss_weight,
                consistency_loss_weight,
                date_group_ids=group_ids,
                ranking_loss_config=ranking_loss_config,
                date_weights=date_weights,
            )
            extra = auxiliary_loss(model)
            return loss if extra is None else loss + extra

        for epoch in range(start_epoch, max_epochs + 1) if not stopped else ():
            model.train()
            running_loss = 0.0
            sample_count = 0

            if batch_mode == "cross_sectional":
                epoch_batches = build_cross_sectional_date_batches(
                    train_dates_array,
                    batch_dates=cross_sectional_batch_dates,
                    min_group_size=min_cross_sectional_group_size,
                    shuffle=True,
                    seed=seed + epoch,
                )
                batch_source = (
                    (
                        train_features[torch.as_tensor(row_indices, dtype=torch.long)].to(device),
                        {
                            name: train_targets[name][torch.as_tensor(row_indices, dtype=torch.long)].to(device)
                            for name in target_names_sorted
                        },
                        torch.as_tensor(train_date_group_ids[row_indices], dtype=torch.int64, device=device)
                        if train_date_group_ids is not None
                        else None,
                        train_date_weights[torch.as_tensor(row_indices, dtype=torch.long)].to(device)
                        if train_date_weights is not None
                        else None,
                    )
                    for row_indices in epoch_batches
                )
            elif profile.lazy_windows:
                batch_source = (
                    (train_features[rows].to(device), {name: train_targets[name][rows].to(device) for name in target_names_sorted}, None, None)
                    for rows in train_loader
                )
            else:
                batch_source = (
                    (
                        batch[0].to(device),
                        {name: tensor.to(device) for name, tensor in zip(target_names_sorted, batch[1:], strict=False)},
                        None,
                        None,
                    )
                    for batch in train_loader
                )

            for batch_features, batch_targets, batch_group_ids, batch_date_weights in batch_source:
                batch_targets = add_rank_label_noise(batch_targets, HORIZON_HEAD_SPECS, label_noise_std, label_noise_generator)
                loss = optimizer_step(optimizer, functools.partial(batch_loss, batch_features, batch_targets, batch_group_ids, batch_date_weights), amp)

                running_loss += float(loss.item()) * len(batch_features)
                sample_count += len(batch_features)

            if scheduler is not None and sample_count:  # an epoch with no batch made no optimizer step (torch warns)
                scheduler.step()

            model.eval()
            validation_outputs = forward_in_batches(model, validation_features)
            with torch.no_grad():
                validation_loss = compute_combined_multitask_loss(
                    validation_outputs,
                    validation_targets,
                    direction_criterion,
                    magnitude_loss_weight,
                    volatility_loss_weight,
                    horizon_head_config,
                    direction_loss_weight,
                    consistency_loss_weight,
                    date_group_ids=validation_date_group_ids,
                    ranking_loss_config=ranking_loss_config,
                )
            # validation_direction_metrics is always computed and recorded
            # for diagnostics regardless of what's actually monitored below
            # (see monitor_rank_ic's assignment above for the monitoring
            # decision itself).
            validation_direction_metrics = compute_binary_metrics(
                validation_outputs["direction"], validation_targets["direction"], direction_criterion, decision_threshold
            )

            history_entry = {
                "epoch": epoch,
                "train_loss": running_loss / max(sample_count, 1),
                "validation_loss": float(validation_loss.item()),
                "validation_direction_balanced_accuracy": validation_direction_metrics["balanced_accuracy"],
            }
            monitor.record(epoch, history_entry, validation_outputs, validation_targets, validation_dates)
            history.append(history_entry)
            candidate_metric = monitor.candidate(history, float(validation_loss.item()))

            is_best = is_new_best_epoch(candidate_metric, best_validation_metric, epoch, min_best_epoch)
            if is_best:
                best_validation_metric = candidate_metric
                best_epoch = epoch
                best_state = copy.deepcopy(model.state_dict())
                epochs_without_improvement = 0
            else:
                epochs_without_improvement += 1
            swa.observe(epoch, model.state_dict(), is_best=is_best)

            stop = epoch >= min_best_epoch and epochs_without_improvement >= patience
            if checkpoint_path is not None and epoch % profile.checkpoint_every == 0:
                save_checkpoint(checkpoint_path, {
                    "epoch": epoch, "stopped": stop, "model": model.state_dict(), "optimizer": optimizer.state_dict(),
                    "scheduler": scheduler.state_dict() if scheduler is not None else None, "best_state": best_state, "best_epoch": best_epoch,
                    "best_validation_metric": best_validation_metric, "epochs_without_improvement": epochs_without_improvement, "history": history,
                    **swa.checkpoint(), "epoch_daily_ic": monitor.daily_rows, "rng": rng_state(label_noise_generator, device_name),
                })
            if stop:
                break

        def evaluate_state(state):
            model.load_state_dict(state)
            model.eval()
            value, _results = monitor.measure(forward_in_batches(model, validation_features), validation_targets, validation_dates)
            return value

        best_state, swa_report = swa.finalize(best_state, evaluate_state, monitor.raw_value(history, best_epoch))

        if best_state is None:
            best_state = copy.deepcopy(model.state_dict())
            best_epoch = len(history)

        model.load_state_dict(best_state)
        if device_name != "cpu":  # trained on the device; the thresholds, metrics and export run on the CPU, as they always did
            model, validation_features, validation_targets, backtest_features, backtest_targets, direction_criterion = to_cpu(
                model, validation_features, validation_targets, backtest_features, backtest_targets, direction_criterion
            )
            device = torch.device("cpu")
        model.eval()
        validation_outputs_for_threshold = forward_in_batches(model, validation_features)
        tuned_threshold, tuned_validation_direction_metrics = find_optimal_threshold(
            validation_outputs_for_threshold["direction"],
            validation_targets["direction"],
            direction_criterion,
            threshold_metric,
            threshold_min,
            threshold_max,
            threshold_steps,
        )
        head_thresholds = {"direction": tuned_threshold}
        for head_name, (_column, kind, _stride) in HORIZON_HEAD_SPECS.items():
            if kind != "binary" or not horizon_head_config[head_name].get("enabled", True):
                continue
            head_threshold, _head_metrics = find_optimal_masked_threshold(
                validation_outputs_for_threshold[head_name],
                validation_targets[head_name],
                direction_criterion,
                threshold_metric,
                threshold_min,
                threshold_max,
                threshold_steps,
            )
            head_thresholds[head_name] = head_threshold if head_threshold is not None else 0.5

        train_features_device = train_features.to(device)
        train_targets_device = {name: tensor.to(device) for name, tensor in train_targets.items()}

        trained_at = datetime.now(timezone.utc).isoformat()
        # V5.1 Phase 4 (items 7, 12) - see train_multitask.py's identical
        # block. `eligible[eligible["split"] == "backtest"]` reconstructs
        # the exact same frame _split_sequence_tensors() already built
        # internally for backtest_features/backtest_targets/backtest_dates
        # above (same mask, same source object, same row order) - the raw
        # ticker/date/target_return_1d columns that function doesn't return.
        backtest_raw_frame = eligible[eligible["split"] == "backtest"]
        net_performance_config = full_config.get("phase1", {}).get("target", {}).get("ranking", {}).get(
            "net_performance", {}
        )
        net_performance_context = (
            {
                "raw_frame": backtest_raw_frame,
                "net_performance_config": net_performance_config,
                "sector_by_ticker": load_sector_mapping(full_config),
                "head": str(net_performance_config.get("head", "rank_20d")),
                "full_config": full_config,
            }
            if net_performance_config.get("enabled", False)
            else None
        )

        metrics = {
            "project": "aether_quant",
            "phase": "sequence_multitask_horizons_phase2",
            "version_id": args.version_id,
            "trained_at": trained_at,
            "window_size": window_size,
            "channels": channels,
            "kernel_size": kernel_size,
            "row_counts": {"train": train_rows, "validation": validation_rows, "backtest": backtest_rows},
            "seed": seed,
            "best_epoch": best_epoch,
            "early_stop_metric": f"{'+'.join(monitor.heads)}_ic" if monitor_rank_ic else "validation_loss",
            "epochs_ran": len(history),
            "loss_weights": {
                "magnitude_loss_weight": magnitude_loss_weight,
                "volatility_loss_weight": volatility_loss_weight,
            },
            # V5.1 Phase 3 (items 1, 10, 11) - see train_multitask.py's
            # identical field.
            "training_recipe": {
                "optimizer": str(training_config.get("optimizer", "adam")),
                "lr_schedule": str(training_config.get("lr_schedule", "none")),
                "normalization": normalization,
                "batch_mode": batch_mode,
                "ranking_loss": ranking_loss_config,
                "swa": swa_report,
                "early_stop_metric": early_stop_metric,
                # the heads stopping watched: early_stop_heads when set, even a single one (#434)
                "early_stop_head": monitor.heads[0] if len(monitor.heads) == 1 else early_stop_head,
                **({"early_stop_heads": monitor.heads} if len(monitor.heads) > 1 or "early_stop_heads" in training_config else {}),
                **({"residual": True} if training_config.get("residual") else {}),
                **({"moe": training_config["moe"]} if (training_config.get("moe") or {}).get("enabled") else {}),
                "early_stop_smoothing_epochs": early_stop_smoothing_epochs,
            },
            "horizon_heads": horizon_head_config,
            "threshold_optimization": {
                "metric": threshold_metric,
                "default_threshold": decision_threshold,
                "selected_threshold": tuned_threshold,
                "selected_validation_metrics": tuned_validation_direction_metrics,
                "head_thresholds": head_thresholds,
            },
            "train": compute_sequence_multitask_metrics(
                model, train_features_device, train_targets_device, train_dates,
                direction_criterion, tuned_threshold, head_thresholds, horizon_head_config,
            ),
            "validation": compute_sequence_multitask_metrics(
                model, validation_features, validation_targets, validation_dates,
                direction_criterion, tuned_threshold, head_thresholds, horizon_head_config,
            ),
            "backtest": compute_sequence_multitask_metrics(
                model, backtest_features, backtest_targets, backtest_dates,
                direction_criterion, tuned_threshold, head_thresholds, horizon_head_config,
                ranking_promotion_config=full_config,
                net_performance_context=net_performance_context,
            ),
            "history": history,
            **({"compute": record} if (record := compute_record(compute_options, device_name, compile_status=compile_status)) else {}),
        }
        # Stage 5 of the rank-pivot roadmap (development/Problems.md#43) -
        # see train_multitask.py's identical wiring and
        # compute_purged_cv_rank_ic_diagnostic()'s docstring for why
        # phase1.target.ranking.purged_cv.enabled was previously dead
        # configuration. Evaluates the SAME already-trained model over the
        # TRAIN split's own purged/embargoed folds - no extra training.
        purged_cv_config = full_config.get("phase1", {}).get("target", {}).get("ranking", {}).get("purged_cv", {})
        if purged_cv_config.get("enabled", False) and horizon_head_config["rank_20d"].get("enabled", True):
            model.eval()
            train_outputs_for_purged_cv = forward_in_batches(model, train_features_device)
            metrics["purged_cv_rank_20d"] = compute_purged_cv_rank_ic_diagnostic(
                train_outputs_for_purged_cv["rank_20d"],
                train_targets_device["rank_20d"],
                train_dates,
                n_folds=int(purged_cv_config.get("n_folds", 5)),
                horizon_days=20,
                embargo_days=int(purged_cv_config.get("embargo_days", 5)),
            )
        metrics["magnitude_quality"] = assess_regression_quality(
            {
                "train": metrics["train"]["magnitude"],
                "validation": metrics["validation"]["magnitude"],
                "backtest": metrics["backtest"]["magnitude"],
            },
            training_config,
        )
        metrics["volatility_quality"] = assess_regression_quality(
            {
                "train": metrics["train"]["volatility"],
                "validation": metrics["validation"]["volatility"],
                "backtest": metrics["backtest"]["volatility"],
            },
            training_config,
        )

        model_payload = {
            "project": "Aether Quant",
            "phase": "v2_sequence_multitask_horizons_model",
            "version_id": args.version_id,
            "status": "trained",
            "trained_at": trained_at,
            "model": {
                "type": "sequence_multitask_direction_magnitude_volatility_horizons",
                "model_input_features": feature_names,
                "window_size": window_size,
                "channels": channels,
                "kernel_size": kernel_size,
                "dropout": dropout,
                # V5.1 Phase 3 (item 10) - was missing here even though the
                # model was already constructed with this value (found while
                # writing a seed-ensemble evaluation script that needs to
                # reconstruct the exact architecture from model.json alone,
                # without also reading training_metrics.json).
                "normalization": normalization,
                "decision_threshold": tuned_threshold,
            },
            "export": export_sequence_multitask_horizons_architecture(model) | {"state_dict": export_state_dict(model)},
        }
        feature_schema_payload = {"model_input_names": feature_names, "window_size": window_size}

        paths = sequence_candidate_output_paths(args.version_id)
        paths["version_dir"].mkdir(parents=True, exist_ok=True)
        paths["sequence_model"].write_text(json.dumps(model_payload, indent=2), encoding="utf-8")
        paths["sequence_feature_schema"].write_text(json.dumps(feature_schema_payload, indent=2), encoding="utf-8")
        paths["sequence_training_metrics"].write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        monitor.write_daily(paths["version_dir"] / "epoch_daily_ic.csv")
        if checkpoint_path is not None:
            checkpoint_path.unlink(missing_ok=True)
        if args.log_peak_memory:
            log_peak(Path(args.log_peak_memory), "sequence", profile=profile.name)

        rank_5d_ic = metrics["backtest"].get("rank_5d_ic") or {}
        LOGGER.info(
            "train_sequence: wrote sequence artifacts for version %s "
            "(backtest direction mcc=%.4f, magnitude mae=%.6f rmse=%.6f [%s], volatility mae=%.6f [%s], "
            "rank_5d mean_ic=%.4f t_stat=%.2f).",
            args.version_id,
            metrics["backtest"]["direction"]["mcc"],
            metrics["backtest"]["magnitude"]["mae"],
            metrics["backtest"]["magnitude"]["rmse"],
            metrics["magnitude_quality"]["quality_status"],
            metrics["backtest"]["volatility"]["mae"],
            metrics["volatility_quality"]["quality_status"],
            rank_5d_ic.get("mean_ic", 0.0),
            rank_5d_ic.get("t_stat", 0.0),
        )
        return 0
    except Exception as exc:  # never let an unexpected failure look ambiguous to the caller
        LOGGER.error("train_sequence: unexpected failure - %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
