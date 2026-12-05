"""Training mechanics shared by the trainers and the lab (moved unchanged from train.py in V6.7.1): seeding, optimizer
and scheduler, weight averaging, early stopping, whole-date batches. `train.py` re-exports every name.
"""

from __future__ import annotations

import random
from typing import Any

import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.utils.data import Sampler


def set_seed(seed: int) -> None:
    """Seed Python, numpy and torch (CPU and CUDA) for a reproducible run."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


# ---------------------------------------------------------------------------
# V5.1 Phase 3 (items 10, 11) - optimizer/schedule/SWA/smoothing helpers
# shared by train_multitask.py and train_sequence.py (the train.py-as-
# master-module convention every other trainer utility in this file
# already follows).
# ---------------------------------------------------------------------------


OPTIMIZERS = ("adam", "adamw", "radam", "radam_lookahead", "sam_adamw")


class SAM:
    """Sharpness-aware minimisation (Foret et al. 2021) around a base optimizer. `first_step` moves every weight `rho` along its
    normalised gradient (the worst nearby point), the caller takes a second gradient there, and `step` restores the weights and
    steps the base optimizer with that gradient. A plain wrapper, not a torch Optimizer: the scheduler acts on `base_optimizer`."""

    def __init__(self, base_optimizer: torch.optim.Optimizer, rho: float = 0.05) -> None:
        if not rho > 0:
            raise ValueError(f"SAM needs rho > 0, got {rho}")
        self.base_optimizer = base_optimizer
        self.rho = float(rho)
        self._perturbation: dict[torch.Tensor, torch.Tensor] = {}

    @property
    def param_groups(self) -> list[dict]:
        return self.base_optimizer.param_groups

    def zero_grad(self, set_to_none: bool = True) -> None:
        self.base_optimizer.zero_grad(set_to_none=set_to_none)

    @torch.no_grad()
    def first_step(self) -> None:
        grads = [p.grad for group in self.param_groups for p in group["params"] if p.grad is not None]
        if not grads:
            return
        scale = self.rho / (float(torch.norm(torch.stack([grad.norm(2) for grad in grads]), 2)) + 1e-12)
        for group in self.param_groups:
            for p in group["params"]:
                if p.grad is not None:
                    shift = p.grad * scale
                    p.add_(shift)
                    self._perturbation[p] = shift

    @torch.no_grad()
    def step(self) -> None:
        for p, shift in self._perturbation.items():
            p.sub_(shift)
        self._perturbation = {}
        self.base_optimizer.step()

    def state_dict(self) -> dict[str, Any]:
        return {"base": self.base_optimizer.state_dict(), "rho": self.rho}

    def load_state_dict(self, state: dict[str, Any]) -> None:
        self.base_optimizer.load_state_dict(state["base"])
        self.rho = float(state["rho"])


class Lookahead:
    """Lookahead (Zhang et al. 2019): every `k` base steps the slow weights move `alpha` of the way to the fast ones, and the fast
    weights restart from them. A plain wrapper, not a torch Optimizer: the scheduler acts on `base_optimizer`."""

    def __init__(self, base_optimizer: torch.optim.Optimizer, k: int = 5, alpha: float = 0.5) -> None:
        if int(k) < 1 or not 0 < float(alpha) <= 1:
            raise ValueError(f"Lookahead needs k >= 1 and 0 < alpha <= 1, got k={k}, alpha={alpha}")
        self.base_optimizer = base_optimizer
        self.k, self.alpha, self.counter = int(k), float(alpha), 0
        self.slow = [[p.detach().clone() for p in group["params"]] for group in base_optimizer.param_groups]

    @property
    def param_groups(self) -> list[dict]:
        return self.base_optimizer.param_groups

    def zero_grad(self, set_to_none: bool = True) -> None:
        self.base_optimizer.zero_grad(set_to_none=set_to_none)

    @torch.no_grad()
    def step(self) -> None:
        self.base_optimizer.step()
        self.counter += 1
        if self.counter % self.k:
            return
        for slow_group, group in zip(self.slow, self.param_groups, strict=True):
            for slow, p in zip(slow_group, group["params"], strict=True):
                slow.add_(p - slow, alpha=self.alpha)
                p.copy_(slow)

    def state_dict(self) -> dict[str, Any]:
        return {"base": self.base_optimizer.state_dict(), "slow": [[t.clone() for t in group] for group in self.slow],
                "counter": self.counter, "k": self.k, "alpha": self.alpha}

    def load_state_dict(self, state: dict[str, Any]) -> None:
        self.base_optimizer.load_state_dict(state["base"])
        self.slow = [[t.clone() for t in group] for group in state["slow"]]
        self.counter, self.k, self.alpha = int(state["counter"]), int(state["k"]), float(state["alpha"])


def build_optimizer(model: nn.Module, training_config: dict[str, Any]) -> torch.optim.Optimizer | SAM | Lookahead:
    """Dispatches on training_config["optimizer"] (OPTIMIZERS) -
    "adam" is the FUNCTION default (preserving every existing caller's
    behavior byte-for-byte when the config key is absent), "adamw" is
    config.json's new default for the multitask/sequence trainers
    specifically; any other name is Adam. V6.7.2 adds "radam" (decoupled decay), "radam_lookahead"
    (`lookahead_k`, `lookahead_alpha`) and "sam_adamw" (`sam_rho`).

    GUARDRAIL: weight_decay under AdamW is DECOUPLED from the learning
    rate (Loshchilov & Hutter 2019) - not comparable to the same numeric
    value under plain Adam (coupled, effectively scaled by lr).
    config.json's weight_decay was re-tuned upward (1e-4 -> 1e-2)
    specifically alongside this switch - never carry the old Adam-tuned
    value over to AdamW unchanged."""
    optimizer_name = str(training_config.get("optimizer", "adam")).lower()
    learning_rate = float(training_config.get("learning_rate", 0.0007))
    weight_decay = float(training_config.get("weight_decay", 0.0001))
    if optimizer_name == "adamw":
        return torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=weight_decay)
    if optimizer_name in ("radam", "radam_lookahead"):
        radam = torch.optim.RAdam(model.parameters(), lr=learning_rate, weight_decay=weight_decay, decoupled_weight_decay=True)
        if optimizer_name == "radam":
            return radam
        return Lookahead(radam, k=int(training_config.get("lookahead_k", 5)), alpha=float(training_config.get("lookahead_alpha", 0.5)))
    if optimizer_name == "sam_adamw":
        return SAM(torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=weight_decay), rho=float(training_config.get("sam_rho", 0.05)))
    return torch.optim.Adam(model.parameters(), lr=learning_rate, weight_decay=weight_decay)


def optimizer_step(optimizer: torch.optim.Optimizer | SAM | Lookahead, compute_loss: Any, amp: Any = None) -> torch.Tensor:
    """One training step: zero the gradients, `compute_loss()` (forward and loss), backward, step. SAM takes the second forward
    and backward at its perturbed weights. With an fp16 `amp` (retraining.compute.Amp) the backward and step go through its gradient
    scaler. Returns the first loss, detached."""
    optimizer.zero_grad()
    loss = compute_loss()
    if amp is not None and amp.scaler is not None:
        amp.backward_and_step(optimizer, loss)
        return loss.detach()
    loss.backward()
    if isinstance(optimizer, SAM):
        optimizer.first_step()
        optimizer.zero_grad()
        compute_loss().backward()
    optimizer.step()
    return loss.detach()


def build_lr_scheduler(optimizer: torch.optim.Optimizer | SAM | Lookahead, training_config: dict[str, Any], max_epochs: int) -> torch.optim.lr_scheduler.LRScheduler | None:
    """Dispatches on training_config["lr_schedule"] in {"none", "cosine"} -
    "none" is the FUNCTION default (returns None - a caller that never
    calls scheduler.step() is completely unaffected by this function
    existing). "cosine" is config.json's new default: CosineAnnealingLR
    decaying the optimizer's current LR down to lr * lr_min_factor over
    max_epochs. A SAM or Lookahead wrapper schedules its base optimizer."""
    schedule_name = str(training_config.get("lr_schedule", "none")).lower()
    if schedule_name != "cosine":
        return None
    target = getattr(optimizer, "base_optimizer", optimizer)
    lr_min_factor = float(training_config.get("lr_min_factor", 0.05))
    base_lr = float(target.param_groups[0]["lr"])
    return torch.optim.lr_scheduler.CosineAnnealingLR(
        target, T_max=max(int(max_epochs), 1), eta_min=base_lr * lr_min_factor
    )


def swa_accumulate(averaged_state: dict[str, Any] | None, model_state: dict[str, Any], count: int) -> tuple[dict, int]:
    """Elementwise running mean over state_dict()s - a plain, from-scratch
    accumulator, deliberately NOT torch.optim.swa_utils.AveragedModel.

    GUARDRAIL: AveragedModel wraps the model with a `module.`-prefixed
    state_dict, which would silently break export_state_dict()/
    export_*_architecture() (both read the raw module's own keys). No
    update_bn() pass is needed either - neither model has any BatchNorm
    (LayerNorm only, which carries no running statistics to recompute).

    GUARDRAIL (pre-empting the obvious objection): this is WITHIN-RUN
    averaging of late-training checkpoints along a SINGLE SGD trajectory -
    the weights are aligned by construction (same init, same optimizer
    path, different epochs), which is the valid case (Izmailov et al.
    2018, Stochastic Weight Averaging). This is NOT the CROSS-SEED weight
    averaging average_ensemble_predictions()'s own docstring correctly
    rejects on permutation-symmetry grounds (two independently-seeded
    runs' hidden units are not aligned, so averaging THEIR weights is
    invalid) - averaging one run's own late-epoch weights against itself
    is a different, well-established technique. Do not conflate the two,
    and do not "fix" this into calling average_ensemble_predictions()'s
    machinery instead.

    averaged_state=None (first call) seeds the accumulator with
    model_state verbatim (count becomes 1, an exact copy - not yet an
    "average" of anything). Returns (new_averaged_state, new_count)."""
    if averaged_state is None:
        return {key: value.clone() for key, value in model_state.items()}, 1
    new_count = count + 1
    new_averaged_state = {key: (averaged_state[key] * count + model_state[key]) / new_count for key in averaged_state}
    return new_averaged_state, new_count


def swa_finalize(averaged_state: dict[str, Any]) -> dict[str, Any]:
    """No-op passthrough today, kept as a named step pairing with
    swa_accumulate() in case a future normalization-recompute pass is ever
    needed here (there is none currently - see swa_accumulate()'s own
    docstring on why no update_bn() equivalent is needed)."""
    return averaged_state


def smoothed_metric(history: list[dict], key: str, window: int) -> float | None:
    """Mean of the last `window` non-None values of history[i][key] - the
    early-stopping monitor for a noisy per-epoch metric. A 365-day
    validation split at stride 20 gives ~18 non-overlapping rank-IC
    observations, so epoch-to-epoch that metric is noisy enough that
    early-stopping on the RAW value reliably picks a lucky epoch rather
    than a genuinely-better one. window=1 reproduces "monitor the raw
    latest value" exactly (today's behavior, byte-for-byte).

    Returns None (never 0.0 - a missing metric must not look like a
    genuine zero) when no history entry has this key with a non-None
    value yet."""
    values = [entry[key] for entry in history if entry.get(key) is not None]
    if not values:
        return None
    window = max(int(window), 1)
    recent = values[-window:]
    return sum(recent) / len(recent)


def early_stop_heads(training_config: dict[str, Any]) -> list[str]:
    """The heads early stopping watches: `early_stop_heads` when set (V6.7.2), else the single `early_stop_head` (default rank_20d)."""
    heads = training_config.get("early_stop_heads")
    if heads:
        return [str(head) for head in heads]
    return [str(training_config.get("early_stop_head", "rank_20d"))]


def monitored_metric_key(heads: list[str], early_stop_metric: str) -> str:
    """The history key of the monitored metric. One head keeps the pre-V6.7.2 key exactly; several join with '+'."""
    suffix = "_non_overlapping_mean_ic" if early_stop_metric == "rank_ic_non_overlapping" else "_mean_ic"
    return f"validation_{'+'.join(heads)}{suffix}"


def composite_head_metric(head_results: dict[str, dict | None], heads: list[str]) -> float | None:
    """The mean of the listed heads' `mean_ic`; None when any head has none or a non-finite one (a missing IC is not a zero)."""
    values = []
    for head in heads:
        result = head_results.get(head)
        value = None if not result else result.get("mean_ic")
        if value is None or not np.isfinite(float(value)):
            return None
        values.append(float(value))
    return sum(values) / len(values) if values else None


def neighbourhood_average(states: dict[int, dict[str, Any]], best_epoch: int, half_width: int) -> tuple[dict[str, Any], list[int]]:
    """The elementwise mean of the stored epoch states within `half_width` epochs of `best_epoch` (V6.7.2, SWA around the best epoch).
    Non-float tensors keep the best epoch's value. Returns the averaged state and the epochs it averaged."""
    if best_epoch not in states:
        raise ValueError(f"the best epoch {best_epoch} has no stored state")
    epochs = sorted(epoch for epoch in states if abs(epoch - best_epoch) <= max(int(half_width), 0))
    averaged = {}
    for key, value in states[best_epoch].items():
        if torch.is_floating_point(value):
            averaged[key] = torch.stack([states[epoch][key] for epoch in epochs]).mean(dim=0)
        else:
            averaged[key] = value.clone()
    return averaged, epochs


class EpochStateWindow:
    """The epoch states SWA "around_best" needs: the trailing `half_width` epochs before the current best and up to `half_width` after
    it. `observe` is called once per epoch, after the best-epoch decision. Its state survives a checkpoint (`to_state`/`from_state`)."""

    def __init__(self, half_width: int) -> None:
        self.half_width = max(int(half_width), 0)
        self.recent: list[tuple[int, dict[str, Any]]] = []
        self.best_epoch: int | None = None
        self.kept: dict[int, dict[str, Any]] = {}

    def observe(self, epoch: int, state: dict[str, Any], *, is_best: bool) -> None:
        clone = {key: value.detach().clone() for key, value in state.items()}
        self.recent = [*self.recent, (epoch, clone)][-(self.half_width + 1):]
        if is_best:
            self.best_epoch = epoch
            self.kept = {past: past_state for past, past_state in self.recent if past >= epoch - self.half_width}
        elif self.best_epoch is not None and epoch <= self.best_epoch + self.half_width:
            self.kept[epoch] = clone

    def average(self) -> tuple[dict[str, Any] | None, list[int]]:
        if self.best_epoch is None:
            return None, []
        return neighbourhood_average(self.kept, self.best_epoch, self.half_width)

    def to_state(self) -> dict[str, Any]:
        return {"half_width": self.half_width, "recent": self.recent, "best_epoch": self.best_epoch, "kept": self.kept}

    @classmethod
    def from_state(cls, state: dict[str, Any] | None, half_width: int) -> EpochStateWindow:
        window = cls(half_width)
        if state:
            window.recent, window.best_epoch, window.kept = list(state["recent"]), state["best_epoch"], dict(state["kept"])
        return window


class EarlyStopMonitor:
    """What early stopping watches, shared by train_sequence.py and train_multitask.py. `early_stop_metric` "rank_ic" is the daily
    rank IC of every validation date; "rank_ic_non_overlapping" every head's stride (about 18-27 dates on a one-year split). With
    `early_stop_heads` the monitored value is the mean over those heads (V6.7.2). `log_epoch_daily_ic` keeps every epoch's daily IC
    series per head for `stack_diagnostics.selection_noise`. `rank_ic` is train.compute_rank_ic."""

    def __init__(self, training_config: dict[str, Any], head_specs: dict[str, Any], horizon_head_config: dict[str, Any], rank_ic: Any) -> None:
        self.metric = str(training_config.get("early_stop_metric", "rank_ic"))
        self.heads = early_stop_heads(training_config)
        self.smoothing = int(training_config.get("early_stop_smoothing_epochs", 1))
        self.active = self.metric in ("rank_ic", "rank_ic_non_overlapping") and all(
            head in horizon_head_config and head in head_specs and horizon_head_config[head].get("enabled", True) for head in self.heads
        )
        self.key = monitored_metric_key(self.heads, self.metric)
        self.log_daily = bool(training_config.get("log_epoch_daily_ic", False))
        self.daily_rows: list[dict[str, Any]] = []
        self._specs, self._rank_ic = head_specs, rank_ic

    def stride(self, head: str) -> int:
        return int(self._specs[head][2]) if self.metric == "rank_ic_non_overlapping" else 1

    def measure(self, outputs: dict[str, Any], targets: dict[str, Any], dates: Any) -> tuple[float | None, dict[str, dict]]:
        results = {head: self._rank_ic(outputs[head], targets[head], dates, non_overlapping_stride=self.stride(head)) for head in self.heads}
        return composite_head_metric(results, self.heads), results

    def record(self, epoch: int, history_entry: dict[str, Any], outputs: dict[str, Any], targets: dict[str, Any], dates: Any) -> None:
        """Adds the epoch's monitored value to `history_entry` (and keeps its daily IC when logging)."""
        if not self.active:
            return
        value, results = self.measure(outputs, targets, dates)
        if value is not None:
            history_entry[self.key] = value
        if self.metric == "rank_ic" and "rank_20d" in results:
            history_entry["validation_rank_20d_mean_ic"] = results["rank_20d"]["mean_ic"]
        if self.log_daily:
            for head in self.heads:
                daily = results[head] if self.stride(head) == 1 else self._rank_ic(outputs[head], targets[head], dates, non_overlapping_stride=1)
                self.daily_rows.append({"epoch": int(epoch), "head": head, "ic_values": [float(value) for value in daily["ic_values"]]})

    def candidate(self, history: list[dict], validation_loss: float) -> float:
        """The value the best-epoch rule compares: the smoothed monitored IC, or minus the validation loss without one."""
        if self.active:
            smoothed = smoothed_metric(history, self.key, self.smoothing)
            if smoothed is not None:
                return smoothed
        return -float(validation_loss)

    def raw_value(self, history: list[dict], epoch: int) -> float | None:
        """The unsmoothed monitored value the history holds for `epoch`."""
        return next((entry.get(self.key) for entry in history if entry.get("epoch") == epoch), None)

    def write_daily(self, path: Any) -> None:
        """epoch_daily_ic.csv in long form (epoch, head, date_index, ic); nothing when not logging."""
        if not self.daily_rows:
            return
        rows = [{"epoch": row["epoch"], "head": row["head"], "date_index": index, "ic": value}
                for row in self.daily_rows for index, value in enumerate(row["ic_values"])]
        pd.DataFrame(rows, columns=["epoch", "head", "date_index", "ic"]).to_csv(path, index=False, lineterminator="\n")


class SwaController:
    """Weight averaging for both trainers. Mode "fixed" (the default, unchanged) averages every epoch from `start_epoch_fraction` of
    the maximum and replaces the early-stopped weights; early stopping usually ends the run first, so it rarely averages anything.
    Mode "around_best" (V6.7.2) averages the epochs within `half_width` of the best epoch and keeps the average only when its
    validation metric is at least the best epoch's."""

    def __init__(self, training_config: dict[str, Any], max_epochs: int) -> None:
        config = training_config.get("swa", {})
        self.enabled = bool(config.get("enabled", False))
        self.mode = str(config.get("mode", "fixed"))
        if self.mode not in ("fixed", "around_best"):
            raise ValueError(f"unknown swa.mode {self.mode!r}: fixed or around_best")
        self.half_width = int(config.get("half_width", 2))
        fraction = float(config.get("start_epoch_fraction", 0.7))
        self.start_epoch = max(1, int(round(max_epochs * fraction))) if self.enabled and self.mode == "fixed" else None
        self.state: dict[str, Any] | None = None
        self.count = 0
        self.window = EpochStateWindow(self.half_width) if self.enabled and self.mode == "around_best" else None

    def observe(self, epoch: int, model_state: dict[str, Any], *, is_best: bool) -> None:
        if self.start_epoch is not None and epoch >= self.start_epoch:
            self.state, self.count = swa_accumulate(self.state, model_state, self.count)
        if self.window is not None:
            self.window.observe(epoch, model_state, is_best=is_best)

    def checkpoint(self) -> dict[str, Any]:
        return {"swa_state": self.state, "swa_count": self.count, "swa_window": self.window.to_state() if self.window is not None else None}

    def restore(self, saved: dict[str, Any]) -> None:
        self.state, self.count = saved["swa_state"], saved["swa_count"]
        if self.window is not None:
            self.window = EpochStateWindow.from_state(saved.get("swa_window"), self.half_width)

    def finalize(self, best_state: dict[str, Any] | None, evaluate: Any, best_metric: float | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """The weights to keep and the report for the training metrics. `evaluate(state)` gives a state's validation metric."""
        report: dict[str, Any] = {"enabled": self.enabled, "epochs_averaged": self.count if self.enabled else 0}
        if self.window is None:
            return (swa_finalize(self.state) if self.enabled and self.state is not None else best_state), report
        averaged, epochs = self.window.average()
        report.update(mode="around_best", candidate_epochs=epochs, kept=False, epochs_averaged=0)
        if averaged is None or len(epochs) < 2:
            return best_state, report
        metric = evaluate(averaged)
        report.update(averaged_metric=metric, best_epoch_metric=best_metric)
        if metric is not None and best_metric is not None and metric >= best_metric:
            report.update(kept=True, epochs_averaged=len(epochs))
            return averaged, report
        return best_state, report


def auxiliary_loss(model: nn.Module) -> torch.Tensor | None:
    """A model's extra training loss (the MoE heads' load balance), or None for a model without one."""
    method = getattr(model, "auxiliary_loss", None)
    return method() if callable(method) else None


def is_new_best_epoch(
    candidate_metric: float,
    best_metric_so_far: float,
    epoch: int,
    min_epoch: int = 3,
) -> bool:
    """Shared early-stopping decision for every direction-classification
    trainer (train_model/_train_expert_classifier here; train_multitask.py/
    train_sequence.py/train_gating.py call this too). Monitors a SKILL
    metric (validation balanced_accuracy - higher is better), not raw
    validation loss.

    Root cause this fixes (development/Problems.md): with near-flat logits,
    validation BCE loss was observed lowest at epoch 1 and rising every
    epoch after - so the old "epoch with min validation loss" rule shipped
    best_epoch=1 for the baseline, multitask AND sequence models alike: the
    checkpoint shipped was essentially the random initialization. Loss and
    balanced-accuracy are not the same surface - the network can still
    improve its decision boundary (balanced-accuracy) for a few epochs even
    while its calibration (BCE loss) degrades, which is exactly what a
    near-noise label produces. `min_epoch` additionally refuses to
    ship an epoch-1/2 checkpoint at all (returns False for epoch <
    min_epoch), forcing at least a few real gradient updates before any
    checkpoint becomes eligible, so a network that never improves past its
    initialization is at least given the chance to."""
    if epoch < min_epoch:
        return False
    return candidate_metric > best_metric_so_far


# ---------------------------------------------------------------------------
# V5.1 Phase 3 (items 1, 10, 11) - cross-sectional date batching, so a
# training batch is a set of WHOLE dates (every asset trading that day)
# rather than a random row sample - the ranking losses below need this to
# compute a per-date rank/softmax, exactly the same grouping
# build_cross_sectional_rank_targets()/_rank_ic_from_arrays() already use
# offline. Pure numpy, no torch - fully unit-testable without a model.
# ---------------------------------------------------------------------------


def build_cross_sectional_date_batches(
    dates: np.ndarray, *, batch_dates: int, min_group_size: int, shuffle: bool, seed: int
) -> list[np.ndarray]:
    """Groups row indices by date, drops dates with fewer than
    min_group_size rows (same "too few names is meaningless" rationale as
    build_cross_sectional_rank_targets()'s min_universe_size), then packs
    `batch_dates` whole dates per batch. Returns a list of row-index arrays
    (dtype int64) - each array is one training batch's row selection into
    the ORIGINAL `dates` array (and, by extension, into a parallel
    features/targets tensor built in the same row order).

    shuffle=True shuffles the DATE order (not rows within a date - every
    row of a kept date always lands in the same batch as its peers) with a
    seeded RNG, so batch composition is reproducible per (seed, epoch).
    shuffle=False keeps dates in their natural sorted order - deterministic,
    used by validation/backtest passes that iterate the whole split once.

    batch_dates <= 0 is treated as 1 (never an empty/negative batch)."""
    batch_dates = max(int(batch_dates), 1)
    frame = pd.DataFrame({"date": np.asarray(dates), "row": np.arange(len(dates))})
    group_sizes = frame.groupby("date")["row"].transform("size")
    eligible = frame[group_sizes >= min_group_size]

    unique_dates = eligible["date"].unique().tolist()
    if shuffle:
        rng = np.random.default_rng(seed)
        rng.shuffle(unique_dates)
    else:
        unique_dates = sorted(unique_dates)

    rows_by_date = {date_value: group["row"].to_numpy(dtype=np.int64) for date_value, group in eligible.groupby("date")}

    batches: list[np.ndarray] = []
    for start in range(0, len(unique_dates), batch_dates):
        chunk_dates = unique_dates[start : start + batch_dates]
        batch_rows = np.concatenate([rows_by_date[date_value] for date_value in chunk_dates])
        batches.append(batch_rows)
    return batches


class CrossSectionalDateBatchSampler(Sampler[list[int]]):
    """torch Sampler wrapper around build_cross_sectional_date_batches() -
    yields one list[int] (row indices) per whole-date batch, for use as
    DataLoader's `batch_sampler`. set_epoch() re-derives the shuffle seed
    per epoch (seed + epoch) so batch composition varies epoch to epoch
    the same way a random-sampling DataLoader's shuffle=True already does,
    while every batch still contains only whole dates."""

    def __init__(self, dates: np.ndarray, *, batch_dates: int, min_group_size: int, shuffle: bool, seed: int) -> None:
        self.dates = np.asarray(dates)
        self.batch_dates = batch_dates
        self.min_group_size = min_group_size
        self.shuffle = shuffle
        self.seed = seed
        self.epoch = 0

    def set_epoch(self, epoch: int) -> None:
        self.epoch = epoch

    def _batches(self) -> list[np.ndarray]:
        return build_cross_sectional_date_batches(
            self.dates,
            batch_dates=self.batch_dates,
            min_group_size=self.min_group_size,
            shuffle=self.shuffle,
            seed=self.seed + self.epoch,
        )

    def __iter__(self):
        for batch in self._batches():
            yield batch.tolist()

    def __len__(self) -> int:
        return len(self._batches())


def build_date_group_ids(dates: np.ndarray) -> np.ndarray:
    """Dense integer group id per row (0, 1, 2, ... one id per unique date,
    in sorted-date order) - the ranking losses below scatter/loop by this
    id rather than the raw date value (a torch.Tensor of ids is simpler to
    index with than a tensor of dates/strings). Pure numpy, int64."""
    _, inverse = np.unique(np.asarray(dates), return_inverse=True)
    return inverse.astype(np.int64)


def select_device(prefer: str = "auto") -> str:
    """'cpu', or 'cuda' when asked for (or 'auto') and torch sees one. A GPU is always opt-in: trainers pass --device, the lab its train.device."""
    from retraining.compute import DEVICES, ComputeOptions, resolve_device

    if prefer not in DEVICES:
        raise ValueError(f"unknown device {prefer!r}; expected one of {', '.join(DEVICES)}")
    return resolve_device(ComputeOptions(device=prefer), torch)
