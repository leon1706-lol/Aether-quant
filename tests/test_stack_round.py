"""evaluation/stack_round.py (V6.7.2): the round's overlays, scores, gates, bootstrap and verdicts."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from evaluation import stack_round as sr


def _score(ic: float, t: float = 3.0, **classes) -> dict:
    class_ic = {name: classes.get(name, ic) for name in sr.CLASSES}
    return {"class_ic": class_ic, "hac_t": t}


def test_merge_patch_merges_dicts_deletes_on_none_and_never_mutates():
    target = {"a": {"b": 1, "c": 2}, "d": [1], "e": 5}
    patched = sr.merge_patch(target, {"a": {"b": 9, "c": None}, "d": [2], "f": {"g": 1}, "e": None})
    assert patched == {"a": {"b": 9}, "d": [2], "f": {"g": 1}}
    assert target == {"a": {"b": 1, "c": 2}, "d": [1], "e": 5}
    assert sr.merge_patch({"a": 1}, [1, 2]) == [1, 2] and sr.merge_patch(3, {"x": 1}) == {"x": 1}


def test_a_control_trains_todays_recipe_and_every_other_trial_adds_its_change_to_f():
    assert sr.trial_overlay("S00") == {} and sr.trial_overlay("M00", {"epochs": 2}) == {"epochs": 2}
    assert sr.trial_overlay("S01") == sr.fixed_training("seq")
    assert sr.fixed_training("mt")["early_stop_heads"] == ["sector_neutral_rank_20d"]
    s10 = sr.trial_overlay("S10", {"epochs": 3})
    assert s10["channels"] == [64, 64, 64, 64] and s10["residual"] and s10["swa"]["mode"] == "around_best" and s10["epochs"] == 3
    assert sr.SCREEN_TRIALS["S03"][3] == "ic_pearson" and len(sr.SCREEN_TRIALS) == 23
    assert sr.TRAIN_ORDER[:4] == ("S00", "M00", "S01", "M01") and sorted(sr.TRAIN_ORDER) == sorted(sr.SCREEN_TRIALS)


def test_a_trial_config_sets_p2_windows_and_patches_only_its_family_section():
    base = {"phase1": {"windows": {"training": {"start": "x"}, "purge_label_horizon_days": 20}},
            "phase_v2": {"retraining": {"sequence_training": {"channels": [32, 32], "epochs": 60}, "multitask_training": {"epochs": 120}}}}
    config = sr.trial_config(base, "S12")
    assert config["phase1"]["windows"]["training"] == sr.P2_WINDOWS["training"] and config["phase1"]["windows"]["purge_label_horizon_days"] == 20
    assert config["phase_v2"]["retraining"]["sequence_training"]["channels"] == [16, 16]
    assert config["phase_v2"]["retraining"]["multitask_training"] == {"epochs": 120}
    assert base["phase_v2"]["retraining"]["sequence_training"]["channels"] == [32, 32]
    other = sr.trial_config({}, "M05", windows={"training": {"start": "a"}})
    assert other["phase1"]["windows"] == {"training": {"start": "a"}} and other["phase_v2"]["retraining"]["multitask_training"]["hidden_layers"] == [32]


def test_the_rules_payload_carries_every_rule_and_trial():
    payload = sr.rules_payload(written="2026-11-22")
    assert set(payload["rules"]) == {"R-DIAG1", "R-STACK1", "R-STACK1-CONFIRM", "R-INSTALL4", "R-EX1"}
    assert payload["screen_trials"]["S08"]["overlay"]["optimizer"] == "sam_adamw" and payload["install4"]["pin_sharpe"] == 0.571


def test_mean_class_ic_needs_every_class():
    assert sr.mean_class_ic(_score(0.04)) == pytest.approx(0.04)
    assert sr.mean_class_ic({"class_ic": {"equity": 0.1}}) is None and sr.mean_class_ic(None) is None
    assert sr.mean_class_ic(_score(0.04, bond=float("nan"))) is None and sr.mean_class_ic(_score(0.04, bond="x")) is None


def test_table_scores_average_the_heads_date_ranks():
    frame = pd.DataFrame({"date": ["d1"] * 3 + ["d2"] * 3, "a": [1, 2, 3, 3, 2, 1], "b": [3, 2, 1, 3, 2, 1]})
    scores = sr.table_scores(frame, ["a", "b"])
    assert list(scores) == pytest.approx([2 / 3, 2 / 3, 2 / 3, 1.0, 2 / 3, 1 / 3])
    assert list(sr.table_scores(frame, ["a"])) == pytest.approx([1 / 3, 2 / 3, 1.0, 1.0, 2 / 3, 1 / 3])


def _score_frame(dates: int = 60, *, perfect: bool = True, classes: dict | None = None) -> tuple[pd.DataFrame, dict]:
    rng = np.random.default_rng(1)
    tickers = {f"E{i}": "equity" for i in range(4)} | {f"B{i}": "bond" for i in range(4)} | {f"F{i}": "forex" for i in range(4)} | {f"C{i}": "crypto" for i in range(4)}
    tickers.update(classes or {})
    rows = []
    for day in range(dates):
        for ticker in tickers:
            outcome = rng.normal()
            rows.append({"date": f"2022-{1 + day // 28:02d}-{1 + day % 28:02d}", "ticker": ticker, "outcome": outcome,
                         "score": outcome + (0.0 if perfect else rng.normal(0, 5))})
    return pd.DataFrame(rows), tickers


def test_the_screen_score_reads_each_class_daily_and_every_twentieth_day():
    frame, classes = _score_frame()
    score = sr.screen_score(frame, classes)
    assert all(value == pytest.approx(1.0) for value in score["class_ic"].values()) and score["mean_class_ic"] == pytest.approx(1.0)
    assert score["dates"] == 60 and score["non_overlapping"]["dates"] == 3
    missing, classes = _score_frame(dates=4, classes={})
    only_equity = {ticker: name for ticker, name in classes.items() if name == "equity"}
    partial = sr.screen_score(missing, only_equity)
    assert partial["class_ic"]["bond"] is None and partial["mean_class_ic"] is None
    one_day, classes = _score_frame(dates=1)
    assert sr.screen_score(one_day, classes)["hac_t"] is None
    nobody = sr.screen_score(missing, {})
    assert nobody["class_ic"] == dict.fromkeys(sr.CLASSES) and nobody["hac_t"] is None


def test_clauses_need_every_bar_the_classes_and_the_t():
    assert sr.clauses(_score(0.05), [0.03, 0.02]) == {"ic_margin": True, "classes": True, "hac_t": True}
    assert not sr.clauses(_score(0.05), [0.045])["ic_margin"], "the margin is 0.01"
    assert not sr.clauses(_score(0.05), [None])["ic_margin"] and not sr.clauses(_score(0.05), [])["ic_margin"]
    assert sr.clauses(_score(0.05, equity=-0.01, bond=0.0), [0.0])["classes"], "a zero class counts as non-negative"
    assert not sr.clauses(_score(0.05, equity=-0.01, bond=-0.01), [0.0])["classes"]
    assert not sr.clauses(_score(0.05, t=1.9), [0.0])["hac_t"] and not sr.clauses({"class_ic": {}}, [0.0])["hac_t"]


def test_the_screen_gate_holds_f_to_the_control_and_the_rest_to_both():
    scores = {name: _score(0.0, t=0.5) for name in sr.SCREEN_TRIALS}
    scores |= {"S00": _score(0.02), "S01": _score(0.04), "S03": _score(0.06), "S10": _score(0.07), "S11": _score(0.045), "S13": None,
               "M00": _score(0.05), "M01": _score(0.055), "M04": _score(0.07)}
    gate = sr.screen_gate(scores)
    assert gate["bars"]["seq"] == {"control": pytest.approx(0.02), "fixed": pytest.approx(0.04)}
    assert gate["trials"]["S00"]["control"] and gate["trials"]["S01"]["survives"]
    assert gate["survivors"]["seq"] == ["S10", "S03", "S01"], "ranked by IC: S11 misses F + 0.01, S13 never trained"
    assert not gate["trials"]["M01"]["survives"], "F has to clear its control by 0.01"
    assert gate["survivors"]["mt"] == ["M04"] and gate["to_confirm"] == {"seq": ["S10", "S03"], "mt": ["M04"]}


def test_seed_means_and_the_confirm_gate():
    assert sr.seed_mean([]) is None and sr.seed_mean([_score(0.1), None]) is None
    mean = sr.seed_mean([_score(0.06, t=2.0), _score(0.04, t=3.0), _score(0.05, t=2.5, bond="x")])
    assert mean["class_ic"]["bond"] is None and mean["hac_t"] == pytest.approx(2.5) and mean["mean_class_ic"] is None
    no_t = sr.seed_mean([{"class_ic": _score(0.1)["class_ic"]}])
    assert no_t["hac_t"] is None and no_t["mean_class_ic"] == pytest.approx(0.1)
    seeds = {"S01": [_score(0.03)] * 3, "S10": [_score(0.06)] * 3, "S03": [_score(0.05)] * 3, "S07": [_score(0.035)] * 3, "M01": [_score(0.05)] * 3}
    verdict = sr.confirm_gate(seeds, {"seq": ["S10", "S03", "S07"], "mt": []})
    assert verdict["seq"]["confirmed"] == ["S10", "S03"] and verdict["seq"]["combination"] == ["S10", "S03"], "depth and loss differ"
    assert verdict["mt"]["confirmed"] == [] and verdict["mt"]["combination"] is None
    same = sr.confirm_gate({"S01": [_score(0.03)] * 3, "S11": [_score(0.06)] * 3, "S10": [_score(0.07)] * 3}, {"seq": ["S10", "S11"]})
    assert same["seq"]["confirmed"] == ["S10", "S11"] and same["seq"]["combination"] is None, "two depth changes do not combine"


def test_the_combination_overlay_and_the_entry_gate():
    overlay = sr.combination_overlay(["S10", "S07"])
    assert overlay["channels"] == [64, 64, 64, 64] and overlay["learning_rate"] == 0.0002 and overlay["early_stop_metric"] == "rank_ic"
    entry = sr.entry_gate(_score(0.08), _score(0.06))
    assert entry["confirmed"] and entry["reference_mean"] == pytest.approx(0.06)
    assert not sr.entry_gate(_score(0.065), _score(0.06))["confirmed"]


def test_the_family_winner_is_the_best_confirmed_entry():
    assert sr.family_winner({"S10": {"confirmed": True, "mean_class_ic": 0.06}, "E_seq": {"confirmed": True, "mean_class_ic": 0.07},
                             "K_seq": {"confirmed": False, "mean_class_ic": 0.09}, "S03": {"confirmed": True, "mean_class_ic": None}}) == "E_seq"
    assert sr.family_winner({"a": {"confirmed": True, "mean_class_ic": 0.05}, "b": {"confirmed": True, "mean_class_ic": 0.05}}) == "a"
    assert sr.family_winner({}) is None


def test_the_stationary_bootstrap_keeps_blocks_and_wraps():
    paths = sr.stationary_bootstrap_indices(10, block=1_000_000, draws=3, seed=0)
    assert paths.shape == (3, 10) and all(((row - row[0]) % 10 == np.arange(10)).all() for row in paths), "a huge block never jumps"
    assert (sr.stationary_bootstrap_indices(5, block=1, draws=2, seed=1) < 5).all()
    with pytest.raises(ValueError, match=">= 1"):
        sr.stationary_bootstrap_indices(0, block=1, draws=1, seed=0)


def test_the_paired_bootstrap_of_a_difference():
    result = sr.paired_block_bootstrap([0.01] * 50 + [float("nan")], block=5, draws=200, seed=0)
    assert result["mean"] == pytest.approx(0.01) and result["se"] == pytest.approx(0.0, abs=1e-12) and result["n"] == 50
    assert result["p05"] == pytest.approx(0.01)
    assert sr.paired_block_bootstrap([0.1]) == {"mean": None, "se": None, "p05": None, "p95": None, "n": 1}


def test_the_sharpe_band_is_the_capped_se_of_the_paired_difference():
    rng = np.random.default_rng(3)
    pin = rng.normal(0.0005, 0.01, 300)
    band = sr.sharpe_band(pin + rng.normal(0, 0.002, 300), pin, draws=200)
    assert band["se"] > 0 and band["band"] == pytest.approx(min(0.05, band["se"])) and band["n"] == 300
    assert sr.sharpe_band(pin + rng.normal(0, 0.05, 300), pin, draws=200)["band"] == 0.05, "a wide interval is capped"
    assert sr.annualised_sharpe(np.zeros(5)) is None and sr.annualised_sharpe(np.ones(1)) is None
    assert sr.annualised_sharpe(np.array([0.01, 0.03])) == pytest.approx(0.02 / np.std([0.01, 0.03], ddof=1) * math.sqrt(252))
    with pytest.raises(ValueError, match="same length"):
        sr.sharpe_band([0.1, 0.2], [0.1])
    with pytest.raises(ValueError, match="same length"):
        sr.sharpe_band([0.1, float("nan")], [0.1, 0.2])


def test_the_ic_test_and_the_install_verdict():
    good = sr.ic_test({"p05": 0.004}, {"equity": -0.01, "bond": 0.02, "forex": 0.0, "crypto": 0.1})
    assert good == {"p05": 0.004, "classes_non_negative": 3, "passed": True}
    assert not sr.ic_test({"p05": 0.0}, dict.fromkeys(sr.CLASSES, 0.1))["passed"]
    assert not sr.ic_test({"p05": None}, {})["passed"]
    lean = {"completed": True, "log_clean": True, "sharpe": 0.55, "max_drawdown": 0.10}
    assert sr.install4_verdict(good, lean, {"band": 0.03}) == {"install": True, "failed": [], "sharpe_floor": pytest.approx(0.541)}
    assert sr.install4_verdict(good, lean, {"band": 0.01})["failed"] == ["c"]
    assert sr.install4_verdict({"passed": False}, None, None) == {"install": False, "failed": ["a", "b", "c", "d"], "sharpe_floor": None}
    assert sr.install4_verdict(good, {**lean, "max_drawdown": 0.2}, {"band": 0.05})["failed"] == ["d"]


def test_the_example_overlay_drops_an_asset_class_gate_the_examples_cannot_feed():
    overlay = sr.example_overlay({"seq": sr._MOE_CLASS, "mt": sr._SAM})
    assert overlay["sequence_training"] == sr.merge_patch(sr.fixed_training("seq"), {"early_stop_heads": ["rank_20d"]}), "the class gate is dropped"
    assert overlay["multitask_training"]["optimizer"] == "sam_adamw" and overlay["multitask_training"]["early_stop_heads"] == ["rank_20d"]


def test_the_example_model_verdict():
    assert sr.ex1_verdict(0.02, 0.03)["adopt"] and not sr.ex1_verdict(0.02, 0.029)["adopt"]
    assert sr.ex1_verdict(None, 0.5) == {"old_ic": None, "new_ic": 0.5, "adopt": False}


def test_r_moe1_is_written_against_g0008s_own_pin():
    payload = sr.moe1_rules_payload(written="2026-11-28")
    assert payload["round"] == "R-MOE1" and payload["moe1"]["pin_run"] == "2026-11-26_13-33-01" and "ml_x1" in payload["rules"]["R-MOE1"]
    assert payload["moe1"]["window"] == list(sr.VERIFICATION_WINDOW) and payload["bootstrap"] == sr.BOOTSTRAP
    lean = {"completed": True, "log_clean": True, "sharpe": 0.55, "max_drawdown": 0.10}
    assert sr.install4_verdict({"passed": True}, lean, {"band": 0.02}, pin_sharpe=sr.MOE1["pin_sharpe"])["sharpe_floor"] == pytest.approx(0.543)
    assert sr.install4_verdict({"passed": True}, lean, {"band": 0.02})["failed"] == ["c"], "R-INSTALL4's own pin stays 0.571"
