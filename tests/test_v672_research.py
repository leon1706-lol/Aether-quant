"""scripts/v672_research.py (V6.7.2): each subcommand reads the evidence files and writes what its rule makes of them. The rules and
verdicts themselves are tested in test_stack_round.py, the diagnostics in test_stack_diagnostics.py."""

from __future__ import annotations

import json
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from script_loader import load_script

CLASSES = {f"E{i}": "equity" for i in range(4)} | {f"B{i}": "bond" for i in range(4)} | {f"F{i}": "forex" for i in range(4)} | {f"C{i}": "crypto" for i in range(4)}


@pytest.fixture
def driver(monkeypatch, tmp_path):
    module = load_script("v672_research")
    out = tmp_path / "v672"
    for name, value in {"OUT": out, "LEDGER": out / "trial_ledger.jsonl", "SCREEN_DATASET": out / "screen_dataset.csv", "PREDICTIONS": out / "predictions",
                        "CONFIGS": out / "configs", "BT_S1": out / "bt_s1", "MOE1_OUT": out / "moe1"}.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module, "asset_classes", lambda: dict(CLASSES))
    return module


def _rows(seed: int = 0, dates: int = 45, signal: float = 1.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for day in range(dates):
        for ticker in CLASSES:
            outcome = rng.normal()
            noise = rng.normal(size=3)
            rows.append({"date": f"2022-{1 + day // 28:02d}-{1 + day % 28:02d}", "ticker": ticker, "outcome": outcome, "rank_20d": signal * outcome + noise[0],
                         "rank_5d": signal * outcome + noise[1], "sector_neutral_rank_20d": signal * outcome + noise[2]})
    return pd.DataFrame(rows)


def _score(ic: float, t: float = 3.0) -> dict:
    return {"class_ic": dict.fromkeys(("equity", "bond", "forex", "crypto"), ic), "hac_t": t, "mean_class_ic": ic, "dates": 40}


def test_p2_labels_each_date_and_purges_the_month_before_a_boundary(driver):
    assert driver.p2_label("2019-06-01") == "train" and driver.p2_label("2020-12-10") == "purged" and driver.p2_label("2020-11-30") == "train"
    assert driver.p2_label("2021-06-01") == "validation" and driver.p2_label("2021-12-20") == "purged"
    assert driver.p2_label("2022-03-01") == "backtest" and driver.p2_label("2023-06-30") == "backtest", "the score window is never purged"
    assert driver.p2_label("2023-07-03") == "sealed" and driver.p2_label("2014-11-03") == "sealed"


def test_rules_once_then_the_resplit_rewrites_only_the_split(driver, tmp_path, capsys):
    with pytest.raises(FileNotFoundError):
        driver.main(["resplit"])
    assert driver.main(["rules"]) == 0 and "sha256" in capsys.readouterr().out
    source = tmp_path / "full.csv"
    source.write_text("date,ticker,split,x\n2019-01-02,A,train,1.50\n2021-03-01,A,train,\n2022-02-01,A,validation,2\n2024-01-02,A,holdout,3\n", encoding="utf-8")
    assert driver.main(["resplit", "--source", str(source), "--chunk-rows", "2"]) == 0
    written = driver.SCREEN_DATASET.read_text(encoding="utf-8").splitlines()
    assert written == ["date,ticker,split,x", "2019-01-02,A,train,1.50", "2021-03-01,A,validation,", "2022-02-01,A,backtest,2", "2024-01-02,A,sealed,3"]
    other = tmp_path / "elsewhere.csv"
    driver.main(["resplit", "--source", str(source), "--out", str(other)])
    assert other.exists()


def test_trials_their_setup_and_their_trainer_command(driver, monkeypatch, capsys):
    driver.main(["rules"])
    assert driver.family_of("S03") == "seq" and driver.family_of("K_mt") == "mt" and driver.family_of("E_seq") == "seq"
    with pytest.raises(SystemExit, match="unknown trial"):
        driver.family_of("Z9")
    overlay, objective = driver.trial_setup("S03")
    assert objective == "ic_pearson" and overlay["early_stop_metric"] == "rank_ic"
    with pytest.raises(SystemExit, match="built from the seeds"):
        driver.trial_setup("E_seq")
    with pytest.raises(SystemExit, match="asks for no combination"):
        driver.trial_setup("K_seq")
    (driver.OUT / "confirm_verdict.json").write_text(json.dumps({"seq": {"combination": ["S10", "S03"]}, "mt": {"combination": ["M04", "M02"]}}), encoding="utf-8")
    overlay, objective = driver.trial_setup("K_seq")
    assert overlay["channels"] == [64, 64, 64, 64] and objective == "ic_pearson"
    assert driver.trial_setup("K_mt")[1] is None
    config = json.loads(driver.write_trial_config("S12", 1).read_text(encoding="utf-8"))
    assert config["phase1"]["windows"]["training"]["end"] == "2020-12-31" and config["phase_v2"]["retraining"]["sequence_training"]["channels"] == [16, 16]
    command = driver.train_command("S03", 0, python="py")
    assert command[0] == "py" and command[command.index("--ranking-objective") + 1] == "ic_pearson" and "--resume" not in command
    fake_root = driver.OUT.parent / "root"
    (fake_root / "ml" / "versions" / driver.version_id("S11", 9)).mkdir(parents=True)
    (fake_root / "ml" / "versions" / driver.version_id("S11", 9) / "checkpoint.pt").write_bytes(b"x")
    (fake_root / "config.json").write_text((driver.ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", fake_root)
    assert "--resume" in driver.train_command("S11", 9, python="py") and "--resume" not in driver.train_command("M02", 9, python="py")


def test_train_needs_the_dataset_and_runs_the_trainer(driver, monkeypatch, capsys):
    driver.main(["rules"])
    with pytest.raises(SystemExit, match="resplit"):
        driver.main(["train", "--trial", "S00"])
    driver.SCREEN_DATASET.write_text("date\n", encoding="utf-8")
    assert driver.main(["train", "--trial", "M00", "--dry-run"]) == 0 and "train_multitask.py" in capsys.readouterr().out
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: types.SimpleNamespace(returncode=3))
    assert driver.main(["train", "--trial", "M00"]) == 3


def test_scores_the_failed_trial_the_pbo_and_the_confirm_gate(driver, monkeypatch, capsys):
    driver.main(["rules"])
    monkeypatch.setattr(driver, "score_rows", lambda trial, seed: _rows(seed, signal=2.0 if trial in ("S10", "M04") else 0.0))
    for trial in ("S00", "S01", "S10", "M00", "M01", "M04"):
        assert driver.main(["score", "--trial", trial]) == 0
    assert driver.main(["score", "--trial", "S13", "--failed"]) == 0 and "recorded as failed" in capsys.readouterr().out
    scores = json.loads((driver.OUT / "screen_scores.json").read_text(encoding="utf-8"))
    assert scores["S13"] is None and scores["S10"]["mean_class_ic"] > 0.5 and set(json.loads((driver.OUT / "tables" / "S10_s0.json").read_text())) == {"ml_a1", "ml_a3"}
    rows = [json.loads(line) for line in driver.LEDGER.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 7 and all(row["role"] == "candidate" for row in rows) and rows[-1]["detail"]["failed"]
    assert driver.main(["screen-gate"]) == 0
    verdict = json.loads((driver.OUT / "screen_verdict.json").read_text(encoding="utf-8"))
    assert verdict["survivors"] == {"seq": ["S10"], "mt": ["M04"]} and verdict["pbo"]["num_trials"] == 6
    for trial in ("S10", "S01", "M04", "M01"):
        for seed in (1, 2):
            assert driver.main(["score", "--trial", trial, "--seed", str(seed)]) == 0
    assert driver.role_for("S10", 1) == "verification"
    assert driver.main(["confirm-gate"]) == 0
    confirm = json.loads((driver.OUT / "confirm_verdict.json").read_text(encoding="utf-8"))
    assert confirm["seq"]["confirmed"] == ["S10"] and confirm["mt"]["confirmed"] == ["M04"]
    assert driver.main(["ensemble", "--family", "seq"]) == 0 and "E_seq" in capsys.readouterr().out
    assert driver.main(["winner"]) == 0
    winners = json.loads((driver.OUT / "winner.json").read_text(encoding="utf-8"))
    assert winners["seq"]["winner"] in ("S10", "E_seq") and winners["mt"]["winner"] == "M04" and "E_mt" not in winners["mt"]["candidates"]


def test_the_gates_need_their_inputs(driver):
    driver.main(["rules"])
    with pytest.raises(SystemExit, match="screen-gate"):
        driver.main(["confirm-gate"])
    with pytest.raises(SystemExit, match="confirm-gate"):
        driver.main(["winner"])
    with pytest.raises(SystemExit, match="confirm-gate"):
        driver.main(["ensemble", "--family", "mt"])
    (driver.OUT / "screen_scores.json").write_text(json.dumps({"S01": _score(0.05)}), encoding="utf-8")
    assert driver.main(["screen-gate"]) == 0 and "pbo" not in json.loads((driver.OUT / "screen_verdict.json").read_text(encoding="utf-8"))


def test_the_winner_reads_a_combination_and_an_ensemble_of_f(driver):
    driver.main(["rules"])
    seeds = {f"{name}_s{seed}": _score(value) for name, value in (("K_seq", 0.08), ("S10", 0.06), ("S03", 0.055), ("S01", 0.03)) for seed in (1, 2)}
    zero = {"K_seq": _score(0.08), "S10": _score(0.06), "S03": _score(0.055), "S01": _score(0.03), "E_mt": _score(0.07), "M01": _score(0.05)}
    (driver.OUT / "screen_scores.json").write_text(json.dumps(zero), encoding="utf-8")
    (driver.OUT / "seed_scores.json").write_text(json.dumps(seeds), encoding="utf-8")
    confirm = {"seq": {"confirmed": ["S10", "S03"], "combination": ["S10", "S03"], "entries": {"S10": {"seed_mean": _score(0.06)}, "S03": {"seed_mean": _score(0.055)}},
                       "fixed_seed_mean": _score(0.03)},
               "mt": {"confirmed": [], "combination": None, "entries": {}, "fixed_seed_mean": _score(0.05)}}
    (driver.OUT / "confirm_verdict.json").write_text(json.dumps(confirm), encoding="utf-8")
    assert driver.main(["winner"]) == 0
    winners = json.loads((driver.OUT / "winner.json").read_text(encoding="utf-8"))
    assert winners["seq"]["winner"] == "K_seq" and winners["mt"]["winner"] == "E_mt" and winners["mt"]["candidates"]["E_mt"]["members"] == "M01"
    assert driver.ensemble_source("mt") == "M01" and driver.ensemble_source("seq") == "S10"


def test_the_overlay_and_the_install_table(driver, capsys):
    driver.main(["rules"])
    with pytest.raises(SystemExit, match="winner"):
        driver.main(["overlay"])
    confirm = {"seq": {"confirmed": ["S10", "S03"], "combination": ["S10", "S03"]}, "mt": {"confirmed": [], "combination": None}}
    overlay, record = driver.winner_overlay({"seq": "K_seq", "mt": "E_mt"}, confirm)
    sequence = overlay["phase_v2"]["retraining"]["sequence_training"]
    assert sequence["ranking_loss"] == {"objective": "ic_pearson"} and sequence["channels"] == [64, 64, 64, 64]
    assert record["mt"] == {"winner": "E_mt", "objective": None, "ensemble_of": "M01"} and overlay["phase1"]["windows"]["purge_label_calendar_days"] == 28
    assert driver.winner_setup("S05", confirm)[1] == "class_balanced"
    with pytest.raises(SystemExit, match="no family has a winner"):
        driver.winner_overlay({"seq": None, "mt": None}, confirm)
    winners = {"seq": {"winner": "S10", "candidates": {"S10": {"mean_class_ic": 0.06}}}, "mt": {"winner": "M04", "candidates": {"M04": {"mean_class_ic": 0.07}}}}
    (driver.OUT / "winner.json").write_text(json.dumps(winners), encoding="utf-8")
    (driver.OUT / "confirm_verdict.json").write_text(json.dumps(confirm), encoding="utf-8")
    assert driver.main(["overlay"]) == 0 and (driver.OUT / "winner_overlay_record.json").exists()
    assert driver.install_table(winners) == "ml_a2" and driver.install_table({"seq": winners["seq"], "mt": {"winner": None}}) == "ml_a1"
    with pytest.raises(SystemExit, match="no family"):
        driver.install_table({})
    changes = driver.example_changes(winners, confirm)
    assert changes["seq"] == {"channels": [64, 64, 64, 64], "residual": True} and changes["mt"]["hidden_layers"] == [128, 128, 64]
    assert driver.example_changes({}, confirm) == {"mt": None, "seq": None}


def test_lean_results_percentages_and_aligned_returns(driver, tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(SystemExit, match="found 0"):
        driver.lean_result(run)
    (run / "123-summary.json").write_text("{}", encoding="utf-8")
    result = {"charts": {"Strategy Equity": {"series": {"Return": {"values": [[86400 * d, 0.1 * d] for d in range(1, 8)]},
                                                         "Equity": {"values": [[86400 * d, 100] for d in range(1, 8)]}}}},
              "statistics": {"Sharpe Ratio": "0.6", "Drawdown": "9.4%"}}
    (run / "123.json").write_text(json.dumps(result), encoding="utf-8")
    assert driver.lean_result(run).name == "123.json"
    assert driver.percent("9.4%") == pytest.approx(0.094) and driver.percent("0.6") == 0.6 and driver.percent(None) is None
    a, b = driver.aligned_returns(run, run)
    assert a == b and len(a) == 5


def test_the_install_verdict_from_the_lean_folder(driver, tmp_path, monkeypatch):
    driver.main(["rules"])
    monkeypatch.setattr(driver, "ROOT", tmp_path)
    rng = np.random.default_rng(0)
    for name in ("cand", driver.sr.INSTALL4["pin_run"]):
        folder = tmp_path / ("backtests" if name != "cand" else "") / name
        folder.mkdir(parents=True)
        values = [[86400 * d, float(rng.normal(0.05, 0.5))] for d in range(1, 60)]
        result = {"charts": {"Strategy Equity": {"series": {"Return": {"values": values}, "Equity": {"values": values}}}}, "statistics": {"Sharpe Ratio": "0.56", "Drawdown": "9%"}}
        (folder / "77.json").write_text(json.dumps(result), encoding="utf-8")
    (driver.OUT / "install4_ic.json").write_text(json.dumps({"test": {"passed": True}}), encoding="utf-8")
    assert driver.main(["install4", "--lean-dir", str(tmp_path / "cand"), "--completed", "--log-clean"]) == 0
    verdict = json.loads((driver.OUT / "r_install4.json").read_text(encoding="utf-8"))
    assert verdict["lean"]["sharpe"] == 0.56 and verdict["band"]["band"] <= 0.05 and set(verdict) >= {"install", "failed", "sharpe_floor"}


def test_bt_s1_refuses_before_the_ic_test(driver):
    driver.main(["rules"])
    with pytest.raises(SystemExit, match="IC test"):
        driver.main(["bt-s1"])


def test_the_example_models_are_built_twice_and_judged(driver, monkeypatch, capsys):
    import subprocess

    driver.main(["rules"])

    def fake_build(command, **kwargs):
        out = Path(command[command.index("--out") + 1])
        out.mkdir(parents=True, exist_ok=True)
        ic = 0.05 if "--recipe-overlay" in command else 0.02
        models = {"example-crypto-mlp": {"backtest_rank_ic_20d": ic}, "example-crypto-seq": {"backtest_rank_ic_20d": 0.03}}
        (out / "example_models_manifest.json").write_text(json.dumps({"models": models}), encoding="utf-8")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_build)
    assert driver.main(["example-models"]) == 0
    verdict = json.loads((driver.OUT / "ex1.json").read_text(encoding="utf-8"))
    assert verdict["models"]["example-crypto-mlp"]["adopt"] and not verdict["models"]["example-crypto-seq"]["adopt"]
    assert verdict["recipe"]["sequence_training"]["early_stop_heads"] == ["rank_20d"]
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: types.SimpleNamespace(returncode=1))
    with pytest.raises(SystemExit, match="old example build failed"):
        driver.main(["example-models"])


def _metrics(best=4):
    split = {"rank_20d_ic": {"mean_ic": 0.3, "num_dates": 19}, "rank_20d_ic_non_overlapping": {"mean_ic": 0.3, "num_dates": 19}}
    return {"best_epoch": best, "epochs_ran": 9, "training_recipe": {"early_stop_metric": "rank_ic_non_overlapping"}, "train": split, "validation": split,
            "history": [{"epoch": 1, "validation_rank_20d_non_overlapping_mean_ic": 0.1}]}


REGIMES = (("regime_trend_bullish", "regime_trend_bearish", "regime_trend_sideways"), ("regime_volatility_low", "regime_volatility_normal", "regime_volatility_high"),
           ("regime_risk_on", "regime_risk_off", "regime_risk_neutral"))


def _diag_frame(heads, start="2021-11-01", days=70):
    rng = np.random.default_rng(3)
    dates = pd.bdate_range(start, periods=days).strftime("%Y-%m-%d")
    rows = []
    for date in dates:
        for ticker in CLASSES:
            outcome = rng.normal()
            row = {"date": date, "ticker": ticker, "target_return_1d": rng.normal(), "target_return_20d": outcome}
            row.update({column: 0.0 for columns in REGIMES for column in columns})
            row["regime_trend_bullish" if ticker < "F" else "regime_trend_bearish"] = 1.0
            row.update({head: outcome + rng.normal() for head in heads})
            rows.append(row)
    return pd.DataFrame(rows)


def test_the_diagnosis_reads_every_record_and_scores_the_models(driver, tmp_path, monkeypatch, capsys):
    import evaluation.dataset_io as dataset_io
    import evaluation.model_predictions as predictions

    driver.main(["rules"])
    ml = tmp_path / "ml"
    sources = driver.diag_sources(ml)
    for name in ("installed_seq", "g0007_mt"):
        source = sources[name]
        source["metrics"].parent.mkdir(parents=True, exist_ok=True)
        source["metrics"].write_text(json.dumps(_metrics()), encoding="utf-8")
        source["model"].write_text("{}", encoding="utf-8")
        source["schema"].write_text(json.dumps({"model_input_names": ["f1"], "window_size": 3}), encoding="utf-8")
    sources["installed_mt"]["schema"].write_text(json.dumps({"model_input_names": ["f1"]}), encoding="utf-8")
    run = ml / "cycle" / f"retrain_{driver.RUN}"
    run.mkdir(parents=True)
    (run / "walk_forward_run_id").write_text("walk-forward-z\n", encoding="utf-8")
    for index in (0, 1):
        window = ml / "versions" / "walk-forward-z" / f"window_{index}"
        window.mkdir(parents=True)
        (window / "sequence_training_metrics.json").write_text(json.dumps(_metrics(3 + index)), encoding="utf-8")
    for expert in ("bullish", "bearish", "sideways", "volatility"):
        (ml / "expert_models" / expert).mkdir(parents=True)
        (ml / "expert_models" / expert / "multitask_model.json").write_text("{}", encoding="utf-8")
    heads = ["direction", "direction_5d", "direction_20d", "rank_5d", "rank_20d", "sector_neutral_rank_20d", "residual_rank_20d"]
    frame = _diag_frame(heads)
    monkeypatch.setattr(dataset_io, "read_dataset_columns", lambda path, columns, start=None: frame.assign(f1=1.0))
    monkeypatch.setattr(predictions, "predict_heads", lambda data, export, names, wanted, **kwargs: {head: data[head].to_numpy() for head in wanted})
    assert driver.main(["diagnose", "--ml-dir", str(ml), "--legacy-moe", "--models", "installed_seq", "g0007_mt", "g0007_seq"]) == 0
    report = json.loads((driver.OUT / "diagnosis.json").read_text(encoding="utf-8"))
    assert set(report["selection"]) == {"installed_seq", "g0007_mt"} and report["walk_forward_selection"]["windows"]["window_1"]["sequence"]["best_epoch"] == 4
    assert report["models"]["installed_seq"]["ic"]["ml_a1"]["mean_class_ic"] > 0.3 and "g0007_seq" not in report["models"], "no model file: not scored"
    assert report["legacy_moe"]["20d"]["experts"] == 4 and set(report["funnel"]["by_class"]) == {"equity", "bond", "forex", "crypto"}
    assert driver.main(["diagnose", "--ml-dir", str(ml), "--skip-predictions", "--out", str(tmp_path / "d.json")]) == 0
    assert json.loads((tmp_path / "d.json").read_text(encoding="utf-8"))["models"] == {}
    assert driver.walk_forward_selection(tmp_path / "nowhere") == {}


def test_the_experts_are_retrained_on_p2_and_scored_beside_the_installed(driver, tmp_path, monkeypatch, capsys):
    import train

    driver.main(["rules"])
    with pytest.raises(SystemExit, match="resplit"):
        driver.main(["experts"])
    driver.SCREEN_DATASET.write_text("date,ticker\n2022-01-03,E0\n", encoding="utf-8")
    fake_root = tmp_path / "root"
    (fake_root / "ml" / "versions" / f"{driver.RUN}_base").mkdir(parents=True)
    (fake_root / "ml" / "versions" / f"{driver.RUN}_base" / "dataset_manifest.json").write_text("{}", encoding="utf-8")
    (fake_root / "config.json").write_text((driver.ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", fake_root)
    trained = {}

    def fake_train(config, dataset, manifest, output_dir, metrics_path):
        trained["windows"] = config["phase1"]["windows"]["training"]["end"]
        for expert in ("bullish", "bearish"):
            (output_dir / expert).mkdir(parents=True, exist_ok=True)
            (output_dir / expert / "multitask_model.json").write_text("{}", encoding="utf-8")
        return {}

    monkeypatch.setattr(train, "train_expert_models", fake_train)
    frame = _diag_frame(["direction"], start="2022-01-03", days=30)
    monkeypatch.setattr(driver, "diag_predictions", lambda source, heads, window: frame)
    assert driver.main(["experts"]) == 0 and trained["windows"] == "2020-12-31"
    report = json.loads((driver.OUT / "diagnosis_experts.json").read_text(encoding="utf-8"))
    assert report["experts"]["bullish"]["retrained"]["mean_class_ic"] is not None and report["experts"]["bullish"]["installed"] is None
    trained.clear()
    assert driver.main(["experts", "--score-only"]) == 0 and trained == {}


def test_score_rows_reads_the_backtest_rows_and_the_real_classes(driver, monkeypatch):
    import evaluation.model_predictions as predictions
    import retraining.slicing as slicing

    frame = _rows().rename(columns={"outcome": "target_return_20d"})
    frame["split"] = ["backtest" if index % 2 else "train" for index in range(len(frame))]
    monkeypatch.setattr(slicing, "read_csv_float32", lambda path: frame.copy())
    monkeypatch.setattr(driver, "load_export", lambda trial, seed: ({}, {"model_input_names": ["x"], "window_size": 30}, "sequence"))
    monkeypatch.setattr(predictions, "predict_heads", lambda data, export, names, heads, **kwargs: {head: np.arange(len(data), dtype=float) for head in heads})
    rows = driver.score_rows("S03", 0)
    assert len(rows) == len(frame) // 2 and list(rows.columns)[:3] == ["date", "ticker", "outcome"] and "sector_neutral_rank_20d" in rows
    real = load_script("v672_research").asset_classes()
    assert real and set(real.values()) >= {"equity", "crypto"}


def test_load_export_reads_a_versions_files(driver, tmp_path, monkeypatch):
    folder = tmp_path / "ml" / "versions" / driver.version_id("M02", 1)
    folder.mkdir(parents=True)
    (folder / "multitask_model.json").write_text('{"export": 1}', encoding="utf-8")
    (folder / "multitask_feature_schema.json").write_text('{"model_input_names": []}', encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", tmp_path)
    assert driver.load_export("M02", 1) == ({"export": 1}, {"model_input_names": []}, "multitask")


def test_the_long_scores_the_ic_test_and_the_book_trial(driver, tmp_path, monkeypatch, capsys):
    import sys as _sys
    import types as _types

    driver.main(["rules"])
    dates = pd.bdate_range("2023-01-02", "2026-11-02").strftime("%Y-%m-%d")
    tickers = list(CLASSES)
    rng = np.random.default_rng(5)
    closes = pd.DataFrame(np.exp(np.cumsum(rng.normal(0, 0.01, (len(dates), len(tickers))), axis=0)), index=dates, columns=tickers)
    future = closes.shift(-20) / closes - 1.0
    tables = {"candidate": future.fillna(0.0) + rng.normal(0, 0.01, future.shape), "installed": pd.DataFrame(rng.normal(size=future.shape), index=dates, columns=tickers)}
    panel = _types.SimpleNamespace(known=closes, asset_class=dict(CLASSES))
    fake = _types.ModuleType("v6610_research")
    fake.score_panel = lambda sources, end: (panel, tables)
    frame = pd.DataFrame({"date": ["2025-06-01", "2025-07-01"], "ticker": ["E0", "E0"], "f": [1.0, 2.0]})
    fake.g7_exports = lambda run: {"multitask": ({}, {"model_input_names": ["f"]}), "sequence": ({}, {"model_input_names": ["f"]})}
    fake.window_overlap = lambda base, window, names, start, end: {"rows": 1}
    monkeypatch.setitem(_sys.modules, "v6610_research", fake)
    (driver.OUT / "winner.json").write_text(json.dumps({"seq": {"winner": "S10", "candidates": {"S10": {"mean_class_ic": 0.06}}}, "mt": {"winner": None}}), encoding="utf-8")
    assert driver.main(["install4-ic"]) == 0
    result = json.loads((driver.OUT / "install4_ic.json").read_text(encoding="utf-8"))
    assert result["table"] == "ml_a1" and result["test"]["passed"] and result["difference"]["p05"] > 0

    import evaluation.dataset_io as dataset_io
    import evaluation.model_book_research as research

    monkeypatch.setattr(dataset_io, "read_dataset_columns", lambda path, columns, start=None: frame.copy())
    score = pd.DataFrame({"date": ["2023-07-03"], "ticker": ["E0"], "score": [0.5]})
    monkeypatch.setattr(research, "installed_score_tables", lambda dataset, exports, start, end, universe: dict.fromkeys(("inst_a1", "inst_a2", "inst_a3"), score))
    walk = tmp_path / "root" / "ml" / "cycle" / f"retrain_{driver.G8_RUN}" / "scores"
    walk.mkdir(parents=True)
    for name in ("ml_a1", "ml_a2", "ml_a3"):
        pd.DataFrame({"date": ["2023-06-30"], "ticker": ["E0"], "score": [0.1]}).to_csv(walk / f"{name}.csv", index=False)
    (tmp_path / "root" / "config.json").write_text((driver.ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", tmp_path / "root")
    assert driver.main(["wf-scores", "--window-dataset", str(tmp_path / "w.csv")]) == 0
    long = pd.read_csv(driver.OUT / "scores" / "long_a1.csv")
    assert list(long["date"]) == ["2023-06-30", "2023-07-03"], "the walk-forward to the seam, then the final models"

    import evaluation.model_book_round as round_module

    v669 = tmp_path / "v669"
    v669.mkdir()
    for name in driver.ROUND_FILES:
        (v669 / name).write_text("x", encoding="utf-8")
    (v669 / "blend_blend.json").write_text(json.dumps({"model_share": 0.3, "sharpe": 0.617}), encoding="utf-8")
    (v669 / "verification.json").write_text(json.dumps({"median_phase": 8}), encoding="utf-8")
    monkeypatch.setattr(driver, "V669", v669)
    spec = _types.SimpleNamespace(rebalance_every=20, params={"table": "ml_a1"})
    monkeypatch.setattr(round_module, "check_freeze", lambda out: {"definition": {}})
    monkeypatch.setattr(round_module, "candidate_spec", lambda frozen: spec)
    seen = {}
    monkeypatch.setattr(round_module, "load_round_context", lambda root, sources: seen.setdefault("sources", sources))

    def blend(context, out, **kwargs):
        (out / "weights").mkdir(parents=True, exist_ok=True)
        (out / "weights" / f"{kwargs['name']}.csv").write_text("date,ticker,weight\n", encoding="utf-8")
        seen.setdefault("windows", []).append((kwargs["name"], kwargs["start"], kwargs["end"]))
        return {"sharpe": 0.6, "rows": 10}

    monkeypatch.setattr(round_module, "blend_stage", blend)
    instrument = _types.ModuleType("v650_instrument")
    instrument.RUN_CONFIGS = tmp_path / "run_configs"
    instrument.target_path_config = lambda base, weights_path, weights_sha256, window: {"weights": weights_path}
    monkeypatch.setitem(_sys.modules, "v650_instrument", instrument)
    monkeypatch.setattr(driver, "BT_S1", tmp_path / "root" / "ml" / "evaluation" / "v672" / "bt_s1")
    assert driver.main(["bt-s1"]) == 0 and (instrument.RUN_CONFIGS / "v672_bt_s1.json").exists()
    assert driver.main(["bt-s1"]) == 0
    rows = [json.loads(line) for line in driver.LEDGER.read_text(encoding="utf-8").splitlines()]
    assert [row["trial_id"] for row in rows] == ["v672_b03_ml_a1"], "the book trial is counted once"
    assert seen["sources"]["ml_a1"].name == "long_a1.csv"
    assert driver.main(["bt-s1", "--long"]) == 0 and (instrument.RUN_CONFIGS / "v672_bt_l.json").exists()
    assert seen["windows"][-1] == ("blend_long", "2019-01-01", "2026-11-02") and len(driver.LEDGER.read_text(encoding="utf-8").splitlines()) == 1, "the long run is no trial"


def test_the_owner_override_names_the_recipes_and_never_rewrites_the_winners(driver):
    driver.main(["rules"])
    (driver.OUT / "winner.json").write_text(json.dumps({"seq": {"winner": None}, "mt": {"winner": None}}), encoding="utf-8")
    (driver.OUT / "confirm_verdict.json").write_text(json.dumps({"seq": {"confirmed": []}, "mt": {"confirmed": []}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="no family has a winner"):
        driver.main(["overlay"])
    with pytest.raises(SystemExit, match="no owner_override.json"):
        driver.main(["overlay", "--owner-override"])
    (driver.OUT / "owner_override.json").write_text(json.dumps({"install": {"seq": "S04", "mt": "M02"}}), encoding="utf-8")
    assert driver.main(["overlay", "--owner-override"]) == 0
    sections = json.loads((driver.OUT / "winner_overlay.json").read_text(encoding="utf-8"))["phase_v2"]["retraining"]
    assert sections["sequence_training"]["ranking_loss"] == {"objective": "ls_sharpe"} and sections["sequence_training"]["early_stop_heads"] == ["rank_20d", "rank_5d"]
    assert sections["multitask_training"]["learning_rate"] == 0.0002 and sections["multitask_training"]["weight_decay"] == 0.05
    assert json.loads((driver.OUT / "winner.json").read_text(encoding="utf-8"))["seq"]["winner"] is None



# ---------------------------------------------------------------------------
# R-MOE1 (owner's choice, 2026-11-28): the legacy mixture of experts as one book trial
# ---------------------------------------------------------------------------


def _moe_panel(monkeypatch, *, informative: bool):
    import sys as _sys
    import types as _types

    dates = pd.bdate_range("2023-01-02", "2026-11-02").strftime("%Y-%m-%d")
    tickers = list(CLASSES)
    rng = np.random.default_rng(11)
    closes = pd.DataFrame(np.exp(np.cumsum(rng.normal(0, 0.01, (len(dates), len(tickers))), axis=0)), index=dates, columns=tickers)
    future = (closes.shift(-20) / closes - 1.0).fillna(0.0)
    noise = pd.DataFrame(rng.normal(size=future.shape), index=dates, columns=tickers)
    candidate = future + rng.normal(0, 0.01, future.shape) if informative else noise
    panel = _types.SimpleNamespace(known=closes, asset_class=dict(CLASSES))
    fake = _types.ModuleType("v6610_research")
    fake.score_panel = lambda sources, end: (panel, {"candidate": candidate, "installed": noise if informative else future})
    monkeypatch.setitem(_sys.modules, "v6610_research", fake)


def _moe_book_world(driver, monkeypatch, tmp_path):
    import sys as _sys
    import types as _types

    import evaluation.model_book_round as round_module

    v669 = tmp_path / "v669"
    v669.mkdir(exist_ok=True)
    for name in driver.ROUND_FILES:
        (v669 / name).write_text("x", encoding="utf-8")
    (v669 / "blend_blend.json").write_text(json.dumps({"model_share": 0.3, "sharpe": 0.617}), encoding="utf-8")
    (v669 / "verification.json").write_text(json.dumps({"median_phase": 8}), encoding="utf-8")
    monkeypatch.setattr(driver, "V669", v669)
    monkeypatch.setattr(round_module, "check_freeze", lambda out: {"definition": {}})
    monkeypatch.setattr(round_module, "candidate_spec", lambda frozen: _types.SimpleNamespace(rebalance_every=20, params={"table": "ml_a1"}))
    seen = {}
    monkeypatch.setattr(round_module, "load_round_context", lambda root, sources: seen.setdefault("sources", sources))

    def blend(context, out, **kwargs):
        (out / "weights").mkdir(parents=True, exist_ok=True)
        (out / "weights" / f"{kwargs['name']}.csv").write_text("date,ticker,weight\n", encoding="utf-8")
        return {"sharpe": 0.68, "rows": 10}

    monkeypatch.setattr(round_module, "blend_stage", blend)
    instrument = _types.ModuleType("v650_instrument")
    instrument.RUN_CONFIGS = tmp_path / "run_configs"
    instrument.target_path_config = lambda base, weights_path, weights_sha256, window: {"weights": weights_path}
    monkeypatch.setitem(_sys.modules, "v650_instrument", instrument)
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    (root / "config.json").write_text((driver.ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", root)
    monkeypatch.setattr(driver, "MOE1_OUT", root / "ml" / "evaluation" / "v672" / "moe1")
    return seen, instrument


def test_r_moe1_rules_are_written_once_before_its_scores(driver, capsys):
    assert driver.main(["moe-rules"]) == 0 and "moe1/rules.json written" in capsys.readouterr().out
    assert json.loads((driver.MOE1_OUT / "rules.json").read_text(encoding="utf-8"))["round"] == "R-MOE1"
    with pytest.raises(SystemExit, match="never rewritten"):
        driver.main(["moe-rules"])


def test_the_moe_scores_need_the_pinned_models_and_write_both_tables_and_their_long_files(driver, monkeypatch, tmp_path, capsys):
    import evaluation.dataset_io as dataset_io
    import retraining.artifact_pins as pins

    driver.main(["moe-rules"])
    root = tmp_path / "root"
    (root / "ml").mkdir(parents=True)
    (root / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(driver, "ROOT", root)
    monkeypatch.setattr(pins, "artifact_problems", lambda ml_dir, path: ["model_weights.json does not match its pin"])
    with pytest.raises(SystemExit, match="not the pinned ones"):
        driver.main(["moe-scores"])
    monkeypatch.setattr(pins, "artifact_problems", lambda ml_dir, path: [])
    scores = driver.OUT / "scores"
    scores.mkdir(parents=True)
    pd.DataFrame({"date": ["2023-07-03"], "ticker": ["E0"], "score": [0.4]}).to_csv(scores / "inst_a1.csv", index=False)
    pd.DataFrame({"date": ["2023-06-30", "2023-07-03"], "ticker": ["E0", "E0"], "score": [0.1, 0.4]}).to_csv(scores / "long_a1.csv", index=False)
    seen = {}
    monkeypatch.setattr(dataset_io, "read_dataset_columns", lambda path, columns, start=None: seen.update(path=path, columns=columns, start=start) or pd.DataFrame())
    monkeypatch.setattr(driver.rnd, "moe_dataset_columns", lambda root: ["f1"])
    table = pd.DataFrame({"date": ["2023-07-03"], "ticker": ["E0"], "score": [0.7]})
    monkeypatch.setattr(driver.rnd, "installed_moe_tables", lambda root, config, dataset, inst_a1, start, end: seen.update(window=(start, end), a1=len(inst_a1))
                        or {"inst_m1": table, "inst_x1": table})
    assert driver.main(["moe-scores"]) == 0
    assert seen["path"] == root / "ml" / "datasets" / "full_dataset.csv" and seen["columns"] == ["date", "ticker", "f1"] and seen["start"] == "2023-06-01"
    assert seen["window"] == tuple(driver.sr.MOE1["window"]) and seen["a1"] == 1 and "inst_x1: 1 rows (1 scored)" in capsys.readouterr().out
    assert pd.read_csv(driver.MOE1_OUT / "scores" / "long_x1.csv")["score"].tolist() == [0.1, 0.7], "the walk-forward ml_a1 to the seam, ml_x1 after it"
    assert driver.main(["moe-scores", "--dataset", str(tmp_path / "d.csv")]) == 0 and seen["path"] == tmp_path / "d.csv"


def test_the_moe_ic_test_reports_the_signal_beside_the_trial(driver, monkeypatch):
    driver.main(["moe-rules"])
    _moe_panel(monkeypatch, informative=False)
    assert driver.main(["moe-ic"]) == 0
    result = json.loads((driver.MOE1_OUT / "ic.json").read_text(encoding="utf-8"))
    assert result["table"] == "ml_x1" and not result["test"]["passed"] and set(result["signal_report"]) == {"candidate_class_ic", "difference", "stride20_class_mean_ic"}
    assert result["stride20_class_mean_ic"]["installed"] > result["stride20_class_mean_ic"]["candidate"]


def test_the_moe_book_is_counted_once_and_gets_a_lean_config_only_after_its_ic_test_passed(driver, monkeypatch, tmp_path):
    driver.main(["moe-rules"])
    seen, instrument = _moe_book_world(driver, monkeypatch, tmp_path)
    driver.MOE1_OUT.mkdir(parents=True)
    for name in ("rules.json", "rules.sha256"):
        (driver.MOE1_OUT / name).write_bytes((driver.OUT / "moe1" / name).read_bytes())
    with pytest.raises(SystemExit, match="moe-ic first"):
        driver.main(["moe-book"])
    (driver.MOE1_OUT / "ic.json").write_text(json.dumps({"test": {"passed": False}}), encoding="utf-8")
    assert driver.main(["moe-book"]) == 0 and not (instrument.RUN_CONFIGS / "v672_moe1.json").exists()
    assert seen["sources"]["ml_a1"].name == "long_x1.csv" and seen["sources"]["ml_a2"].name == "long_a2.csv"
    book = json.loads((driver.MOE1_OUT / "book.json").read_text(encoding="utf-8"))
    assert book["ic_passed"] is False and book["sharpe"] == 0.68 and "run_config" not in book
    (driver.MOE1_OUT / "ic.json").write_text(json.dumps({"test": {"passed": True}}), encoding="utf-8")
    assert driver.main(["moe-book"]) == 0 and (instrument.RUN_CONFIGS / "v672_moe1.json").exists()
    rows = [json.loads(line) for line in driver.LEDGER.read_text(encoding="utf-8").splitlines()]
    assert [(row["trial_id"], row["track"]) for row in rows] == [("v672_moe1_ml_x1", "R-MOE1")], "one counted trial"


def test_the_moe_verdict_without_and_with_its_lean_run(driver, monkeypatch, tmp_path):
    driver.main(["moe-rules"])
    (driver.MOE1_OUT / "ic.json").write_text(json.dumps({"test": {"passed": False}}), encoding="utf-8")
    assert driver.main(["moe-verdict"]) == 0
    verdict = json.loads((driver.MOE1_OUT / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["install"] is False and verdict["failed"] == ["a", "b", "c", "d"] and verdict["lean"] is None
    (driver.MOE1_OUT / "ic.json").write_text(json.dumps({"test": {"passed": True}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="needs the Lean run"):
        driver.main(["moe-verdict"])
    monkeypatch.setattr(driver, "ROOT", tmp_path)
    rng = np.random.default_rng(1)
    for name in ("cand", driver.sr.MOE1["pin_run"]):
        folder = tmp_path / ("backtests" if name != "cand" else "") / name
        folder.mkdir(parents=True)
        values = [[86400 * d, float(rng.normal(0.05, 0.5))] for d in range(1, 60)]
        result = {"charts": {"Strategy Equity": {"series": {"Return": {"values": values}, "Equity": {"values": values}}}}, "statistics": {"Sharpe Ratio": "0.58", "Drawdown": "9%"}}
        (folder / "5.json").write_text(json.dumps(result), encoding="utf-8")
    assert driver.main(["moe-verdict", "--lean-dir", str(tmp_path / "cand"), "--completed", "--log-clean"]) == 0
    verdict = json.loads((driver.MOE1_OUT / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["lean"]["sharpe"] == 0.58 and verdict["sharpe_floor"] == pytest.approx(driver.sr.MOE1["pin_sharpe"] - verdict["band"]["band"])


def test_the_override_gives_the_moe_book_its_lean_configs_for_both_windows(driver, monkeypatch, tmp_path):
    driver.main(["moe-rules"])
    _seen, instrument = _moe_book_world(driver, monkeypatch, tmp_path)
    driver.MOE1_OUT.mkdir(parents=True)
    for name in ("rules.json", "rules.sha256"):
        (driver.MOE1_OUT / name).write_bytes((driver.OUT / "moe1" / name).read_bytes())
    (driver.MOE1_OUT / "ic.json").write_text(json.dumps({"test": {"passed": False}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="only an installed book"):
        driver.main(["moe-book", "--long"])
    (driver.MOE1_OUT / "owner_override.json").write_text(json.dumps({"install": "ml_x1"}), encoding="utf-8")
    assert driver.main(["moe-book"]) == 0 and (instrument.RUN_CONFIGS / "v672_moe1.json").exists()
    assert driver.main(["moe-book", "--long"]) == 0 and (instrument.RUN_CONFIGS / "v672_moe1_l.json").exists()
    assert json.loads((driver.MOE1_OUT / "book_long.json").read_text(encoding="utf-8"))["owner_override"] is True
    assert len(driver.LEDGER.read_text(encoding="utf-8").splitlines()) == 1, "the long run is no trial"


CONFIG_TEXT = '{\r\n "phase_v2": {\r\n  "target_weights": {\r\n   "weights_sha256": "' + "a" * 64 + '"\r\n  },\r\n  "model_book": {\r\n   "legacy_moe": {\r\n    "enabled": false\r\n   }\r\n  }\r\n }\r\n}\r\n'


def test_the_moe_config_edit_changes_the_hash_and_the_switch_only(driver):
    changed = driver.moe_config_text(CONFIG_TEXT, weights_sha256="b" * 64, enabled=True)
    assert changed == CONFIG_TEXT.replace("a" * 64, "b" * 64).replace('"enabled": false', '"enabled": true') and "\r\n" in changed
    assert driver.moe_config_text(changed, weights_sha256="a" * 64, enabled=False) == CONFIG_TEXT
    with pytest.raises(SystemExit, match="no target_weights"):
        driver.moe_config_text("{}", weights_sha256="b" * 64, enabled=True)


def test_the_moe_install_needs_the_override_and_a_clean_run_within_the_band_and_restores(driver, monkeypatch, tmp_path):
    driver.main(["moe-rules"])
    root = tmp_path / "root"
    (root / "ml").mkdir(parents=True)
    monkeypatch.setattr(driver, "ROOT", root)
    (root / "config.json").write_bytes(CONFIG_TEXT.encode("utf-8"))
    (root / "ml" / "target_weights.csv").write_text("date,ticker,weight\nold\n", encoding="utf-8")
    (root / "ml" / "target_weights_candidate.json").write_text(json.dumps({"kind": "blend", "pinned_run": "2026-11-26_13-33-01"}), encoding="utf-8")
    weights = driver.MOE1_OUT / "bt" / "weights" / "blend.csv"
    weights.parent.mkdir(parents=True)
    weights.write_text("date,ticker,weight\nnew\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="no moe1/owner_override.json"):
        driver.main(["moe-install", "--lean-dir", "backtests/run1"])
    (driver.MOE1_OUT / "owner_override.json").write_text(json.dumps({"install": "ml_x1"}), encoding="utf-8")
    (driver.MOE1_OUT / "verdict.json").write_text(json.dumps({"failed": ["a"], "lean": {"run": "other", "completed": True, "log_clean": True}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="clean engine log"):
        driver.main(["moe-install", "--lean-dir", "backtests/run1"])
    (driver.MOE1_OUT / "verdict.json").write_text(json.dumps({"failed": ["a", "c"], "lean": {"run": "run1", "completed": True, "log_clean": True}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="ask the owner again"):
        driver.main(["moe-install", "--lean-dir", "backtests/run1"])
    (driver.MOE1_OUT / "verdict.json").write_text(json.dumps({"failed": ["a"], "lean": {"run": "run1", "completed": True, "log_clean": True}}), encoding="utf-8")
    assert driver.main(["moe-install", "--lean-dir", "backtests/run1"]) == 0
    import hashlib

    config = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert config["phase_v2"]["model_book"]["legacy_moe"]["enabled"] is True
    assert config["phase_v2"]["target_weights"]["weights_sha256"] == hashlib.sha256(weights.read_bytes()).hexdigest()
    assert (root / "ml" / "target_weights.csv").read_text(encoding="utf-8").endswith("new\n")
    assert json.loads((root / "ml" / "target_weights_candidate.json").read_text(encoding="utf-8"))["pinned_run"] == "run1"
    lifecycle = [json.loads(line) for line in (root / "ml" / "generations" / "lifecycle.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lifecycle[-1]["payload"]["event"] == "book_signal_changed" and lifecycle[-1]["payload"]["verified"] is False
    with pytest.raises(SystemExit, match="already installed"):
        driver.main(["moe-install", "--lean-dir", "backtests/run1"])
    assert driver.main(["moe-restore"]) == 0
    assert (root / "config.json").read_bytes() == CONFIG_TEXT.encode("utf-8") and (root / "ml" / "target_weights.csv").read_text(encoding="utf-8").endswith("old\n")
    assert not (root / "ml" / "backups" / "pre_moe1").exists()
    with pytest.raises(SystemExit, match="nothing to restore"):
        driver.main(["moe-restore"])


def test_the_driver_runs_as_a_script(monkeypatch, capsys):
    from script_loader import run_script

    assert run_script("v672_research", ["--help"], monkeypatch) == 0 and "moe-install" in capsys.readouterr().out
