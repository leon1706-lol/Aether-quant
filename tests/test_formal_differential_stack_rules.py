"""evaluation/stack_round's verdicts and exact statistics against their Lean 4 model (formal/AetherFormal/StackRules.lean), V6.7.2:
R-STACK1's clauses, R-INSTALL4's IC test, band and verdict, R-EX1, the family winner, the stationary bootstrap's paths, a table score
and the bootstrap's mean and percentiles."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from aether_quant.formal import load_cases, to_float
from evaluation import stack_round as sr


def _score(class_ic, hac_t):
    return {"class_ic": dict(zip(sr.CLASSES, class_ic, strict=True)), "hac_t": hac_t}


def test_python_matches_the_lean_model():
    for index, case in enumerate(load_cases("stack_rules")["cases"]):
        given, expected = case["input"], case["expected"]
        ics = [to_float(value) for value in given["class_ic"]]
        bars = [to_float(value) for value in given["bars"]]
        score = _score(ics, to_float(given["hac_t"]))
        mean = sr.mean_class_ic(score)
        assert (mean is None) == (expected["mean_class_ic"] is None), index
        if mean is not None:
            assert mean == pytest.approx(to_float(expected["mean_class_ic"])), index
        verdict = sr.clauses(score, bars)
        assert verdict == {"ic_margin": expected["margin"], "classes": expected["non_negative"] >= 3, "hac_t": expected["t_ok"]}, index
        assert all(verdict.values()) is expected["survives"], index
        nonneg = given["non_negative"]
        class_ic = dict(zip(sr.CLASSES, [0.1] * nonneg + [-0.1] * (4 - nonneg), strict=True))
        assert sr.ic_test({"p05": to_float(given["p05"])}, class_ic)["passed"] is expected["ic_test"], index
        assert sr.capped_band(to_float(given["se"]), to_float(given["cap"])) == pytest.approx(to_float(expected["band"])), index
        lean = {"completed": given["completed"], "log_clean": given["log_clean"], "sharpe": to_float(given["sharpe"]), "max_drawdown": to_float(given["max_drawdown"])}
        band = None if given["band"] is None else {"band": to_float(given["band"])}
        assert sr.install4_verdict({"passed": given["ic_passed"]}, lean, band)["install"] is expected["install"], index
        assert sr.ex1_verdict(to_float(given["old_ic"]), to_float(given["new_ic"]))["adopt"] is expected["adopt"], index
        entries = {f"e{entry['id']}": {"confirmed": entry["confirmed"], "mean_class_ic": to_float(entry["ic"])} for entry in given["entries"]}
        winner = sr.family_winner(entries)
        assert winner == (None if expected["winner"] is None else f"e{expected['winner']}"), index
        paths = sr.stationary_paths(np.array([given["starts"]]), np.array([given["jumps"]]))
        assert paths[0].tolist() == expected["path"], index
        heads = [[to_float(value) for value in head] for head in given["heads"]]
        frame = pd.DataFrame({"date": ["d"] * len(heads[0]), "h1": heads[0], "h2": heads[1]})
        assert float(sr.table_scores(frame, ["h1", "h2"]).iloc[given["row"]]) == pytest.approx(to_float(expected["table_score"])), index
        summary = sr.bootstrap_summary(np.array([to_float(value) for value in given["values"]]), np.array(given["paths"]))
        for key in ("mean", "p05", "p95"):
            assert summary[key] == pytest.approx(to_float(expected[key]), abs=1e-12), (index, key)
        sharpe = sr.annualised_sharpe(np.array([to_float(value) for value in given["returns"]]))
        assert sharpe ** 2 == pytest.approx(to_float(expected["sharpe_sq"]), rel=1e-9) and (sharpe > 0) is expected["sharpe_sign"], index
