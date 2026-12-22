"""Shared constructive scheduling helpers for greedy and repair solvers."""

from __future__ import annotations

import bisect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from synaps.accelerators import resource_capacity_window_is_feasible
from synaps.calendar import earliest_open_occupancy, open_shift_spans
from synaps.solvers._time_windows import operation_latest_finish_offset_minutes
from synaps.timegrain import duration_minutes_for

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime
    from uuid import UUID

    from synaps.model import (
        Assignment,
        AuxiliaryResource,
        Operation,
        OperationAuxRequirement,
        Order,
        ScheduleProblem,
        WorkCenter,
    )


@dataclass(frozen=True)
class DispatchContext:
    horizon_start: datetime
    ops_by_id: dict[UUID, Operation]
    wc_by_id: dict[UUID, WorkCenter]
    setup_minutes: dict[tuple[UUID, UUID, UUID], int]
    material_loss: dict[tuple[UUID, UUID, UUID], float]
    requirements_by_op: dict[UUID, list[OperationAuxRequirement]]
    resources_by_id: dict[UUID, AuxiliaryResource]
    #: Orders by id: an operation starts no earlier than the release of its order.
    orders_by_id: dict[UUID, Order] = field(default_factory=dict)
    #: Open spans of the machines and resources that publish a calendar.
    #: A missing id is open 24/7, an empty list is never open.
    machine_shifts: dict[UUID, list[tuple[int, int]]] = field(default_factory=dict)
    resource_shifts: dict[UUID, list[tuple[int, int]]] = field(default_factory=dict)


class MachineIndex:
    """Incremental per-machine sorted assignment index with lazy caching.

    Avoids O(A) filter+sort on every ``find_earliest_feasible_slot`` call
    by keeping per-machine buckets sorted. Derived data (setup-window starts,
    resource-capacity windows) is computed on first use; after that ``add()``
    updates the two entries an insertion can change: the new operation and the
    one behind it, whose setup now starts from another state.
    """

    __slots__ = (
        "_all",
        "_by_machine",
        "_context",
        "_resource_windows_cache",
        "_setup_window_starts",
    )

    def __init__(self, context: DispatchContext) -> None:
        self._context = context
        self._by_machine: dict[Any, list[Assignment]] = {}
        self._all: list[Assignment] = []
        self._setup_window_starts: dict[Any, float] | None = None
        self._resource_windows_cache: dict[
            frozenset[Any],
            dict[Any, ResourceWindowSeries],
        ] = {}

    # -- mutators ---------------------------------------------------------

    def add(self, assignment: Assignment) -> None:
        bucket = self._by_machine.setdefault(assignment.work_center_id, [])
        position = bisect.bisect_right(bucket, assignment.start_time, key=lambda a: a.start_time)
        bucket.insert(position, assignment)
        self._all.append(assignment)
        if self._setup_window_starts is None:
            return
        previous = bucket[position - 1] if position else None
        self._setup_window_starts[assignment.operation_id] = self._setup_window_start(
            previous, assignment
        )
        if position + 1 < len(bucket):
            self._reset_setup_window(assignment, bucket[position + 1])
        if self._context.requirements_by_op.get(assignment.operation_id):
            self._append_assignment_resource_windows(assignment)

    def remove(self, assignment: Assignment) -> None:
        """Take ``assignment`` out again; the operation behind it is set up anew."""
        bucket = self._by_machine[assignment.work_center_id]
        position = position_of(assignment, bucket)
        del bucket[position]
        del self._all[position_of(assignment, self._all)]
        if self._setup_window_starts is None:
            return
        begin = self._setup_window_starts.pop(assignment.operation_id)
        end = _offset_minutes(self._context, assignment, end=True)
        for requirement in self._context.requirements_by_op.get(assignment.operation_id, []):
            window = (begin, end, int(requirement.quantity_needed))
            for series_by_resource in self._resource_windows_cache.values():
                series = series_by_resource.get(requirement.aux_resource_id)
                if series is not None:
                    series.drop(window)
        if position < len(bucket):
            self._reset_setup_window(bucket[position - 1] if position else None, bucket[position])

    def extend(self, assignments: list[Assignment]) -> None:
        """Bulk-load assignments with one sort per machine (residual cover)."""

        if not assignments:
            return
        for assignment in assignments:
            self._by_machine.setdefault(assignment.work_center_id, []).append(assignment)
            self._all.append(assignment)
        for bucket in self._by_machine.values():
            bucket.sort(key=lambda item: item.start_time)
        self._setup_window_starts = None
        self._resource_windows_cache.clear()

    # -- queries ----------------------------------------------------------

    def get_machine_assignments(self, work_center_id: Any) -> list[Assignment]:
        return self._by_machine.get(work_center_id, [])

    def tail(self, work_center_id: Any) -> tuple[float, UUID | None]:
        """End of the last operation on a machine and the state it left."""
        bucket = self._by_machine.get(work_center_id)
        if not bucket:
            return 0.0, None
        last = bucket[-1]
        state: UUID | None = _assignment_state_id(self._context, last)
        return _offset_minutes(self._context, last, end=True), state

    @property
    def all_assignments(self) -> list[Assignment]:
        return self._all

    def get_setup_window_starts(self) -> dict[Any, float]:
        if self._setup_window_starts is None:
            self._setup_window_starts = self._compute_setup_window_starts()
        return self._setup_window_starts

    def get_resource_windows(
        self,
        required_resource_ids: set[Any],
    ) -> dict[Any, ResourceWindowSeries]:
        if not required_resource_ids:
            return {}
        key = frozenset(required_resource_ids)
        if key not in self._resource_windows_cache:
            self._resource_windows_cache[key] = _resource_windows_by_resource(
                self._context,
                self._all,
                self.get_setup_window_starts(),
                required_resource_ids,
            )
        return self._resource_windows_cache[key]

    # -- internal ---------------------------------------------------------

    def _setup_window_start(self, previous: Assignment | None, current: Assignment) -> float:
        """Offset at which the setup of ``current`` after ``previous`` begins."""
        return _offset_minutes(self._context, current, end=False) - _setup_between(
            self._context, previous, current
        )

    def _compute_setup_window_starts(self) -> dict[Any, float]:
        result: dict[Any, float] = {}
        for machine_assignments in self._by_machine.values():
            previous: Assignment | None = None
            for assignment in machine_assignments:
                result[assignment.operation_id] = self._setup_window_start(previous, assignment)
                previous = assignment
        return result

    def _reset_setup_window(self, previous: Assignment | None, following: Assignment) -> None:
        """``following`` has a new predecessor: move the start of its occupancy."""
        starts = self.get_setup_window_starts()
        before = starts[following.operation_id]
        after = self._setup_window_start(previous, following)
        if after == before:
            return
        starts[following.operation_id] = after
        end_offset = _offset_minutes(self._context, following, end=True)
        for requirement in self._context.requirements_by_op.get(following.operation_id, []):
            window = (before, end_offset, int(requirement.quantity_needed))
            for series_by_resource in self._resource_windows_cache.values():
                series = series_by_resource.get(requirement.aux_resource_id)
                if series is not None and window in series.windows:
                    index = series.windows.index(window)
                    series.windows[index] = (after, end_offset, window[2])
                    series.start_offsets[index] = after

    def _append_assignment_resource_windows(self, assignment: Assignment) -> None:
        """Keep cached aux occupancy current without rebuilding 20k frozen rows."""

        if not self._resource_windows_cache:
            return
        start_offset = self.get_setup_window_starts()[assignment.operation_id]
        end_offset = _offset_minutes(self._context, assignment, end=True)
        for requirement in self._context.requirements_by_op.get(assignment.operation_id, []):
            window = (start_offset, end_offset, int(requirement.quantity_needed))
            for series_by_resource in self._resource_windows_cache.values():
                series = series_by_resource.get(requirement.aux_resource_id)
                if series is None:
                    continue
                series.windows.append(window)
                series.start_offsets.append(start_offset)
                series.end_offsets.append(end_offset)
                series.quantities.append(window[2])
                bisect.insort(series.ends_sorted, end_offset)


def position_of(assignment: Assignment, rows: Sequence[Assignment]) -> int:
    """Index of this very object; comparing models field by field is slow."""
    return next(index for index, row in enumerate(rows) if row is assignment)


@dataclass(frozen=True)
class SlotCandidate:
    start_offset: float
    end_offset: float
    setup_minutes: int
    material_loss: float
    aux_resource_ids: list[UUID]


@dataclass(frozen=True)
class ResourceWindowSeries:
    windows: list[tuple[float, float, int]]
    start_offsets: list[float]
    end_offsets: list[float]
    quantities: list[int]
    ends_sorted: list[float]

    def drop(self, window: tuple[float, float, int]) -> None:
        index = self.windows.index(window)
        for column in (self.windows, self.start_offsets, self.end_offsets, self.quantities):
            del column[index]
        del self.ends_sorted[bisect.bisect_left(self.ends_sorted, window[1])]


#: Occupancy of the given resources by the assignments placed so far.
_WindowsOf = Callable[[set[Any]], dict[Any, ResourceWindowSeries]]


def recompute_assignment_setups(
    assignments: list[Assignment],
    context: DispatchContext,
) -> float:
    """Recompute each Assignment.setup_minutes based on actual machine sequence.

    After constructive insertion or gap-filling, the *following* operation's
    setup_minutes may still reflect the old predecessor.  This post-hoc pass
    rebuilds setup costs from scratch, matching the CP-SAT solver's
    ``_extract_solution_and_objective`` logic.

    Returns the recomputed aggregate total_setup (sum of all setup_minutes).
    """
    by_machine: dict[Any, list[Assignment]] = {}
    for assignment in assignments:
        by_machine.setdefault(assignment.work_center_id, []).append(assignment)

    total_setup = 0.0
    for machine_assignments in by_machine.values():
        machine_assignments.sort(key=lambda a: a.start_time)
        previous: Assignment | None = None
        for assignment in machine_assignments:
            assignment.setup_minutes = _setup_between(context, previous, assignment)
            total_setup += assignment.setup_minutes
            previous = assignment

    return total_setup


def with_actual_setups(
    assignments: list[Assignment], context: DispatchContext
) -> tuple[list[Assignment], float]:
    """The plan with every changeover stamped for its real neighbour, and their sum.

    A row whose stamp changes is replaced by a copy: it may belong to the plan
    of the caller, who still needs it when the repair is turned down.
    """
    rows = list(assignments)
    by_machine: dict[Any, list[int]] = {}
    for index, assignment in enumerate(rows):
        by_machine.setdefault(assignment.work_center_id, []).append(index)
    total_setup = 0.0
    for indices in by_machine.values():
        indices.sort(key=lambda index: rows[index].start_time)
        previous: Assignment | None = None
        for index in indices:
            current = rows[index]
            setup = _setup_between(context, previous, current)
            total_setup += setup
            if setup != current.setup_minutes:
                rows[index] = current.model_copy(update={"setup_minutes": setup})
            previous = current
    return rows, total_setup


def has_aux_capacity_violation(
    context: DispatchContext,
    assignments: list[Assignment],
) -> bool:
    """True when any auxiliary pool is over-capacity on ``assignments``.

    Sweep-line over setup+processing windows already in the assignment set
    (no double-counting). Empty aux requirements are vacuously clean.
    """
    if not context.requirements_by_op or not assignments:
        return False

    setup_window_starts = _assignment_setup_window_starts(context, assignments)
    events_by_resource: dict[Any, list[tuple[float, int]]] = {}
    for assignment in assignments:
        for requirement in context.requirements_by_op.get(assignment.operation_id, []):
            start_offset = setup_window_starts.get(
                assignment.operation_id,
                _offset_minutes(context, assignment, end=False),
            )
            end_offset = _offset_minutes(context, assignment, end=True)
            events_by_resource.setdefault(requirement.aux_resource_id, []).append(
                (start_offset, requirement.quantity_needed)
            )
            events_by_resource.setdefault(requirement.aux_resource_id, []).append(
                (end_offset, -requirement.quantity_needed)
            )

    for resource_id, events in events_by_resource.items():
        resource = context.resources_by_id.get(resource_id)
        if resource is None:
            continue
        in_use = 0
        ordered = sorted(events, key=lambda item: (item[0], 0 if item[1] < 0 else 1))
        for _timestamp, delta in ordered:
            in_use += delta
            if in_use > resource.pool_size:
                return True
    return False


def build_dispatch_context(problem: ScheduleProblem) -> DispatchContext:
    requirements_by_op: dict[Any, list[Any]] = {}
    for requirement in problem.aux_requirements:
        requirements_by_op.setdefault(requirement.operation_id, []).append(requirement)

    return DispatchContext(
        horizon_start=problem.planning_horizon_start,
        ops_by_id={operation.id: operation for operation in problem.operations},
        wc_by_id={work_center.id: work_center for work_center in problem.work_centers},
        setup_minutes={
            (entry.work_center_id, entry.from_state_id, entry.to_state_id): entry.setup_minutes
            for entry in problem.setup_matrix
        },
        material_loss={
            (entry.work_center_id, entry.from_state_id, entry.to_state_id): entry.material_loss
            for entry in problem.setup_matrix
        },
        requirements_by_op=requirements_by_op,
        resources_by_id={resource.id: resource for resource in problem.auxiliary_resources},
        orders_by_id={order.id: order for order in problem.orders},
        machine_shifts=_published_shifts(problem.work_centers, problem.planning_horizon_start),
        resource_shifts=_published_shifts(
            problem.auxiliary_resources, problem.planning_horizon_start
        ),
    )


def _published_shifts(
    owners: Sequence[WorkCenter] | Sequence[AuxiliaryResource], horizon_start: datetime
) -> dict[UUID, list[tuple[int, int]]]:
    """Open spans of every machine or resource that has a calendar."""
    shifts: dict[UUID, list[tuple[int, int]]] = {}
    for owner in owners:
        spans = open_shift_spans(owner.calendar, horizon_start)
        if spans is not None:
            shifts[owner.id] = spans
    return shifts


def _offset_minutes(context: DispatchContext, assignment: Assignment, *, end: bool) -> float:
    anchor = assignment.end_time if end else assignment.start_time
    return float((anchor - context.horizon_start).total_seconds() / 60.0)


def _assignment_state_id(
    context: DispatchContext,
    assignment: Assignment | None,
) -> Any | None:
    if assignment is None:
        return None
    operation = context.ops_by_id.get(assignment.operation_id)
    return operation.state_id if operation is not None else None


def _setup_between(
    context: DispatchContext, previous: Assignment | None, current: Assignment
) -> int:
    """Changeover minutes between two neighbours of one machine sequence."""
    minutes, _material = changeover(
        context,
        current.work_center_id,
        _assignment_state_id(context, previous),
        _assignment_state_id(context, current),
    )
    return minutes


def changeover(
    context: DispatchContext, work_center_id: Any, from_state: Any | None, to_state: Any | None
) -> tuple[int, float]:
    """Minutes and material loss of a changeover; nothing without a neighbour."""
    if from_state is None or to_state is None:
        return 0, 0.0
    key = (work_center_id, from_state, to_state)
    return context.setup_minutes.get(key, 0), context.material_loss.get(key, 0.0)


def _assignment_setup_window_starts(
    context: DispatchContext,
    scheduled_assignments: list[Assignment],
) -> dict[Any, float]:
    setup_window_starts: dict[Any, float] = {}
    by_machine: dict[Any, list[Assignment]] = {}
    for assignment in scheduled_assignments:
        by_machine.setdefault(assignment.work_center_id, []).append(assignment)

    for machine_assignments in by_machine.values():
        machine_assignments.sort(key=lambda assignment: assignment.start_time)
        previous: Assignment | None = None
        for assignment in machine_assignments:
            setup_window_starts[assignment.operation_id] = _offset_minutes(
                context, assignment, end=False
            ) - _setup_between(context, previous, assignment)
            previous = assignment

    return setup_window_starts


def _resource_is_feasible(
    context: DispatchContext,
    resource_windows_by_resource: dict[UUID, ResourceWindowSeries],
    operation_id: UUID,
    start_offset: float,
    end_offset: float,
    setup_minutes: int,
) -> bool:
    requirements = context.requirements_by_op.get(operation_id, [])
    candidate_window_start = start_offset - setup_minutes

    for requirement in requirements:
        resource = context.resources_by_id.get(requirement.aux_resource_id)
        if resource is None:
            continue
        resource_windows = resource_windows_by_resource.get(requirement.aux_resource_id)
        if resource_windows is None:
            continue
        if not resource_capacity_window_is_feasible(
            window_starts=resource_windows.start_offsets,
            window_ends=resource_windows.end_offsets,
            window_quantities=resource_windows.quantities,
            candidate_start=candidate_window_start,
            candidate_end=end_offset,
            requested_quantity=requirement.quantity_needed,
            pool_size=resource.pool_size,
        ):
            return False

    return True


def _resource_windows_by_resource(
    context: DispatchContext,
    scheduled_assignments: list[Assignment],
    setup_window_starts: dict[Any, float],
    required_resource_ids: set[UUID],
) -> dict[UUID, ResourceWindowSeries]:
    resource_windows: dict[UUID, list[tuple[float, float, int]]] = {
        resource_id: [] for resource_id in required_resource_ids
    }

    for assignment in scheduled_assignments:
        assignment_requirements = context.requirements_by_op.get(assignment.operation_id, [])
        if not assignment_requirements:
            continue

        start_offset = setup_window_starts.get(
            assignment.operation_id,
            _offset_minutes(context, assignment, end=False),
        )
        end_offset = _offset_minutes(context, assignment, end=True)
        for requirement in assignment_requirements:
            if requirement.aux_resource_id not in required_resource_ids:
                continue
            resource_windows.setdefault(requirement.aux_resource_id, []).append(
                (start_offset, end_offset, requirement.quantity_needed)
            )

    return {
        resource_id: _window_series(windows) for resource_id, windows in resource_windows.items()
    }


def _window_series(windows: list[tuple[float, float, int]]) -> ResourceWindowSeries:
    return ResourceWindowSeries(
        windows=windows,
        start_offsets=[window[0] for window in windows],
        end_offsets=[window[1] for window in windows],
        quantities=[window[2] for window in windows],
        ends_sorted=sorted(window[1] for window in windows),
    )


def _candidate_starts(
    context: DispatchContext,
    scheduled_assignments: list[Assignment],
    operation_id: UUID,
    gap_start: float,
    latest_start: float,
    setup_minutes: int,
    resource_windows_by_resource: dict[UUID, ResourceWindowSeries] | None = None,
) -> list[float]:
    starts = {gap_start}
    required_resource_ids = {
        requirement.aux_resource_id
        for requirement in context.requirements_by_op.get(operation_id, [])
    }
    if not required_resource_ids:
        return [gap_start]

    if resource_windows_by_resource is not None:
        lo_end = gap_start - setup_minutes
        hi_end = latest_start - setup_minutes
        for resource_windows in resource_windows_by_resource.values():
            ends = resource_windows.ends_sorted
            left = bisect.bisect_left(ends, lo_end)
            right = bisect.bisect_right(ends, hi_end)
            for other_end in ends[left:right]:
                starts.add(other_end + setup_minutes)
        return sorted(starts)

    for assignment in scheduled_assignments:
        for requirement in context.requirements_by_op.get(assignment.operation_id, []):
            if requirement.aux_resource_id not in required_resource_ids:
                continue
            release_offset = _offset_minutes(context, assignment, end=True) + setup_minutes
            if gap_start <= release_offset <= latest_start:
                starts.add(release_offset)
            break

    return sorted(starts)


APPEND_GAP_SCAN_MIN_OPS = 2000


def operation_has_hard_windows(operation: Any) -> bool:
    """True when the op publishes a hard ``earliest_start`` or ``latest_finish``."""

    return (
        getattr(operation, "earliest_start", None) is not None
        or getattr(operation, "latest_finish", None) is not None
    )


def operations_have_hard_windows(operations: Any) -> bool:
    return any(operation_has_hard_windows(operation) for operation in operations)


def gap_scan_for(n_ops: int, operation: Any | None = None) -> str:
    """Append on large unconstrained timelines; window-clipped scan when ops have hard windows.

    Does not change ``global_greedy_cover_min_ops``. Night leftover fill cannot
    append after the last daytime job: that slot sits outside the 8 h window.
    """

    if operation is not None and operation_has_hard_windows(operation):
        return "window" if n_ops >= APPEND_GAP_SCAN_MIN_OPS else "all"
    return "append" if n_ops >= APPEND_GAP_SCAN_MIN_OPS else "all"


def find_earliest_feasible_slot(
    context: DispatchContext,
    scheduled_assignments: list[Assignment],
    operation: Operation,
    work_center_id: UUID,
    earliest_start: float,
    machine_index: MachineIndex | None = None,
    *,
    gap_scan: str = "all",
    latest_end: float | None = None,
) -> SlotCandidate | None:
    """Earliest legal placement of ``operation`` on one machine, or ``None``.

    Legal means what the notary checks: the occupancy ``[start - setup, end)``
    follows the previous operation, ends inside the hard window of the
    operation and by ``latest_end`` (the horizon, or the start of a fixed
    successor), sits in one shift of the machine and of every resource held,
    and keeps every pool within its size. The operation behind the gap gets a
    new predecessor, so its own occupancy, now starting at the new setup, is
    checked as well.

    Without ``latest_end`` the slot may lie past the horizon: RHC extends its
    own and counts what it clips.
    """
    work_center: Any = context.wc_by_id.get(work_center_id)
    if work_center is None:
        from types import SimpleNamespace

        work_center = SimpleNamespace(id=work_center_id, speed_factor=1.0)
    duration = float(duration_minutes_for(operation, work_center))
    aux_resource_ids = [
        requirement.aux_resource_id
        for requirement in context.requirements_by_op.get(operation.id, [])
    ]
    windows_of, machine_assignments = _slot_machine_view(
        context,
        scheduled_assignments,
        work_center_id,
        machine_index,
    )
    resource_windows_by_resource = windows_of(set(aux_resource_ids))
    op_latest = operation_latest_finish_offset_minutes(operation, context.horizon_start)
    deadline = min(
        float("inf") if latest_end is None else latest_end,
        float("inf") if op_latest is None else op_latest,
    )

    def evaluate_gap(
        previous: Assignment | None, following: Assignment | None
    ) -> SlotCandidate | None:
        return _evaluate_slot_gap(
            context=context,
            work_center_id=work_center_id,
            operation=operation,
            duration=duration,
            earliest_start=earliest_start,
            deadline=deadline,
            resource_windows_by_resource=resource_windows_by_resource,
            windows_of=windows_of,
            aux_resource_ids=aux_resource_ids,
            previous=previous,
            following=following,
        )

    if gap_scan == "append":
        if not machine_assignments:
            return evaluate_gap(None, None)
        return evaluate_gap(machine_assignments[-1], None)
    if gap_scan == "window":
        return _scan_gaps_overlapping_window(
            machine_assignments,
            evaluate_gap,
            context,
            float(earliest_start),
            deadline,
        )
    return _scan_all_gaps(machine_assignments, evaluate_gap)


def _slot_machine_view(
    context: DispatchContext,
    scheduled_assignments: list[Assignment],
    work_center_id: UUID,
    machine_index: MachineIndex | None,
) -> tuple[_WindowsOf, list[Assignment]]:
    """Occupancy lookup by resource ids, and the sequence of the machine."""
    if machine_index is not None:
        return (
            machine_index.get_resource_windows,
            machine_index.get_machine_assignments(work_center_id),
        )
    setup_window_starts = _assignment_setup_window_starts(context, scheduled_assignments)

    def windows_of(resource_ids: set[Any]) -> dict[Any, ResourceWindowSeries]:
        return _resource_windows_by_resource(
            context, scheduled_assignments, setup_window_starts, resource_ids
        )

    return windows_of, sorted(
        [
            assignment
            for assignment in scheduled_assignments
            if assignment.work_center_id == work_center_id
        ],
        key=lambda assignment: assignment.start_time,
    )


def _evaluate_slot_gap(
    *,
    context: DispatchContext,
    work_center_id: UUID,
    operation: Operation,
    duration: float,
    earliest_start: float,
    deadline: float,
    resource_windows_by_resource: dict[Any, ResourceWindowSeries],
    windows_of: _WindowsOf,
    aux_resource_ids: list[Any],
    previous: Assignment | None,
    following: Assignment | None,
) -> SlotCandidate | None:
    """Earliest legal start between two neighbours of a machine sequence."""
    previous_end = _offset_minutes(context, previous, end=True) if previous is not None else 0.0
    setup_before, material_loss = changeover(
        context, work_center_id, _assignment_state_id(context, previous), operation.state_id
    )
    setup_after, _material = changeover(
        context, work_center_id, operation.state_id, _assignment_state_id(context, following)
    )
    end_limit = deadline
    if following is not None:
        end_limit = min(deadline, _offset_minutes(context, following, end=False) - setup_after)
    occupied_from = max(previous_end, earliest_start - setup_before)
    if occupied_from + setup_before + duration > end_limit + 1e-9:
        return None

    windows = resource_windows_by_resource
    if following is not None and windows:
        windows = _with_reset_following(
            context, windows, previous=previous, following=following, setup_after=setup_after
        )
    begin = earliest_legal_occupancy(
        context,
        operation.id,
        work_center_id,
        windows,
        occupied_from,
        setup_before + duration,
        end_limit,
    )
    if begin is None:
        return None
    if following is not None and not _following_stays_legal(
        context,
        work_center_id,
        windows_of,
        previous=previous,
        following=following,
        setup_after=setup_after,
    ):
        return None
    return SlotCandidate(
        start_offset=begin + setup_before,
        end_offset=begin + setup_before + duration,
        setup_minutes=setup_before,
        material_loss=material_loss,
        aux_resource_ids=aux_resource_ids,
    )


def earliest_legal_occupancy(
    context: DispatchContext,
    operation_id: UUID,
    work_center_id: UUID,
    windows: dict[Any, ResourceWindowSeries],
    occupied_from: float,
    occupied_minutes: float,
    end_limit: float,
) -> float | None:
    """Earliest begin of an occupancy that the shifts and the pools allow.

    The occupancy is setup and processing together, ``windows`` is what others
    hold of the resources the operation needs. Let the least legal begin be
    later than ``occupied_from``. Beginning a little earlier then breaks a rule
    at the left end, and only two can break there: a shift had not opened yet,
    or a unit had not been returned yet. So the search steps from one shift
    opening or unit return to the next one and cannot jump over a legal begin.
    """
    calendars = _held_calendars(context, work_center_id, operation_id)
    while True:
        begin = earliest_open_occupancy(occupied_from, occupied_minutes, calendars)
        if begin is None or begin + occupied_minutes > end_limit + 1e-9:
            return None
        end = begin + occupied_minutes
        if _resource_is_feasible(context, windows, operation_id, begin, end, 0):
            return begin
        returned = _next_return(windows, begin)
        if returned is None:
            return None
        occupied_from = returned


def _held_calendars(
    context: DispatchContext, work_center_id: UUID, operation_id: UUID
) -> list[list[tuple[int, int]]]:
    """Open spans of the machine and of every resource the operation holds."""
    calendars = []
    if work_center_id in context.machine_shifts:
        calendars.append(context.machine_shifts[work_center_id])
    if context.resource_shifts:
        calendars.extend(
            context.resource_shifts[requirement.aux_resource_id]
            for requirement in context.requirements_by_op.get(operation_id, [])
            if requirement.aux_resource_id in context.resource_shifts
        )
    return calendars


def _next_return(windows: dict[Any, ResourceWindowSeries], after: float) -> float | None:
    """First moment after ``after`` at which a unit of a held resource comes back."""
    returns = []
    for series in windows.values():
        index = bisect.bisect_right(series.ends_sorted, after + 1e-9)
        if index < len(series.ends_sorted):
            returns.append(series.ends_sorted[index])
    return min(returns, default=None)


def _with_reset_following(
    context: DispatchContext,
    windows: dict[Any, ResourceWindowSeries],
    *,
    previous: Assignment | None,
    following: Assignment,
    setup_after: int,
) -> dict[Any, ResourceWindowSeries]:
    """The occupancy of others once ``following`` is set up from the new operation.

    Only a setup that becomes shorter matters here: the new operation ends
    before the new setup begins, so a longer one never meets it.
    """
    setup_now = _setup_between(context, previous, following)
    requirements = [
        requirement
        for requirement in context.requirements_by_op.get(following.operation_id, [])
        if requirement.aux_resource_id in windows
    ]
    if setup_after >= setup_now or not requirements:
        return windows
    start_offset = _offset_minutes(context, following, end=False)
    end_offset = _offset_minutes(context, following, end=True)
    changed = dict(windows)
    for requirement in requirements:
        quantity = int(requirement.quantity_needed)
        rows = list(changed[requirement.aux_resource_id].windows)
        stale = (start_offset - setup_now, end_offset, quantity)
        if stale in rows:
            rows[rows.index(stale)] = (start_offset - setup_after, end_offset, quantity)
            changed[requirement.aux_resource_id] = _window_series(rows)
    return changed


def _following_stays_legal(
    context: DispatchContext,
    work_center_id: UUID,
    windows_of: _WindowsOf,
    *,
    previous: Assignment | None,
    following: Assignment,
    setup_after: int,
) -> bool:
    """A longer setup of the next operation must fit its shifts and pools too."""
    setup_now = _setup_between(context, previous, following)
    if setup_after <= setup_now:
        return True
    start_offset = _offset_minutes(context, following, end=False)
    occupied_from = start_offset - setup_after
    occupied_minutes = _offset_minutes(context, following, end=True) - occupied_from
    calendars = _held_calendars(context, work_center_id, following.operation_id)
    if earliest_open_occupancy(occupied_from, occupied_minutes, calendars) != occupied_from:
        return False
    requirements = context.requirements_by_op.get(following.operation_id, [])
    if not requirements:
        return True
    # Only the minutes the setup gains are new; the rest was legal already.
    return _resource_is_feasible(
        context,
        windows_of({requirement.aux_resource_id for requirement in requirements}),
        following.operation_id,
        occupied_from,
        start_offset - setup_now,
        0,
    )


def machine_sequence_is_legal_without(
    context: DispatchContext, machine_index: MachineIndex, assignment: Assignment
) -> bool:
    """May ``assignment`` go while the operation behind it stays where it is?

    That operation is then set up from an earlier state, and the longer setup
    has to fit behind the previous operation, into the shifts and the pools.
    """
    sequence = machine_index.get_machine_assignments(assignment.work_center_id)
    position = position_of(assignment, sequence)
    if position + 1 == len(sequence):
        return True
    previous = sequence[position - 1] if position else None
    following = sequence[position + 1]
    setup_after = _setup_between(context, previous, following)
    if not _changeover_fits(context, previous, following, setup_after):
        return False
    return _following_stays_legal(
        context,
        assignment.work_center_id,
        machine_index.get_resource_windows,
        previous=assignment,
        following=following,
        setup_after=setup_after,
    )


def stranded_operations(
    context: DispatchContext, sequence: list[Assignment], freed: Collection[UUID]
) -> set[UUID]:
    """What cannot stay on a machine once ``freed`` has left its sequence.

    The next operation is then set up from an earlier state. A longer
    changeover may not fit behind the previous operation or into the shift.
    Whether the pools allow it depends on every machine, so an operation that
    would hold units for longer counts as stranded without a closer look.
    """
    stranded: set[UUID] = set()
    last_kept: Assignment | None = None
    neighbour: Assignment | None = None
    for current in sequence:
        operation_id = current.operation_id
        keeps = operation_id not in freed
        if keeps and neighbour is not last_kept:
            setup_after = _setup_between(context, last_kept, current)
            keeps = setup_after <= _setup_between(context, neighbour, current) or (
                not context.requirements_by_op.get(operation_id)
                and _changeover_fits(context, last_kept, current, setup_after)
            )
            if not keeps:
                stranded.add(operation_id)
        if keeps:
            last_kept = current
        neighbour = current
    return stranded


def _changeover_fits(
    context: DispatchContext, previous: Assignment | None, following: Assignment, setup: int
) -> bool:
    """Room for ``setup`` right before ``following``, behind ``previous`` and in a shift."""
    previous_end = _offset_minutes(context, previous, end=True) if previous is not None else 0.0
    occupied_from = _offset_minutes(context, following, end=False) - setup
    if previous_end > occupied_from + 1e-9:
        return False
    occupied_minutes = _offset_minutes(context, following, end=True) - occupied_from
    calendars = _held_calendars(context, following.work_center_id, following.operation_id)
    return earliest_open_occupancy(occupied_from, occupied_minutes, calendars) == occupied_from


def _scan_all_gaps(
    machine_assignments: list[Assignment],
    evaluate_gap: Callable[[Assignment | None, Assignment | None], SlotCandidate | None],
) -> SlotCandidate | None:
    previous_assignment: Assignment | None = None
    for assignment in machine_assignments:
        candidate = evaluate_gap(previous_assignment, assignment)
        if candidate is not None:
            return candidate
        previous_assignment = assignment
    return evaluate_gap(previous_assignment, None)


def _scan_gaps_overlapping_window(
    machine_assignments: list[Assignment],
    evaluate_gap: Callable[[Assignment | None, Assignment | None], SlotCandidate | None],
    context: DispatchContext,
    window_lo: float,
    window_hi: float,
) -> SlotCandidate | None:
    """Interior gaps that can still meet a hard window; not a full-timeline walk."""

    if not machine_assignments:
        return evaluate_gap(None, None)
    starts = [_offset_minutes(context, assignment, end=False) for assignment in machine_assignments]
    left = bisect.bisect_left(starts, window_lo)
    right = bisect.bisect_right(starts, window_hi)
    lo = max(0, left - 1)
    hi = min(len(machine_assignments), right + 1)
    previous_assignment: Assignment | None = machine_assignments[lo - 1] if lo > 0 else None
    for assignment in machine_assignments[lo:hi]:
        candidate = evaluate_gap(previous_assignment, assignment)
        if candidate is not None:
            return candidate
        previous_assignment = assignment
    return evaluate_gap(previous_assignment, None)
