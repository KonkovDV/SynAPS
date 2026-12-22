"""The native dispatch kernel puts every operation where the Python loops do.

The loops in ``greedy_dispatch`` and ``incremental_repair`` are the reference:
``_tiny_shop`` and the exhaustive oracle vouch for them. Same operations, same
machines, same microseconds, also where a dispatch gets stuck half way.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import pytest

from synaps import accelerators
from synaps.model import SolverStatus
from synaps.solvers import _native_dispatch, greedy_dispatch
from synaps.solvers._dispatch_support import build_dispatch_context
from synaps.solvers._native_dispatch import TIMED_OUT, build_native_shop
from synaps.solvers.feasibility_checker import FeasibilityChecker
from synaps.solvers.greedy_dispatch import (
    BeamSearchDispatch,
    GreedyDispatch,
    _BeamRun,
    _virtualize_parallel_lanes,
)
from synaps.solvers.incremental_repair import (
    IncrementalRepair,
    _fixed_successor_starts,
    _GreedyRepairLoop,
)
from tests._random_problem import random_problem
from tests._tiny_shop import Job, Shop, as_problem, as_rows, job_id, random_shop

if TYPE_CHECKING:
    from collections.abc import Iterable

    from synaps.model import Assignment, ScheduleProblem

pytestmark = pytest.mark.skipif(
    accelerators.native_dispatch_shop is None, reason="synaps_native is not installed"
)

BLOCK = 60


def _keys(rows: Iterable[Assignment]) -> list[tuple[Any, ...]]:
    return [
        (row.operation_id, row.work_center_id, row.start_time, row.end_time, row.aux_resource_ids)
        for row in rows
    ]


def _on_lanes(problem: ScheduleProblem) -> ScheduleProblem:
    """The problem the loops work on: one work center per lane."""
    return _virtualize_parallel_lanes(problem)[0]


def _problems(block: int, *, with_edges: bool = False) -> Iterable[ScheduleProblem]:
    for seed in range(BLOCK * block, BLOCK * (block + 1)):
        yield _on_lanes(random_problem(seed, with_edges=with_edges and seed % 3 == 0))
        yield _on_lanes(as_problem(random_shop(seed)))


@pytest.mark.parametrize("block", range(4))
def test_greedy_equals_the_python_loop(block: int, python_loops: None) -> None:
    for problem in _problems(block, with_edges=True):
        shop = build_native_shop(problem, build_dispatch_context(problem))
        assert shop is not None
        native = GreedyDispatch()._solve_core(problem, shop=shop)
        python = GreedyDispatch()._solve_core(problem)
        assert (native.status, native.error_category) == (python.status, python.error_category)
        assert native.metadata.get("error") == python.metadata.get("error")
        assert _keys(native.assignments) == _keys(python.assignments)
        if native.assignments and not native.metadata.get("error"):
            assert native.objective == python.objective


@pytest.mark.parametrize("block", range(2))
def test_beam_equals_the_python_loop(block: int, python_loops: None) -> None:
    for problem in list(_problems(block))[1::2]:
        shop = build_native_shop(problem, build_dispatch_context(problem))
        assert shop is not None
        for width, placed in enumerate(shop.kernel.beam(3, 2.0, 0.5, 0.5), start=1):
            run = _BeamRun(BeamSearchDispatch(width), problem, width, {})
            run.execute()
            assert _keys(shop.assignments(placed)) == _keys(run.incumbent or [])


@pytest.mark.parametrize("block", range(4))
def test_repair_equals_the_python_loop(block: int, python_loops: None) -> None:
    repaired = 0
    for number, problem in enumerate(_problems(block)):
        whole = GreedyDispatch()._solve_core(problem).assignments
        if len(whole) < len(problem.operations):
            continue
        context = build_dispatch_context(problem)
        shop = build_native_shop(problem, context)
        assert shop is not None
        dice = random.Random(number)
        gone = {row.operation_id for row in dice.sample(whole, 1 + len(whole) // 3)}
        fixed = [row for row in whole if row.operation_id not in gone]
        todo = [operation for operation in problem.operations if operation.id in gone]
        native = _GreedyRepairLoop(problem, context, fixed, shop=shop)
        python = _GreedyRepairLoop(problem, context, fixed)
        assert native.shop is shop and python.shop is None
        assert native.run(todo) == python.run(todo)
        assert _keys(native.repaired) == _keys(python.repaired)
        assert native.scheduled_ids == python.scheduled_ids
        repaired += 1
    assert repaired > BLOCK


def test_public_solvers_use_the_kernel_and_the_notary_agrees() -> None:
    for seed in range(40):
        problem = random_problem(seed)
        for solver in (GreedyDispatch(), BeamSearchDispatch(2)):
            result = solver.solve(problem)
            assert result.metadata["acceleration"]["dispatch_backend"] == "native"
            if len(result.assignments) == len(problem.operations):
                assert not FeasibilityChecker().check(problem, result.assignments)


def test_a_dispatch_without_time_says_so() -> None:
    problem = _on_lanes(random_problem(3))
    shop = build_native_shop(problem, build_dispatch_context(problem))
    assert shop is not None
    placed = shop.kernel.greedy(2.0, 0.5, 0.5, 0.0)
    assert placed[0] == TIMED_OUT
    assert len(shop.assignments(placed)) < len(problem.operations)


@pytest.mark.parametrize("solver", [GreedyDispatch(), BeamSearchDispatch(3)])
def test_public_solvers_out_of_time_return_what_they_have(
    solver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = random_problem(3)
    monkeypatch.setattr(greedy_dispatch, "_dispatch_time_limit", lambda _: 0.0)
    result = solver.solve(problem, time_limit_s=0.0)
    assert result.metadata["acceleration"]["dispatch_backend"] == "native"
    assert result.status is SolverStatus.TIMEOUT
    assert result.metadata["partial_schedule"] is True
    assert len(result.assignments) < len(problem.operations)


def test_a_gap_too_short_goes_to_the_exact_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixed work leaves 15 minutes for 20: the kernel says so and CP-SAT is asked."""
    shop = Shop(horizon=60, jobs=(Job({0: 20}),) * 3, machines=((1, ()),))
    problem = as_problem(shop)
    asked: list[set[Any]] = []
    exact = IncrementalRepair._cpsat_fallback

    def spy(self: Any, problem: Any, fixed: Any, left: set[Any], *args: Any, **kwargs: Any) -> Any:
        asked.append(set(left))
        return exact(self, problem, fixed, left, *args, **kwargs)

    monkeypatch.setattr(IncrementalRepair, "_cpsat_fallback", spy)
    rows = as_rows(shop, {0: (0, 0, 5), 1: (0, 0, 20), 2: (0, 0, 40)})
    result = IncrementalRepair().solve(
        problem,
        base_assignments=rows,
        disrupted_op_ids=[job_id(1)],
        radius=0,
        exact_retry=False,
    )
    assert asked == [{job_id(1)}]
    assert result.status is SolverStatus.INFEASIBLE
    assert result.metadata["unrepaired_count"] == 1


def test_a_problem_with_too_many_setup_cells_stays_in_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    problem = _on_lanes(random_problem(1))
    context = build_dispatch_context(problem)
    native = GreedyDispatch()._solve_core(problem)
    monkeypatch.setattr(_native_dispatch, "_MAX_TABLE_CELLS", 0)
    assert build_native_shop(problem, context) is None
    assert _keys(GreedyDispatch()._solve_core(problem).assignments) == _keys(native.assignments)


def test_rows_of_another_problem_are_not_taken() -> None:
    problem, other = _on_lanes(random_problem(1)), _on_lanes(random_problem(2))
    shop = build_native_shop(problem, build_dispatch_context(problem))
    assert shop is not None
    rows = GreedyDispatch()._solve_core(other).assignments
    assert not shop.knows(rows)
    loop = _GreedyRepairLoop(problem, build_dispatch_context(problem), rows, shop=shop)
    assert loop.shop is None


@pytest.mark.parametrize(
    ("fixed", "todo", "closes"),
    [
        (([10**6], [0], [0], [1]), [], []),
        (([0], [99], [0], [1]), [], []),
        (([0], [0], [0], []), [], []),
        (([], [], [], []), [-1], []),
        (([], [], [], []), [], [(10**6, 0)]),
    ],
)
def test_the_kernel_refuses_what_it_does_not_know(fixed: Any, todo: Any, closes: Any) -> None:
    problem = _on_lanes(random_problem(1))
    shop = build_native_shop(problem, build_dispatch_context(problem))
    assert shop is not None
    with pytest.raises(ValueError, match="dispatch shop"):
        shop.kernel.repair(fixed, todo, closes)


def test_fixed_successors_close_the_door(python_loops: None) -> None:
    """An operation goes back in front of the work that waits for it, or not at all."""
    seen = 0
    for seed in range(80):
        problem = _on_lanes(random_problem(seed))
        whole = GreedyDispatch()._solve_core(problem).assignments
        first = {op.predecessor_op_id for op in problem.operations} - {None}
        if len(whole) < len(problem.operations) or not first:
            continue
        shop = build_native_shop(problem, build_dispatch_context(problem))
        assert shop is not None
        gone = random.Random(seed).choice(sorted(first, key=str))
        fixed = [row for row in whole if row.operation_id != gone]
        todo = [operation for operation in problem.operations if operation.id == gone]
        closes = _fixed_successor_starts(problem, fixed)
        for row in shop.assignments(shop.repair(fixed, todo, closes)):
            assert row.end_time <= closes[row.operation_id]
            seen += 1
    assert seen > 40
