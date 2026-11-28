"""evaluation/stack_diagnostics' exact parts against their Lean 4 model (formal/AetherFormal/StackDiagnostics.lean), V6.7.2: the epoch a
resample of the dates picks, the share of flat dates and of a direction head's rows above 0.5, and a gate's use per expert and the
share of rows one expert dominates."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from aether_quant.formal import load_cases, to_float
from evaluation import stack_diagnostics as sd


def test_python_matches_the_lean_model():
    for index, case in enumerate(load_cases("stack_diagnostics")["cases"]):
        given, expected = case["input"], case["expected"]
        matrix = np.array([[to_float(value) for value in row] for row in given["matrix"]])
        assert sd.epoch_wins(matrix, np.array(given["paths"]), list(range(len(matrix)))) == expected["wins"], index
        days = [[to_float(value) for value in day] for day in given["days"]]
        outputs = pd.DataFrame({"head": [value for day in days for value in day]})
        dates = [number for number, day in enumerate(days) for _ in day]
        dispersion = sd.head_dispersion(outputs, dates, binary_heads=["head"])["head"]
        assert dispersion["flat_date_share"] == pytest.approx(to_float(expected["flat_share"])), index
        assert dispersion["positive_rate"] == pytest.approx(to_float(expected["positive_rate"])), index
        gate = np.array([[to_float(value) for value in row] for row in given["gate"]])
        report = sd.gate_report(gate, np.zeros_like(gate), np.zeros(len(gate)), [f"d{row}" for row in range(len(gate))])
        assert [report["utilisation"][str(j)] for j in range(gate.shape[1])] == pytest.approx([to_float(value) for value in expected["utilisation"]]), index
        assert report["dominated_row_share"] == pytest.approx(to_float(expected["dominated_share"])), index
