"""monitoring/topology_state.py: the topology the dashboard shows when the run wrote none (offline, from local daily bars)."""

import json
import zipfile

import pytest
from fastapi import HTTPException

import monitoring.api_server as api_server
from monitoring import topology_state


def _write_zip(root, ticker, closes, days):
    path = root / "data" / f"{ticker.lower()}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [f"{day} 00:00,1,1,1,{close},100" for day, close in zip(days, closes, strict=True)]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{ticker.lower()}.csv", "\n".join(rows))
    return f"data/{ticker.lower()}.zip"


def _days(count):
    return [f"2026{month:02d}{day:02d}" for month in (1, 2, 3) for day in range(1, 29)][:count]


def _universe(root, series, **topology_settings):
    days = _days(len(next(iter(series.values()))))
    assets = [{"ticker": ticker, "data_path": _write_zip(root, ticker, closes, days)} for ticker, closes in series.items()]
    return {"phase1": {"universe": {"assets": assets}}, "phase_v2": {"topology": topology_settings}}


def _walk(seed, count=40):
    value, out = 100.0, []
    for step in range(count):
        value *= 1 + 0.01 * (((step * seed) % 7) - 3) / 3
        out.append(value)
    return out


SERIES = {"AAA": _walk(1), "BBB": _walk(1), "CCC": _walk(2), "DDD": _walk(3)}


def test_builds_a_topology_from_the_local_daily_bars(tmp_path):
    config = _universe(tmp_path, SERIES, embedding_dimensions=3, top_peers_n=2, link_threshold=0.4)
    result = topology_state.build_offline_topology(tmp_path, config, window=30)
    assert result["state"] == "ready" and {node["symbol"] for node in result["nodes"]} == set(SERIES)
    assert result["source"] == "local_data" and result["window_days"] == 30 and result["as_of"] == "2026-02-12"
    assert result["dimensions"]["depth"] > 1


def test_nothing_without_a_universe_or_data(tmp_path):
    assert topology_state.build_offline_topology(tmp_path, {}) == {}
    assert topology_state.build_offline_topology(tmp_path, {"phase1": {"universe": {"assets": [{"ticker": "X", "data_path": "data/x.zip"}, {"data_path": "y"}]}}}) == {}


def test_an_unreadable_zip_is_skipped(tmp_path):
    config = _universe(tmp_path, SERIES)
    (tmp_path / "data" / "ddd.zip").write_bytes(b"not a zip")
    (tmp_path / "data" / "ccc.zip").write_bytes(b"")
    result = topology_state.build_offline_topology(tmp_path, config, window=30)
    assert {node["symbol"] for node in result["nodes"]} == {"AAA", "BBB"}


def test_an_asset_missing_a_day_of_the_calendar_is_left_out(tmp_path):
    config = _universe(tmp_path, {**SERIES, "EEE": _walk(4), "FFF": _walk(5)})
    days = _days(40)
    gap = [(day, close) for day, close in zip(days, SERIES["DDD"], strict=True) if day != days[-5]]
    _write_zip(tmp_path, "DDD", [close for _, close in gap], [day for day, _ in gap])
    result = topology_state.build_offline_topology(tmp_path, config, window=30)
    assert "DDD" not in {node["symbol"] for node in result["nodes"]}


def test_a_short_row_and_a_zip_without_a_csv_are_ignored(tmp_path):
    path = tmp_path / "data" / "aaa.zip"
    path.parent.mkdir(parents=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("aaa.csv", "20260101 00:00,1\n20260102 00:00,1,1,1,5,1")
    assert topology_state._closes_by_day(path, 10) == {"20260102": 5.0}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("readme.txt", "x")
    config = {"phase1": {"universe": {"assets": [{"ticker": "AAA", "data_path": "data/aaa.zip"}]}}}
    assert topology_state.build_offline_topology(tmp_path, config) == {}


def test_a_universe_with_no_common_days_says_insufficient_data(tmp_path):
    config = {"phase1": {"universe": {"assets": [{"ticker": "AAA", "data_path": _write_zip(tmp_path, "AAA", [1.0, 2.0], ["20260101", "20260102"])}]}}}
    result = topology_state.build_offline_topology(tmp_path, config)
    assert result["state"] == "insufficient_data" and len(result["nodes"]) <= 1


def test_no_calendar_days_gives_no_as_of(monkeypatch, tmp_path):
    config = _universe(tmp_path, SERIES)
    monkeypatch.setattr(topology_state, "_aligned_closes", lambda per_asset, window: ({}, []))
    result = topology_state.build_offline_topology(tmp_path, config)
    assert result["as_of"] is None and result["window_days"] == 0


def test_the_result_is_cached_for_a_few_minutes(monkeypatch, tmp_path):
    topology_state._CACHE.clear()
    calls = []
    monkeypatch.setattr(topology_state, "build_offline_topology", lambda root, config, window: calls.append(1) or {"state": "ready", "nodes": [1]})
    assert topology_state.cached_offline_topology(tmp_path, {}, now=0.0) == {"state": "ready", "nodes": [1]}
    topology_state.cached_offline_topology(tmp_path, {}, now=topology_state.CACHE_SECONDS - 1)
    assert len(calls) == 1
    topology_state.cached_offline_topology(tmp_path, {}, now=topology_state.CACHE_SECONDS + 1)
    assert len(calls) == 2
    topology_state._CACHE.clear()
    topology_state.cached_offline_topology(tmp_path, {})
    assert len(calls) == 3
    topology_state._CACHE.clear()


@pytest.fixture
def served(monkeypatch, tmp_path):
    topology_state._CACHE.clear()
    visualization = tmp_path / "visualization"
    visualization.mkdir()
    monkeypatch.setattr(api_server, "VISUALIZATION_DIR", visualization)
    monkeypatch.setattr(api_server, "DATA_ROOT", tmp_path)
    yield tmp_path
    topology_state._CACHE.clear()


def test_the_api_serves_the_runs_topology_when_it_has_nodes(served):
    (served / "visualization" / "topology_state.json").write_text(json.dumps({"nodes": [{"symbol": "Z"}]}), encoding="utf-8")
    assert api_server.get_topology() == {"nodes": [{"symbol": "Z"}]}


def test_the_api_builds_one_from_local_data_when_the_run_wrote_none(served):
    (served / "visualization" / "topology_state.json").write_text("{}", encoding="utf-8")
    (served / "config.json").write_text(json.dumps(_universe(served, SERIES)), encoding="utf-8")
    assert api_server.get_topology()["source"] == "local_data"


def test_the_api_builds_one_when_the_file_is_missing(served):
    (served / "config.json").write_text(json.dumps(_universe(served, SERIES)), encoding="utf-8")
    assert len(api_server.get_topology()["nodes"]) == 4


def test_the_api_keeps_an_empty_file_and_a_404_when_there_is_no_data(served):
    with pytest.raises(HTTPException) as error:
        api_server.get_topology()
    assert error.value.status_code == 404
    (served / "visualization" / "topology_state.json").write_text("{}", encoding="utf-8")
    assert api_server.get_topology() == {}
