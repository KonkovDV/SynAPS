"""One problem as arrays for the native dispatch kernel.

The loops of ``greedy_dispatch`` and ``incremental_repair`` stay the reference.
The kernel puts the same operations at the same minutes and is used whenever the
extension is there and can hold the problem.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import numpy as np

from synaps.accelerators import native_dispatch_shop
from synaps.model import Assignment
from synaps.solvers._dispatch_support import gap_scan_for
from synaps.solvers._time_windows import (
    horizon_end_offset_minutes,
    operation_earliest_offset_minutes,
    operation_latest_finish_offset_minutes,
)
from synaps.timegrain import (
    duration_minutes_for,
    min_duration_minutes_for,
    physical_processing_minutes_for,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from datetime import datetime
    from uuid import UUID

    from synaps.model import Operation, ScheduleProblem
    from synaps.solvers._dispatch_support import DispatchContext

DONE, NOTHING_READY, NO_SLOT, TIMED_OUT = range(4)

#: Setup tables are dense; beyond this many cells the Python loops take over.
_MAX_TABLE_CELLS = 50_000_000
#: A minute no plan reaches: the shift of a calendar that never opens.
_NEVER = 10**10

_Spans = tuple[list[int], list[int], list[int]]


@dataclass(frozen=True)
class NativeShop:
    """The kernel's copy of a problem and the way back to its objects."""

    kernel: Any
    context: DispatchContext
    operations: Sequence[Operation]
    machine_ids: list[UUID]
    operation_index: dict[UUID, int]
    machine_index: dict[UUID, int]

    def knows(self, rows: Iterable[Assignment]) -> bool:
        """True when every row is about an operation and a machine of the problem."""
        return all(
            row.operation_id in self.operation_index and row.work_center_id in self.machine_index
            for row in rows
        )

    def assignments(self, placed: Any) -> list[Assignment]:
        """Rows of a kernel answer, setups stamped for their real neighbours."""
        _status, operations, machines, starts, ends, setups = placed
        requirements = self.context.requirements_by_op
        origin = self.context.horizon_start
        rows = []
        for op, machine, start, end, setup in zip(
            operations.tolist(),
            machines.tolist(),
            starts.tolist(),
            ends.tolist(),
            setups.tolist(),
            strict=True,
        ):
            operation_id = self.operations[op].id
            rows.append(
                Assignment(
                    operation_id=operation_id,
                    work_center_id=self.machine_ids[machine],
                    start_time=origin + timedelta(microseconds=start),
                    end_time=origin + timedelta(microseconds=end),
                    setup_minutes=setup,
                    aux_resource_ids=[
                        r.aux_resource_id for r in requirements.get(operation_id, [])
                    ],
                )
            )
        return rows

    def repair(
        self,
        fixed: Sequence[Assignment],
        todo: Iterable[Operation],
        closes: Mapping[UUID, datetime],
    ) -> Any:
        """Put ``todo`` back around ``fixed``; the kernel's twin of ``_GreedyRepairLoop``."""
        origin = self.context.horizon_start
        microsecond = timedelta(microseconds=1)
        index = self.operation_index
        return self.kernel.repair(
            (
                [index[row.operation_id] for row in fixed],
                [self.machine_index[row.work_center_id] for row in fixed],
                [(row.start_time - origin) // microsecond for row in fixed],
                [(row.end_time - origin) // microsecond for row in fixed],
            ),
            [index[operation.id] for operation in todo],
            [
                (index[operation_id], (moment - origin) // microsecond)
                for operation_id, moment in closes.items()
            ],
        )


def build_native_shop(problem: ScheduleProblem, context: DispatchContext) -> NativeShop | None:
    """The kernel loaded with ``problem``; ``None`` when Python has to do the work."""
    if native_dispatch_shop is None:
        return None
    machine_index = {machine.id: k for k, machine in enumerate(problem.work_centers)}
    states: dict[UUID, int] = {}
    for operation in problem.operations:
        states.setdefault(operation.state_id, len(states))
    tables = _setup_tables(context, machine_index, states)
    if tables is None:
        return None
    setup, material, table_of = tables
    operation_index = {operation.id: k for k, operation in enumerate(problem.operations)}
    resources = {resource.id: k for k, resource in enumerate(problem.auxiliary_resources)}
    kernel = native_dispatch_shop(
        operations=_operation_columns(problem, context, states, operation_index),
        ranking=_ranking_columns(problem, context),
        choices=_choice_columns(problem, machine_index),
        holds=_hold_columns(problem, context, resources),
        relations=_relation_columns(problem, operation_index),
        tables=(len(states), setup, material),
        machines=(table_of, _ranks(machine_index)),
        pools=[resource.pool_size for resource in problem.auxiliary_resources],
        shifts=[
            _spans(context.machine_shifts, machine_index),
            _spans(context.resource_shifts, resources),
        ],
    )
    return NativeShop(
        kernel=kernel,
        context=context,
        operations=problem.operations,
        machine_ids=list(machine_index),
        operation_index=operation_index,
        machine_index=machine_index,
    )


def _setup_tables(
    context: DispatchContext, machine_index: dict[UUID, int], states: dict[UUID, int]
) -> tuple[Any, Any, list[int]] | None:
    """Dense setups and losses, one table for machines that share all of them."""
    size = len(states)
    cells: dict[UUID, list[tuple[int, int, float]]] = {}
    for (machine_id, before, after), minutes in context.setup_minutes.items():
        row, column = states.get(before), states.get(after)
        if row is not None and column is not None:
            loss = context.material_loss[machine_id, before, after]
            cells.setdefault(machine_id, []).append((row * size + column, minutes, loss))
    table_by_cells: dict[tuple[tuple[int, int, float], ...], int] = {}
    table_of = [
        table_by_cells.setdefault(tuple(sorted(cells.get(machine_id, ()))), len(table_by_cells))
        for machine_id in machine_index
    ]
    if len(table_by_cells) * size * size > _MAX_TABLE_CELLS:
        return None
    setup = np.zeros((len(table_by_cells), size * size), dtype=np.int64)
    material = np.zeros((len(table_by_cells), size * size), dtype=np.float64)
    for entries, table in table_by_cells.items():
        if entries:
            columns = list(zip(*entries, strict=True))
            setup[table, list(columns[0])] = columns[1]
            material[table, list(columns[0])] = columns[2]
    return setup.ravel(), material.ravel(), table_of


def _operation_columns(
    problem: ScheduleProblem,
    context: DispatchContext,
    states: dict[UUID, int],
    operation_index: dict[UUID, int],
) -> tuple[list[Any], ...]:
    origin = context.horizon_start
    horizon = horizon_end_offset_minutes(problem)
    n_ops = len(problem.operations)
    earliest, latest, append_only = [], [], []
    for operation in problem.operations:
        order = context.orders_by_id[operation.order_id]
        earliest.append(int(operation_earliest_offset_minutes(operation, order, origin)))
        finish = operation_latest_finish_offset_minutes(operation, origin)
        latest.append(int(horizon if finish is None else min(horizon, finish)))
        append_only.append(gap_scan_for(n_ops, operation) == "append")
    targets = {edge.dst_op_id for edge in problem.precedence_edges}
    return (
        [states[operation.state_id] for operation in problem.operations],
        [
            -1 if o.predecessor_op_id is None else operation_index.get(o.predecessor_op_id, -2)
            for o in problem.operations
        ],
        earliest,
        latest,
        [
            _shortest(operation, problem, context) if operation.id in targets else 0
            for operation in problem.operations
        ],
        append_only,
    )


def _shortest(operation: Operation, problem: ScheduleProblem, context: DispatchContext) -> int:
    machines = operation.eligible_wc_ids or [machine.id for machine in problem.work_centers]
    return min(min_duration_minutes_for(operation, context.wc_by_id[m]) for m in machines)


def _ranking_columns(problem: ScheduleProblem, context: DispatchContext) -> tuple[list[Any], ...]:
    origin = context.horizon_start
    due = {order.id: (order.due_date - origin).total_seconds() / 60.0 for order in problem.orders}
    orders = [context.orders_by_id[operation.order_id] for operation in problem.operations]
    return (
        [order.priority / 500.0 for order in orders],
        [due[order.id] for order in orders],
        [operation.base_duration_min for operation in problem.operations],
        [order.priority for order in orders],
        [operation.seq_in_order for operation in problem.operations],
        _ranks([operation.id for operation in problem.operations]),
    )


def _choice_columns(
    problem: ScheduleProblem, machine_index: dict[UUID, int]
) -> tuple[list[int], list[int], list[int], list[float]]:
    machines = {machine.id: machine for machine in problem.work_centers}
    everywhere = list(machines)
    offsets, chosen, minutes, physical = [0], [], [], []
    for operation in problem.operations:
        for machine_id in operation.eligible_wc_ids or everywhere:
            machine = machines[machine_id]
            chosen.append(machine_index[machine_id])
            minutes.append(duration_minutes_for(operation, machine))
            physical.append(physical_processing_minutes_for(operation, machine))
        offsets.append(len(chosen))
    return offsets, chosen, minutes, physical


def _hold_columns(
    problem: ScheduleProblem, context: DispatchContext, resources: dict[UUID, int]
) -> _Spans:
    offsets, held, units = [0], [], []
    for operation in problem.operations:
        for requirement in context.requirements_by_op.get(operation.id, []):
            held.append(resources[requirement.aux_resource_id])
            units.append(requirement.quantity_needed)
        offsets.append(len(held))
    return offsets, held, units


def _relation_columns(
    problem: ScheduleProblem, operation_index: dict[UUID, int]
) -> tuple[list[Any], ...]:
    incoming: list[list[Any]] = [[] for _ in problem.operations]
    for edge in problem.precedence_edges:
        incoming[operation_index[edge.dst_op_id]].append(edge)
    offsets = [0]
    for edges in incoming:
        offsets.append(offsets[-1] + len(edges))
    flat = [edge for edges in incoming for edge in edges]
    return (
        offsets,
        [operation_index[edge.src_op_id] for edge in flat],
        [edge.min_lag for edge in flat],
        [edge.src_anchor == "end" for edge in flat],
        [edge.dst_anchor == "end" for edge in flat],
    )


def _spans(shifts: Mapping[UUID, list[tuple[int, int]]], owners: Mapping[UUID, int]) -> _Spans:
    """Open spans per owner; none at all is 24/7, so "never open" becomes a far one."""
    offsets, opens, closes = [0], [], []
    for owner_id in owners:
        spans = shifts.get(owner_id)
        if spans is not None:
            for open_minute, close_minute in spans or [(_NEVER, _NEVER)]:
                opens.append(open_minute)
                closes.append(close_minute)
        offsets.append(len(opens))
    return offsets, opens, closes


def _ranks(ids: Iterable[UUID]) -> list[int]:
    """Position of every id among the ids sorted as text, the order of all tie-breaks."""
    texts = [str(item) for item in ids]
    ranks = [0] * len(texts)
    for rank, position in enumerate(sorted(range(len(texts)), key=texts.__getitem__)):
        ranks[position] = rank
    return ranks
