"""V6.7.2, the owner override (Problems #432): install generation vintage v672_g0008 (S04 + M02). Not verified: no trial survived R-STACK1.

    python scripts/v672_install.py experts                      # the four regime experts, refitted on the vintage's own dataset
    python scripts/v672_install.py models --window-dataset F    # back up, then copy the whole set (models, schemas, scaler, experts, dataset) and pin it
    python scripts/v672_install.py book --lean-dir backtests/R  # after a clean Lean run with those models: weights file, config, candidate, registry
    python scripts/v672_install.py check                        # what is installed against the vintage, [] when it all agrees
    python scripts/v672_install.py restore                      # everything back as it was before `models`

Models, schemas, scaler and dataset are one set (#382): a file left from the old set would mis-scale every input. `models` runs before the Lean run, so
the run that clears the install is one that loaded these models. The gate is the owner's: the run completed with a clean engine log. Nothing else is required.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evaluation import model_book_round as rnd  # noqa: E402
from retraining.artifact_pins import EXPERTS, artifact_problems, write_artifact_pins  # noqa: E402

RUN = "v672_g0008"
GENERATION = "g0006"
OUT = ROOT / "ml" / "evaluation" / "v672"
SCORES_DIR = "ml/evaluation/v672/scores"
SEAM = "2025-06-29"
PARTS: dict[str, tuple[str, ...]] = {
    "base": ("model_weights.json", "feature_schema.json", "scaler_stats.json", "dataset_manifest.json", "training_metrics.json"),
    "mt": ("multitask_model.json", "multitask_feature_schema.json", "multitask_training_metrics.json"),
    "seq": ("sequence_model.json", "sequence_feature_schema.json", "sequence_training_metrics.json"),
    "gate": ("gating_model.json", "gating_feature_schema.json", "gating_training_metrics.json"),
}
EXPERT_FILES = ("model_weights.json", "multitask_model.json", "metrics.json", "model.pt", "multitask_training_metrics.json")
SPLIT_FILES = {"train": "train_dataset.csv", "validation": "validation_dataset.csv", "backtest": "backtest_dataset.csv"}
STATE_FILES = ("config.json", "ml/target_weights.csv", "ml/target_weights_candidate.json", "ml/artifact_pins.json", "ml/generations/registry.json",
               "ml/generations/lifecycle.jsonl")
csv.field_size_limit(min(sys.maxsize, 2**31 - 1))


def versions(part: str) -> Path:
    return ROOT / "ml" / "versions" / f"{RUN}_{part}"


def backup_paths() -> tuple[Path, Path]:
    """(the zip of every replaced file, the folder the replaced datasets move to)."""
    folder = ROOT / "ml" / "backups"
    return folder / "pre_install_v672.zip", folder / "pre_install_v672_datasets"


def copies() -> dict[str, Path]:
    """{path under ml/: the vintage's file} for every artifact the install replaces."""
    found = {name: versions(part) / name for part, names in PARTS.items() for name in names}
    experts = versions("experts")
    found.update({f"expert_models/{expert}/{name}": experts / expert / name for expert in EXPERTS for name in EXPERT_FILES})
    return {**found, "expert_training_metrics.json": experts / "expert_training_metrics.json"}


def decision() -> dict[str, Any]:
    recorded = rnd.read_json(OUT / "owner_override.json")
    if not recorded:
        raise SystemExit("no owner_override.json: without the owner's decision nothing is installed")
    return recorded


def cmd_experts(args) -> int:
    import train
    from retraining.slicing import read_csv_float32

    folder = versions("experts")
    folder.mkdir(parents=True, exist_ok=True)
    config = json.loads((ROOT / "ml" / "cycle" / f"retrain_{RUN}" / "config.json").read_text(encoding="utf-8"))
    manifest = json.loads((versions("base") / "dataset_manifest.json").read_text(encoding="utf-8"))
    dataset = read_csv_float32(versions("base") / "full_dataset.csv")
    dataset["date"] = dataset["date"].astype(str).str[:10]
    train.train_expert_models(config, dataset, manifest, output_dir=folder, metrics_path=folder / "expert_training_metrics.json")
    missing = [str(path) for name, path in copies().items() if name.startswith("expert_") and not path.is_file()]
    print(json.dumps({"experts": str(folder), "missing": missing}))
    return 1 if missing else 0


def joined_rows(base: Path, window: Path, *, seam: str, holdout_start: str, counts: dict[str, int]) -> Iterator[list[str]]:
    """The header, the base's rows up to `seam`, then the window's rows after it with the splits the dataset's windows give them. Both
    files must hold the same columns; a window row outside the narrow build's scored split is dropped and counted."""
    with base.open(newline="", encoding="utf-8") as first, window.open(newline="", encoding="utf-8") as second:
        base_rows, window_rows = csv.reader(first), csv.reader(second)
        header = next(base_rows)
        if next(window_rows) != header:
            raise SystemExit(f"{window.name} does not hold the columns of {base.name}")
        date, split = header.index("date"), header.index("split")
        yield header
        for row in base_rows:
            if row[date][:10] <= seam:
                counts["base"] = counts.get("base", 0) + 1
                yield row
        for row in window_rows:
            if row[date][:10] <= seam:
                continue
            if row[split] != "backtest":
                counts["dropped"] = counts.get("dropped", 0) + 1
                continue
            row[split] = "holdout" if row[date][:10] >= holdout_start else "backtest"
            counts["window"] = counts.get("window", 0) + 1
            yield row


def write_datasets(folder: Path, rows: Iterator[list[str]]) -> None:
    """`full_dataset.csv` and the three per-split files the trainers read, in one pass."""
    header = next(rows)
    split = header.index("split")
    handles = {name: (folder / name).open("w", newline="", encoding="utf-8") for name in ("full_dataset.csv", *SPLIT_FILES.values())}
    try:
        writers = {name: csv.writer(handle, lineterminator="\n") for name, handle in handles.items()}
        for writer in writers.values():
            writer.writerow(header)
        for row in rows:
            writers["full_dataset.csv"].writerow(row)
            name = SPLIT_FILES.get(row[split])
            if name:
                writers[name].writerow(row)
    finally:
        for handle in handles.values():
            handle.close()


def cmd_models(args) -> int:
    decision()
    archive, moved = backup_paths()
    if archive.exists():
        raise SystemExit(f"{archive.name} exists: the models are installed already (`restore` first)")
    sources = copies()
    window = Path(args.window_dataset)
    missing = [str(path) for path in [*sources.values(), versions("base") / "full_dataset.csv", window] if not path.is_file()]
    if missing:
        raise SystemExit(f"the vintage is not complete: {missing}")
    ml = ROOT / "ml"
    archive.parent.mkdir(parents=True, exist_ok=True)
    partial = archive.with_suffix(".tmp")
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as backup:
        for name in (*(f"ml/{name}" for name in sources), *STATE_FILES):
            if (ROOT / name).is_file():
                backup.write(ROOT / name, name)
    partial.replace(archive)
    moved.mkdir(parents=True, exist_ok=True)
    for name in ("full_dataset.csv", *SPLIT_FILES.values()):
        if (ml / "datasets" / name).is_file():
            shutil.move(str(ml / "datasets" / name), str(moved / name))
    for name, source in sources.items():
        (ml / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, ml / name)  # the model's age is its file's time: the kill switch must count from the training, not from the copy
    counts: dict[str, int] = {}
    holdout = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))["phase1"]["windows"]["holdout"]["start"]
    (ml / "datasets").mkdir(parents=True, exist_ok=True)
    write_datasets(ml / "datasets", joined_rows(versions("base") / "full_dataset.csv", window, seam=args.seam, holdout_start=holdout, counts=counts))
    write_artifact_pins(ml, ml / "artifact_pins.json")
    print(json.dumps({"copied": len(sources), "rows": counts, "backup": str(archive)}))
    return 0


def cmd_restore(args) -> int:
    archive, moved = backup_paths()
    if not archive.exists():
        raise SystemExit(f"no {archive.name}: nothing to restore")
    with zipfile.ZipFile(archive) as backup:
        for info in backup.infolist():
            path = ROOT / info.filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(backup.read(info))
            stamp = datetime.datetime(*info.date_time).timestamp()
            os.utime(path, (stamp, stamp))
    for path in sorted(moved.glob("*.csv")) if moved.is_dir() else []:
        path.replace(ROOT / "ml" / "datasets" / path.name)
    archive.replace(archive.with_name("pre_install_v672_restored.zip"))
    print("restored: the models, the dataset, the book and the config are as they were")
    return 0


def installed_config(text: str, *, weights_sha256: str, selection_dir: str) -> str:
    """`config.json` with the weight file's hash and the model book's score folders, and nothing else."""
    changed, count = re.subn(r'("weights_sha256": ")[0-9a-f]{64}(")', rf"\g<1>{weights_sha256}\g<2>", text)
    if count != 1:
        raise SystemExit(f"config.json holds {count} weights_sha256 values, not one")
    folders = f'"scores_dir": "{SCORES_DIR}",\n            "selection_scores_dir": "{selection_dir}",\n            '
    if "\r\n" in text:
        folders = folders.replace("\n", "\r\n")
    changed, count = re.subn(r'("model_book": \{\s*)(?=")', lambda match: match.group(1) + ("" if '"scores_dir"' in text else folders), changed)
    if count != 1:
        raise SystemExit("config.json has no single model_book block")
    return changed


def add_vintage(*, weights_sha256: str, lean_run: str, created_at: str) -> None:
    """The vintage on the book's generation, with the recipe that trained it in the hash-chained lifecycle: the generation's own procedure
    hash stays the one it was admitted with."""
    from dataclasses import replace

    from evaluation.generation_registry import append_lifecycle, load_registry, save_registry

    folder = ROOT / "ml" / "generations"
    registry = load_registry(folder / "registry.json")
    owner = registry[GENERATION]
    if RUN in owner.vintages:
        return
    note = f"{owner.note} Vintage {RUN} (S04 + M02) installed by owner override, not verified (V6.7.2, #432)."
    registry[GENERATION] = replace(owner, vintages=(*owner.vintages, RUN), note=note)
    save_registry(folder / "registry.json", registry)
    append_lifecycle(folder / "lifecycle.jsonl", event="vintage_added", created_at=created_at, payload={
        "generation": GENERATION, "vintage": RUN, "owner_override": decision()["install"], "recipe": rnd.read_json(OUT / "winner_overlay.json"),
        "lean_run": lean_run, "weights_sha256": weights_sha256, "verified": False,
    })


def cmd_book(args) -> int:
    decision()
    lean_run = Path(args.lean_dir).name
    lean = (rnd.read_json(OUT / "r_install4.json") or {}).get("lean") or {}
    if lean.get("run") != lean_run or not (lean.get("completed") and lean.get("log_clean")):
        raise SystemExit("the Lean run did not complete with a clean engine log (r_install4.json): `restore`, do not install")
    if not backup_paths()[0].exists():
        raise SystemExit("run `models` first: the Lean run must have loaded these models")
    weights = OUT / "bt_s1" / "weights" / "blend.csv"
    sha = hashlib.sha256(weights.read_bytes()).hexdigest()
    config = ROOT / "config.json"
    changed = installed_config(config.read_bytes().decode("utf-8"), weights_sha256=sha, selection_dir=f"ml/cycle/retrain_{RUN}/scores")
    candidate_path = ROOT / "ml" / "target_weights_candidate.json"
    candidate = {**json.loads(candidate_path.read_text(encoding="utf-8")), "pinned_run": lean_run}
    shutil.copyfile(weights, ROOT / "ml" / "target_weights.csv")
    config.write_bytes(changed.encode("utf-8"))
    candidate_path.write_text(json.dumps(candidate, indent=1) + "\n", encoding="utf-8", newline="\n")
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    add_vintage(weights_sha256=sha, lean_run=lean_run, created_at=now)
    print(json.dumps({"weights_sha256": sha, "pinned_run": lean_run, "generation": GENERATION, "vintage": RUN, "verified": False}))
    return 0


def install_problems() -> list[str]:
    """Where the installed set differs from the vintage, the pins or the config, as messages."""
    ml = ROOT / "ml"
    problems = artifact_problems(ml, ml / "artifact_pins.json")
    problems += [f"{name} is not the vintage's" for name, source in copies().items()
                 if not (ml / name).is_file() or not source.is_file() or (ml / name).read_bytes() != source.read_bytes()]
    phase = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))["phase_v2"]
    weights = ml / "target_weights.csv"
    if phase["target_weights"]["weights_sha256"] != hashlib.sha256(weights.read_bytes()).hexdigest():
        problems.append("ml/target_weights.csv is not the file config.json names")
    if phase["model_book"].get("scores_dir") != SCORES_DIR:
        problems.append("the model book reads another install's scores")
    return problems


def cmd_check(args) -> int:
    problems = install_problems()
    print(json.dumps({"problems": problems}, indent=1))
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("experts", "check", "restore"):
        commands.add_parser(name)
    models = commands.add_parser("models")
    models.add_argument("--window-dataset", required=True, help="the rows after --seam, built with the vintage's own scaler")
    models.add_argument("--seam", default=SEAM, help="the vintage dataset's last date")
    commands.add_parser("book").add_argument("--lean-dir", required=True, help="the Lean run's folder, backtests/<run>")
    args = parser.parse_args(argv)
    return {"experts": cmd_experts, "models": cmd_models, "book": cmd_book, "check": cmd_check, "restore": cmd_restore}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
