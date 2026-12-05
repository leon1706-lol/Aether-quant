"""retraining/parallel.py: an ordered map that never lets one failure cancel the others."""

from __future__ import annotations

import pytest

from retraining.parallel import Outcome, run_ordered


def square(value):
    if value == 3:
        raise ValueError("three")
    return value * value


def test_one_job_is_a_plain_loop_and_raises_at_once():
    assert [o.value for o in run_ordered(square, [1, 2, 4])] == [1, 4, 16]
    with pytest.raises(ValueError, match="three"):
        run_ordered(square, [1, 3, 2])


def test_the_sequential_loop_reports_every_outcome_as_it_finishes():
    seen = []
    done = run_ordered(square, [1, 2], on_outcome=seen.append)
    assert seen == done and [o.index for o in seen] == [0, 1]


def test_a_single_item_stays_in_process_whatever_the_jobs():
    assert run_ordered(square, [5], jobs=4)[0].value == 25


@pytest.mark.parametrize("kind", ["thread", "process"])
def test_many_jobs_keep_input_order_and_isolate_a_failure(kind):
    outcomes = run_ordered(square, [4, 3, 2, 1], jobs=2, kind=kind)
    assert [o.index for o in outcomes] == [0, 1, 2, 3]
    assert [o.value for o in outcomes] == [16, None, 4, 1]
    assert [o.ok for o in outcomes] == [True, False, True, True]
    assert isinstance(outcomes[1].error, ValueError)


def test_arguments_are_checked():
    with pytest.raises(ValueError, match="kind"):
        run_ordered(square, [1], kind="fiber")
    with pytest.raises(ValueError, match="jobs"):
        run_ordered(square, [1], jobs=0)
    assert Outcome(0, 1).ok and not Outcome(0, None, RuntimeError()).ok
    assert run_ordered(square, []) == []


def test_the_pooled_run_reports_each_outcome_in_input_order():
    seen = []
    done = run_ordered(square, [1, 2, 4], jobs=2, kind="thread", on_outcome=seen.append)
    assert [o.index for o in seen] == [0, 1, 2] and [o.value for o in done] == [1, 4, 16]
