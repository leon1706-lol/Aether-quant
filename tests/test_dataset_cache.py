"""retraining/dataset_cache.py: the parquet cache returns the very frame the CSV read returns, and every cache fault falls back to the CSV (V6.7.3)."""

from __future__ import annotations

import os

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pyarrow")

from retraining import dataset_cache as cache


def make_csv(path, rows=40, seed=0):
    rng = np.random.default_rng(seed)
    frame = pd.DataFrame({"date": [f"2020-01-{1 + day % 28:02d}" for day in range(rows)], "ticker": [f"T{day % 5}" for day in range(rows)],
                          "split": ["train"] * rows, "training_eligible": [True] * (rows - 1) + [False], "f_a": rng.normal(size=rows), "f_b": rng.normal(size=rows),
                          "count": np.arange(rows), "sparse": [np.nan if day % 3 == 0 else 1.5 for day in range(rows)]})
    frame.to_csv(path, index=False)
    return frame


@pytest.mark.parametrize("float32", [False, True])
def test_the_cached_frame_equals_the_csv_frame_on_first_and_later_reads(tmp_path, float32):
    csv, folder = tmp_path / "d.csv", tmp_path / "cache"
    make_csv(csv)
    plain = cache.read_dataset(csv, chunk_rows=7, float32=float32)
    first = cache.read_dataset(csv, chunk_rows=7, float32=float32, cache=True, cache_dir=folder)
    again = cache.read_dataset(csv, chunk_rows=7, float32=float32, cache=True, cache_dir=folder)
    pd.testing.assert_frame_equal(first, plain, check_dtype=True)
    pd.testing.assert_frame_equal(again, plain, check_dtype=True)
    assert sorted(path.suffix for path in folder.iterdir()) == [".json", ".parquet"]
    assert (again["f_a"].dtype == np.float32) is float32


def test_a_changed_csv_rebuilds_its_entry(tmp_path):
    csv, folder = tmp_path / "d.csv", tmp_path / "cache"
    make_csv(csv, rows=40)
    cache.read_dataset(csv, cache=True, cache_dir=folder)
    make_csv(csv, rows=50, seed=1)
    assert len(cache.read_dataset(csv, cache=True, cache_dir=folder)) == 50
    os.utime(csv, ns=(1, 1))
    assert len(cache.read_dataset(csv, cache=True, cache_dir=folder)) == 50


def test_a_torn_cache_entry_is_rebuilt_with_a_warning(tmp_path, caplog):
    csv, folder = tmp_path / "d.csv", tmp_path / "cache"
    expected = make_csv(csv)
    cache.read_dataset(csv, cache=True, cache_dir=folder)
    next(folder.glob("*.parquet")).write_bytes(b"not parquet")
    with caplog.at_level("WARNING", logger="aether_quant.dataset_cache"):
        frame = cache.read_dataset(csv, cache=True, cache_dir=folder)
    assert len(frame) == len(expected) and "unusable" in caplog.text
    pd.testing.assert_frame_equal(cache.read_dataset(csv, cache=True, cache_dir=folder), frame)


def test_a_cache_folder_that_cannot_be_written_still_returns_the_csv_frame(tmp_path, caplog):
    csv, blocker = tmp_path / "d.csv", tmp_path / "cache"
    expected = make_csv(csv)
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    with caplog.at_level("WARNING", logger="aether_quant.dataset_cache"):
        frame = cache.read_dataset(csv, cache=True, cache_dir=blocker)
    assert len(frame) == len(expected) and "could not write" in caplog.text


def test_entries_are_named_by_path_and_precision_and_clearing_removes_them(tmp_path):
    assert cache.cache_key(tmp_path / "a.csv") != cache.cache_key(tmp_path / "b.csv")
    assert cache.cache_key(tmp_path / "a.csv", True) != cache.cache_key(tmp_path / "a.csv", False)
    csv, folder = tmp_path / "d.csv", tmp_path / "cache"
    make_csv(csv)
    cache.read_dataset(csv, cache=True, cache_dir=folder)
    (folder / "x.partial").write_text("", encoding="utf-8")
    (folder / "keep.txt").write_text("", encoding="utf-8")
    (folder / "subdir").mkdir()
    assert cache.clear_cache(folder) == 3 and (folder / "keep.txt").exists()
    assert cache.clear_cache(tmp_path / "missing") == 0
