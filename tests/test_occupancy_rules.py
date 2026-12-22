"""One rule of occupancy, read the same way by every component (audit 2026-12).

An operation occupies its machine and its pools from the start of the changeover
in front of it to its own end, in one shift, on one lane. The dispatcher, the
checker, the exact model, the repairs and the two covers each had their own copy
of that rule. Every test here is a shop on which one of the copies was wrong.
"""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

import pytest

import synaps.solvers.feasibility_checker as feasibility_checker
from synaps.accelerators import get_acceleration_status
from synaps.model import (
    Assignment,
    ModeRequirement,
    OperationMode,
    Order,
    ScheduleProblem,
    ShiftInterval,
    SolverStatus,
)
from synaps.objective import evaluate
from synaps.portfolio import solve_schedule
from synaps.solvers._dispatch_support import (
    MachineIndex,
    build_dispatch_context,
    find_earliest_feasible_slot,
)
from synaps.solvers.alns_solver import _reanchor_against_frozen, _repair_cpsat_outcome
from synaps.solvers.cpsat_solver import CpSatSolver
from synaps.solvers.feasibility_checker import FeasibilityChecker, proven_hard_violations
from synaps.solvers.incremental_repair import IncrementalRepair
from synaps.solvers.rhc import _cover as cover
from synaps.solvers.rhc._solver import RhcSolver
from tests._tiny_shop import (
    H0,
    Job,
    Plan,
    Shop,
    as_plan,
    as_problem,
    as_rows,
    clock,
    job_id,
    random_shop,
    why_illegal,
)

RED, BLUE, GREEN = 0, 1, 2


def _kinds(problem: ScheduleProblem, rows: list[Assignment]) -> set[str]:
    checked = FeasibilityChecker().check(problem, rows, exhaustive=True)
    return {violation.kind for violation in proven_hard_violations(checked)}


# --------------------------------------------------------------- exact model


def test_lanes_of_two_machines_are_not_taken_for_each_other() -> None:
    """The line and the press have two lanes each, only the line has changeovers."""
    shop = Shop(
        horizon=200,
        machines=((2, ()), (2, ())),
        jobs=(Job({0: 30}, RED), Job({0: 30}, BLUE), Job({1: 30}, RED), Job({1: 30}, BLUE)),
        setups={(0, RED, BLUE): 10},
    )
    result = solve_schedule(as_problem(shop), solver_config="CPSAT-10")
    assert result.status == SolverStatus.OPTIMAL
    assert why_illegal(shop, as_plan(shop, result.assignments)) == ""
    assert result.objective.makespan_minutes == 30


def test_machines_with_different_shifts_are_not_interchangeable() -> None:
    """Symmetry breaking put the job on the first machine, whose shift is too short."""
    shop = Shop(
        horizon=60,
        machines=((1, ((0, 10),)), (1, ((0, 60),))),
        jobs=(Job({0: 30, 1: 30}),),
    )
    result = CpSatSolver().solve(
        as_problem(shop), time_limit_s=10, num_workers=1, enable_symmetry_breaking=True
    )
    assert result.status == SolverStatus.OPTIMAL
    assert as_plan(shop, result.assignments) == {0: (1, 0, 0)}


def test_a_shift_without_a_whole_minute_is_closed() -> None:
    """Rounded to nothing, the only shift vanished and the machine ran all day."""
    shop = Shop(horizon=60, machines=((1, ()),), jobs=(Job({0: 1}),))
    problem = as_problem(shop)
    problem.work_centers[0].calendar = [ShiftInterval(start=clock(0.2), end=clock(0.8))]
    result = CpSatSolver().solve(problem, time_limit_s=10, num_workers=1)
    assert result.status == SolverStatus.INFEASIBLE


def test_the_changeover_behind_fixed_work_is_the_real_one() -> None:
    """Fixed red work at 30-60: blue does not fit in front and waits for its setup."""
    shop = Shop(
        horizon=200,
        machines=((1, ()),),
        jobs=(Job({0: 30}, RED), Job({0: 20}, BLUE)),
        setups={(0, RED, BLUE): 10, (0, BLUE, RED): 15},
    )
    problem = as_problem(shop)
    fixed = as_rows(shop, {0: (0, 0, 30)})
    result = CpSatSolver().solve(
        problem.model_copy(update={"operations": problem.operations[1:]}),
        time_limit_s=10,
        num_workers=1,
        frozen_assignments=fixed,
        frozen_context_operations=problem.operations,
    )
    assert result.status == SolverStatus.OPTIMAL
    (row,) = [row for row in result.assignments if row.operation_id == job_id(1)]
    assert (row.start_time, row.setup_minutes) == (clock(70), 10)


def test_fixed_neighbours_without_room_for_their_changeover_need_a_third() -> None:
    """Red 0-2 and green 4-6 are legal only while blue stands between them."""
    shop = Shop(
        horizon=20,
        machines=((1, ()), (1, ())),
        jobs=(Job({0: 2}, RED), Job({0: 2}, GREEN), Job({0: 2, 1: 1}, BLUE)),
        setups={(0, RED, GREEN): 3, (0, RED, BLUE): 0, (0, BLUE, GREEN): 0},
    )
    plan: Plan = {0: (0, 0, 0), 1: (0, 0, 4), 2: (0, 0, 2)}
    assert why_illegal(shop, plan) == ""
    outcome = _repair_cpsat_outcome(
        as_problem(shop), as_rows(shop, {0: plan[0], 1: plan[1]}), {job_id(2)}
    )
    assert as_plan(shop, outcome.assignments) == {2: plan[2]}


def test_a_mode_waits_for_the_shift_of_what_it_uses() -> None:
    """The model read the needs of the operation, which its modes replace."""
    shop = Shop(horizon=200, machines=((1, ()),), jobs=(Job({0: 30}),), pools=((1, ((20, 60),)),))
    problem = as_problem(shop)
    crane = ModeRequirement(aux_resource_id=problem.auxiliary_resources[0].id, quantity_needed=1)
    problem.operations[0] = problem.operations[0].model_copy(
        update={
            "modes": [
                OperationMode(code="hand", duration_min=30, requirements=[]),
                OperationMode(code="crane", duration_min=5, requirements=[crane]),
            ]
        }
    )
    result = CpSatSolver().solve(problem, time_limit_s=10, num_workers=1)
    assert result.status == SolverStatus.OPTIMAL
    assert [row.start_time for row in result.assignments] == [clock(20)]
    assert _kinds(problem, result.assignments) == set()


def test_an_order_without_operations_is_late_by_the_same_rule() -> None:
    """``evaluate`` lets it end with the horizon, the model let it end at once."""
    shop = Shop(horizon=60, machines=((1, ()),), jobs=(Job({0: 5}),))
    problem = as_problem(shop)
    problem.orders.append(Order(external_ref="empty", due_date=clock(40)))
    result = CpSatSolver().solve(
        problem, time_limit_s=10, num_workers=1, objective_weights={"tardiness": 1}
    )
    assert evaluate(problem, result.assignments).total_tardiness_minutes == 20
    assert result.metadata["objective_components"]["total_tardiness_minutes"] == 20


# ------------------------------------------------------------------- checker


def test_work_of_no_duration_may_share_the_start_of_the_next_job() -> None:
    shop = Shop(horizon=60, machines=((1, ()),), jobs=(Job({0: 30}), Job({0: 1})))
    problem = as_problem(shop)
    problem.operations[1] = problem.operations[1].model_copy(
        update={"modes": [OperationMode(code="skip", duration_min=0, requirements=[])]}
    )
    rows = as_rows(shop, {0: (0, 0, 5), 1: (0, 0, 5)})
    rows[1] = rows[1].model_copy(update={"mode_code": "skip", "end_time": clock(5)})
    assert _kinds(problem, rows) == set()
    assert _kinds(problem, rows[::-1]) == set()


def test_lanes_are_found_for_long_plans_too() -> None:
    """One level of recursion per assignment ended at the limit of the interpreter."""
    count = 1300
    shop = Shop(
        horizon=count,
        machines=((2, ()),),
        jobs=tuple(Job({0: 1}, state=i % 2) for i in range(count)),
        setups={(0, RED, BLUE): 1, (0, BLUE, RED): 1},
    )
    problem = as_problem(shop)
    plan = {i: (0, i % 2, i // 2) for i in range(count)}
    nameless = as_rows(shop, plan, name_lanes=False)
    assert evaluate(problem, nameless).total_setup_minutes == 0
    assert _kinds(problem, nameless) == set()


@pytest.mark.parametrize("rule", ["shift", "pool"])
def test_lanes_nobody_named_are_chosen_by_every_rule(rule: str) -> None:
    """Blue at 8 behind red needs a changeover from 5, which the rule forbids.

    Behind the other blue job it needs none, and then the plan is legal.
    """
    shifts = ((0, 5), (7, 20)) if rule == "shift" else ()
    pool = {0: 1} if rule == "pool" else {}
    shop = Shop(
        horizon=20,
        machines=((2, shifts), (1, ())),
        pools=((1, ()),) if pool else (),
        jobs=(
            Job({0: 4}, RED),
            Job({0: 3}, BLUE),
            Job({0: 2}, BLUE, needs=pool),
            Job({1: 2}, RED, needs=pool),
        ),
        setups={(0, RED, BLUE): 3},
    )
    plan: Plan = {0: (0, 0, 0), 1: (0, 1, 0), 2: (0, 1, 8), 3: (1, 0, 5)}
    assert why_illegal(shop, plan) == ""
    assert why_illegal(shop, plan | {2: (0, 0, 8)}) != ""
    assert _kinds(as_problem(shop), as_rows(shop, plan, name_lanes=False)) == set()


def test_lanes_beyond_the_search_are_unproven_not_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heuristic picks the lane that leaves the shift; another one does not."""
    monkeypatch.setattr(feasibility_checker, "_LANE_EXACT_MAX_OPS", 2)
    shop = Shop(
        horizon=20,
        machines=((2, ((0, 5), (7, 20))),),
        jobs=(Job({0: 4}, RED), Job({0: 3}, BLUE), Job({0: 2}, BLUE)),
        setups={(0, RED, BLUE): 3},
    )
    plan: Plan = {0: (0, 0, 0), 1: (0, 1, 0), 2: (0, 1, 8)}
    nameless = _kinds(as_problem(shop), as_rows(shop, plan, name_lanes=False))
    assert "LANE_INFERENCE_UNPROVEN" in nameless
    assert _kinds(as_problem(shop), as_rows(shop, plan)) == set()


# ------------------------------------------------- dispatcher and its index


def _slots(problem: ScheduleProblem, index: MachineIndex, placed: set[Any]) -> list[Any]:
    return [
        find_earliest_feasible_slot(
            build_dispatch_context(problem),
            index.all_assignments,
            operation,
            machine,
            0.0,
            machine_index=index,
        )
        for operation in problem.operations
        if operation.id not in placed
        for machine in operation.eligible_wc_ids
    ]


def test_a_removed_assignment_leaves_no_trace_in_the_index() -> None:
    """Slots found after additions and removals equal those of a fresh index."""
    rng = random.Random(7)
    for seed in range(60):
        shop = random_shop(seed)
        if any(lanes > 1 for lanes, _ in shop.machines):
            continue
        problem = as_problem(shop)
        context = build_dispatch_context(problem)
        index = MachineIndex(context)
        placed: dict[Any, Assignment] = {}
        for _ in range(12):
            operation = rng.choice(problem.operations)
            if operation.id in placed:
                index.remove(placed.pop(operation.id))
            else:
                machine = rng.choice(operation.eligible_wc_ids)
                slot = find_earliest_feasible_slot(
                    context, index.all_assignments, operation, machine, 0.0, machine_index=index
                )
                if slot is None:
                    continue
                placed[operation.id] = Assignment(
                    operation_id=operation.id,
                    work_center_id=machine,
                    start_time=clock(slot.start_offset),
                    end_time=clock(slot.end_offset),
                    aux_resource_ids=slot.aux_resource_ids,
                )
                index.add(placed[operation.id])
            fresh = MachineIndex(context)
            fresh.extend(sorted(placed.values(), key=lambda row: row.start_time))
            assert _slots(problem, index, set(placed)) == _slots(problem, fresh, set(placed)), seed


def test_a_fast_machine_does_not_make_the_next_operation_wait() -> None:
    """The earliest start of a chain counted durations at speed 1 on every machine."""
    shop = Shop(
        horizon=60,
        machines=((1, ()),),
        jobs=(Job({0: 10}, order=1), Job({0: 10}, order=1, after=0)),
    )
    problem = as_problem(shop)
    problem.work_centers[0].speed_factor = 2.0
    earliest: dict[Any, float] = {}
    RhcSolver._compute_earliest_starts(problem, earliest)
    assert earliest[job_id(1)] <= 5


# ------------------------------------------------------- the two list covers


def _cover_plan(problem: ScheduleProblem, native: bool, **rules: Any) -> dict[Any, Any]:
    """Machine, start, end and setup of every operation the cover placed."""
    rows: list[Assignment] = []
    earliest: dict[Any, float] = {}
    RhcSolver._compute_earliest_starts(problem, earliest)
    place = (
        cover._try_native_list_schedule if native else cover._place_operations_list_schedule_python
    )
    stats = place(
        operations=problem.operations,
        dispatch_context=build_dispatch_context(problem),
        assignments=rows,
        assignment_by_op={},
        scheduled_ids=set(),
        horizon_start=H0,
        horizon_minutes=(problem.planning_horizon_end - H0) / timedelta(minutes=1),
        op_earliest=earliest,
        default_wc_ids=[machine.id for machine in problem.work_centers],
        order_priority_by_id={order.id: order.priority for order in problem.orders},
        **rules,
    )
    assert stats is not None
    return {
        row.operation_id: (row.work_center_id, row.start_time, row.end_time, row.setup_minutes)
        for row in rows
    }


@pytest.mark.skipif(
    not get_acceleration_status()["native_available"], reason="needs the native kernel"
)
@pytest.mark.parametrize(
    "rules",
    [
        {"cover_ready_rule": "fifo"},
        {"cover_ready_rule": "fifo", "cover_atcs_exhaust_window": 3.0},
        {"cover_ready_rule": "atcs"},
        {"cover_ready_rule": "atcs", "cover_atcs_floor_window": 2.0},
        {"cover_ready_rule": "atcs", "cover_atcs_exhaust_window": 3.0},
    ],
    ids=["fifo", "fifo-exhaust", "atcs", "atcs-floor", "atcs-exhaust"],
)
def test_the_two_covers_place_every_operation_alike(
    rules: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cover, "_NATIVE_LIST_SCHEDULE_MIN_OPS", 1)
    monkeypatch.setattr(cover, "_MAX_LIST_SCHEDULE_GAP_INSERTS", 0)
    rng = random.Random(5)
    for seed in range(400):
        shop = random_shop(seed)
        # The kernel reads one duration per operation and the speed of the machine;
        # work with a window of its own is ordered and recovered in Python only.
        if any(lanes > 1 for lanes, _ in shop.machines) or any(
            len(set(job.minutes.values())) > 1 or job.earliest or job.latest is not None
            for job in shop.jobs
        ):
            continue
        problem = as_problem(shop)
        for machine in problem.work_centers:
            machine.speed_factor = rng.choice((1.0, 1.0, 0.5, 1.3, 2.0))
        for entry in problem.setup_matrix:
            entry.material_loss = float(rng.choice((0, 0, 3, 9)))
        native = _cover_plan(problem, True, **rules)
        assert native == _cover_plan(problem, False, **rules), seed
        rows = [
            Assignment(operation_id=op, work_center_id=m, start_time=a, end_time=b, setup_minutes=s)
            for op, (m, a, b, s) in native.items()
        ]
        assert _kinds(problem, rows) <= {"MISSING_ASSIGNMENT"}, seed


# ------------------------------------------------------- repairs and the ALNS


def test_the_exact_repair_sees_a_pool_held_on_another_machine() -> None:
    shop = Shop(
        horizon=60,
        machines=((1, ()), (1, ())),
        pools=((1, ()),),
        jobs=(Job({0: 10}, needs={0: 1}), Job({1: 5}, needs={0: 1})),
    )
    outcome = _repair_cpsat_outcome(as_problem(shop), as_rows(shop, {0: (0, 0, 0)}), {job_id(1)})
    assert as_plan(shop, outcome.assignments) == {1: (1, 0, 10)}


def test_the_exact_repair_waits_for_a_predecessor_that_ends_between_minutes() -> None:
    shop = Shop(horizon=60, machines=((1, ()),), jobs=(Job({0: 5}),))
    outcome = _repair_cpsat_outcome(
        as_problem(shop), [], {job_id(0)}, frozen_predecessor_end_offsets={job_id(0): 3.4}
    )
    assert outcome.assignments[0].start_time == clock(4)


def test_a_repair_ends_before_the_successor_it_may_not_move() -> None:
    """The urgent hour goes first and leaves the other job behind its successor."""
    shop = Shop(
        horizon=200,
        machines=((1, ()), (1, ())),
        jobs=(Job({0: 10}, order=1), Job({1: 10}, after=0, order=1), Job({0: 60}, order=2)),
    )
    plan: Plan = {0: (0, 0, 0), 1: (1, 0, 15), 2: (0, 0, 70)}
    problem = as_problem(shop)
    problem.orders[1].priority = 900
    result = IncrementalRepair().solve(
        problem,
        base_assignments=as_rows(shop, plan),
        disrupted_op_ids=[job_id(0), job_id(2)],
        radius=0,
    )
    repaired = as_plan(shop, result.assignments)
    assert result.status == SolverStatus.FEASIBLE
    assert why_illegal(shop, repaired) == ""
    assert repaired[1] == plan[1]


def test_a_repair_that_blocks_itself_is_solved_exactly() -> None:
    """Taken one by one, the urgent job sits where the other one has to go."""
    shop = Shop(
        horizon=20,
        machines=((1, ()),),
        jobs=(Job({0: 5}, latest=20), Job({0: 5}, latest=5), Job({0: 5})),
    )
    problem = as_problem(shop)
    problem.orders[0].priority = 900
    base = as_rows(shop, {0: (0, 0, 5), 1: (0, 0, 0), 2: (0, 0, 10)})
    result = IncrementalRepair().solve(
        problem, base_assignments=base, disrupted_op_ids=[job_id(0), job_id(1)], radius=0
    )
    assert result.status == SolverStatus.FEASIBLE
    assert as_plan(shop, result.assignments)[1] == (0, 0, 0)


def test_work_put_back_around_fixed_work_waits_for_its_release() -> None:
    """The inner solver kept the release, moving its plan along lost it."""
    shop = Shop(
        horizon=200,
        machines=((1, ()),),
        jobs=(Job({0: 10}, order=1), Job({0: 20}, order=2)),
        releases={2: 60},
    )
    problem = as_problem(shop)
    fixed, moved = as_rows(shop, {0: (0, 0, 55), 1: (0, 0, 60)})
    placed, _ = _reanchor_against_frozen(
        [moved],
        problem=problem,
        frozen_assignments=[fixed],
        ops_by_id={operation.id: operation for operation in problem.operations},
        op_positions={operation.id: i for i, operation in enumerate(problem.operations)},
        frozen_assignments_by_op={fixed.operation_id: fixed},
        frozen_predecessor_end_offsets={},
        dispatch_context=build_dispatch_context(problem),
    )
    assert [row.start_time for row in placed] == [clock(65)]
