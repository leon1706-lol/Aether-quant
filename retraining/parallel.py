"""An ordered parallel map (V6.7.3): `run_ordered(fn, items, jobs=N)` returns every item's outcome in input order.

`jobs` 1 is a plain loop in this process, so an exception propagates at once and the result is what a loop written inline gives.
With more jobs the items run on a pool (processes by default, started with `spawn`, the only start method Windows has, so `fn` and
the items must be picklable); an item that raises comes back as an `Outcome` carrying its error while the others finish.
`on_outcome` is called with each outcome in input order as it becomes available, so a caller can save its progress as it goes.
"""

from __future__ import annotations

import multiprocessing
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")
R = TypeVar("R")
KINDS = ("process", "thread")


@dataclass(frozen=True)
class Outcome(Generic[R]):
    """One item's result: its position, the value, or the error it raised."""
    index: int
    value: R | None = None
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def run_ordered(fn: Callable[[T], R], items: Sequence[T], *, jobs: int = 1, kind: str = "process", on_outcome: Callable[[Outcome[R]], None] | None = None) -> list[Outcome[R]]:
    """`fn` on every item, in input order. See the module docstring for how `jobs` changes error handling."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}, not {kind!r}")
    if int(jobs) < 1:
        raise ValueError(f"jobs must be 1 or more, got {jobs}")
    items = list(items)
    if jobs == 1 or len(items) <= 1:
        done: list[Outcome[R]] = []
        for index, item in enumerate(items):
            done.append(Outcome(index, fn(item)))
            if on_outcome is not None:
                on_outcome(done[-1])
        return done
    options: dict[str, Any] = {"mp_context": multiprocessing.get_context("spawn")} if kind == "process" else {}
    executor = ProcessPoolExecutor if kind == "process" else ThreadPoolExecutor
    outcomes: list[Outcome[R]] = []
    with executor(max_workers=min(int(jobs), len(items)), **options) as pool:
        futures = [pool.submit(fn, item) for item in items]
        for index, future in enumerate(futures):
            try:
                outcomes.append(Outcome(index, future.result()))
            except Exception as error:  # the others finish; the caller decides what a failed item means
                outcomes.append(Outcome(index, None, error))
            if on_outcome is not None:
                on_outcome(outcomes[-1])
    return outcomes
