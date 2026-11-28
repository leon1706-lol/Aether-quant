"""Where the model stack loses information (V6.7.2, R-DIAG1): pure diagnostics of trained models, their training runs and the
mixture of experts, for `aq stack diagnose` and `scripts/v672_research.py diagnose`.

Nothing here selects or counts a trial. Each function reads what a trainer or a scorer already wrote:
- `epoch_selection_report`: what early stopping chose, on how many dates, and the train-against-validation IC gap per head;
- `selection_noise`: how often a bootstrap of the validation dates would have chosen the same epoch;
- `head_dispersion`: collapsed heads (no cross-sectional spread, a direction head that is always one side);
- `gate_report`: a mixture's gate entropy, expert use and each expert's IC;
- `table_ic_report`: the per-class IC of score tables (daily and stride-20, Newey-West t);
- `legacy_moe_reachability`: whether the regime experts and the gate can reach a traded position under a config;
- `information_funnel`: head IC, then table IC, then book Sharpe, per class.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

CLASSES = ("equity", "bond", "forex", "crypto")
RANK_HEADS = ("rank_5d", "rank_20d", "sector_neutral_rank_20d", "residual_rank_5d", "residual_rank_20d")


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def epoch_selection_report(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """One `*_training_metrics.json`: the chosen epoch, how long the run went, what early stopping watched and on how many dates,
    SWA's record, and per rank head the train, validation and backtest IC with the train-minus-validation gap."""
    recipe = metrics.get("training_recipe") or {}
    metric = str(recipe.get("early_stop_metric", "rank_ic"))
    heads = list(recipe.get("early_stop_heads") or [recipe.get("early_stop_head", "rank_20d")])
    suffix = "_ic_non_overlapping" if metric == "rank_ic_non_overlapping" else "_ic"
    validation = metrics.get("validation") or {}
    monitored_dates = [int((validation.get(f"{head}{suffix}") or {}).get("num_dates") or 0) for head in heads]
    by_head = {}
    for head in RANK_HEADS:
        values = {split: _finite(((metrics.get(split) or {}).get(f"{head}_ic") or {}).get("mean_ic")) for split in ("train", "validation", "backtest")}
        if all(value is None for value in values.values()):
            continue
        gap = None if values["train"] is None or values["validation"] is None else values["train"] - values["validation"]
        by_head[head] = {**values, "train_minus_validation": gap}
    history = metrics.get("history") or []
    best = metrics.get("best_epoch")
    return {
        "version": metrics.get("version_id"), "best_epoch": best, "epochs_ran": metrics.get("epochs_ran", len(history)),
        "stopped_at_first_eligible_epochs": best is not None and int(best) <= 5,
        "early_stop": {"metric": metric, "heads": heads, "dates_per_epoch": min(monitored_dates) if monitored_dates else 0,
                       "smoothing_epochs": recipe.get("early_stop_smoothing_epochs")},
        "swa": recipe.get("swa"), "heads": by_head,
    }


def monitored_history(metrics: Mapping[str, Any]) -> list[tuple[int, float]]:
    """(epoch, monitored validation IC) from a run's history: the first `validation_*_ic` key each entry carries."""
    rows = []
    for entry in metrics.get("history") or []:
        key = next((name for name in entry if name.startswith("validation_") and name.endswith("_ic")), None)
        value = _finite(entry.get(key)) if key else None
        if value is not None:
            rows.append((int(entry["epoch"]), value))
    return rows


def selection_noise(epoch_daily_ic: pd.DataFrame, *, chosen_epoch: int, block: int = 20, draws: int = 1000, seed: int = 0) -> dict[str, Any]:
    """`epoch_daily_ic` has one row per epoch (index: epoch) and one column per validation date (that date's IC). Resamples the dates in
    blocks, takes each draw's best epoch (by mean IC), and reports how often each epoch wins and how often the chosen one does."""
    from evaluation.stack_round import stationary_bootstrap_indices

    matrix = epoch_daily_ic.sort_index().to_numpy(dtype=float)
    epochs = [int(epoch) for epoch in epoch_daily_ic.sort_index().index]
    if matrix.ndim != 2 or matrix.shape[0] < 2 or matrix.shape[1] < 2:
        return {"draws": 0, "chosen_epoch": chosen_epoch, "chosen_share": None, "wins": {}}
    matrix = np.nan_to_num(matrix, nan=0.0)
    winners = np.array(epoch_wins(matrix, stationary_bootstrap_indices(matrix.shape[1], block=block, draws=draws, seed=seed), epochs))
    wins = {epoch: float(np.mean(winners == epoch)) for epoch in epochs if np.any(winners == epoch)}
    full_sample = epochs[int(np.argmax(matrix.mean(axis=1)))]
    return {"draws": int(draws), "chosen_epoch": int(chosen_epoch), "chosen_share": wins.get(int(chosen_epoch), 0.0), "full_sample_best": full_sample,
            "distinct_winners": len(wins), "wins": wins}


def epoch_wins(matrix: np.ndarray, paths: np.ndarray, epochs: Sequence[int]) -> list[int]:
    """For each resampled path of dates, the epoch (row of `matrix`, epochs x dates) with the highest mean IC over the path's dates;
    the first such epoch on a tie."""
    return [int(epochs[int(np.argmax(np.asarray(matrix, dtype=float)[:, path].mean(axis=1)))]) for path in paths]


def daily_ic_matrix(long_form: pd.DataFrame, head: str) -> pd.DataFrame:
    """`epoch_daily_ic.csv` (epoch, head, date_index, ic) for one head as an epoch x date matrix."""
    part = long_form[long_form["head"] == head]
    return part.pivot_table(index="epoch", columns="date_index", values="ic", aggfunc="last")


def head_dispersion(outputs: pd.DataFrame, dates: Sequence[Any], *, binary_heads: Sequence[str] = ()) -> dict[str, Any]:
    """Per head column of `outputs`: the mean cross-sectional std per date, the share of dates whose spread is under 1e-4, and for the
    `binary_heads` (sigmoid outputs) the share above 0.5. A head with no spread, or a direction head on one side, has collapsed."""
    frame = outputs.copy()
    frame["_date"] = list(dates)
    report = {}
    for head in list(outputs.columns):
        spread = frame.groupby("_date")[head].std(ddof=0)
        entry = {"mean_daily_std": _finite(spread.mean()), "flat_date_share": _finite((spread < 1e-4).mean()) if len(spread) else None}
        if head in binary_heads:
            entry["positive_rate"] = _finite((frame[head] > 0.5).mean())
        entry["collapsed"] = bool((entry["flat_date_share"] or 0.0) > 0.5 or (head in binary_heads and entry.get("positive_rate") is not None
                                                                              and not 0.05 <= entry["positive_rate"] <= 0.95))
        report[head] = entry
    return report


def _daily_ic(score: np.ndarray, outcome: np.ndarray, dates: np.ndarray, *, min_names: int = 3) -> pd.Series:
    from evaluation.alpha_behaviour import session_rank_ic

    frame = pd.DataFrame({"date": dates, "row": np.arange(len(dates)), "score": score, "outcome": outcome})
    wide_score = frame.pivot_table(index="date", columns="row", values="score", aggfunc="last")
    wide_outcome = frame.pivot_table(index="date", columns="row", values="outcome", aggfunc="last").reindex_like(wide_score)
    return session_rank_ic(wide_score, wide_outcome, min_names=min_names)


def gate_report(weights: np.ndarray, expert_scores: np.ndarray, outcome: np.ndarray, dates: Sequence[Any], *, min_names: int = 3) -> dict[str, Any]:
    """A mixture over rows: `weights` (rows, K) the gate's weights, `expert_scores` (rows, K) each expert's output, `outcome` the realised
    forward return. Reports the gate's mean normalised entropy (1 = uniform, 0 = one expert per row), each expert's mean weight, the
    share of rows one expert dominates (> 0.9), each expert's daily rank IC and the blend's."""
    gate = np.asarray(weights, dtype=float)
    experts = np.asarray(expert_scores, dtype=float)
    if gate.ndim != 2 or gate.shape != experts.shape or gate.shape[0] != len(outcome) or gate.shape[1] < 2:
        raise ValueError("gate_report needs (rows, K >= 2) weights and expert scores matching the outcome's rows")
    k = gate.shape[1]
    safe = np.clip(gate, 1e-12, 1.0)
    entropy = -(gate * np.log(safe)).sum(axis=1) / math.log(k)
    date_array = np.asarray(list(dates))
    outcome_array = np.asarray(outcome, dtype=float)
    expert_ic = {}
    for index in range(k):
        series = _daily_ic(experts[:, index], outcome_array, date_array, min_names=min_names).dropna()
        expert_ic[str(index)] = _finite(series.mean()) if len(series) else None
    blend = (gate * experts).sum(axis=1)
    blend_ic = _daily_ic(blend, outcome_array, date_array, min_names=min_names).dropna()
    utilisation = gate.mean(axis=0)
    return {
        "experts": k, "mean_normalised_entropy": _finite(entropy.mean()), "utilisation": {str(i): float(u) for i, u in enumerate(utilisation)},
        "dominated_row_share": _finite((gate.max(axis=1) > 0.9).mean()), "expert_ic": expert_ic, "blend_ic": _finite(blend_ic.mean()) if len(blend_ic) else None,
        "collapsed": bool(utilisation.max() > 0.9),
    }


def table_ic_report(tables: Mapping[str, pd.DataFrame], outcome: pd.DataFrame, asset_class: Mapping[str, str], *, lags: int = 20, stride: int = 20) -> dict[str, Any]:
    """Per score table (wide: date x ticker) and class: the mean daily rank IC against the wide `outcome` with its Newey-West t, and
    the stride-20 mean beside it."""
    from evaluation.alpha_behaviour import ic_summary, session_rank_ic

    report: dict[str, Any] = {}
    for name, table in tables.items():
        by_class = {}
        for group in CLASSES:
            members = [ticker for ticker in table.columns if asset_class.get(ticker) == group and ticker in outcome.columns]
            if not members:
                by_class[group] = {"mean_ic": None, "t_hac": None, "n": 0, "stride_mean_ic": None}
                continue
            daily = session_rank_ic(table[members], outcome[members], min_names=3)
            summary = ic_summary(daily, lags=lags)
            stride_values = daily.iloc[::stride].dropna()
            by_class[group] = {**summary, "stride_mean_ic": _finite(stride_values.mean()) if len(stride_values) else None}
        values = [by_class[group]["mean_ic"] for group in CLASSES]
        mean = None if any(value is None for value in values) else float(sum(values) / len(values))
        report[name] = {"by_class": by_class, "mean_class_ic": mean}
    return report


def legacy_moe_reachability(config: Mapping[str, Any]) -> dict[str, Any]:
    """Whether the regime experts (moe/) and the learned gate can move a traded position under `config`. main.py's on_data() returns on
    the target-weights path before the member book and the legacy direction signal trade: with source "file" right after the risk
    refresh (`_target_weights_tick`), with source "model_book" after the rank heads are scored (`_model_book_tick`). Under either,
    neither can; the learned gate is used only when `gating_network.learned_model_enabled`."""
    phase = config.get("phase_v2") or {}
    target = phase.get("target_weights") or {}
    target_path = bool(target.get("enabled")) and str(target.get("source", "file")) in ("file", "model_book")
    gating = (config.get("gating_network") or phase.get("gating_network") or {})
    learned = bool(gating.get("learned_model_enabled", False))
    reasons = []
    if target_path:
        reasons.append(f"target_weights.enabled with source {target.get('source', 'file')!r}: on_data() trades the target weights and returns before the member book")
    if not learned:
        reasons.append("gating_network.learned_model_enabled is false: the learned gate is never consulted")
    return {"target_weights_path": target_path, "experts_reach_trades": not target_path, "learned_gate_reaches_trades": (not target_path) and learned,
            "learned_gate_enabled": learned, "reasons": reasons}


def information_funnel(head_ic: Mapping[str, Mapping[str, Any]], table_ic: Mapping[str, Mapping[str, Any]], book: Mapping[str, Any]) -> dict[str, Any]:
    """Per class, the best raw head's IC, the traded table's IC and the book's Sharpe beside them: where the information goes.
    `head_ic` {head: {class: ic}}, `table_ic` {table: {class: ic}}, `book` {"table", "sharpe", "sharpe_by_class"?}."""
    traded = str(book.get("table", "ml_a1"))
    rows = {}
    for group in CLASSES:
        heads = {name: _finite(values.get(group)) for name, values in head_ic.items()}
        best_head = max((item for item in heads.items() if item[1] is not None), key=lambda item: item[1], default=(None, None))
        tables = {name: _finite(values.get(group)) for name, values in table_ic.items()}
        rows[group] = {"best_head": best_head[0], "best_head_ic": best_head[1], "traded_table_ic": tables.get(traded), "tables": tables,
                       "book_sharpe": _finite((book.get("sharpe_by_class") or {}).get(group))}
    return {"traded_table": traded, "book_sharpe": _finite(book.get("sharpe")), "by_class": rows}
