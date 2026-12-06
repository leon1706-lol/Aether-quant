"""A market topology for the dashboard when the run wrote none.

The target-weights book returns before `main.py` builds a topology, so `visualization/topology_state.json` stays `{}` and the
webui's Topology tab would stay empty. `build_offline_topology` fills it from the last daily closes in `data/`, with the same pure
`build_market_topology` the engine uses (deterministic layer only: no regimes, no learned overlay). It reads the Lean daily zips
directly, so the dashboard image needs neither pandas nor torch.
"""

from __future__ import annotations

import time
import zipfile
from pathlib import Path
from typing import Any

from features.cross_asset_timing import cross_asset_inputs
from topology.market_topology import build_market_topology

WINDOW_DAYS = 90
# a date counts as a trading day of the universe when this share of the assets has a bar on it (crypto trades weekends,
# equities do not, forex skips some holidays)
CALENDAR_SHARE = 0.8
CACHE_SECONDS = 300.0
_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}


def _closes_by_day(zip_path: Path, tail: int) -> dict[str, float]:
    """YYYYMMDD -> close for the last `tail` bars of a Lean daily zip (prices as stored: only returns are used)."""
    with zipfile.ZipFile(zip_path) as archive:
        member = next(name for name in archive.namelist() if name.endswith(".csv"))
        rows = archive.read(member).decode("utf-8").splitlines()[-tail:]
    closes: dict[str, float] = {}
    for row in rows:
        fields = row.split(",")
        if len(fields) >= 5:
            closes[fields[0][:8]] = float(fields[4])
    return closes


def _aligned_closes(per_asset: dict[str, dict[str, float]], window: int) -> tuple[dict[str, list[float]], list[str]]:
    """Closes of every asset that has a bar on each of the universe's last `window + 1` trading days, and those days."""
    counts: dict[str, int] = {}
    for closes in per_asset.values():
        for day in closes:
            counts[day] = counts.get(day, 0) + 1
    needed = CALENDAR_SHARE * len(per_asset)
    days = sorted(day for day, count in counts.items() if count >= needed)[-(window + 1) :]
    aligned = {symbol: [closes[day] for day in days] for symbol, closes in per_asset.items() if all(day in closes for day in days)}
    return aligned, days


def build_offline_topology(root: Path, config: dict[str, Any], *, window: int = WINDOW_DAYS) -> dict[str, Any]:
    """The topology of the config's universe over the last `window` trading days of its local data; `{}` when no data is there."""
    settings = (config.get("phase_v2") or {}).get("topology") or {}
    per_asset: dict[str, dict[str, float]] = {}
    for asset in ((config.get("phase1") or {}).get("universe") or {}).get("assets") or []:
        path = root / str(asset.get("data_path", ""))
        if asset.get("ticker") and path.is_file():
            try:
                per_asset[str(asset["ticker"])] = _closes_by_day(path, window * 2)
            except (OSError, StopIteration, ValueError, zipfile.BadZipFile):
                continue
    if not per_asset:
        return {}
    aligned, days = _aligned_closes(per_asset, window)
    returns_by_symbol, _ = cross_asset_inputs(aligned)
    result = build_market_topology(
        returns_by_symbol=returns_by_symbol,
        correlation_threshold=float(settings.get("correlation_threshold", 0.6)),
        link_threshold=float(settings.get("link_threshold", 0.5)),
        min_observations=int(settings.get("min_observations", 5)),
        embedding_iterations=int(settings.get("embedding_iterations", 100)),
        top_peers_n=int(settings.get("top_peers_n", 3)),
        embedding_dimensions=int(settings.get("embedding_dimensions", 2)),
    ).to_dict()
    result["source"] = "local_data"
    result["as_of"] = f"{days[-1][:4]}-{days[-1][4:6]}-{days[-1][6:8]}" if days else None
    result["window_days"] = max(len(days) - 1, 0)
    return result


def cached_offline_topology(root: Path, config: dict[str, Any], *, window: int = WINDOW_DAYS, now: float | None = None) -> dict[str, Any]:
    """`build_offline_topology`, kept for `CACHE_SECONDS`: the dashboard asks every few seconds and daily bars do not move."""
    now = time.monotonic() if now is None else now
    key = (str(root), window)
    hit = _CACHE.get(key)
    if hit is not None and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    topology = build_offline_topology(root, config, window=window)
    _CACHE[key] = (now, topology)
    return topology
