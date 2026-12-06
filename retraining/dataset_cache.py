"""A parquet cache for the training dataset (V6.7.3): the 800 MB CSV is parsed once, and later runs read the parquet.

`read_dataset(path, cache=False)` is exactly the CSV read every trainer made before (float32 in chunks, or `pd.read_csv`). With
`cache=True` the same frame is written to `ml/cache/datasets/<key>.parquet` on first use and read back after, so a walk-forward's
trainers, a sweep and a resumed run stop re-parsing the file. A cache entry is valid only while the CSV's size and modification time
are unchanged; any problem with the cache (a missing pyarrow, a torn file, a read-only folder) logs once and falls back to the CSV.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd

LOGGER = logging.getLogger("aether_quant.dataset_cache")
ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "ml" / "cache" / "datasets"


def cache_key(path: Path | str, float32: bool = False) -> str:
    """Names a cache entry: the CSV's resolved path, and whether the frame was read as float32 (the two frames differ)."""
    digest = hashlib.sha1(str(Path(path).resolve()).encode("utf-8"), usedforsecurity=False).hexdigest()[:20]
    return f"{digest}_{'f32' if float32 else 'f64'}"


def _signature(path: Path | str) -> dict[str, int]:
    stat = Path(path).stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _read_csv(path: Path | str, chunk_rows: int, float32: bool) -> pd.DataFrame:
    import pandas as pd

    if float32:
        from retraining.slicing import read_csv_float32

        return read_csv_float32(path, chunk_rows=chunk_rows)
    return pd.read_csv(path)


def read_dataset(path: Path | str, *, chunk_rows: int = 40_000, float32: bool = False, cache: bool = False, cache_dir: Path | str = CACHE_DIR) -> pd.DataFrame:
    """The dataset CSV as a frame: the plain read, or (cache=True) the parquet cache's copy of that same frame."""
    if not cache:
        return _read_csv(path, chunk_rows, float32)
    import pandas as pd

    directory = Path(cache_dir)
    stem = cache_key(path, float32)
    parquet, meta = directory / f"{stem}.parquet", directory / f"{stem}.json"
    signature = _signature(path)
    try:
        if parquet.exists() and meta.exists():
            info = json.loads(meta.read_text(encoding="utf-8"))
            if info.get("signature") == signature:
                frame = pd.read_parquet(parquet)
                return frame.astype({name: kind for name, kind in info["dtypes"].items() if str(frame[name].dtype) != kind})
    except Exception as error:  # a torn or unreadable entry is rebuilt below
        LOGGER.warning("dataset cache: %s is unusable (%s: %s); rebuilding it", parquet.name, type(error).__name__, error)
    frame = _read_csv(path, chunk_rows, float32)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        partial = parquet.with_name(parquet.name + ".partial")
        frame.to_parquet(partial, index=False)
        os.replace(partial, parquet)
        meta.write_text(json.dumps({"signature": signature, "dtypes": {name: str(kind) for name, kind in frame.dtypes.items()}, "source": str(path)}),
                        encoding="utf-8", newline="\n")
    except Exception as error:  # the run goes on with the frame it already has
        LOGGER.warning("dataset cache: could not write %s (%s: %s)", parquet.name, type(error).__name__, error)
    return frame


def clear_cache(cache_dir: Path | str = CACHE_DIR) -> int:
    """Deletes every cache entry; returns how many files went."""
    directory = Path(cache_dir)
    if not directory.is_dir():
        return 0
    removed = 0
    for entry in directory.iterdir():
        if entry.is_file() and entry.suffix in {".parquet", ".json", ".partial"}:
            entry.unlink()
            removed += 1
    return removed
