"""V6.7.2: the model-stack round, from the rules to the install decision (R-DIAG1, R-STACK1, R-STACK1-CONFIRM, R-INSTALL4, R-EX1).
The rules and verdicts live in `evaluation/stack_round.py`; this script only reads and writes the evidence files under ml/evaluation/v672/.

    python scripts/v672_research.py rules                       # once: rules.json and its hash (then scripts/vault_record.py)
    python scripts/v672_research.py resplit                     # g0007's dataset with protocol P2's split column -> screen_dataset.csv
    python scripts/v672_research.py train --trial S03 [--seed 0]   # one screen trial's trainer (low profile; resumes a sequence checkpoint)
    python scripts/v672_research.py score --trial S03 [--seed 0] [--failed]   # its score on 2022-01..2023-06, a ledger row
    python scripts/v672_research.py screen-gate                 # screen_scores.json -> screen_verdict.json (with the PBO)
    python scripts/v672_research.py confirm-gate                # seed_scores.json -> confirm_verdict.json
    python scripts/v672_research.py ensemble --family seq       # E: the three seeds' mean outputs, scored (counted)
    python scripts/v672_research.py winner                      # K and E judged, each family's winner -> winner.json
    python scripts/v672_research.py diagnose [--legacy-moe]     # R-DIAG1: diagnosis.json (selection window only, no trial)
    python scripts/v672_research.py experts [--score-only]       # R-DIAG1: the regime experts retrained on P2 against the installed ones
    python scripts/v672_research.py overlay                     # the winners' config patch for the g0008 stack retrain -> winner_overlay.json
    python scripts/v672_research.py wf-scores --window-dataset W.csv   # g0008's long score tables (walk-forward, then the final models)
    python scripts/v672_research.py install4-ic                 # R-INSTALL4 (a): the daily IC difference against the installed ml_a1
    python scripts/v672_research.py bt-s1                       # R-INSTALL4 (b): the book trial's weights, its ledger row and the Lean run config
    python scripts/v672_research.py install4 --lean-dir backtests/<run> --completed --log-clean   # the verdict with the band
    python scripts/v672_research.py example-models              # R-EX1: the example models as today and with the fixed recipe -> ex1.json
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evaluation import model_book_research as research_tables  # noqa: E402
from evaluation import model_book_round as rnd  # noqa: E402
from evaluation import stack_round as sr  # noqa: E402

OUT = ROOT / "ml" / "evaluation" / "v672"
RUN = "v6610_g0007"
LEDGER = OUT / "trial_ledger.jsonl"
SCREEN_DATASET = OUT / "screen_dataset.csv"
PREDICTIONS = OUT / "predictions"
CONFIGS = OUT / "configs"
OUTCOME = "target_return_20d"
FAMILY_HEADS = {"seq": ["rank_20d", "rank_5d", "sector_neutral_rank_20d"], "mt": ["sector_neutral_rank_20d", "rank_20d", "rank_5d"]}
TABLE_HEADS = {"ml_a1": ["rank_20d", "rank_5d"], "ml_a2": ["sector_neutral_rank_20d"], "ml_a3": ["sector_neutral_rank_20d"]}
TRAINERS = {"seq": "train_sequence.py", "mt": "train_multitask.py"}
EXPORTS = {"seq": ("sequence_model.json", "sequence_feature_schema.json", "sequence"),
           "mt": ("multitask_model.json", "multitask_feature_schema.json", "multitask")}


def base_dir(run: str = RUN) -> Path:
    return ROOT / "ml" / "versions" / f"{run}_base"


def version_id(trial: str, seed: int) -> str:
    return f"v672_{trial}_s{seed}"


def cmd_rules(args) -> int:
    digest = rnd.write_rules(OUT, sr.rules_payload(written=datetime.date.today().isoformat()))
    print(f"rules.json written; sha256 {digest}")
    return 0


MOE1_OUT = OUT / "moe1"


def cmd_moe_rules(args) -> int:
    """R-MOE1's rules (the legacy mixture of experts as one book trial), written once before any of its scores."""
    if (MOE1_OUT / "rules.json").exists():
        raise SystemExit("R-MOE1's rules are already written: a pre-registered rule is never rewritten")
    digest = rnd.write_rules(MOE1_OUT, sr.moe1_rules_payload(written=datetime.date.today().isoformat()))
    print(f"moe1/rules.json written; sha256 {digest}")
    return 0


def p2_label(date: str) -> str:
    """Protocol P2's split of one date: train, validation, backtest, purged (28 calendar days before the next split) or sealed."""
    stamp = datetime.date.fromisoformat(str(date)[:10])
    windows = sr.P2_WINDOWS
    for name, key in (("train", "training"), ("validation", "validation"), ("backtest", "backtest")):
        start, end = (datetime.date.fromisoformat(windows[key][edge]) for edge in ("start", "end"))
        if start <= stamp <= end:
            following = {"train": "validation", "validation": "backtest"}.get(name)
            if following is not None:
                boundary = datetime.date.fromisoformat(windows[following]["start"])
                if (boundary - stamp).days <= sr.P2_PURGE_CALENDAR_DAYS:
                    return "purged"
            return name
    return "sealed"


def cmd_resplit(args) -> int:
    """The screen's dataset: g0007's own rows, every column as written, with only `split` replaced by P2's labels (streamed in chunks)."""
    import pandas as pd

    rnd.check_rules(OUT)
    source = Path(args.source) if args.source else base_dir(args.run) / "full_dataset.csv"
    destination = Path(args.out) if args.out else SCREEN_DATASET
    destination.parent.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    cache: dict[str, str] = {}
    first = True
    with destination.open("w", encoding="utf-8", newline="") as handle:
        for chunk in pd.read_csv(source, dtype=str, keep_default_na=False, chunksize=int(args.chunk_rows)):
            labels = [cache.setdefault(date, p2_label(date)) for date in chunk["date"].str[:10]]
            chunk["split"] = labels
            for label in labels:
                counts[label] = counts.get(label, 0) + 1
            chunk.to_csv(handle, index=False, header=first, lineterminator="\n")
            first = False
    print(json.dumps({"out": str(destination), "rows_by_split": counts}, indent=1))
    return 0


def family_of(trial: str) -> str:
    if trial in sr.SCREEN_TRIALS:
        return sr.SCREEN_TRIALS[trial][0]
    if trial in ("K_seq", "E_seq"):
        return "seq"
    if trial in ("K_mt", "E_mt"):
        return "mt"
    raise SystemExit(f"unknown trial {trial!r}")


def trial_setup(trial: str) -> tuple[dict[str, Any], str | None]:
    """A trial's trainer-section overlay and ranking objective: a screen trial's own, or K's from the confirm verdict."""
    if trial in sr.SCREEN_TRIALS:
        return sr.trial_overlay(trial), sr.SCREEN_TRIALS[trial][3]
    if not trial.startswith("K_"):
        raise SystemExit(f"{trial} is not trained: E is built from the seeds by `ensemble`")
    verdict = rnd.read_json(OUT / "confirm_verdict.json") or {}
    names = (verdict.get(family_of(trial)) or {}).get("combination")
    if not names:
        raise SystemExit(f"{trial}: the confirm verdict asks for no combination in this family")
    objectives = [sr.SCREEN_TRIALS[name][3] for name in names if sr.SCREEN_TRIALS[name][3]]
    return sr.combination_overlay(names), (objectives[0] if objectives else None)


def write_trial_config(trial: str, seed: int) -> Path:
    family = family_of(trial)
    overlay, _objective = trial_setup(trial)
    base = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    config = sr.merge_patch(base, {"phase1": {"windows": sr.P2_WINDOWS}, "phase_v2": {"retraining": {sr.FAMILY_SECTION[family]: overlay}}})
    CONFIGS.mkdir(parents=True, exist_ok=True)
    path = CONFIGS / f"{trial}_s{seed}.json"
    path.write_text(json.dumps(config, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    return path


def train_command(trial: str, seed: int, *, python: str = sys.executable, run: str = RUN) -> list[str]:
    """One trial's trainer on the P2 dataset under the low profile; a sequence trainer resumes from its checkpoint when one exists."""
    family = family_of(trial)
    _overlay, objective = trial_setup(trial)
    config_path = write_trial_config(trial, seed)
    version = version_id(trial, seed)
    checkpoint = ROOT / "ml" / "versions" / version / "checkpoint.pt"
    return [
        python, str(ROOT / TRAINERS[family]), "--version-id", version, "--config-path", str(config_path),
        "--dataset-path", str(SCREEN_DATASET), "--feature-schema-path", str(base_dir(run) / "feature_schema.json"),
        "--seed", str(seed), "--memory-profile", "low", "--log-peak-memory", str(OUT / "peaks.jsonl"),
        *(["--ranking-objective", objective] if objective else []),
        *(["--resume"] if family == "seq" and checkpoint.exists() else []),
    ]


def cmd_train(args) -> int:
    import subprocess

    rnd.check_rules(OUT)
    if not SCREEN_DATASET.exists():
        raise SystemExit("run `resplit` first: the screen trains on P2's dataset")
    command = train_command(args.trial, args.seed, run=args.run)
    if args.dry_run:
        print(" ".join(command))
        return 0
    return subprocess.run(command, cwd=str(ROOT), check=False).returncode


def load_export(trial: str, seed: int) -> tuple[dict, dict, str]:
    model_file, schema_file, kind = EXPORTS[family_of(trial)]
    version = ROOT / "ml" / "versions" / version_id(trial, seed)
    return (json.loads((version / model_file).read_text(encoding="utf-8")), json.loads((version / schema_file).read_text(encoding="utf-8")), kind)


def score_rows(trial: str, seed: int) -> Any:
    """The trial's raw head outputs on the score window's rows (P2's backtest split): date, ticker, outcome and one column per head."""
    from evaluation.model_predictions import predict_heads
    from retraining.slicing import read_csv_float32

    export, schema, kind = load_export(trial, seed)
    frame = read_csv_float32(SCREEN_DATASET).sort_values(["ticker", "date"]).reset_index(drop=True)
    frame["date"] = frame["date"].astype(str).str[:10]
    mask = (frame["split"] == "backtest").to_numpy()
    heads = FAMILY_HEADS[family_of(trial)]
    outputs = predict_heads(frame, export, schema["model_input_names"], heads, model_kind=kind, sequence_feature_schema=schema if kind == "sequence" else None,
                            configured_window_size=int(schema.get("window_size", 30)), row_mask=mask, batched=True)
    rows = frame.loc[mask, ["date", "ticker", OUTCOME]].rename(columns={OUTCOME: "outcome"}).reset_index(drop=True)
    for head in heads:
        rows[head] = outputs[head][mask]
    return rows


def score_table(rows: Any, family: str, asset_class: dict[str, str]) -> dict[str, Any]:
    """Every table a family's heads give (ml_a1 and ml_a3 for the sequence model, ml_a2 for the multitask), the primary one first."""
    tables = {"seq": ("ml_a1", "ml_a3"), "mt": ("ml_a2",)}[family]
    result = {}
    for table in tables:
        frame = rows[["date", "ticker", "outcome"]].copy()
        frame["score"] = sr.table_scores(rows, TABLE_HEADS[table])
        result[table] = sr.screen_score(frame, asset_class)
    return result


def asset_classes() -> dict[str, str]:
    from train import asset_class_by_ticker_from_config

    return asset_class_by_ticker_from_config(json.loads((ROOT / "config.json").read_text(encoding="utf-8")))


def record_score(trial: str, seed: int, tables: dict[str, Any] | None, *, ledger: Path, role: str) -> dict[str, Any] | None:
    family = family_of(trial)
    primary = None if tables is None else tables[sr.FAMILY_TABLE[family]]
    store = OUT / ("screen_scores.json" if seed == 0 else "seed_scores.json")
    key = trial if seed == 0 else f"{trial}_s{seed}"
    scores = rnd.read_json(store, {})
    scores[key] = primary
    rnd.write_json(store, scores)
    if tables is not None:
        rnd.write_json(OUT / "tables" / f"{trial}_s{seed}.json", tables)
    from evaluation.trial_ledger import append_trial

    append_trial(ledger, trial_id=f"v672_{trial}_s{seed}", track="R-STACK1", window="v672_selection", role=role, annualised_sharpe=None,
                 n_obs=int((primary or {}).get("dates") or 0),
                 detail={"class_ic": (primary or {}).get("class_ic"), "hac_t": (primary or {}).get("hac_t"), "table": sr.FAMILY_TABLE[family], "phase": sr.PHASE,
                         "failed": tables is None})
    return primary


def role_for(trial: str, seed: int) -> str:
    """A trial's first seed counts in N (K and E included); seeds 1 and 2 verify."""
    return "candidate" if seed == 0 else "verification"


def cmd_score(args) -> int:
    """One trained trial's score on the score window, written to screen_scores.json (seed 0) or seed_scores.json, with a ledger row.
    `--failed` records a trial that failed to train twice: no score, and it still counts."""
    rnd.check_rules(OUT)
    ledger = Path(args.ledger) if args.ledger else LEDGER
    if args.failed:
        record_score(args.trial, args.seed, None, ledger=ledger, role=role_for(args.trial, args.seed))
        print(f"{args.trial} seed {args.seed}: recorded as failed (no score)")
        return 0
    rows = score_rows(args.trial, args.seed)
    PREDICTIONS.mkdir(parents=True, exist_ok=True)
    rows.to_csv(PREDICTIONS / f"{args.trial}_s{args.seed}.csv", index=False, lineterminator="\n", float_format="%.7g")
    tables = score_table(rows, family_of(args.trial), asset_classes())
    primary = record_score(args.trial, args.seed, tables, ledger=ledger, role=role_for(args.trial, args.seed))
    print(json.dumps({args.trial: {"seed": args.seed, "mean_class_ic": primary["mean_class_ic"], "class_ic": primary["class_ic"], "hac_t": primary["hac_t"]}}, indent=1))
    return 0


def daily_class_mean(trial: str, seed: int, asset_class: dict[str, str]) -> Any:
    """The daily mean of the class ICs of a trial's primary table, from its stored predictions (the PBO's input)."""
    import pandas as pd

    from evaluation.alpha_behaviour import session_rank_ic

    rows = pd.read_csv(PREDICTIONS / f"{trial}_s{seed}.csv", dtype={"date": str, "ticker": str})
    family = family_of(trial)
    rows["score"] = sr.table_scores(rows, TABLE_HEADS[sr.FAMILY_TABLE[family]])
    score = rows.pivot_table(index="date", columns="ticker", values="score", aggfunc="last").sort_index()
    outcome = rows.pivot_table(index="date", columns="ticker", values="outcome", aggfunc="last").reindex_like(score)
    series = {name: session_rank_ic(score[[t for t in score.columns if asset_class.get(t) == name]], outcome[[t for t in score.columns if asset_class.get(t) == name]], min_names=3)
              for name in sr.CLASSES}
    return pd.concat(series, axis=1).mean(axis=1, skipna=True)


def cmd_screen_gate(args) -> int:
    """R-STACK1's gate, with the PBO over the trained trials' daily class-mean IC series (CSCV, 16 blocks)."""
    import pandas as pd

    from evaluation.pbo import probability_of_backtest_overfitting

    rnd.check_rules(OUT)
    scores = rnd.read_json(OUT / "screen_scores.json", {})
    verdict = sr.screen_gate(scores)
    asset_class = asset_classes()
    trained = [name for name in sr.SCREEN_TRIALS if (PREDICTIONS / f"{name}_s0.csv").exists()]
    if len(trained) >= 2:
        matrix = pd.concat({name: daily_class_mean(name, 0, asset_class) for name in trained}, axis=1).dropna()
        verdict["pbo"] = probability_of_backtest_overfitting(matrix.to_numpy(), blocks=16)
        verdict["pbo_trials"] = trained
    rnd.write_json(OUT / "screen_verdict.json", verdict)
    print(json.dumps({"survivors": verdict["survivors"], "bars": verdict["bars"], "pbo": verdict.get("pbo")}, indent=1, default=str))
    return 0


def cmd_confirm_gate(args) -> int:
    rnd.check_rules(OUT)
    screen = rnd.read_json(OUT / "screen_verdict.json")
    if screen is None:
        raise SystemExit("run `screen-gate` first")
    zero, seeds = rnd.read_json(OUT / "screen_scores.json", {}), rnd.read_json(OUT / "seed_scores.json", {})
    to_confirm = screen["to_confirm"]
    entries = {name for names in to_confirm.values() for name in names} | set(sr.FIXED.values())
    seed_scores = {name: [zero.get(name), *(seeds.get(f"{name}_s{seed}") for seed in sr.VERIFICATION_SEEDS)] for name in entries}
    verdict = sr.confirm_gate(seed_scores, to_confirm)
    rnd.write_json(OUT / "confirm_verdict.json", verdict)
    print(json.dumps({family: {"confirmed": value["confirmed"], "combination": value["combination"]} for family, value in verdict.items()}, indent=1))
    return 0


def ensemble_source(family: str) -> str:
    """E's members: the family's best confirmed model, or F when none is confirmed."""
    verdict = rnd.read_json(OUT / "confirm_verdict.json")
    if verdict is None:
        raise SystemExit("run `confirm-gate` first")
    confirmed = verdict[family]["confirmed"]
    return confirmed[0] if confirmed else sr.FIXED[family]


def cmd_ensemble(args) -> int:
    """E (counted): the mean over seeds 0-2 of each head's raw output (inference.exported_model.average_head_outputs' rule), scored."""
    import pandas as pd

    rnd.check_rules(OUT)
    source = ensemble_source(args.family)
    members = [pd.read_csv(PREDICTIONS / f"{source}_s{seed}.csv", dtype={"date": str, "ticker": str}) for seed in (0, *sr.VERIFICATION_SEEDS)]
    rows = members[0][["date", "ticker", "outcome"]].copy()
    for head in FAMILY_HEADS[args.family]:
        rows[head] = sum(member[head] for member in members) / len(members)
    trial = f"E_{args.family}"
    rows.to_csv(PREDICTIONS / f"{trial}_s0.csv", index=False, lineterminator="\n", float_format="%.7g")
    tables = score_table(rows, args.family, asset_classes())
    primary = record_score(trial, 0, tables, ledger=Path(args.ledger) if args.ledger else LEDGER, role="candidate")
    print(json.dumps({trial: {"members": source, "mean_class_ic": primary["mean_class_ic"], "hac_t": primary["hac_t"]}}, indent=1))
    return 0


def cmd_winner(args) -> int:
    """K and E judged against their references, and each family's winner (R-STACK1-CONFIRM) -> winner.json."""
    rnd.check_rules(OUT)
    verdict = rnd.read_json(OUT / "confirm_verdict.json")
    if verdict is None:
        raise SystemExit("run `confirm-gate` first")
    zero, seeds = rnd.read_json(OUT / "screen_scores.json", {}), rnd.read_json(OUT / "seed_scores.json", {})
    result: dict[str, Any] = {}
    for family, family_verdict in verdict.items():
        candidates = {name: {"confirmed": True, "mean_class_ic": family_verdict["entries"][name]["seed_mean"]["mean_class_ic"]} for name in family_verdict["confirmed"]}
        combination = family_verdict.get("combination")
        if combination:
            k = f"K_{family}"
            k_mean = sr.seed_mean([zero.get(k), *(seeds.get(f"{k}_s{seed}") for seed in sr.VERIFICATION_SEEDS)])
            reference = family_verdict["entries"][combination[0]]["seed_mean"]
            candidates[k] = sr.entry_gate(k_mean, reference)
        e = f"E_{family}"
        if zero.get(e) is not None:
            source = family_verdict["confirmed"][0] if family_verdict["confirmed"] else sr.FIXED[family]
            reference = family_verdict["entries"][source]["seed_mean"] if source in family_verdict["entries"] else family_verdict["fixed_seed_mean"]
            candidates[e] = {**sr.entry_gate(zero[e], reference), "members": source}
        result[family] = {"candidates": candidates, "winner": sr.family_winner(candidates)}
    rnd.write_json(OUT / "winner.json", result)
    print(json.dumps({family: value["winner"] for family, value in result.items()}, indent=1))
    return 0


# ---------------------------------------------------------------------------
# R-DIAG1: where the stack loses information (diagnostic only, the selection window)
# ---------------------------------------------------------------------------

DIAG_START, DIAG_CONTEXT = "2022-01-01", "2021-11-01"  # the selection window, and the rows a 30-bar sequence window reads before it
DIAG_END = "2023-06-30"
REGIME_COLUMNS = research_tables.REGIME_COLUMNS


def diag_sources(ml: Path) -> dict[str, dict[str, Path]]:
    """The trained models R-DIAG1 reads: name -> {"metrics", "model", "schema", "dataset", "kind"} (a model file may be absent)."""
    versions = ml / "versions"
    sources = {
        "installed_seq": {"metrics": ml / "sequence_training_metrics.json", "model": ml / "sequence_model.json", "schema": ml / "sequence_feature_schema.json",
                          "dataset": ml / "datasets" / "full_dataset.csv", "kind": "sequence"},
        "installed_mt": {"metrics": ml / "multitask_training_metrics.json", "model": ml / "multitask_model.json", "schema": ml / "multitask_feature_schema.json",
                         "dataset": ml / "datasets" / "full_dataset.csv", "kind": "multitask"},
        "g0007_seq": {"metrics": versions / f"{RUN}_seq" / "sequence_training_metrics.json", "model": versions / f"{RUN}_seq" / "sequence_model.json",
                      "schema": versions / f"{RUN}_seq" / "sequence_feature_schema.json", "dataset": versions / f"{RUN}_base" / "full_dataset.csv", "kind": "sequence"},
        "g0007_mt": {"metrics": versions / f"{RUN}_mt" / "multitask_training_metrics.json", "model": versions / f"{RUN}_mt" / "multitask_model.json",
                     "schema": versions / f"{RUN}_mt" / "multitask_feature_schema.json", "dataset": versions / f"{RUN}_base" / "full_dataset.csv", "kind": "multitask"},
        "rloss1_L0": {"metrics": versions / "v6610_loss_L0_s0" / "sequence_training_metrics.json", "kind": "sequence"},
    }
    return sources


def walk_forward_selection(ml: Path, run: str = RUN) -> dict[str, Any]:
    """Every walk-forward window's chosen epoch and its early-stop dates, per trainer (the g0007 retrain's own windows)."""
    from evaluation.stack_diagnostics import epoch_selection_report

    marker = ml / "cycle" / f"retrain_{run}" / "walk_forward_run_id"
    if not marker.exists():
        return {}
    folder = ml / "versions" / marker.read_text(encoding="utf-8").strip()
    result: dict[str, Any] = {"walk_forward": folder.name, "windows": {}}
    for window in sorted(folder.glob("window_*"), key=lambda path: int(path.name.split("_")[1])):
        entry = {}
        for name in ("sequence_training_metrics.json", "multitask_training_metrics.json"):
            path = window / name
            if path.exists():
                report = epoch_selection_report(json.loads(path.read_text(encoding="utf-8")))
                entry[name.split("_")[0]] = {"best_epoch": report["best_epoch"], "epochs_ran": report["epochs_ran"], "dates_per_epoch": report["early_stop"]["dates_per_epoch"],
                                             "rank_20d": report["heads"].get("rank_20d")}
        result["windows"][window.name] = entry
    return result


def diag_predictions(source: dict[str, Path], heads: list[str], *, window: tuple[str, str] = (DIAG_START, DIAG_END)) -> Any:
    """One model's head outputs on the selection window's rows of its own dataset: date, ticker, the 1- and 20-session forward returns, the
    regime one-hots and one column per head."""
    from evaluation.dataset_io import read_dataset_columns
    from evaluation.model_predictions import predict_heads

    export = json.loads(source["model"].read_text(encoding="utf-8"))
    schema = json.loads(source["schema"].read_text(encoding="utf-8"))
    names = list(schema["model_input_names"])
    regime_columns = [column for columns in REGIME_COLUMNS.values() for column in columns]
    columns = ["date", "ticker", "target_return_1d", OUTCOME, *dict.fromkeys([*names, *regime_columns])]
    frame = read_dataset_columns(source["dataset"], columns, start=DIAG_CONTEXT).sort_values(["ticker", "date"]).reset_index(drop=True)
    mask = ((frame["date"] >= window[0]) & (frame["date"] <= window[1])).to_numpy()
    outputs = predict_heads(frame, export, names, heads, model_kind=source["kind"], sequence_feature_schema=schema if source["kind"] == "sequence" else None,
                            configured_window_size=int(schema.get("window_size", 30)), row_mask=mask, batched=True)
    rows = frame.loc[mask, ["date", "ticker", "target_return_1d", OUTCOME, *regime_columns]].reset_index(drop=True)
    for head in heads:
        rows[head] = outputs[head][mask]
    return rows


def wide(rows: Any, column: str) -> Any:
    return rows.pivot_table(index="date", columns="ticker", values=column, aggfunc="last").sort_index()


def model_diagnosis(name: str, source: dict[str, Path], asset_class: dict[str, str]) -> dict[str, Any]:
    """One model's head IC per class (daily and stride 20), head dispersion and the funnel's head part."""
    from evaluation import stack_diagnostics as sd

    heads = ["direction_5d", "direction_20d", "rank_5d", "rank_20d", "sector_neutral_rank_20d", "residual_rank_20d"]
    rows = diag_predictions(source, heads)
    outcome = wide(rows, OUTCOME)
    tables = {head: wide(rows, head) for head in heads if rows[head].notna().any()}
    if {"rank_20d", "rank_5d"} <= set(tables):
        rows["ml_a1"] = sr.table_scores(rows, ["rank_20d", "rank_5d"])
        tables["ml_a1"] = wide(rows, "ml_a1")
    report = sd.table_ic_report(tables, outcome, asset_class)
    dispersion = sd.head_dispersion(rows[[head for head in heads if head in tables]], rows["date"], binary_heads=["direction_5d", "direction_20d"])
    return {"model": name, "rows": int(len(rows)), "ic": report, "dispersion": dispersion}


def legacy_diagnosis(ml: Path, base: dict[str, Path], asset_class: dict[str, str]) -> dict[str, Any]:
    """The four regime experts on the installed dataset's selection window: each expert's direction probability as a cross-sectional score
    (daily rank IC against the 1- and 20-session forward returns), the hand-written gate's entropy and use, and the blend's IC."""
    import numpy as np

    from evaluation import stack_diagnostics as sd
    from moe.gating import EXPERT_NAMES

    metrics_path = ml / "expert_training_metrics.json"
    expert_metrics = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else {}
    probabilities = []
    rows = None
    for expert in EXPERT_NAMES:
        folder = ml / "expert_models" / expert
        source = {"model": folder / "multitask_model.json", "schema": base["schema"], "dataset": base["dataset"], "kind": "multitask"}
        part = diag_predictions(source, ["direction"])
        rows = part if rows is None else rows
        probabilities.append(part["direction"].to_numpy())
    experts = np.column_stack(probabilities)
    weights = research_tables.gate_weight_rows(rows, expert_metrics)
    result = {"experts": list(EXPERT_NAMES)}
    for horizon, column in (("1d", "target_return_1d"), ("20d", OUTCOME)):
        result[horizon] = sd.gate_report(weights, experts, rows[column].to_numpy(), rows["date"].to_numpy())
    result["quality"] = {name: (expert_metrics.get("experts", {}).get(name) or {}).get("quality_status") for name in EXPERT_NAMES}
    return result


def cmd_diagnose(args) -> int:
    """R-DIAG1 (diagnostic only): what early stopping chose and on how many dates, the train-against-validation gap, collapsed heads, the
    head and table IC per class on the selection window, the regime experts and their gate, and whether they can reach a trade."""
    from evaluation import stack_diagnostics as sd

    rnd.check_rules(OUT)
    ml = Path(args.ml_dir) if args.ml_dir else ROOT / "ml"
    sources = diag_sources(ml)
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    report: dict[str, Any] = {"window": [DIAG_START, DIAG_END], "reachability": sd.legacy_moe_reachability(config), "selection": {}, "models": {}}
    for name, source in sources.items():
        if source["metrics"].exists():
            metrics = json.loads(source["metrics"].read_text(encoding="utf-8"))
            report["selection"][name] = {**sd.epoch_selection_report(metrics), "history": sd.monitored_history(metrics)}
    report["walk_forward_selection"] = walk_forward_selection(ml)
    if not args.skip_predictions:
        asset_class = asset_classes()
        for name in args.models:
            source = sources[name]
            if source.get("model") is not None and source["model"].exists():
                report["models"][name] = model_diagnosis(name, source, asset_class)
        if args.legacy_moe:
            report["legacy_moe"] = legacy_diagnosis(ml, sources["installed_mt"], asset_class)
    alpha = rnd.read_json(ROOT / "ml" / "evaluation" / "v6610" / "alpha_behaviour.json") or {}
    book = (rnd.read_json(ROOT / "ml" / "evaluation" / "v669" / "r_book1.json") or {}).get("trials", {}).get("b03", {})
    head_ic = {head: {group: values["mean_ic"] for group, values in table["by_class"].items()}
               for head, table in (report["models"].get("g0007_seq") or {}).get("ic", {}).items()}
    table_ic = {table: {group: (values or {}).get("mean_ic") for group, values in (alpha.get(table) or {}).get("by_class", {}).items()} for table in ("ml_a1", "ml_a2", "ml_a3")}
    report["funnel"] = sd.information_funnel(head_ic, table_ic, {"table": "ml_a1", "sharpe": book.get("sharpe")})
    out = Path(args.out) if args.out else OUT / "diagnosis.json"
    rnd.write_json(out, report)
    summary = {name: {"best_epoch": entry["best_epoch"], "dates_per_epoch": entry["early_stop"]["dates_per_epoch"],
                      "rank_20d_gap": (entry["heads"].get("rank_20d") or {}).get("train_minus_validation")} for name, entry in report["selection"].items()}
    print(json.dumps({"out": str(out), "reachability": report["reachability"], "selection": summary}, indent=1, default=str))
    return 0


# ---------------------------------------------------------------------------
# W6-W7: the winner's stack retrain (g0008) and R-INSTALL4
# ---------------------------------------------------------------------------

G8_RUN = "v672_g0008"
V669 = ROOT / "ml" / "evaluation" / "v669"
BT_S1 = OUT / "bt_s1"
ROUND_FILES = ("rules.json", "rules.sha256", "freeze.json", "freeze.sha256")


def winner_setup(name: str, confirm: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None]:
    """A family winner's trainer-section patch, its ranking objective and, for E, the confirmed model whose seeds it averages."""
    family = family_of(name)
    if name.startswith("E_"):
        source = confirm[family]["confirmed"][0] if confirm[family]["confirmed"] else sr.FIXED[family]
        overlay, objective, _ = winner_setup(source, confirm)
        return overlay, objective, source
    if name.startswith("K_"):
        names = confirm[family]["combination"]
        objectives = [sr.SCREEN_TRIALS[item][3] for item in names if sr.SCREEN_TRIALS[item][3]]
        return sr.combination_overlay(names), (objectives[0] if objectives else None), None
    return sr.trial_overlay(name), sr.SCREEN_TRIALS[name][3], None


def winner_overlay(winners: dict[str, str | None], confirm: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The config patch the g0008 stack trains with (each winning family's trainer section, its objective as `ranking_loss.objective`,
    and the calendar purge) and the record of what it came from. Raises when no family won."""
    sections: dict[str, Any] = {}
    record = {}
    for family, name in winners.items():
        if not name:
            continue
        overlay, objective, members = winner_setup(name, confirm)
        if objective:
            overlay = sr.merge_patch(overlay, {"ranking_loss": {"objective": objective}})
        sections[sr.FAMILY_SECTION[family]] = overlay
        record[family] = {"winner": name, "objective": objective, "ensemble_of": members}
    if not sections:
        raise SystemExit("no family has a winner: R-STACK1-CONFIRM installs nothing, so there is no stack to retrain")
    return {"phase1": {"windows": {"purge_label_calendar_days": sr.P2_PURGE_CALENDAR_DAYS}}, "phase_v2": {"retraining": sections}}, record


def owner_override() -> dict[str, Any] | None:
    """The owner's recorded decision to install recipes no rule selected (owner_override.json), or None. `winner.json` stays the rules' own result."""
    return rnd.read_json(OUT / "owner_override.json")


def cmd_overlay(args) -> int:
    rnd.check_rules(OUT)
    winners = rnd.read_json(OUT / "winner.json")
    confirm = rnd.read_json(OUT / "confirm_verdict.json")
    if winners is None or confirm is None:
        raise SystemExit("run `confirm-gate` and `winner` first")
    chosen = {family: value["winner"] for family, value in winners.items()}
    if args.owner_override:
        decision = owner_override()
        if decision is None:
            raise SystemExit("no owner_override.json: the rules' winners are the only ones to retrain")
        chosen = dict(decision["install"])
    overlay, record = winner_overlay(chosen, confirm)
    destination = OUT / "winner_overlay.json"
    rnd.write_json(destination, overlay)
    rnd.write_json(OUT / "winner_overlay_record.json", record)
    print(json.dumps({"overlay": str(destination), "from": record}, indent=1))
    return 0


def install_table(winners: dict[str, Any]) -> str:
    """R-INSTALL4's table T: the winning family's (ml_a1 for the sequence model, ml_a2 for the multitask); with both, the higher three-seed
    selection IC (E's own score for E)."""
    ranked = [(entry["candidates"][entry["winner"]]["mean_class_ic"], family) for family, entry in winners.items() if entry.get("winner")]
    if not ranked:
        raise SystemExit("no family has a winner")
    return sr.FAMILY_TABLE[max(ranked)[1]]


def cmd_wf_scores(args) -> int:
    """g0008's score tables, as the installed models' were built (V6.6.9): the walk-forward's to 2023-06-30, then the final models' on
    the verification window from a dataset built with g0008's own scaler (`--window-dataset`, checked against g0008's dataset on the
    overlap). Writes scores/g8_a{1,2,3}.csv and scores/long_a{1,2,3}.csv."""
    import pandas as pd

    from evaluation import model_book_research as research
    from evaluation.dataset_io import read_dataset_columns

    sys.path.insert(0, str(ROOT / "scripts"))
    from v6610_research import g7_exports, window_overlap

    rnd.check_rules(OUT)
    exports = g7_exports(args.run)
    names = sorted({name for _export, schema in exports.values() for name in schema["model_input_names"]})
    dataset = read_dataset_columns(base_dir(args.run) / "full_dataset.csv", ["date", "ticker", *names], start=args.context_start)
    window = read_dataset_columns(Path(args.window_dataset), ["date", "ticker", *names], start=args.context_start)
    overlap = window_overlap(dataset, window, names, start=args.check_from, end=args.seam)
    dataset = pd.concat([dataset[dataset["date"] <= args.seam], window[window["date"] > args.seam]], ignore_index=True)
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tables = research.installed_score_tables(dataset, exports, start=research.VERIFICATION[0], end=research.VERIFICATION[1], universe=research.universe_tickers(config))
    folder = OUT / "scores"
    folder.mkdir(parents=True, exist_ok=True)
    walk = ROOT / "ml" / "cycle" / f"retrain_{args.run}" / "scores"
    for name, table in tables.items():
        short = folder / f"g8_{name[-2:]}.csv"
        table.sort_values(["date", "ticker"]).to_csv(short, index=False, lineterminator="\n", float_format="%.6f")
        # the tables are keyed inst_a1..; the walk-forward wrote ml_a1..
        rnd.combine_score_files(walk / f"ml_{name[-2:]}.csv", short, folder / f"long_{name[-2:]}.csv", last_selection=research.SELECTION[2])
        print(f"{short.name}: {len(table)} rows {table['date'].min()}..{table['date'].max()}")
    print(json.dumps({"overlap": overlap}))
    return 0


def daily_class_ics(table: Any, closes: Any, asset_class: dict[str, str], *, start: str, end: str, horizon: int = 20) -> Any:
    """Per class, the daily Spearman IC of a score table (sessions x tickers) against the forward `horizon`-session return of `closes`."""
    import pandas as pd

    from evaluation.alpha_behaviour import session_rank_ic

    forward = closes.shift(-horizon) / closes - 1.0
    window = slice(start, end)
    columns = {}
    for name in sr.CLASSES:
        members = [ticker for ticker in table.columns if asset_class.get(ticker) == name and ticker in forward.columns]
        columns[name] = session_rank_ic(table.loc[window, members], forward.loc[window, members], min_names=3) if members else pd.Series(dtype=float)
    return pd.concat(columns, axis=1)


def ic_comparison(candidate_path: Path, installed_path: Path, table: str) -> dict[str, Any]:
    """R-INSTALL4 (a)'s comparison of two long score files on the verification window, day by day: each class's IC, the paired
    bootstrap of the daily class-mean difference and its test, and (reported only) the stride-20 class-mean IC of each."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from v6610_research import score_panel

    panel, tables = score_panel({"candidate": candidate_path, "installed": installed_path}, end=sr.VERIFICATION_WINDOW[1])
    start, end = sr.VERIFICATION_WINDOW
    candidate = daily_class_ics(tables["candidate"], panel.known, panel.asset_class, start=start, end=end)
    installed = daily_class_ics(tables["installed"], panel.known, panel.asset_class, start=start, end=end)
    diff = (candidate.mean(axis=1, skipna=True) - installed.mean(axis=1, skipna=True)).dropna()
    bootstrap = sr.paired_block_bootstrap(diff.to_numpy())
    class_ic = {name: (float(candidate[name].dropna().mean()) if candidate[name].notna().any() else None) for name in sr.CLASSES}
    installed_ic = {name: (float(installed[name].dropna().mean()) if installed[name].notna().any() else None) for name in sr.CLASSES}
    stride = sr.NON_OVERLAPPING["stride"]
    stride20 = {key: sr._finite(frame.mean(axis=1, skipna=True).dropna().iloc[::stride].mean()) for key, frame in (("candidate", candidate), ("installed", installed))}
    return {"table": table, "window": list(sr.VERIFICATION_WINDOW), "candidate_class_ic": class_ic, "installed_class_ic": installed_ic,
            "difference": bootstrap, "test": sr.ic_test(bootstrap, class_ic), "stride20_class_mean_ic": stride20}


def cmd_install4_ic(args) -> int:
    """R-INSTALL4 (a): g0008's table T against the installed ml_a1 on the verification window, day by day."""
    rnd.check_rules(OUT)
    winners = rnd.read_json(OUT / "winner.json") or {}
    table = args.table or install_table(winners)
    result = ic_comparison(OUT / "scores" / f"long_{table[-2:]}.csv", V669 / "scores" / "inst_a1.csv", table)
    rnd.write_json(OUT / "install4_ic.json", result)
    print(json.dumps({key: result[key] for key in ("table", "candidate_class_ic", "installed_class_ic", "test")}, indent=1))
    return 0


def book_trial(slot_file: Path, *, folder: Path, long: bool, trial: dict[str, Any] | None, run_config: str | None) -> dict[str, Any]:
    """b03 frozen in V6.6.9 (its rules and freeze copied into `folder` with their hashes, its share and phase kept) with `slot_file` in
    its own table slot and the installed ml_a2/ml_a3: the shipped 70/30 blend's weight file and offline numbers, the ledger row `trial`
    (track, trial_id, detail; never for the long window) and, with `run_config`, the Lean run config."""
    import hashlib
    import shutil

    from evaluation import model_book_research as research
    from evaluation.premia_research import phase_offsets
    from evaluation.trial_ledger import append_trial, read_ledger

    folder.mkdir(parents=True, exist_ok=True)
    for name in ROUND_FILES:
        shutil.copyfile(V669 / name, folder / name)
    frozen = rnd.check_freeze(folder)
    spec = rnd.candidate_spec(frozen)
    share = float(rnd.read_json(V669 / "blend_blend.json")["model_share"])
    phase_index = phase_offsets(spec.rebalance_every).index(rnd.read_json(V669 / "verification.json")["median_phase"])
    slot = str(spec.params.get("table", "ml_a1"))
    sources = {name: OUT / "scores" / f"long_{name[-2:]}.csv" for name in ("ml_a1", "ml_a2", "ml_a3")}
    sources[slot] = slot_file
    context = rnd.load_round_context(ROOT, sources)
    name, window = ("blend_long", (research.SELECTION[0], research.VERIFICATION[1])) if long else ("blend", research.VERIFICATION)
    summary = rnd.blend_stage(context, folder, name=name, start=window[0], end=window[1], share=share, phase_index=phase_index)
    if trial is not None and not long and trial["trial_id"] not in {row.get("trial_id") for row in read_ledger(trial["ledger"])}:
        append_trial(trial["ledger"], trial_id=trial["trial_id"], track=trial["track"], window="v672_verification", role="candidate",
                     annualised_sharpe=summary.get("sharpe"), n_obs=int(summary.get("rows") or 0), detail={**trial["detail"], "slot": slot, "phase": sr.PHASE})
    result = {**summary, "slot": slot, "pin_offline_sharpe": rnd.read_json(V669 / "blend_blend.json")["sharpe"]}
    if run_config is None:
        return result
    sys.path.insert(0, str(ROOT / "scripts"))
    from v650_instrument import RUN_CONFIGS, target_path_config

    base = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    base["phase_v2"]["forex_risk"]["enabled"] = True
    base["phase_v2"]["target_weights"]["uses_model"] = True
    weights = folder / "weights" / f"{name}.csv"
    config = target_path_config(base, weights_path=weights.relative_to(ROOT).as_posix(), weights_sha256=hashlib.sha256(weights.read_bytes()).hexdigest(),
                                window=window)
    RUN_CONFIGS.mkdir(parents=True, exist_ok=True)
    (RUN_CONFIGS / run_config).write_text(json.dumps(config, indent=4), encoding="utf-8", newline="\n")
    return {**result, "run_config": f"ml/evaluation/run_configs/{run_config}"}


def cmd_bt_s1(args) -> int:
    """R-INSTALL4 (b), the one counted book trial: b03 on g0008's table T, fed through b03's own table slot (`book_trial`). `--long` is the
    same book over the long window (SELECTION's start to the verification's end): the README pin's long-window companion, not a trial."""
    rnd.check_rules(OUT)
    test = rnd.read_json(OUT / "install4_ic.json")
    if not (test or {}).get("test", {}).get("passed") and owner_override() is None:
        raise SystemExit("R-INSTALL4 (a) has not passed: the Lean run is only for a candidate whose IC test passed (or an owner override)")
    table = (test or {}).get("table") or install_table(rnd.read_json(OUT / "winner.json") or {})
    trial = {"ledger": Path(args.ledger) if args.ledger else LEDGER, "trial_id": f"v672_b03_{table}", "track": "R-INSTALL4", "detail": {"table": table}}
    result = book_trial(OUT / "scores" / f"long_{table[-2:]}.csv", folder=BT_S1, long=args.long, trial=trial,
                        run_config="v672_bt_l.json" if args.long else "v672_bt_s1.json")
    print(json.dumps({**result, "table": table}, indent=1, default=str))
    return 0


def lean_result(run_dir: Path) -> Path:
    """A Lean run folder's result JSON (`<id>.json`, not its -summary or -order-events)."""
    found = [path for path in run_dir.glob("*.json") if path.stem.isdigit()]
    if len(found) != 1:
        raise SystemExit(f"{run_dir}: expected one <id>.json result, found {len(found)}")
    return found[0]


def percent(value: Any) -> float | None:
    """Lean's "9.2%" (or a number) as a fraction."""
    try:
        return float(str(value).strip().rstrip("%")) / 100.0 if str(value).strip().endswith("%") else float(value)
    except (TypeError, ValueError):
        return None


def aligned_returns(candidate_dir: Path, pin_dir: Path) -> tuple[list[float], list[float]]:
    """The two runs' daily performance on the days both have, in date order."""
    from evaluation.lean_statistics import load_backtest_series

    first, second = load_backtest_series(lean_result(candidate_dir)), load_backtest_series(lean_result(pin_dir))
    a = dict(zip(first["performance_dates"], first["performance"], strict=False))
    b = dict(zip(second["performance_dates"], second["performance"], strict=False))
    days = sorted(set(a) & set(b))
    return [a[day] for day in days], [b[day] for day in days]


def cmd_install4(args) -> int:
    """R-INSTALL4's verdict from (a), BT-S1's statistics and engine-log facts, and the band against the pin's daily returns."""

    rnd.check_rules(OUT)
    ic = (rnd.read_json(OUT / "install4_ic.json") or {}).get("test", {"passed": False})
    verdict = lean_verdict(ic, Path(args.lean_dir), completed=args.completed, log_clean=args.log_clean, pin_run=sr.INSTALL4["pin_run"],
                           pin_sharpe=sr.INSTALL4["pin_sharpe"])
    rnd.write_json(OUT / "r_install4.json", verdict)
    print(json.dumps(verdict, indent=1, default=str))
    return 0


def lean_verdict(ic: dict[str, Any], run_dir: Path | None, *, completed: bool, log_clean: bool, pin_run: str, pin_sharpe: float) -> dict[str, Any]:
    """R-INSTALL4's clauses from (a)'s test and a Lean run folder (None: no run, so (b)-(d) fail), its band against `pin_run`'s daily returns."""
    from evaluation.lean_statistics import load_backtest_series

    if run_dir is None:
        return {**sr.install4_verdict(ic, None, None, pin_sharpe=pin_sharpe), "lean": None, "band": None, "ic": ic}
    statistics = load_backtest_series(lean_result(run_dir))["statistics"]
    lean = {"completed": completed, "log_clean": log_clean, "sharpe": percent(statistics.get("Sharpe Ratio")), "max_drawdown": percent(statistics.get("Drawdown"))}
    candidate, pin = aligned_returns(run_dir, ROOT / "backtests" / pin_run)
    band = sr.sharpe_band(candidate, pin)
    return {**sr.install4_verdict(ic, lean, band, pin_sharpe=pin_sharpe), "lean": {**lean, "run": run_dir.name}, "band": band, "ic": ic}


# ---------------------------------------------------------------------------
# R-MOE1: the legacy mixture of experts as one book trial (owner's choice, 2026-11-28)
# ---------------------------------------------------------------------------


def cmd_moe_scores(args) -> int:
    """R-MOE1's tables on the verification window from the installed experts and g0008's installed ml_a1: moe1/scores/inst_m1.csv,
    inst_x1.csv, and long_m1/long_x1.csv (the walk-forward ml_a1 to the seam, so the long files read like the installed ones)."""
    import pandas as pd

    from evaluation import model_book_research as research
    from evaluation.dataset_io import read_dataset_columns
    from retraining.artifact_pins import artifact_problems

    rnd.check_rules(MOE1_OUT)
    problems = artifact_problems(ROOT / "ml", ROOT / "ml" / "artifact_pins.json")
    if problems:
        raise SystemExit(f"the installed model files are not the pinned ones: {problems}")
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    dataset = read_dataset_columns(Path(args.dataset) if args.dataset else ROOT / "ml" / "datasets" / "full_dataset.csv",
                                   ["date", "ticker", *rnd.moe_dataset_columns(ROOT)], start=args.context_start)
    inst_a1 = pd.read_csv(OUT / "scores" / "inst_a1.csv", dtype={"date": str, "ticker": str})
    start, end = sr.MOE1["window"]
    tables = rnd.installed_moe_tables(ROOT, config, dataset, inst_a1, start=start, end=end)
    folder = MOE1_OUT / "scores"
    folder.mkdir(parents=True, exist_ok=True)
    for name, table in tables.items():
        table.to_csv(folder / f"{name}.csv", index=False, lineterminator="\n", float_format="%.6f")
        rnd.combine_score_files(OUT / "scores" / "long_a1.csv", folder / f"{name}.csv", folder / f"long_{name[-2:]}.csv", last_selection=research.SELECTION[2])
        print(f"{name}: {len(table)} rows ({int(table['score'].notna().sum())} scored) {table['date'].min()}..{table['date'].max()}")
    return 0


def cmd_moe_ic(args) -> int:
    """R-MOE1 (a): ml_x1 against the installed ml_a1, and (reported only) ml_m1 alone against it."""
    rnd.check_rules(MOE1_OUT)
    baseline = ROOT / sr.MOE1["baseline_scores"]
    result = ic_comparison(MOE1_OUT / "scores" / "long_x1.csv", baseline, sr.MOE1["table"])
    signal = ic_comparison(MOE1_OUT / "scores" / "long_m1.csv", baseline, sr.MOE1["signal"])
    result["signal_report"] = {key: signal[key] for key in ("candidate_class_ic", "difference", "stride20_class_mean_ic")}
    rnd.write_json(MOE1_OUT / "ic.json", result)
    print(json.dumps({key: result[key] for key in ("candidate_class_ic", "installed_class_ic", "test", "stride20_class_mean_ic")} | {"ml_m1": result["signal_report"]["candidate_class_ic"]}, indent=1))
    return 0


def cmd_moe_book(args) -> int:
    """R-MOE1 (b), its one counted trial: b03 with ml_x1 in its ml_a1 slot in the 70/30 blend, offline; the Lean run config only once (a)
    has passed (the rules run Lean only then)."""
    rnd.check_rules(MOE1_OUT)
    ic = rnd.read_json(MOE1_OUT / "ic.json")
    if ic is None:
        raise SystemExit("run moe-ic first: the trial's IC test comes before its book")
    trial = {"ledger": Path(args.ledger) if args.ledger else LEDGER, "trial_id": sr.MOE1["trial_id"], "track": "R-MOE1", "detail": {"table": sr.MOE1["table"]}}
    passed = bool(ic.get("test", {}).get("passed"))
    override = moe_override() is not None
    if args.long and not override:
        raise SystemExit("the long window is the README pin's companion: only an installed book (an owner override here) gets one")
    lean = passed or override
    run_config = ("v672_moe1_l.json" if args.long else "v672_moe1.json") if lean else None
    result = book_trial(MOE1_OUT / "scores" / "long_x1.csv", folder=MOE1_OUT / "bt", long=args.long, trial=trial, run_config=run_config)
    rnd.write_json(MOE1_OUT / ("book_long.json" if args.long else "book.json"), {**result, "ic_passed": passed, "owner_override": override})
    print(json.dumps({**result, "ic_passed": passed, "owner_override": override}, indent=1, default=str))
    return 0


def moe_override() -> dict[str, Any] | None:
    """The owner's recorded decision to wire the legacy mixture of experts in although R-MOE1 failed (moe1/owner_override.json), or None."""
    return rnd.read_json(MOE1_OUT / "owner_override.json")


def moe_config_text(text: str, *, weights_sha256: str, enabled: bool) -> str:
    """`config.json` with only the weight file's hash and `phase_v2.model_book.legacy_moe.enabled` changed (its line endings kept)."""
    import re

    changed, hashes = re.subn(r'("weights_sha256": ")[0-9a-f]{64}(")', rf"\g<1>{weights_sha256}\g<2>", text, count=1)
    changed, switches = re.subn(r'("legacy_moe": \{\s*"enabled": )(?:true|false)', rf"\g<1>{'true' if enabled else 'false'}", changed, count=1)
    if hashes != 1 or switches != 1:
        raise SystemExit("config.json has no target_weights.weights_sha256 or no phase_v2.model_book.legacy_moe block to change")
    return changed


MOE1_BACKUP_FILES = ("config.json", "ml/target_weights.csv", "ml/target_weights_candidate.json")


def cmd_moe_install(args) -> int:
    """The owner's override (moe1/owner_override.json): the MoE book's weight file in place, its hash and the switch in config.json, the
    candidate's pinned run, a lifecycle row. Needs its Lean run recorded complete and clean (moe1/verdict.json); backs up first."""
    import hashlib
    import shutil

    from evaluation.generation_registry import append_lifecycle

    rnd.check_rules(MOE1_OUT)
    decision = moe_override()
    if decision is None:
        raise SystemExit("no moe1/owner_override.json: R-MOE1 failed, so only the owner's recorded decision installs it")
    verdict = rnd.read_json(MOE1_OUT / "verdict.json") or {}
    lean = verdict.get("lean") or {}
    run = Path(args.lean_dir).name
    if lean.get("run") != run or not (lean.get("completed") and lean.get("log_clean")):
        raise SystemExit("the Lean run did not complete with a clean engine log (moe1/verdict.json): nothing is installed")
    failed = sorted(set(verdict.get("failed") or []) - {"a"})
    if failed:
        raise SystemExit(f"the override waives only the IC test; the Lean run also failed {failed} (band or drawdown): ask the owner again")
    backup = ROOT / "ml" / "backups" / "pre_moe1"
    if backup.exists():
        raise SystemExit(f"{backup} exists: the book is already installed (moe-restore undoes it)")
    for name in MOE1_BACKUP_FILES:
        (backup / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, backup / name)
    weights = MOE1_OUT / "bt" / "weights" / "blend.csv"
    sha = hashlib.sha256(weights.read_bytes()).hexdigest()
    config = ROOT / "config.json"
    config.write_bytes(moe_config_text(config.read_bytes().decode("utf-8"), weights_sha256=sha, enabled=True).encode("utf-8"))
    shutil.copyfile(weights, ROOT / "ml" / "target_weights.csv")
    candidate_path = ROOT / "ml" / "target_weights_candidate.json"
    candidate_path.write_text(json.dumps({**json.loads(candidate_path.read_text(encoding="utf-8")), "pinned_run": run}, indent=1) + "\n", encoding="utf-8", newline="\n")
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    append_lifecycle(ROOT / "ml" / "generations" / "lifecycle.jsonl", event="book_signal_changed", created_at=now, payload={
        "generation": "g0006", "signal": sr.MOE1["table"], "slot": sr.MOE1["slot"], "owner_override": decision.get("install"), "lean_run": run,
        "weights_sha256": sha, "verified": False})
    print(json.dumps({"weights_sha256": sha, "pinned_run": run, "legacy_moe": True, "backup": str(backup), "verified": False}))
    return 0


def cmd_moe_restore(args) -> int:
    """Undo moe-install: config.json, the weight file and the candidate back from ml/backups/pre_moe1/, and a lifecycle row."""
    import shutil

    from evaluation.generation_registry import append_lifecycle

    backup = ROOT / "ml" / "backups" / "pre_moe1"
    if not backup.exists():
        raise SystemExit("no ml/backups/pre_moe1/: nothing to restore")
    for name in MOE1_BACKUP_FILES:
        shutil.copy2(backup / name, ROOT / name)
    shutil.rmtree(backup)
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    append_lifecycle(ROOT / "ml" / "generations" / "lifecycle.jsonl", event="book_signal_restored", created_at=now,
                     payload={"generation": "g0006", "signal": sr.MOE1["slot"], "verified": False})
    print(json.dumps({"restored": list(MOE1_BACKUP_FILES)}))
    return 0


def cmd_moe_verdict(args) -> int:
    """R-MOE1's verdict: (a) from moe1/ic.json, (b)-(d) from the Lean run (none when (a) failed) against the pin 2026-11-26_13-33-01."""
    rnd.check_rules(MOE1_OUT)
    ic = (rnd.read_json(MOE1_OUT / "ic.json") or {}).get("test", {"passed": False})
    run_dir = Path(args.lean_dir) if args.lean_dir else None
    if run_dir is None and ic.get("passed"):
        raise SystemExit("(a) passed: the verdict needs the Lean run (--lean-dir backtests/<run>)")
    verdict = lean_verdict(ic, run_dir, completed=args.completed, log_clean=args.log_clean, pin_run=sr.MOE1["pin_run"], pin_sharpe=sr.MOE1["pin_sharpe"])
    rnd.write_json(MOE1_OUT / "verdict.json", verdict)
    print(json.dumps(verdict, indent=1, default=str))
    return 0


# ---------------------------------------------------------------------------
# W8: R-EX1, the example models
# ---------------------------------------------------------------------------


def example_changes(winners: dict[str, Any], confirm: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
    """Each family winner's own change (its overlay without F's keys), or None for a family without a winner."""
    changes: dict[str, dict[str, Any] | None] = {}
    for family in sr.EXAMPLE_SECTIONS:
        name = (winners.get(family) or {}).get("winner")
        if not name:
            changes[family] = None
            continue
        overlay, _objective, _members = winner_setup(name, confirm)
        changes[family] = {key: value for key, value in overlay.items() if key not in sr.fixed_training(family)}
    return changes


def cmd_example_models(args) -> int:
    """R-EX1: the example models built as today and with R-EX1's recipe, each judged on its model card's backtest rank IC."""
    import subprocess

    rnd.check_rules(OUT)
    winners = rnd.read_json(OUT / "winner.json") or {}
    confirm = rnd.read_json(OUT / "confirm_verdict.json") or {}
    folder = OUT / "examples"
    folder.mkdir(parents=True, exist_ok=True)
    recipe = sr.example_overlay(example_changes(winners, confirm))
    rnd.write_json(folder / "recipe.json", recipe)
    builder = [sys.executable, str(ROOT / "scripts" / "build_example_models.py")]
    manifests = {}
    for name, extra in (("old", []), ("new", ["--recipe-overlay", str(folder / "recipe.json")])):
        if subprocess.run([*builder, "--out", str(folder / name), *extra], cwd=str(ROOT), check=False).returncode != 0:
            raise SystemExit(f"the {name} example build failed")
        manifests[name] = json.loads((folder / name / "example_models_manifest.json").read_text(encoding="utf-8"))["models"]
    verdict = {model: sr.ex1_verdict(manifests["old"][model].get("backtest_rank_ic_20d"), manifests["new"].get(model, {}).get("backtest_rank_ic_20d"))
               for model in manifests["old"]}
    rnd.write_json(OUT / "ex1.json", {"recipe": recipe, "models": verdict})
    print(json.dumps(verdict, indent=1))
    return 0


def cmd_experts(args) -> int:
    """R-DIAG1, the regime experts retrained (diagnostic, never installed): `train.train_expert_models` on P2's split into
    ml/versions/v672_experts/, then each expert's direction probability as a cross-sectional score on the score window, per class, beside
    the installed experts' on the same rows."""
    import train
    from evaluation import stack_diagnostics as sd
    from moe.gating import EXPERT_NAMES
    from retraining.slicing import read_csv_float32

    rnd.check_rules(OUT)
    if not SCREEN_DATASET.exists():
        raise SystemExit("run `resplit` first: the experts train on P2's dataset")
    folder = ROOT / "ml" / "versions" / "v672_experts"
    folder.mkdir(parents=True, exist_ok=True)
    config = json.loads(write_trial_config("M01", 0).read_text(encoding="utf-8"))
    manifest = json.loads((base_dir(args.run) / "dataset_manifest.json").read_text(encoding="utf-8"))
    if not args.score_only:
        dataset = read_csv_float32(SCREEN_DATASET)
        dataset["date"] = dataset["date"].astype(str).str[:10]
        train.train_expert_models(config, dataset, manifest, output_dir=folder, metrics_path=folder / "expert_training_metrics.json")
        del dataset
    schema = base_dir(args.run) / "feature_schema.json"
    asset_class = asset_classes()
    report: dict[str, Any] = {"window": list(sr.SELECTION_WINDOW), "experts": {}}
    for expert in EXPERT_NAMES:
        entry = {}
        for name, root in (("retrained", folder), ("installed", ROOT / "ml" / "expert_models")):
            model = root / expert / "multitask_model.json"
            if not model.exists():
                entry[name] = None
                continue
            # each expert on rows its own scaler wrote: the retrained ones on g0007's dataset, the installed ones on the installed dataset
            data = {"schema": schema, "dataset": SCREEN_DATASET} if name == "retrained" else {"schema": ROOT / "ml" / "multitask_feature_schema.json", "dataset": ROOT / "ml" / "datasets" / "full_dataset.csv"}
            rows = diag_predictions({"model": model, "kind": "multitask", **data}, ["direction"], window=sr.SELECTION_WINDOW)
            entry[name] = sd.table_ic_report({"direction": wide(rows, "direction")}, wide(rows, OUTCOME), asset_class)["direction"]
        report["experts"][expert] = entry
    rnd.write_json(OUT / "diagnosis_experts.json", report)
    print(json.dumps({expert: {name: (value or {}).get("mean_class_ic") for name, value in entry.items()} for expert, entry in report["experts"].items()}, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rules")
    commands.add_parser("moe-rules")
    resplit = commands.add_parser("resplit")
    resplit.add_argument("--run", default=RUN)
    resplit.add_argument("--source", default=None, help=argparse.SUPPRESS)
    resplit.add_argument("--out", default=None, help=argparse.SUPPRESS)
    resplit.add_argument("--chunk-rows", type=int, default=200_000)
    trials = sorted([*sr.SCREEN_TRIALS, "K_seq", "K_mt"])
    train = commands.add_parser("train")
    train.add_argument("--trial", required=True, choices=trials)
    train.add_argument("--seed", type=int, default=0)
    train.add_argument("--run", default=RUN)
    train.add_argument("--dry-run", action="store_true")
    score = commands.add_parser("score")
    score.add_argument("--trial", required=True, choices=trials)
    score.add_argument("--seed", type=int, default=0)
    score.add_argument("--failed", action="store_true", help="record a trial that failed to train twice (no score, still counted)")
    score.add_argument("--ledger", default=None, help=argparse.SUPPRESS)
    commands.add_parser("screen-gate")
    commands.add_parser("confirm-gate")
    ensemble = commands.add_parser("ensemble")
    ensemble.add_argument("--family", required=True, choices=["seq", "mt"])
    ensemble.add_argument("--ledger", default=None, help=argparse.SUPPRESS)
    commands.add_parser("winner")
    diagnose = commands.add_parser("diagnose")
    diagnose.add_argument("--ml-dir", default=None, help=argparse.SUPPRESS)
    diagnose.add_argument("--models", nargs="*", default=["installed_seq", "installed_mt", "g0007_seq", "g0007_mt"], help="the models whose heads are scored")
    diagnose.add_argument("--legacy-moe", action="store_true", help="also score the four regime experts and their hand-written gate")
    diagnose.add_argument("--skip-predictions", action="store_true", help="only the training records (no model is run)")
    diagnose.add_argument("--out", default=None)
    overlay = commands.add_parser("overlay")
    overlay.add_argument("--owner-override", action="store_true", help="the recipes of owner_override.json instead of the rules' winners")
    wf = commands.add_parser("wf-scores")
    wf.add_argument("--run", default=G8_RUN)
    wf.add_argument("--window-dataset", required=True, help="rows after --seam built with g0008's scaler (splice_holdout_dataset.py --build --scaler-stats ...)")
    wf.add_argument("--seam", default="2025-06-29", help="g0008's dataset's last date; the window file's rows after it are used")
    wf.add_argument("--check-from", default="2025-06-02", help="the overlap guard compares both files from here to --seam")
    wf.add_argument("--context-start", default="2023-03-01", help="the first row read (a sequence window reads 30 bars before its row)")
    ic = commands.add_parser("install4-ic")
    ic.add_argument("--table", default=None, choices=["ml_a1", "ml_a2", "ml_a3"], help="default: the winner's table T")
    bt = commands.add_parser("bt-s1")
    bt.add_argument("--ledger", default=None, help=argparse.SUPPRESS)
    bt.add_argument("--long", action="store_true", help="the same book over the long window, for the README pin's long run (no ledger row)")
    install = commands.add_parser("install4")
    install.add_argument("--lean-dir", required=True, help="the BT-S1 run folder, backtests/<run>")
    install.add_argument("--completed", action="store_true", help="the engine log shows the run completed")
    install.add_argument("--log-clean", action="store_true", help="the engine log shows a clean teardown and no error")
    commands.add_parser("example-models")
    moe_scores = commands.add_parser("moe-scores")
    moe_scores.add_argument("--dataset", default=None, help=argparse.SUPPRESS)
    moe_scores.add_argument("--context-start", default="2023-06-01", help="the first dataset row read")
    commands.add_parser("moe-ic")
    moe_book = commands.add_parser("moe-book")
    moe_book.add_argument("--ledger", default=None, help=argparse.SUPPRESS)
    moe_book.add_argument("--long", action="store_true", help="the same book over the long window, for the README pin's long run (an installed book only)")
    moe_install = commands.add_parser("moe-install")
    moe_install.add_argument("--lean-dir", required=True, help="the MoE book's Lean run folder, backtests/<run>")
    commands.add_parser("moe-restore")
    moe_verdict = commands.add_parser("moe-verdict")
    moe_verdict.add_argument("--lean-dir", default=None, help="the Lean run folder, backtests/<run> (needed once (a) passed)")
    moe_verdict.add_argument("--completed", action="store_true", help="the engine log shows the run completed")
    moe_verdict.add_argument("--log-clean", action="store_true", help="the engine log shows a clean teardown and no error")
    experts = commands.add_parser("experts")
    experts.add_argument("--run", default=RUN)
    experts.add_argument("--score-only", action="store_true", help="score the experts already trained into ml/versions/v672_experts/")
    args = parser.parse_args(argv)
    handler = {"rules": cmd_rules, "moe-rules": cmd_moe_rules, "resplit": cmd_resplit, "train": cmd_train, "score": cmd_score, "screen-gate": cmd_screen_gate,
               "confirm-gate": cmd_confirm_gate, "ensemble": cmd_ensemble, "winner": cmd_winner, "diagnose": cmd_diagnose,
               "overlay": cmd_overlay, "wf-scores": cmd_wf_scores, "install4-ic": cmd_install4_ic, "bt-s1": cmd_bt_s1, "install4": cmd_install4,
               "example-models": cmd_example_models, "experts": cmd_experts, "moe-scores": cmd_moe_scores,
               "moe-ic": cmd_moe_ic, "moe-book": cmd_moe_book, "moe-verdict": cmd_moe_verdict,
               "moe-install": cmd_moe_install, "moe-restore": cmd_moe_restore}[args.command]
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
