"""scripts/v672_install.py (V6.7.2, #432): the owner override replaces the whole model set or nothing, needs a clean Lean run before the
book moves, and goes back exactly as it was."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pytest

from evaluation.generation_registry import Generation, lifecycle_is_intact, load_registry, read_lifecycle, save_registry
from script_loader import fake_module, load_script, run_script

CONFIG = """{
    "phase1": {"windows": {"holdout": {"start": "2025-07-01", "end": "2026-11-02"}}},
    "phase_v2": {
        "target_weights": {
            "weights_sha256": "%s"
        },
        "model_book": {
            "candidate_path": "ml/target_weights_candidate.json"
        }
    }
}
""" % ("0" * 64)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _csv(path: Path, rows) -> Path:
    return _write(path, "\n".join(",".join(row) for row in [("date", "split", "x"), *rows]) + "\n")


@pytest.fixture
def install(monkeypatch, tmp_path):
    module = load_script("v672_install")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "OUT", tmp_path / "ml" / "evaluation" / "v672")
    _write(tmp_path / "config.json", CONFIG)
    _write(module.OUT / "owner_override.json", json.dumps({"install": {"seq": "S04", "mt": "M02"}}))
    _write(module.OUT / "winner_overlay.json", json.dumps({"phase_v2": {}}))
    return module


@pytest.fixture
def vintage(install, tmp_path):
    """The vintage's files, an installed set that differs, and the book's state files."""
    for name, source in install.copies().items():
        _write(source, f"new {name}")
        _write(tmp_path / "ml" / name, f"old {name}")
        os.utime(source, (1_700_000_000, 1_700_000_000))
    _csv(install.versions("base") / "full_dataset.csv", [("2021-01-04", "train", "1"), ("2022-01-03", "validation", "2"), ("2025-06-27", "backtest", "3"), ("2025-06-30", "backtest", "gone")])
    _csv(tmp_path / "ml" / "datasets" / "full_dataset.csv", [("2021-01-04", "train", "old")])
    _write(tmp_path / "ml" / "target_weights.csv", "old weights")
    _write(tmp_path / "ml" / "target_weights_candidate.json", json.dumps({"kind": "blend", "pinned_run": "old"}))
    generations = tmp_path / "ml" / "generations"
    generations.mkdir(parents=True)
    save_registry(generations / "registry.json", {"g0006": Generation(id="g0006", kind="model", tier="installed", stage="active", born="2026-11-16", procedure_sha256="a" * 64, note="the model book.")})
    _write(install.OUT / "bt_s1" / "weights" / "blend.csv", "new weights")
    return _csv(tmp_path / "window.csv", [("2025-06-27", "backtest", "seen"), ("2025-06-30", "backtest", "4"), ("2025-07-01", "backtest", "5"), ("2025-07-02", "train", "6")])


def _lean(install, *, run="2026-11-28_10-00-00", **facts):
    _write(install.OUT / "r_install4.json", json.dumps({"install": False, "lean": {"run": run, "completed": True, "log_clean": True, **facts}}))
    return f"backtests/{run}"


def test_nothing_is_installed_without_the_owners_decision_or_with_a_file_missing(install, vintage):
    (install.versions("seq") / "sequence_model.json").unlink()
    with pytest.raises(SystemExit, match="not complete.*sequence_model.json"):
        install.main(["models", "--window-dataset", str(vintage)])
    assert not install.backup_paths()[0].exists()
    (install.OUT / "owner_override.json").unlink()
    for command in (["models", "--window-dataset", str(vintage)], ["book", "--lean-dir", "x"]):
        with pytest.raises(SystemExit, match="owner's decision"):
            install.main(command)


def test_the_models_go_in_as_one_set_with_the_dataset_rebuilt_and_come_back_as_they_were(install, vintage, tmp_path, capsys):
    ml = tmp_path / "ml"
    assert install.main(["models", "--window-dataset", str(vintage)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == {"base": 3, "window": 2, "dropped": 1} and report["copied"] == len(install.copies())
    assert (ml / "scaler_stats.json").read_text(encoding="utf-8") == "new scaler_stats.json"
    assert (ml / "expert_models" / "bullish" / "model.pt").read_text(encoding="utf-8") == "new expert_models/bullish/model.pt"
    assert int((ml / "sequence_model.json").stat().st_mtime) == 1_700_000_000, "the model's age is counted from its training"
    with (ml / "datasets" / "full_dataset.csv").open(encoding="utf-8") as handle:
        assert [tuple(row) for row in csv.reader(handle)][1:] == [("2021-01-04", "train", "1"), ("2022-01-03", "validation", "2"), ("2025-06-27", "backtest", "3"),
                                                                  ("2025-06-30", "backtest", "4"), ("2025-07-01", "holdout", "5")]
    assert (ml / "datasets" / "backtest_dataset.csv").read_text(encoding="utf-8") == "date,split,x\n2025-06-27,backtest,3\n2025-06-30,backtest,4\n"
    assert json.loads((ml / "artifact_pins.json").read_text(encoding="utf-8"))["files"]["scaler_stats.json"]
    with pytest.raises(SystemExit, match="installed already"):
        install.main(["models", "--window-dataset", str(vintage)])
    assert install.main(["restore"]) == 0
    assert (ml / "scaler_stats.json").read_text(encoding="utf-8") == "old scaler_stats.json"
    assert "old" in (ml / "datasets" / "full_dataset.csv").read_text(encoding="utf-8") and (tmp_path / "config.json").read_text(encoding="utf-8") == CONFIG
    assert not install.backup_paths()[0].exists(), "a restored install can be repeated"
    with pytest.raises(SystemExit, match="nothing to restore"):
        install.main(["restore"])


def test_a_restore_without_moved_datasets_and_a_window_with_other_columns(install, vintage, tmp_path):
    (tmp_path / "ml" / "datasets" / "full_dataset.csv").unlink()
    _write(vintage, "date,split,other\n")
    with pytest.raises(SystemExit, match="does not hold the columns"):
        install.main(["models", "--window-dataset", str(vintage)])
    install.backup_paths()[1].rmdir()
    assert install.main(["restore"]) == 0
    assert (tmp_path / "ml" / "scaler_stats.json").read_text(encoding="utf-8") == "old scaler_stats.json"


def test_the_book_moves_only_after_a_clean_lean_run_of_these_models(install, vintage, tmp_path, capsys):
    with pytest.raises(SystemExit, match="did not complete"):
        install.main(["book", "--lean-dir", "backtests/2026-11-28_10-00-00"])
    for facts in ({"completed": False}, {"log_clean": False}):
        with pytest.raises(SystemExit, match="did not complete"):
            install.main(["book", "--lean-dir", _lean(install, **facts)])
    folder = _lean(install)
    with pytest.raises(SystemExit, match="did not complete"):
        install.main(["book", "--lean-dir", "backtests/another"])
    with pytest.raises(SystemExit, match="run `models` first"):
        install.main(["book", "--lean-dir", folder])
    install.main(["models", "--window-dataset", str(vintage)])
    assert install.main(["check"]) == 1
    problems = json.loads(capsys.readouterr().out.split("\n", 1)[1])["problems"]
    assert problems == ["ml/target_weights.csv is not the file config.json names", "the model book reads another install's scores"]
    assert install.main(["book", "--lean-dir", folder]) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is False
    config = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["phase_v2"]
    assert config["model_book"] == {"scores_dir": "ml/evaluation/v672/scores", "selection_scores_dir": "ml/cycle/retrain_v672_g0008/scores",
                                    "candidate_path": "ml/target_weights_candidate.json"}
    assert json.loads((tmp_path / "ml" / "target_weights_candidate.json").read_text(encoding="utf-8")) == {"kind": "blend", "pinned_run": "2026-11-28_10-00-00"}
    generations = tmp_path / "ml" / "generations"
    owner = load_registry(generations / "registry.json")["g0006"]
    assert owner.vintages == ("v672_g0008",) and "not verified" in owner.note and owner.procedure_sha256 == "a" * 64
    event = read_lifecycle(generations / "lifecycle.jsonl")[-1]["payload"]
    assert event["owner_override"] == {"seq": "S04", "mt": "M02"} and event["verified"] is False and lifecycle_is_intact(generations / "lifecycle.jsonl")[0]
    assert install.main(["check"]) == 0 and json.loads(capsys.readouterr().out) == {"problems": []}
    assert install.main(["book", "--lean-dir", folder]) == 0 and len(read_lifecycle(generations / "lifecycle.jsonl")) == 1, "a repeat adds no second vintage"
    (tmp_path / "ml" / "gating_model.json").write_text("rewritten", encoding="utf-8")
    assert install.install_problems() == ["gating_model.json does not match its pin", "gating_model.json is not the vintage's"]


def test_the_config_keeps_its_line_endings_and_refuses_another_shape(install):
    text = CONFIG.replace("\n", "\r\n")
    changed = install.installed_config(text, weights_sha256="f" * 64, selection_dir="wf")
    assert "\n" not in changed.replace("\r\n", "") and json.loads(changed)["phase_v2"]["target_weights"]["weights_sha256"] == "f" * 64
    with pytest.raises(SystemExit, match="weights_sha256 values"):
        install.installed_config("{}", weights_sha256="f" * 64, selection_dir="wf")
    with pytest.raises(SystemExit, match="model_book block"):
        install.installed_config(CONFIG.replace("model_book", "other"), weights_sha256="f" * 64, selection_dir="wf")


def test_the_experts_are_refitted_on_the_vintages_dataset(install, monkeypatch, tmp_path, capsys):
    _write(tmp_path / "ml" / "cycle" / "retrain_v672_g0008" / "config.json", json.dumps({"name": "x"}))
    _write(install.versions("base") / "dataset_manifest.json", "{}")
    _csv(install.versions("base") / "full_dataset.csv", [("2021-01-04 00:00:00", "train", "1")])
    seen = {}

    def fit(config, dataset, manifest, *, output_dir, metrics_path):
        seen.update(config=config, dates=list(dataset["date"]))
        for name, path in install.copies().items():
            if name.startswith("expert_") and not (seen.get("partial") and path.name == "model.pt"):
                _write(path, "fitted")

    fake_module(monkeypatch, "train", train_expert_models=fit)
    assert install.main(["experts"]) == 0 and seen["config"] == {"name": "x"} and seen["dates"] == ["2021-01-04"]
    assert json.loads(capsys.readouterr().out)["missing"] == []
    next(path for name, path in install.copies().items() if name.endswith("model.pt")).unlink()
    seen["partial"] = True
    assert install.main(["experts"]) == 1


def test_run_as_a_script_it_refuses_a_missing_command(monkeypatch, capsys):
    assert run_script("v672_install", [], monkeypatch) == 2
    assert "required" in capsys.readouterr().err
