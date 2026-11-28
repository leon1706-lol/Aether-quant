"""The V6.7.2 model-stack round as rules and verdicts (R-DIAG1, R-STACK1, R-STACK1-CONFIRM, R-INSTALL4, R-EX1).

The rules are written once (`model_book_round.write_rules`) and recorded in the vault before any score. Every verdict here is a pure
function of numbers a stage already wrote, so a decision can be re-derived from the evidence files alone. The trial overlays are JSON
merge patches (RFC 7386, `merge_patch`) on the trainer's section of `config.json`.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

CLASSES = ("equity", "bond", "forex", "crypto")
PHASE = "v672"

# Protocol P2: the screen's own splits of g0007's dataset. Early stopping reads 2021, the score reads 2022-01..2023-06, and nothing
# after 2023-06-30 is read by the screen.
P2_WINDOWS = {
    "training": {"start": "2014-12-01", "end": "2020-12-31"},
    "validation": {"start": "2021-01-01", "end": "2021-12-31"},
    "backtest": {"start": "2022-01-01", "end": "2023-06-30"},
}
P2_PURGE_CALENDAR_DAYS = 28
SELECTION_WINDOW = ("2022-01-01", "2023-06-30")
VERIFICATION_WINDOW = ("2023-07-01", "2026-11-02")

CLAUSES = {"ic_margin": 0.01, "min_classes_non_negative": 3, "min_hac_t": 2.0}
HAC_LAGS = 20  # daily IC of a 20-session label: consecutive values share 19 of 20 days
NON_OVERLAPPING = {"stride": 20, "lags": 4}
VERIFICATION_SEEDS = (1, 2)
CONFIRM_PER_FAMILY = 2
BOOTSTRAP = {"block": 20, "draws": 2000, "seed": 0}
INSTALL4 = {"pin_run": "2026-11-16_16-25-28", "pin_sharpe": 0.571, "band_cap": 0.05, "max_drawdown": 0.15, "ic_p05_floor": 0.0}
EX1 = {"ic_margin": 0.01}
RANK_HEADS = ("rank_20d", "rank_5d", "sector_neutral_rank_20d")

FAMILY_SECTION = {"seq": "sequence_training", "mt": "multitask_training"}
FAMILY_TABLE = {"seq": "ml_a1", "mt": "ml_a2"}
FAMILY_EARLY_STOP_HEADS = {"seq": ["rank_20d", "rank_5d"], "mt": ["sector_neutral_rank_20d"]}


def fixed_training(family: str) -> dict[str, Any]:
    """F: today's recipe with the three training fixes (daily early stopping, the traded heads, SWA around the best epoch)."""
    return {"early_stop_metric": "rank_ic", "early_stop_heads": list(FAMILY_EARLY_STOP_HEADS[family]),
            "swa": {"enabled": True, "mode": "around_best", "half_width": 2}}


_MOE_LEARNED = {"moe": {"enabled": True, "gate": "learned", "experts": 4, "heads": list(RANK_HEADS), "balance_weight": 0.01}}
_MOE_CLASS = {"moe": {"enabled": True, "gate": "asset_class", "heads": list(RANK_HEADS), "classes": list(CLASSES)}}
_STRONG_REG = {"learning_rate": 0.0002, "weight_decay": 0.05}
_SAM = {"optimizer": "sam_adamw", "sam_rho": 0.05}

# id -> (family, category, change on top of F, ranking objective or None). The controls (category "control") train today's recipe.
SCREEN_TRIALS: dict[str, tuple[str, str, dict[str, Any], str | None]] = {
    "S00": ("seq", "control", {}, None),
    "S01": ("seq", "training", {}, None),
    "S02": ("seq", "loss", {}, "listnet"),
    "S03": ("seq", "loss", {}, "ic_pearson"),
    "S04": ("seq", "loss", {}, "ls_sharpe"),
    "S05": ("seq", "loss", {}, "class_balanced"),
    "S06": ("seq", "loss", {}, "cost_aware"),
    "S07": ("seq", "optimizer", _STRONG_REG, None),
    "S08": ("seq", "optimizer", _SAM, None),
    "S09": ("seq", "optimizer", {"optimizer": "radam_lookahead", "lookahead_k": 5, "lookahead_alpha": 0.5}, None),
    "S10": ("seq", "depth", {"channels": [64, 64, 64, 64], "residual": True}, None),
    "S11": ("seq", "depth", {"channels": [64, 64]}, None),
    "S12": ("seq", "depth", {"channels": [16, 16]}, None),
    "S13": ("seq", "moe", _MOE_LEARNED, None),
    "S14": ("seq", "moe", _MOE_CLASS, None),
    "M00": ("mt", "control", {}, None),
    "M01": ("mt", "training", {}, None),
    "M02": ("mt", "optimizer", _STRONG_REG, None),
    "M03": ("mt", "optimizer", _SAM, None),
    "M04": ("mt", "depth", {"hidden_layers": [128, 128, 64], "residual": True, "dropout": 0.3}, None),
    "M05": ("mt", "depth", {"hidden_layers": [32]}, None),
    "M06": ("mt", "moe", _MOE_LEARNED, None),
    "M07": ("mt", "moe", _MOE_CLASS, None),
}
CONTROLS = {"seq": "S00", "mt": "M00"}
FIXED = {"seq": "S01", "mt": "M01"}
TRAIN_ORDER = ("S00", "M00", "S01", "M01", *sorted(name for name in SCREEN_TRIALS if name not in ("S00", "M00", "S01", "M01")))

RULES_TEXT = {
    "R-DIAG1": (
        "Diagnostic only. It reads the installed models, g0007 and R-LOSS1's L0 on the selection window 2022-01-01..2023-06-30 and their "
        "training metrics, never a date from 2023-07-01 on. It reports whether the regime experts and the gate can reach a traded position, "
        "the early-stopping selection noise, collapsed heads, gate entropy and expert use, and the information funnel from head IC to table "
        "IC to book Sharpe. It selects nothing and counts no trial."
    ),
    "R-STACK1": (
        "23 counted trials (ids, families and changes in screen_trials), each trained once (seed 0, low memory profile) on g0007's dataset "
        "resplit as protocol P2: train 2014-12-01..2020-12-31, early stopping on 2021, the score on 2022-01-01..2023-06-30, rows within 28 "
        "calendar days before a boundary purged, nothing after 2023-06-30 read. The sequence family scores ml_a1 (the mean of the date's "
        "percentile ranks of rank_20d and rank_5d), the multitask family ml_a2 (sector_neutral_rank_20d). The score: for each class (equity, "
        "bond, forex, crypto) the mean daily Spearman IC against the forward 20-session return (at least 3 names), their mean (mean class IC), "
        "and the Newey-West t (lag 20) of the daily mean of the class ICs. The stride-20 version is reported only. C0 (S00, M00) trains "
        "today's recipe; F (S01, M01) adds daily early stopping on the traded heads and SWA around the best epoch; every other trial is F plus "
        "one change. A trial survives iff (i) its mean class IC >= its family's F + 0.01 (F itself: >= C0 + 0.01), (ii) >= its family's C0 + "
        "0.01, (iii) at least 3 of 4 classes have IC >= 0, and (iv) its t >= 2.0. A trial that fails to train twice scores None and fails. "
        "Disclosure: the scaled inputs carry g0007's scaler, fit on rows to 2021-12-31 (the early-stop year, no score row)."
    ),
    "R-STACK1-CONFIRM": (
        "Per family, the up to 2 best survivors (by mean class IC, ties by t) and F are retrained with seeds 1 and 2 (role verification, not "
        "counted). A survivor is confirmed iff its three-seed mean passes (i), (iii) and (iv) against F's three-seed mean. If a family has 2 "
        "confirmed survivors of different categories, K (F plus both changes, counted) trains seeds 0-2 and is confirmed iff its three-seed "
        "mean passes (i), (iii) and (iv) against the better single's. E (counted) averages the raw head outputs of the 3 seeds of the family's "
        "best confirmed model, or of F when none is confirmed, and is confirmed iff it passes (i), (iii) and (iv) against that model's three-seed "
        "mean. The family winner is the confirmed entry with the highest three-seed mean (E's own score for E); with none, the family keeps "
        "the installed recipe. With no winner in either family the phase installs nothing."
    ),
    "R-INSTALL4": (
        "The winning recipe is retrained as a full stack (walk-forward to 2023-06-30, then the final models), candidate g0008. Its table T is "
        "the winning family's (ml_a1 or ml_a2; with both, the higher three-seed selection IC). Install iff (a) on 2023-07-01..2026-11-02 the "
        "daily class-mean IC of g0008's T minus the installed ml_a1's has a stationary block bootstrap (block 20, 2000 draws, seed 0) 5th "
        "percentile > 0 and at least 3 of 4 classes have IC >= 0; (b) the book trial (b03, inverse_vol every 20 sessions, unchanged caps and "
        "forex guard, on g0008's T; one counted trial) in the shipped 70/30 blend runs in Lean with a clean engine log and a finished "
        "teardown; (c) its Lean Sharpe >= 0.571 - band, band = min(0.05, the bootstrap SE of the Sharpe difference of its daily returns "
        "against the pin 2026-11-16_16-25-28's, the same days resampled together); and (d) max drawdown <= 15%. Otherwise nothing changes."
    ),
    "R-EX1": (
        "The two example models (example-crypto-mlp, example-crypto-seq) are rebuilt twice from scripts/build_example_models.py: as today, and "
        "with F (daily early stopping on rank_20d, the head their model card reports, and SWA around the best epoch) plus the family winner's "
        "change when it applies to the examples' six inputs (an asset-class gate does not; F alone otherwise or with no winner). A new model "
        "replaces the old iff its model card's backtest rank IC (20 sessions) is >= the old's + 0.01; adopting it makes that recipe the builder's "
        "default for the next release. Not counted in N: the example models never trade."
    ),
}


# R-MOE1 (owner's choice, 2026-11-28): the legacy mixture of experts as one counted book trial, judged by R-INSTALL4's clauses against
# the installed g0008 book. Written before any of its scores (ml/evaluation/v672/moe1/rules.json, vault v672-moe1-rules).
MOE1 = {"pin_run": "2026-11-26_13-33-01", "pin_sharpe": 0.563, "slot": "ml_a1", "table": "ml_x1", "signal": "ml_m1",
        "baseline_scores": "ml/evaluation/v672/scores/long_a1.csv", "window": list(VERIFICATION_WINDOW), "trial_id": "v672_moe1_ml_x1"}
MOE1_RULES = (
    "One counted trial of the legacy mixture of experts as a score of the model book. Signal ml_m1: on every row of the installed dataset "
    "(ml/datasets/full_dataset.csv, g0008's scaler) in the config's universe, the four installed regime experts' up-probabilities from their "
    "model_weights.json exports (inference/exported_model.run_exported_models_across_symbols, the call main.py makes live), blended by the "
    "hand-written gate (moe/gating.build_gating_decision without the baseline and without the learned gate, as phase_v2.gating_network sets "
    "it, its disabled_experts excluded) on the row's regime one-hots: the sum of each expert's gate weight times its probability over the "
    "experts with a probability, divided by those weights' sum; no score where no expert has one or every weight is 0. Trial table ml_x1: "
    "per row the mean of the date's percentile ranks of g0008's installed ml_a1 (inst_a1) and ml_m1, on the rows both score. Window "
    "2023-07-01..2026-11-02. It is wired into the decisions iff R-INSTALL4's clauses hold against the installed book: (a) the daily "
    "class-mean IC (forward 20-session return, at least 3 names per class) of ml_x1 minus the installed ml_a1's "
    "(ml/evaluation/v672/scores/long_a1.csv) has a stationary block bootstrap (block 20, 2000 draws, seed 0) 5th percentile > 0, and at "
    "least 3 of 4 classes have ml_x1 IC >= 0; (b) b03 as frozen in V6.6.9 with ml_x1 in its ml_a1 slot (ml_a2 and ml_a3 as installed), in "
    "the shipped 70/30 blend (the one counted trial), runs in Lean (aq backtest --no-publish, only if (a) passes) with a clean engine log "
    "and a finished teardown; (c) its Lean Sharpe >= 0.563 (the pin 2026-11-26_13-33-01) - band, band = min(0.05, the bootstrap SE of the "
    "Sharpe difference of the two runs' daily returns, the same days resampled together); and (d) max drawdown <= 15%. On a pass "
    "phase_v2.model_book.legacy_moe turns on (the owner's instruction to wire it into the decisions) and the README pin moves to the run; "
    "otherwise it stays off and the owner decides. Reported only: ml_m1's own class IC and the stride-20 IC. Disclosure: the window was read "
    "before (R-INSTALL4 judged g0008 on it), so it is not a fresh holdout; the experts trained on 2014-12-01..2021-12-31 and stopped early "
    "on 2022-01-01..2023-06-30, but the gate's quality and performance weights read their backtest-split metrics (2023-07-01..2025-06-30): "
    "one scalar per expert from inside the window, as live reads them."
)


def moe1_rules_payload(*, written: str) -> dict[str, Any]:
    """R-MOE1's rules, fixed before any of its scores."""
    return {"written": written, "phase": PHASE, "round": "R-MOE1", "moe1": dict(MOE1), "bootstrap": dict(BOOTSTRAP), "install4": dict(INSTALL4),
            "rules": {"R-MOE1": MOE1_RULES}}


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch: a dict patch merges key by key (None deletes), anything else replaces. Never mutates its inputs."""
    if not isinstance(patch, Mapping):
        return copy.deepcopy(patch)
    result = copy.deepcopy(dict(target)) if isinstance(target, Mapping) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def trial_overlay(trial: str, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The trainer-section patch of a screen trial: nothing for a control, F plus the trial's change otherwise (plus `extra`)."""
    family, category, change, _objective = SCREEN_TRIALS[trial]
    if category == "control":
        return dict(extra or {})
    return merge_patch(merge_patch(fixed_training(family), change), dict(extra or {}))


def trial_config(base_config: Mapping[str, Any], trial: str, *, extra: Mapping[str, Any] | None = None, windows: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The config a screen trial trains with: `base_config` with P2's windows (or `windows`) and the trial's overlay on its trainer section."""
    family = SCREEN_TRIALS[trial][0]
    config = copy.deepcopy(dict(base_config))
    phase1 = config.setdefault("phase1", {})
    phase1["windows"] = merge_patch(phase1.get("windows", {}), dict(windows or P2_WINDOWS))
    section = config.setdefault("phase_v2", {}).setdefault("retraining", {})
    section[FAMILY_SECTION[family]] = merge_patch(section.get(FAMILY_SECTION[family], {}), trial_overlay(trial, extra))
    return config


def rules_payload(*, written: str) -> dict[str, Any]:
    """Everything V6.7.2 fixes before a score exists."""
    return {
        "written": written, "phase": PHASE, "p2_windows": P2_WINDOWS, "p2_purge_calendar_days": P2_PURGE_CALENDAR_DAYS,
        "selection_window": list(SELECTION_WINDOW), "verification_window": list(VERIFICATION_WINDOW), "clauses": dict(CLAUSES),
        "hac_lags": HAC_LAGS, "non_overlapping": dict(NON_OVERLAPPING), "verification_seeds": list(VERIFICATION_SEEDS),
        "confirm_per_family": CONFIRM_PER_FAMILY, "bootstrap": dict(BOOTSTRAP), "install4": dict(INSTALL4), "ex1": dict(EX1),
        "family_table": dict(FAMILY_TABLE), "screen_trials": {name: {"family": spec[0], "category": spec[1], "overlay": trial_overlay(name),
                                                                       "objective": spec[3]} for name, spec in SCREEN_TRIALS.items()},
        "train_order": list(TRAIN_ORDER), "rules": dict(RULES_TEXT),
    }


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def mean_class_ic(score: Mapping[str, Any] | None) -> float | None:
    """The mean of the four classes' IC of a score; None unless every class has a finite IC."""
    class_ic = (score or {}).get("class_ic") or {}
    values = [_finite(class_ic.get(name)) for name in CLASSES]
    if any(value is None for value in values):
        return None
    return sum(values) / len(values)  # type: ignore[arg-type]


def table_scores(frame: Any, heads: Sequence[str]) -> Any:
    """A score per row from raw head outputs: the mean over `heads` of each date's percentile rank (ml_a1 for rank_20d and rank_5d);
    one head is ranked the same way, which leaves its per-class Spearman IC unchanged."""
    ranks = [frame.groupby("date")[head].rank(pct=True) for head in heads]
    return sum(ranks) / len(ranks)


def screen_score(frame: Any, asset_class: Mapping[str, str], *, lags: int = HAC_LAGS, min_names: int = 3) -> dict[str, Any]:
    """R-STACK1's score of one trained trial from its score-window rows (columns date, ticker, score, outcome): each class's mean daily
    Spearman IC, the Newey-West t of the daily mean of the class ICs, and the stride-20 version beside it."""
    import pandas as pd

    from evaluation.alpha_behaviour import session_rank_ic
    from evaluation.rank_ic_core import newey_west_t_stat

    score = frame.pivot_table(index="date", columns="ticker", values="score", aggfunc="last").sort_index()
    outcome = frame.pivot_table(index="date", columns="ticker", values="outcome", aggfunc="last").reindex_like(score)

    def summarise(dates: list[Any], hac_lags: int) -> dict[str, Any]:
        daily = {}
        for name in CLASSES:
            members = [ticker for ticker in score.columns if asset_class.get(ticker) == name]
            daily[name] = session_rank_ic(score.loc[dates, members], outcome.loc[dates, members], min_names=min_names) if members else pd.Series(dtype=float)
        class_ic = {name: (float(series.dropna().mean()) if series.notna().any() else None) for name, series in daily.items()}
        pooled = pd.concat(daily, axis=1).mean(axis=1, skipna=True).dropna() if any(len(s) for s in daily.values()) else pd.Series(dtype=float)
        hac_t = float(newey_west_t_stat(pooled.to_numpy(), lags=hac_lags)) if len(pooled) > 1 else None
        return {"class_ic": class_ic, "hac_t": _finite(hac_t), "dates": len(dates), "class_mean_series_mean": float(pooled.mean()) if len(pooled) else None}

    every = list(score.index)
    result = summarise(every, lags)
    result["non_overlapping"] = summarise(every[:: NON_OVERLAPPING["stride"]], NON_OVERLAPPING["lags"])
    result["mean_class_ic"] = mean_class_ic(result)
    return result


def clauses(score: Mapping[str, Any] | None, bars: Sequence[float | None]) -> dict[str, bool]:
    """(i)/(ii) the mean class IC clears every bar + the margin, (iii) at least 3 of 4 classes >= 0, (iv) t >= 2.0. A missing bar fails."""
    mean = mean_class_ic(score)
    class_ic = (score or {}).get("class_ic") or {}
    values = [_finite(class_ic.get(name)) for name in CLASSES]
    non_negative = sum(1 for value in values if value is not None and value >= 0.0)
    hac_t = _finite((score or {}).get("hac_t"))
    return {
        "ic_margin": mean is not None and bool(bars) and all(bar is not None and mean >= bar + CLAUSES["ic_margin"] for bar in bars),
        "classes": non_negative >= CLAUSES["min_classes_non_negative"],
        "hac_t": hac_t is not None and hac_t >= CLAUSES["min_hac_t"],
    }


def screen_gate(scores: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """R-STACK1 over every trial's score: per trial its clauses and whether it survives, the survivors per family, and the bars."""
    bars = {family: {"control": mean_class_ic(scores.get(CONTROLS[family])), "fixed": mean_class_ic(scores.get(FIXED[family]))} for family in CONTROLS}
    trials: dict[str, Any] = {}
    survivors: dict[str, list[str]] = {family: [] for family in CONTROLS}
    for name, (family, category, _change, _objective) in SCREEN_TRIALS.items():
        if category == "control":
            trials[name] = {"family": family, "category": category, "mean_class_ic": bars[family]["control"], "control": True}
            continue
        family_bars = [bars[family]["control"]] if category == "training" else [bars[family]["fixed"], bars[family]["control"]]
        verdict = clauses(scores.get(name), family_bars)
        survives = all(verdict.values())
        trials[name] = {"family": family, "category": category, "mean_class_ic": mean_class_ic(scores.get(name)),
                        "hac_t": _finite((scores.get(name) or {}).get("hac_t")), "clauses": verdict, "survives": survives}
        if survives:
            survivors[family].append(name)
    for family in survivors:
        survivors[family].sort(key=lambda name: (-(trials[name]["mean_class_ic"] or 0.0), -(trials[name]["hac_t"] or 0.0), name))
    return {"bars": bars, "trials": trials, "survivors": survivors,
            "to_confirm": {family: names[:CONFIRM_PER_FAMILY] for family, names in survivors.items()}}


def seed_mean(seed_scores: Sequence[Mapping[str, Any] | None]) -> dict[str, Any] | None:
    """The mean over seeds of each class IC and of the t; None when any seed has no score, a class missing in any seed stays missing."""
    if not seed_scores or any(score is None for score in seed_scores):
        return None
    class_ic: dict[str, float | None] = {}
    for name in CLASSES:
        values = [_finite((score.get("class_ic") or {}).get(name)) for score in seed_scores]  # type: ignore[union-attr]
        class_ic[name] = None if any(value is None for value in values) else sum(values) / len(values)  # type: ignore[arg-type]
    t_values = [_finite(score.get("hac_t")) for score in seed_scores]  # type: ignore[union-attr]
    hac_t = None if any(value is None for value in t_values) else sum(t_values) / len(t_values)  # type: ignore[arg-type]
    result = {"class_ic": class_ic, "hac_t": hac_t, "seeds": len(seed_scores)}
    result["mean_class_ic"] = mean_class_ic(result)
    return result


def confirm_gate(seed_scores: Mapping[str, Sequence[Mapping[str, Any] | None]], to_confirm: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """R-STACK1-CONFIRM's seed step. `seed_scores` holds each retrained entry's scores for seeds 0, 1 and 2. Returns per family F's
    three-seed mean, each candidate's mean and verdict, the confirmed names (best first), and the combination K a family needs."""
    result: dict[str, Any] = {}
    for family, names in to_confirm.items():
        fixed = seed_mean(seed_scores.get(FIXED[family], ()))
        entries = {}
        confirmed = []
        for name in names:
            mean = seed_mean(seed_scores.get(name, ()))
            verdict = clauses(mean, [mean_class_ic(fixed)])
            entries[name] = {"seed_mean": mean, "clauses": verdict, "confirmed": all(verdict.values())}
            if entries[name]["confirmed"]:
                confirmed.append(name)
        confirmed.sort(key=lambda name: (-(entries[name]["seed_mean"]["mean_class_ic"] or 0.0), name))
        categories = [SCREEN_TRIALS[name][1] for name in confirmed]
        combination = confirmed[:2] if len(confirmed) >= 2 and categories[0] != categories[1] else None
        result[family] = {"fixed_seed_mean": fixed, "entries": entries, "confirmed": confirmed, "combination": combination}
    return result


def combination_overlay(names: Sequence[str]) -> dict[str, Any]:
    """K's trainer-section patch: F plus every listed trial's change (and the first listed objective, if any, is passed separately)."""
    family = SCREEN_TRIALS[names[0]][0]
    overlay = fixed_training(family)
    for name in names:
        overlay = merge_patch(overlay, SCREEN_TRIALS[name][2])
    return overlay


def entry_gate(candidate: Mapping[str, Any] | None, reference: Mapping[str, Any] | None) -> dict[str, Any]:
    """K or E against its reference's three-seed mean: (i) with the reference as the bar, (iii), (iv)."""
    verdict = clauses(candidate, [mean_class_ic(reference)])
    return {"clauses": verdict, "confirmed": all(verdict.values()), "mean_class_ic": mean_class_ic(candidate), "reference_mean": mean_class_ic(reference)}


def family_winner(candidates: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The confirmed entry with the highest mean class IC ({name: {"confirmed", "mean_class_ic"}}), ties by name; None when none is."""
    ranked = sorted(((entry["mean_class_ic"], name) for name, entry in candidates.items() if entry.get("confirmed") and _finite(entry.get("mean_class_ic")) is not None),
                    key=lambda item: (-item[0], item[1]))
    return ranked[0][1] if ranked else None


def stationary_paths(starts: np.ndarray, jumps: np.ndarray) -> np.ndarray:
    """The stationary bootstrap's index paths from its draws: `starts` (draws, length) uniform indices below `length`, `jumps` (draws,
    length) whether a step starts a new block. Step 0 always takes its start; a later step takes its start on a jump, else the previous
    index plus one, wrapping at `length`."""
    starts, jumps = np.asarray(starts, dtype=np.int64), np.asarray(jumps, dtype=bool)
    length = starts.shape[1]
    paths = np.empty(starts.shape, dtype=np.int64)
    for step in range(length):
        paths[:, step] = starts[:, step] if step == 0 else np.where(jumps[:, step], starts[:, step], (paths[:, step - 1] + 1) % length)
    return paths


def stationary_bootstrap_indices(length: int, *, block: int, draws: int, seed: int) -> np.ndarray:
    """Politis-Romano stationary bootstrap index paths (draws, length): each step continues the block with probability 1 - 1/block,
    else jumps to a uniform start; indices wrap around (`stationary_paths`)."""
    if length < 1 or block < 1 or draws < 1:
        raise ValueError(f"the bootstrap needs length, block and draws >= 1, got {length}, {block}, {draws}")
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, length, size=(draws, length))
    jumps = rng.random((draws, length)) < 1.0 / block
    return stationary_paths(starts, jumps)


def bootstrap_summary(values: np.ndarray, paths: np.ndarray) -> dict[str, Any]:
    """The mean of `values` and the distribution of their means over `paths`: SE, and the 5th and 95th percentiles (linear interpolation)."""
    means = np.asarray(values, dtype=float)[paths].mean(axis=1)
    return {"mean": float(np.mean(values)), "se": float(means.std(ddof=1)) if len(means) > 1 else 0.0, "p05": float(np.percentile(means, 5)),
            "p95": float(np.percentile(means, 95)), "n": int(len(values))}


def paired_block_bootstrap(diff: Sequence[float], *, block: int = BOOTSTRAP["block"], draws: int = BOOTSTRAP["draws"], seed: int = BOOTSTRAP["seed"]) -> dict[str, Any]:
    """The mean of a daily difference series and its stationary block bootstrap distribution: mean, SE, 5th and 95th percentiles."""
    values = np.asarray([value for value in diff if _finite(value) is not None], dtype=float)
    if len(values) < 2:
        return {"mean": None, "se": None, "p05": None, "p95": None, "n": int(len(values))}
    return bootstrap_summary(values, stationary_bootstrap_indices(len(values), block=block, draws=draws, seed=seed))


def capped_band(se: float, cap: float = INSTALL4["band_cap"]) -> float:
    """R-INSTALL4's band: the bootstrap SE, never wider than `cap`."""
    return float(min(cap, se))


def annualised_sharpe(returns: np.ndarray, periods: int = 252) -> float | None:
    """Mean over standard deviation of daily returns, times sqrt(periods); None without spread."""
    std = float(np.std(returns, ddof=1)) if len(returns) > 1 else 0.0
    return None if std <= 0 or not math.isfinite(std) else float(np.mean(returns) / std * math.sqrt(periods))


def sharpe_band(candidate: Sequence[float], pin: Sequence[float], *, cap: float = INSTALL4["band_cap"], block: int = BOOTSTRAP["block"],
                draws: int = BOOTSTRAP["draws"], seed: int = BOOTSTRAP["seed"]) -> dict[str, Any]:
    """R-INSTALL4's noise band: the bootstrap SE of the Sharpe difference of two aligned daily return series, the same days resampled
    together, capped at `cap`."""
    a, b = np.asarray(candidate, dtype=float), np.asarray(pin, dtype=float)
    if a.shape != b.shape or len(a) < 2 or not (np.isfinite(a).all() and np.isfinite(b).all()):
        raise ValueError("the band needs two finite daily return series of the same length (>= 2)")
    paths = stationary_bootstrap_indices(len(a), block=block, draws=draws, seed=seed)
    deltas = [(annualised_sharpe(a[path]) or 0.0) - (annualised_sharpe(b[path]) or 0.0) for path in paths]
    se = float(np.std(deltas, ddof=1))
    delta = (annualised_sharpe(a) or 0.0) - (annualised_sharpe(b) or 0.0)
    return {"delta": float(delta), "se": se, "band": capped_band(se, cap), "n": int(len(a))}


def ic_test(diff_bootstrap: Mapping[str, Any], class_ic: Mapping[str, Any]) -> dict[str, Any]:
    """R-INSTALL4 (a): the bootstrap 5th percentile of the daily IC difference > 0, and at least 3 of 4 classes with IC >= 0."""
    p05 = _finite(diff_bootstrap.get("p05"))
    values = [_finite(class_ic.get(name)) for name in CLASSES]
    non_negative = sum(1 for value in values if value is not None and value >= 0.0)
    passed = p05 is not None and p05 > INSTALL4["ic_p05_floor"] and non_negative >= CLAUSES["min_classes_non_negative"]
    return {"p05": p05, "classes_non_negative": non_negative, "passed": bool(passed)}


def install4_verdict(ic: Mapping[str, Any], lean: Mapping[str, Any] | None, band: Mapping[str, Any] | None, *,
                     pin_sharpe: float = INSTALL4["pin_sharpe"]) -> dict[str, Any]:
    """R-INSTALL4 from (a)'s result, the Lean run {"completed", "log_clean", "sharpe", "max_drawdown"} and the band (R-MOE1: its own pin)."""
    failed = []
    if not ic.get("passed"):
        failed.append("a")
    lean = lean or {}
    if not (lean.get("completed") and lean.get("log_clean")):
        failed.append("b")
    sharpe, drawdown, width = _finite(lean.get("sharpe")), _finite(lean.get("max_drawdown")), _finite((band or {}).get("band"))
    floor = None if width is None else pin_sharpe - width
    if sharpe is None or floor is None or sharpe < floor:
        failed.append("c")
    if drawdown is None or drawdown > INSTALL4["max_drawdown"]:
        failed.append("d")
    return {"install": not failed, "failed": failed, "sharpe_floor": floor}


EXAMPLE_SECTIONS = {"mt": "multitask_training", "seq": "sequence_training"}


def example_overlay(winner_changes: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """R-EX1's recipe for the example models: per trainer, F on rank_20d (the head the model card reports) plus the family winner's change
    (`winner_changes[family]`, None for no winner) unless it is an asset-class gate, which needs inputs the examples lack."""
    overlay: dict[str, Any] = {}
    for family, section in EXAMPLE_SECTIONS.items():
        recipe = merge_patch(fixed_training(family), {"early_stop_heads": ["rank_20d"]})
        change = dict(winner_changes.get(family) or {})
        if (change.get("moe") or {}).get("gate") == "asset_class":
            change = {}
        overlay[section] = merge_patch(recipe, change)
    return overlay


def ex1_verdict(old_ic: float | None, new_ic: float | None) -> dict[str, Any]:
    """R-EX1 for one example model: the new one replaces the old iff its backtest rank IC >= the old's + 0.01."""
    old, new = _finite(old_ic), _finite(new_ic)
    adopt = old is not None and new is not None and new >= old + EX1["ic_margin"]
    return {"old_ic": old, "new_ic": new, "adopt": bool(adopt)}
