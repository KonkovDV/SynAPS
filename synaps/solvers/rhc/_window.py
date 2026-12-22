"""Per-window scheduling kernels for the RHC solver.

This module hosts the four largest pure-functional kernels of the RHC
window loop, decomposed from `synaps/solvers/rhc/_solver.py` as part of
the R7 subpackage split (see AGENTS.md Wave 4 / R7 roadmap):

* `collect_commit_candidates` — pick a precedence-closed subset of inner
  assignments that fully completes inside the active horizon and the
  rolling commit boundary.
* `reanchor_inner_assignments` — replay an inner solver's assignment
  bundle on top of the frozen schedule, finding earliest feasible slots
  while preserving precedence and machine/setup constraints.
* `select_backtracking_assignments` — when bounded backtracking is on,
  rewind a tail of recent commits whose end time falls into the
  next-window backtracking horizon.
* `settle_committed_plan` — ask the notary for a verdict on the finished
  plan, and `stabilize_temporal_consistency` only when it objects: a
  bounded forward-only pass over residual precedence, machine/setup and
  pool conflicts. The pass does not read calendars, so a lawful plan
  must not go through it.

Academic basis:

* The "commit set must be precedence-closed" invariant in
  `collect_commit_candidates` mirrors the standard rolling-horizon
  freeze policy from receding-horizon control (Rawlings & Mayne 2009):
  partial precedence closures across the horizon boundary cause
  reanchoring failures in the next window.
* `reanchor_inner_assignments` follows the slot-search reanchor pattern
  described in Pernas-Alvarez et al. (2025, IJPR) for CP-based
  decomposition of large shipbuilding schedules: the inner solver's
  output is replayed against the frozen baseline, accepting only
  slot-feasible reassignments and rolling back atomically on failure.
* The topological-stabilizer pass implements the standard "as-early-as-
  possible repair" used in scheduling literature (e.g., Pinedo 2016):
  forward-only shifts respecting precedence and setup transitions
  cannot create new conflicts and converge in at most O(passes * |ops|)
  steps.

All functions in this module are side-effect-free with respect to
solver-owned state: they may mutate only the ``Assignment`` objects in
their input list (the temporal-consistency stabilizer is by design an
in-place repair).
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from synaps.model import Assignment, ScheduleProblem, SolverStatus
from synaps.solvers._dispatch_support import recompute_assignment_setups

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from synaps.model import Operation
    from synaps.solvers._dispatch_support import DispatchContext
    from synaps.solvers.feasibility_checker import FeasibilityViolation

#: Violations a later start may cure; the stabiliser runs for nothing else.
_CURED_BY_A_LATER_START = frozenset(
    {
        "PRECEDENCE_VIOLATION",
        "MACHINE_CAPACITY_VIOLATION",
        "MACHINE_OVERLAP",
        "SETUP_GAP_VIOLATION",
        "AUX_RESOURCE_CAPACITY_VIOLATION",
    }
)
#: Report of a stabiliser that had nothing to do.
_NOTHING_MOVED = {
    "passes": 0,
    "precedence_shifts": 0,
    "machine_shifts": 0,
    "aux_shifts": 0,
    "ceiling_blocks": 0,
    "converged": 1,
}


# ---------------------------------------------------------------------------
# Commit candidate selection
# ---------------------------------------------------------------------------


def collect_commit_candidates(
    assignments: list[Assignment],
    *,
    commit_boundary: float,
    commit_all: bool,
    frozen_ids: set[UUID],
    eligible_ids: set[UUID] | None,
    horizon_start: datetime,
    horizon_minutes: float,
    ops_by_id: Mapping[UUID, Operation],
) -> tuple[dict[UUID, Assignment], int]:
    """Pick the precedence-closed set of inner assignments to freeze.

    Returns ``(candidates, horizon_clipped_count)``:
    the caller is expected to fold the clipped count into its own
    `horizon_clipped_assignments` counter.

    Selection rules (preserved from the original closure):

    * Drop assignments whose ``operation_id`` is already in
      ``frozen_ids`` (already committed in a previous window).
    * Drop assignments not in ``eligible_ids`` if that set is provided
      (used by the rewind path to limit the eligible scope).
    * Drop assignments ending past ``horizon_minutes`` (count them as
      clipped) — they cannot be committed.
    * Keep only assignments ending no later than ``commit_boundary``
      unless ``commit_all`` is True; the rest survive as the overlap
      tail for the next window.
    * Iteratively drop any candidate whose direct predecessor is neither
      already frozen nor present in the candidate set; repeat until
      stable. This precedence closure is required so the next window
      can extend the frozen schedule without orphaned operations.

    Pure function: does not mutate any of its inputs.
    """
    candidates: dict[UUID, Assignment] = {}
    horizon_clipped_count = 0

    for assignment in assignments:
        op_id = assignment.operation_id
        if op_id in frozen_ids:
            continue
        if eligible_ids is not None and op_id not in eligible_ids:
            continue

        end_offset = (assignment.end_time - horizon_start).total_seconds() / 60.0
        if end_offset > horizon_minutes + 1e-9:
            horizon_clipped_count += 1
            continue

        # Freeze only work that fully completes inside the active horizon.
        # Assignments crossing the rolling boundary survive as overlap tail
        # so they can seed the next window.
        if end_offset <= commit_boundary + 1e-9 or commit_all:
            candidates[op_id] = assignment

    # Commit set must be precedence-closed: drop ops whose predecessors
    # are neither already frozen nor in the candidate set itself.
    changed = True
    while changed:
        changed = False
        for op_id in list(candidates.keys()):
            operation = ops_by_id.get(op_id)
            predecessor_op_id = operation.predecessor_op_id if operation is not None else None
            if predecessor_op_id is None:
                continue
            if predecessor_op_id not in frozen_ids and predecessor_op_id not in candidates:
                del candidates[op_id]
                changed = True

    return candidates, horizon_clipped_count


# ---------------------------------------------------------------------------
# Commit-time precedence gate (temporal closure)
# ---------------------------------------------------------------------------


def filter_commit_candidates_by_precedence(
    candidates: dict[UUID, Assignment],
    *,
    committed_assignment_by_op: Mapping[UUID, Assignment],
    ops_by_id: Mapping[UUID, Operation],
) -> tuple[dict[UUID, Assignment], set[UUID]]:
    """Defer commit candidates that would violate cross-window precedence.

    ``collect_commit_candidates`` enforces a *structural* precedence closure
    (the predecessor is frozen or co-committed) but not a *temporal* one:
    an inner solver may return an incumbent where a successor starts before
    its predecessor ends, and committing it bakes the violation into the
    frozen schedule (the boundary documented in
    BENCHMARK_EVIDENCE_SEARCH_COVER_2026_07_29.md §3).

    This gate walks candidates in ``(start_time, seq_in_order)`` order and
    defers any candidate whose predecessor either

    * is not placed at all (neither committed earlier nor kept in this
      batch — defense in depth on top of the structural closure), or
    * ends after the candidate starts (mirrors the strict
      ``start < pred_end`` check in ``FeasibilityChecker``).

    Deferral cascades: once a predecessor is deferred it never enters the
    kept set, so all its co-committed descendants defer too. Deferred ops
    stay unscheduled and are picked up by later windows or the residual
    greedy fill, both of which place with the true predecessor end time.

    Returns ``(kept_candidates, deferred_op_ids)``. Pure function.
    """
    kept: dict[UUID, Assignment] = {}
    deferred: set[UUID] = set()

    ordered = sorted(
        candidates.items(),
        key=lambda item: (
            item[1].start_time,
            ops_by_id[item[0]].seq_in_order if item[0] in ops_by_id else 0,
        ),
    )
    for op_id, assignment in ordered:
        operation = ops_by_id.get(op_id)
        predecessor_op_id = operation.predecessor_op_id if operation is not None else None
        if predecessor_op_id is not None:
            predecessor_assignment = kept.get(predecessor_op_id)
            if predecessor_assignment is None:
                predecessor_assignment = committed_assignment_by_op.get(predecessor_op_id)
            if predecessor_assignment is None:
                # Predecessor is deferred, unplaced, or ordered after this
                # candidate (start(child) <= start(pred) < end(pred) would
                # violate precedence anyway): defer the child.
                deferred.add(op_id)
                continue
            if assignment.start_time < predecessor_assignment.end_time:
                deferred.add(op_id)
                continue
        kept[op_id] = assignment

    return kept, deferred


# ---------------------------------------------------------------------------
# Reanchor inner assignments on the frozen baseline
# ---------------------------------------------------------------------------


def reanchor_inner_assignments(
    assignments: list[Assignment],
    *,
    frozen_assignments: list[Assignment],
    frozen_assignment_by_op: dict[UUID, Assignment],
    dispatch_context: DispatchContext,
    machine_index_factory: Any,
    find_earliest_feasible_slot: Any,
    ops_by_id: Mapping[UUID, Operation],
    op_earliest: Mapping[UUID, float],
    op_positions: Mapping[UUID, int],
    horizon_start: datetime,
) -> tuple[list[Assignment], int]:
    """Replay ``assignments`` on top of ``frozen_assignments``.

    Each pending assignment is reassigned to the earliest feasible slot
    on its work center, respecting:

    * its operation's predecessor end time (if assigned),
    * its operation's release/earliest-start (``op_earliest``), and
    * the existing scheduled assignments on that work center.

    The procedure is monotone: each pass either anchors at least one
    pending assignment or aborts. If a full pass makes no progress, or
    any assignment is left unanchored after the bounded number of
    passes, returns ``([], 0)`` so callers refuse the illegal schedule
    (Wave 13 / H13-3) instead of committing the original fail-open plan.

    ``machine_index_factory`` is ``MachineIndex`` (the constructor; we
    cannot import it directly from this module without creating a
    runtime cycle), and ``find_earliest_feasible_slot`` is the matching
    slot finder. Both are passed as parameters to keep the dependency
    direction Solver -> Window helpers (and never the other way).

    Returns ``(reanchored_assignments, changed_count)`` where
    ``changed_count`` is the number of assignments whose start, end, or
    work center differ from the original assignment.

    Pure function: does not mutate inputs except by appending to
    locally-allocated lists.
    """
    if not assignments or not frozen_assignments:
        return list(assignments), 0

    original_by_op = {assignment.operation_id: assignment for assignment in assignments}
    scheduled_assignments = list(frozen_assignments)
    machine_index = machine_index_factory(dispatch_context)
    for assignment in scheduled_assignments:
        machine_index.add(assignment)

    anchored_by_op = dict(frozen_assignment_by_op)
    pending_assignments = sorted(
        assignments,
        key=lambda assignment: (
            assignment.start_time,
            ops_by_id[assignment.operation_id].seq_in_order,
            op_positions[assignment.operation_id],
        ),
    )
    reanchored_assignments: list[Assignment] = []

    for _ in range(len(pending_assignments) + 1):
        if not pending_assignments:
            break
        progress_made = False
        next_pending: list[Assignment] = []

        for assignment in pending_assignments:
            operation = ops_by_id[assignment.operation_id]
            earliest_start = op_earliest.get(operation.id, 0.0)
            if operation.predecessor_op_id is not None:
                predecessor_assignment = anchored_by_op.get(operation.predecessor_op_id)
                if predecessor_assignment is None:
                    next_pending.append(assignment)
                    continue
                predecessor_end = (
                    predecessor_assignment.end_time - horizon_start
                ).total_seconds() / 60.0
                earliest_start = max(earliest_start, predecessor_end)

            slot = find_earliest_feasible_slot(
                dispatch_context,
                scheduled_assignments,
                operation,
                assignment.work_center_id,
                earliest_start,
                machine_index=machine_index,
            )
            if slot is None:
                next_pending.append(assignment)
                continue

            anchored_assignment = Assignment(
                operation_id=operation.id,
                work_center_id=assignment.work_center_id,
                start_time=horizon_start + timedelta(minutes=slot.start_offset),
                end_time=horizon_start + timedelta(minutes=slot.end_offset),
                setup_minutes=slot.setup_minutes,
                aux_resource_ids=slot.aux_resource_ids,
            )
            scheduled_assignments.append(anchored_assignment)
            machine_index.add(anchored_assignment)
            anchored_by_op[operation.id] = anchored_assignment
            reanchored_assignments.append(anchored_assignment)
            progress_made = True

        if not progress_made:
            return [], 0
        pending_assignments = next_pending

    if pending_assignments:
        return [], 0

    from synaps.solvers._dispatch_support import has_aux_capacity_violation

    if has_aux_capacity_violation(dispatch_context, scheduled_assignments):
        return [], 0

    changed_assignment_count = sum(
        1
        for assignment in reanchored_assignments
        if original_by_op[assignment.operation_id].start_time != assignment.start_time
        or original_by_op[assignment.operation_id].end_time != assignment.end_time
        or original_by_op[assignment.operation_id].work_center_id != assignment.work_center_id
    )
    return sorted(
        reanchored_assignments,
        key=lambda assignment: assignment.start_time,
    ), changed_assignment_count


# ---------------------------------------------------------------------------
# Backtracking selection
# ---------------------------------------------------------------------------


def select_backtracking_assignments(
    *,
    window_start_offset: float,
    backtracking_enabled: bool,
    backtracking_tail_minutes: float,
    backtracking_max_ops: int,
    committed_assignments: list[Assignment],
    committed_assignment_by_op: Mapping[UUID, Assignment],
    ops_by_id: Mapping[UUID, Operation],
    horizon_start: datetime,
) -> list[Assignment]:
    """Return the assignments to rewind into the next window.

    Selection rules (preserved from the original closure):

    * If backtracking is disabled, the tail size is non-positive, the
      max-ops cap is non-positive, or there are no commits yet, return
      an empty list.
    * Otherwise compute the rewind boundary
      ``max(0, window_start_offset - backtracking_tail_minutes)`` and
      take every committed assignment whose end offset is strictly
      after the rewind boundary.
    * Close that set under successors: an op whose predecessor is being
      rewound must also be rewound.
    * If the closure exceeds ``backtracking_max_ops``, abort and return
      an empty list (the caller will not rewind anything).

    Pure function.
    """
    if (
        not backtracking_enabled
        or backtracking_tail_minutes <= 0.0
        or backtracking_max_ops <= 0
        or not committed_assignments
    ):
        return []

    rewind_boundary = max(0.0, window_start_offset - backtracking_tail_minutes)
    rewound_ids = {
        assignment.operation_id
        for assignment in committed_assignments
        if ((assignment.end_time - horizon_start).total_seconds() / 60.0 > rewind_boundary + 1e-9)
    }
    if not rewound_ids:
        return []

    changed = True
    while changed:
        changed = False
        for op_id in committed_assignment_by_op:
            if op_id in rewound_ids:
                continue
            operation = ops_by_id.get(op_id)
            predecessor_op_id = operation.predecessor_op_id if operation is not None else None
            if predecessor_op_id in rewound_ids:
                rewound_ids.add(op_id)
                changed = True

    if len(rewound_ids) > backtracking_max_ops:
        return []

    return sorted(
        [committed_assignment_by_op[op_id] for op_id in rewound_ids],
        key=lambda assignment: assignment.start_time,
    )


# ---------------------------------------------------------------------------
# Cross-window stable-op detection (L-RHO variable fixing)
# ---------------------------------------------------------------------------


def detect_cross_window_stable_ops(
    *,
    prev_committed_by_op: Mapping[UUID, Assignment],
    curr_committed_by_op: Mapping[UUID, Assignment],
    tolerance_minutes: float = 1.0,
) -> set[UUID]:
    """Return ops whose signature is unchanged across two consecutive windows.

    Signature equality is defined as:
    ``(work_center_id, start_time_offset)`` within ``tolerance_minutes``.
    If either window lacks the op, it is not stable.

    Academic basis:
        - L-RHO variable fixing (Liang et al. 2023, Omega): freezing
          operations whose temporal position has converged across rolling
          windows reduces the effective search space of the inner solver
          without changing the global optimum when the fixing tolerance is
          smaller than the inner-window resolution.
    """
    stable: set[UUID] = set()
    for op_id, curr in curr_committed_by_op.items():
        prev = prev_committed_by_op.get(op_id)
        if prev is None:
            continue
        if curr.work_center_id != prev.work_center_id:
            continue
        delta_minutes = abs((curr.start_time - prev.start_time).total_seconds()) / 60.0
        if delta_minutes <= tolerance_minutes + 1e-9:
            stable.add(op_id)
    return stable


# ---------------------------------------------------------------------------
# Temporal-consistency stabilizer (forward-only repair)
# ---------------------------------------------------------------------------


def _ceiling_end_for_op(operation: Any, horizon_end: datetime | None) -> datetime | None:
    latest = getattr(operation, "latest_finish", None) if operation is not None else None
    if latest is None:
        return horizon_end
    if not isinstance(latest, datetime):
        return horizon_end
    if horizon_end is None:
        return latest
    return min(latest, horizon_end)


def _apply_later_shift(
    assignment: Assignment,
    required_start: datetime,
    ceiling_end: datetime | None,
) -> int:
    """Shift later to ``required_start``. 0=no-op, 1=shifted, -1=ceiling block."""
    if assignment.start_time >= required_start:
        return 0
    new_end = required_start + (assignment.end_time - assignment.start_time)
    if ceiling_end is not None and new_end > ceiling_end:
        return -1
    delta = required_start - assignment.start_time
    assignment.start_time += delta
    assignment.end_time += delta
    return 1


def _shift_later_for_precedence(
    topo_order: list[UUID],
    *,
    ops_by_id: Mapping[UUID, Operation],
    assignment_by_op: dict[UUID, Assignment],
    immutable_op_ids: set[UUID],
    horizon_end: datetime | None = None,
) -> tuple[int, int]:
    shifts = 0
    blocks = 0
    for op_id in topo_order:
        if op_id in immutable_op_ids:
            continue
        operation = ops_by_id.get(op_id)
        if operation is None or operation.predecessor_op_id is None:
            continue
        predecessor_assignment = assignment_by_op.get(operation.predecessor_op_id)
        current_assignment = assignment_by_op.get(op_id)
        if predecessor_assignment is None or current_assignment is None:
            continue
        outcome = _apply_later_shift(
            current_assignment,
            predecessor_assignment.end_time,
            None,
        )
        if outcome > 0:
            shifts += 1
        elif outcome < 0:
            blocks += 1
    return shifts, blocks


def _shift_later_for_machine_setup(
    assignment_by_op: dict[UUID, Assignment],
    *,
    ops_by_id: Mapping[UUID, Operation],
    setup_minutes: Mapping[tuple[UUID, UUID, UUID], int],
    immutable_op_ids: set[UUID],
    horizon_end: datetime | None = None,
) -> tuple[int, int]:
    shifts = 0
    blocks = 0
    assignments_by_machine: dict[UUID, list[Assignment]] = defaultdict(list)
    for assignment in assignment_by_op.values():
        assignments_by_machine[assignment.work_center_id].append(assignment)

    for work_center_id, machine_assignments in assignments_by_machine.items():
        machine_assignments.sort(key=lambda assignment: assignment.start_time)
        previous_assignment: Assignment | None = None
        for current_assignment in machine_assignments:
            if previous_assignment is None:
                previous_assignment = current_assignment
                continue
            if current_assignment.operation_id in immutable_op_ids:
                previous_assignment = current_assignment
                continue

            previous_operation = ops_by_id.get(previous_assignment.operation_id)
            current_operation = ops_by_id.get(current_assignment.operation_id)
            required_setup = 0
            if previous_operation is not None and current_operation is not None:
                required_setup = setup_minutes.get(
                    (
                        work_center_id,
                        previous_operation.state_id,
                        current_operation.state_id,
                    ),
                    0,
                )

            required_start = previous_assignment.end_time + timedelta(minutes=required_setup)
            outcome = _apply_later_shift(
                current_assignment,
                required_start,
                _ceiling_end_for_op(current_operation, horizon_end),
            )
            if outcome > 0:
                shifts += 1
            elif outcome < 0:
                blocks += 1
            previous_assignment = current_assignment
    return shifts, blocks


def _relocate_one_aux_assignment(
    assignment: Assignment,
    *,
    assignments: list[Assignment],
    dispatch_context: Any,
    ops_by_id: Mapping[UUID, Operation],
    horizon_end: datetime | None,
    helpers: Any,
) -> int:
    """0=already feasible, 1=shifted, -1=blocked."""
    (
        assignment_setup_window_starts,
        candidate_starts,
        offset_minutes,
        resource_is_feasible,
        resource_windows_by_resource,
    ) = helpers
    others = [item for item in assignments if item.operation_id != assignment.operation_id]
    requirements = dispatch_context.requirements_by_op.get(assignment.operation_id, [])
    required_ids = {requirement.aux_resource_id for requirement in requirements}
    setup_starts = assignment_setup_window_starts(dispatch_context, others)
    windows = resource_windows_by_resource(dispatch_context, others, setup_starts, required_ids)
    start_offset = offset_minutes(dispatch_context, assignment, end=False)
    end_offset = offset_minutes(dispatch_context, assignment, end=True)
    duration = end_offset - start_offset
    setup_minutes = int(assignment.setup_minutes or 0)
    if resource_is_feasible(
        dispatch_context, windows, assignment.operation_id, start_offset, end_offset, setup_minutes
    ):
        return 0
    ceiling = _ceiling_end_for_op(ops_by_id.get(assignment.operation_id), horizon_end)
    latest = float("inf")
    if ceiling is not None:
        latest = ((ceiling - dispatch_context.horizon_start).total_seconds() / 60.0) - duration
    for candidate in candidate_starts(
        dispatch_context,
        others,
        assignment.operation_id,
        start_offset,
        latest,
        setup_minutes,
        resource_windows_by_resource=windows,
    ):
        if candidate < start_offset - 1e-9:
            continue
        if not resource_is_feasible(
            dispatch_context,
            windows,
            assignment.operation_id,
            candidate,
            candidate + duration,
            setup_minutes,
        ):
            continue
        required_start = dispatch_context.horizon_start + timedelta(minutes=candidate)
        outcome = _apply_later_shift(assignment, required_start, ceiling)
        if outcome != 0:
            return outcome
    return -1


def _shift_later_for_aux(
    assignment_by_op: dict[UUID, Assignment],
    *,
    dispatch_context: Any,
    immutable_op_ids: set[UUID],
    ops_by_id: Mapping[UUID, Operation],
    horizon_end: datetime | None,
) -> tuple[int, int]:
    """Push aux-infeasible ops to the next feasible gap, or block at the ceiling."""
    if dispatch_context is None or not getattr(dispatch_context, "requirements_by_op", None):
        return 0, 0

    from synaps.solvers._dispatch_support import (
        _assignment_setup_window_starts,
        _candidate_starts,
        _offset_minutes,
        _resource_is_feasible,
        _resource_windows_by_resource,
        has_aux_capacity_violation,
    )

    assignments = list(assignment_by_op.values())
    if not has_aux_capacity_violation(dispatch_context, assignments):
        return 0, 0

    helpers = (
        _assignment_setup_window_starts,
        _candidate_starts,
        _offset_minutes,
        _resource_is_feasible,
        _resource_windows_by_resource,
    )
    shifts = 0
    blocks = 0
    for assignment in assignments:
        if assignment.operation_id in immutable_op_ids:
            continue
        if not dispatch_context.requirements_by_op.get(assignment.operation_id):
            continue
        outcome = _relocate_one_aux_assignment(
            assignment,
            assignments=assignments,
            dispatch_context=dispatch_context,
            ops_by_id=ops_by_id,
            horizon_end=horizon_end,
            helpers=helpers,
        )
        if outcome > 0:
            shifts += 1
        elif outcome < 0:
            blocks += 1
    return shifts, blocks


def stabilization_pass_budget(
    *,
    ops_by_id: Mapping[UUID, Operation],
    assigned_op_ids: set[UUID],
) -> int:
    """Pass cap from precedence-chain depth, not a shrinking function of n."""
    depth: dict[UUID, int] = {}
    for op_id in assigned_op_ids:
        if op_id in depth:
            continue
        chain: list[UUID] = []
        current: UUID | None = op_id
        while current is not None and current not in depth:
            if current in chain:
                break
            chain.append(current)
            operation = ops_by_id.get(current)
            pred = operation.predecessor_op_id if operation is not None else None
            current = pred if pred in assigned_op_ids else None
        running = depth.get(current, 0) if current is not None else 0
        for node in reversed(chain):
            if node not in depth:
                running += 1
                depth[node] = running
    max_depth = max(depth.values(), default=1)
    return max(8, min(64, max_depth + 2))


def _topo_order_assigned_ops(
    assigned_op_ids: set[UUID],
    ops_by_id: Mapping[UUID, Operation],
) -> list[UUID]:
    indegree: dict[UUID, int] = dict.fromkeys(assigned_op_ids, 0)
    successors: dict[UUID, list[UUID]] = defaultdict(list)
    for op_id in assigned_op_ids:
        operation = ops_by_id.get(op_id)
        if operation is None:
            continue
        predecessor_op_id = operation.predecessor_op_id
        if predecessor_op_id is None or predecessor_op_id not in assigned_op_ids:
            continue
        successors[predecessor_op_id].append(op_id)
        indegree[op_id] = indegree.get(op_id, 0) + 1

    def seq(op_id: UUID) -> int:
        return ops_by_id[op_id].seq_in_order if op_id in ops_by_id else 0

    topo_queue = deque(sorted([op_id for op_id, deg in indegree.items() if deg == 0], key=seq))
    topo_order: list[UUID] = []
    while topo_queue:
        op_id = topo_queue.popleft()
        topo_order.append(op_id)
        for succ_id in successors.get(op_id, []):
            indegree[succ_id] -= 1
            if indegree[succ_id] == 0:
                topo_queue.append(succ_id)
    if len(topo_order) < len(assigned_op_ids):
        topo_order.extend(sorted(assigned_op_ids - set(topo_order), key=seq))
    return topo_order


def _stabilize_one_pass(
    topo_order: list[UUID],
    *,
    ops_by_id: Mapping[UUID, Operation],
    assignment_by_op: dict[UUID, Assignment],
    setup_minutes: Mapping[tuple[UUID, UUID, UUID], int],
    sealed: set[UUID],
    horizon_end: datetime | None,
    dispatch_context: Any,
) -> tuple[int, int, int, int]:
    """One stabilize pass: resources, then a closing order-precedence sweep."""

    pred_shift, pred_block = _shift_later_for_precedence(
        topo_order,
        ops_by_id=ops_by_id,
        assignment_by_op=assignment_by_op,
        immutable_op_ids=sealed,
        horizon_end=horizon_end,
    )
    mach_shift, mach_block = _shift_later_for_machine_setup(
        assignment_by_op,
        ops_by_id=ops_by_id,
        setup_minutes=setup_minutes,
        immutable_op_ids=sealed,
        horizon_end=horizon_end,
    )
    aux_shift, aux_block = _shift_later_for_aux(
        assignment_by_op,
        dispatch_context=dispatch_context,
        immutable_op_ids=sealed,
        ops_by_id=ops_by_id,
        horizon_end=horizon_end,
    )
    pred_close, pred_close_block = _shift_later_for_precedence(
        topo_order,
        ops_by_id=ops_by_id,
        assignment_by_op=assignment_by_op,
        immutable_op_ids=sealed,
        horizon_end=horizon_end,
    )
    blocks = pred_block + mach_block + aux_block + pred_close_block
    return pred_shift + pred_close, mach_shift, aux_shift, blocks


def stabilize_temporal_consistency(
    assignments: list[Assignment],
    *,
    ops_by_id: Mapping[UUID, Operation],
    setup_minutes: Mapping[tuple[UUID, UUID, UUID], int],
    max_passes: int = 8,
    immutable_op_ids: set[UUID] | None = None,
    horizon_end: datetime | None = None,
    dispatch_context: Any = None,
) -> dict[str, int]:
    """Repair residual precedence, machine/setup, and aux conflicts in-place.

    Forward-only and bounded. Shifts that would exceed ``latest_finish`` or
    ``horizon_end`` are refused (ceiling block) and count as non-convergence.
    ``immutable_op_ids`` (A15-P1-6) are never moved. Each pass re-closes
    order precedence after machine/aux pushes so a resource shift cannot
    leave ``start < pred_end`` as the last mutation.

    Returns passes/shift counters plus ``converged`` (1/0).
    """
    sealed = set(immutable_op_ids or ())
    if not assignments:
        return dict(_NOTHING_MOVED)

    assignment_by_op: dict[UUID, Assignment] = {
        assignment.operation_id: assignment for assignment in assignments
    }
    assigned_op_ids = set(assignment_by_op.keys())
    topo_order = _topo_order_assigned_ops(assigned_op_ids, ops_by_id)

    precedence_shifts = 0
    machine_shifts = 0
    aux_shifts = 0
    ceiling_blocks = 0
    passes = 0
    converged = True

    for pass_index in range(max_passes):
        passes = pass_index + 1
        pred_shift, mach_shift, aux_shift, pass_blocks = _stabilize_one_pass(
            topo_order,
            ops_by_id=ops_by_id,
            assignment_by_op=assignment_by_op,
            setup_minutes=setup_minutes,
            sealed=sealed,
            horizon_end=horizon_end,
            dispatch_context=dispatch_context,
        )
        precedence_shifts += pred_shift
        machine_shifts += mach_shift
        aux_shifts += aux_shift
        ceiling_blocks += pass_blocks
        if pred_shift == 0 and mach_shift == 0 and aux_shift == 0:
            if pass_blocks:
                converged = False
            break
    else:
        converged = False

    if ceiling_blocks:
        converged = False

    return {
        "passes": passes,
        "precedence_shifts": precedence_shifts,
        "machine_shifts": machine_shifts,
        "aux_shifts": aux_shifts,
        "ceiling_blocks": ceiling_blocks,
        "converged": 1 if converged else 0,
    }


def settle_committed_plan(
    problem: ScheduleProblem,
    assignments: list[Assignment],
    *,
    dispatch_context: DispatchContext,
    sealed_op_ids: set[UUID],
) -> tuple[dict[str, int], list[FeasibilityViolation]]:
    """Stamp the changeovers and judge the plan, moving work only if that may help.

    Returns the report of the stabiliser and the proven hard violations left.
    """
    from synaps.solvers.feasibility_checker import FeasibilityChecker, proven_hard_violations

    def judge() -> list[FeasibilityViolation]:
        recompute_assignment_setups(assignments, dispatch_context)
        checker = FeasibilityChecker()
        return proven_hard_violations(checker.check(problem, assignments, exhaustive=True))

    ops_by_id = dispatch_context.ops_by_id
    hard = judge()
    if not any(violation.kind in _CURED_BY_A_LATER_START for violation in hard):
        return dict(_NOTHING_MOVED), hard
    report = stabilize_temporal_consistency(
        assignments,
        ops_by_id=ops_by_id,
        setup_minutes=dispatch_context.setup_minutes,
        max_passes=stabilization_pass_budget(
            ops_by_id=ops_by_id, assigned_op_ids={row.operation_id for row in assignments}
        ),
        immutable_op_ids=sealed_op_ids,
        horizon_end=problem.planning_horizon_end,
        dispatch_context=dispatch_context,
    )
    return report, judge()


def finalize_rhc_claim_status(
    *,
    hard: list[FeasibilityViolation],
    scheduled_count: int,
    total_ops: int,
    stabilization: dict[str, int],
) -> tuple[SolverStatus, dict[str, Any]]:
    """A15-P0-1 / P0-4: full coverage is not feasibility.

    RHC may only claim FEASIBLE when every op is scheduled, the independent
    notary reports no proven hard violations, and temporal stabilization
    converged inside its pass cap.
    """

    converged = int(stabilization.get("converged", 1)) == 1
    feasible = scheduled_count == total_ops and not hard and converged
    extra = {
        "notary_hard_violation_count": len(hard),
        "notary_hard_violation_kinds": sorted({v.kind for v in hard}),
        "temporal_stabilization_converged": converged,
    }
    return (SolverStatus.FEASIBLE if feasible else SolverStatus.ERROR), extra
