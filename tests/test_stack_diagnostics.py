"""evaluation/stack_diagnostics.py (V6.7.2, R-DIAG1): what early stopping chose, its noise, collapsed heads, gate use, table IC, the
legacy mixture's reach and the information funnel."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from evaluation import stack_diagnostics as sd


def _metrics(**recipe) -> dict:
    split = lambda value: {"rank_20d_ic": {"mean_ic": value, "num_dates": 375}, "rank_20d_ic_non_overlapping": {"mean_ic": value, "num_dates": 19}}  # noqa: E731
    return {"version_id": "v1", "best_epoch": 4, "epochs_ran": 19, "training_recipe": {"early_stop_metric": "rank_ic_non_overlapping", "early_stop_head": "rank_20d",
            "early_stop_smoothing_epochs": 3, "swa": {"enabled": True, "epochs_averaged": 0}, **recipe},
            "train": split(0.33), "validation": split(0.01), "backtest": split(0.05),
            "history": [{"epoch": 1, "validation_rank_20d_non_overlapping_mean_ic": -0.02}, {"epoch": 2, "validation_rank_20d_non_overlapping_mean_ic": "x"}, {"epoch": 3}]}


def test_the_epoch_selection_report_shows_the_dates_and_the_overfit_gap():
    report = sd.epoch_selection_report(_metrics())
    assert report["early_stop"]["dates_per_epoch"] == 19 and report["stopped_at_first_eligible_epochs"]
    assert report["heads"] == {"rank_20d": {"train": 0.33, "validation": 0.01, "backtest": 0.05, "train_minus_validation": pytest.approx(0.32)}}
    daily = sd.epoch_selection_report(_metrics(early_stop_metric="rank_ic", early_stop_heads=["rank_20d"]))
    assert daily["early_stop"]["dates_per_epoch"] == 375 and daily["early_stop"]["heads"] == ["rank_20d"]
    empty = sd.epoch_selection_report({"train": {"rank_5d_ic": {"mean_ic": 0.1}}})
    assert empty["heads"]["rank_5d"]["train_minus_validation"] is None and empty["early_stop"]["dates_per_epoch"] == 0 and not empty["stopped_at_first_eligible_epochs"]
    assert sd.epoch_selection_report({"training_recipe": {"early_stop_heads": []}})["early_stop"]["dates_per_epoch"] == 0


def test_the_monitored_history_keeps_finite_values():
    assert sd.monitored_history(_metrics()) == [(1, -0.02)] and sd.monitored_history({}) == []


def test_selection_noise_counts_how_often_each_epoch_wins():
    rng = np.random.default_rng(0)
    clear = pd.DataFrame([rng.normal(0.0, 0.01, 40), rng.normal(0.2, 0.01, 40), rng.normal(0.0, 0.01, 40)], index=[1, 2, 3])
    report = sd.selection_noise(clear, chosen_epoch=2, block=5, draws=100)
    assert report["chosen_share"] == 1.0 and report["full_sample_best"] == 2 and report["distinct_winners"] == 1
    noisy = pd.DataFrame(rng.normal(0.0, 0.1, (6, 30)), index=range(1, 7))
    spread = sd.selection_noise(noisy, chosen_epoch=99, block=5, draws=200)
    assert spread["chosen_share"] == 0.0 and spread["distinct_winners"] > 1 and sum(spread["wins"].values()) == pytest.approx(1.0)
    assert sd.selection_noise(pd.DataFrame([[0.1, 0.2]]), chosen_epoch=1)["chosen_share"] is None


def test_the_daily_ic_matrix_is_epoch_by_date():
    long_form = pd.DataFrame({"epoch": [1, 1, 2, 2, 1], "head": ["rank_20d"] * 4 + ["rank_5d"], "date_index": [0, 1, 0, 1, 0], "ic": [0.1, 0.2, 0.3, 0.4, 9.0]})
    matrix = sd.daily_ic_matrix(long_form, "rank_20d")
    assert matrix.loc[2, 1] == 0.4 and matrix.shape == (2, 2)


def test_head_dispersion_flags_a_flat_head_and_a_one_sided_direction_head():
    dates = ["a"] * 3 + ["b"] * 3
    outputs = pd.DataFrame({"rank_20d": [0.1, 0.5, 0.9, 0.2, 0.4, 0.8], "flat": [0.5] * 6, "direction": [0.9] * 6, "balanced": [0.1, 0.9, 0.2, 0.8, 0.3, 0.7]})
    report = sd.head_dispersion(outputs, dates, binary_heads=["direction", "balanced"])
    assert not report["rank_20d"]["collapsed"] and report["flat"]["collapsed"] and report["flat"]["flat_date_share"] == 1.0
    assert report["direction"]["positive_rate"] == 1.0 and report["direction"]["collapsed"] and not report["balanced"]["collapsed"]


def test_the_gate_report_reads_entropy_use_and_each_experts_ic():
    rng = np.random.default_rng(2)
    rows, dates = 60, np.repeat(np.arange(10), 6)
    outcome = rng.normal(size=rows)
    experts = np.column_stack([outcome, rng.normal(size=rows)])
    uniform = sd.gate_report(np.full((rows, 2), 0.5), experts, outcome, dates)
    assert uniform["mean_normalised_entropy"] == pytest.approx(1.0) and uniform["dominated_row_share"] == 0.0 and not uniform["collapsed"]
    assert uniform["expert_ic"]["0"] == pytest.approx(1.0)
    one = np.zeros((rows, 2))
    one[:, 0] = 1.0
    collapsed = sd.gate_report(one, experts, outcome, dates)
    assert collapsed["collapsed"] and collapsed["mean_normalised_entropy"] == pytest.approx(0.0, abs=1e-9) and collapsed["blend_ic"] == pytest.approx(1.0)
    few = sd.gate_report(np.full((2, 2), 0.5), experts[:2], outcome[:2], ["a", "b"])
    assert few["expert_ic"] == {"0": None, "1": None} and few["blend_ic"] is None
    with pytest.raises(ValueError, match="K >= 2"):
        sd.gate_report(np.ones((3, 1)), np.ones((3, 1)), np.ones(3), ["a"] * 3)


def test_the_table_report_per_class_with_a_missing_class():
    rng = np.random.default_rng(4)
    index = pd.Index([f"2022-01-{day:02d}" for day in range(1, 26)])
    tickers = ["E1", "E2", "E3", "E4", "B1", "B2", "B3", "F1", "F2", "F3", "C1", "C2", "C3"]
    outcome = pd.DataFrame(rng.normal(size=(25, len(tickers))), index=index, columns=tickers)
    classes = {t: {"E": "equity", "B": "bond", "F": "forex", "C": "crypto"}[t[0]] for t in tickers}
    report = sd.table_ic_report({"perfect": outcome.copy()}, outcome, classes)
    assert report["perfect"]["mean_class_ic"] == pytest.approx(1.0) and report["perfect"]["by_class"]["bond"]["stride_mean_ic"] == pytest.approx(1.0)
    partial = sd.table_ic_report({"t": outcome[["E1", "E2", "E3"]]}, outcome, classes)
    assert partial["t"]["mean_class_ic"] is None and partial["t"]["by_class"]["crypto"]["n"] == 0
    short = sd.table_ic_report({"t": outcome.iloc[:0]}, outcome.iloc[:0], classes)
    assert short["t"]["by_class"]["equity"]["stride_mean_ic"] is None


def test_the_legacy_mixture_reaches_no_trade_on_the_target_weights_path():
    shipped = {"phase_v2": {"target_weights": {"enabled": True, "source": "file"}, "gating_network": {"learned_model_enabled": False}}}
    report = sd.legacy_moe_reachability(shipped)
    assert not report["experts_reach_trades"] and not report["learned_gate_reaches_trades"] and len(report["reasons"]) == 2
    member = sd.legacy_moe_reachability({"gating_network": {"learned_model_enabled": True}, "phase_v2": {"target_weights": {"enabled": False}}})
    assert member["experts_reach_trades"] and member["learned_gate_reaches_trades"] and member["reasons"] == []
    in_lean = sd.legacy_moe_reachability({"phase_v2": {"target_weights": {"enabled": True, "source": "model_book"}}})
    assert in_lean["target_weights_path"] and not in_lean["learned_gate_enabled"]


def test_the_funnel_puts_head_table_and_book_side_by_side():
    funnel = sd.information_funnel({"rank_20d": {"equity": 0.01, "bond": None}, "sector_neutral_rank_20d": {"equity": 0.05}},
                                   {"ml_a1": {"equity": 0.02}, "ml_a2": {"equity": 0.04}}, {"table": "ml_a1", "sharpe": 0.04, "sharpe_by_class": {"equity": -0.1}})
    assert funnel["by_class"]["equity"] == {"best_head": "sector_neutral_rank_20d", "best_head_ic": 0.05, "traded_table_ic": 0.02,
                                            "tables": {"ml_a1": 0.02, "ml_a2": 0.04}, "book_sharpe": -0.1}
    assert funnel["by_class"]["bond"]["best_head"] is None and funnel["book_sharpe"] == 0.04 and funnel["traded_table"] == "ml_a1"
