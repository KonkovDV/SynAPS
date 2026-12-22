"""Random shops of 10 to 60 operations with every kind of rule in the mix.

``_tiny_shop`` is small enough to enumerate all plans. These are for comparing
two implementations: queues in front of machines, gaps, pools that run dry.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from synaps.model import (
    AuxiliaryResource,
    Operation,
    OperationAuxRequirement,
    Order,
    ScheduleProblem,
    SetupEntry,
    ShiftInterval,
    State,
    WorkCenter,
)
from synaps.precedence import PrecedenceEdge, PrecedenceType

if TYPE_CHECKING:
    from collections.abc import Sequence

ORIGIN = datetime(2026, 4, 6, tzinfo=UTC)


class _Dice(random.Random):
    def uid(self) -> UUID:
        return UUID(int=self.getrandbits(128))

    def chance(self, share: float) -> bool:
        return self.random() < share


def _shifts(dice: _Dice, days: int, share: float) -> list[ShiftInterval]:
    """Two shifts a day, or no calendar at all."""
    if not dice.chance(share):
        return []
    length = dice.choice([300, 480, 720])
    first = dice.randint(0, 600)
    opens = [first + half * 720 for half in range(2 * days)]
    return [
        ShiftInterval(
            start=ORIGIN + timedelta(minutes=minute),
            end=ORIGIN + timedelta(minutes=min(minute + length, days * 1440)),
        )
        for minute in opens
        if minute < days * 1440
    ]


def _setup_matrix(
    dice: _Dice, machines: Sequence[WorkCenter], states: Sequence[State]
) -> list[SetupEntry]:
    longest = dice.choice([10, 30, 90])
    return [
        SetupEntry(
            work_center_id=machine.id,
            from_state_id=before.id,
            to_state_id=after.id,
            setup_minutes=dice.randint(0, longest),
            material_loss=round(3 * dice.random(), 2) if dice.chance(0.5) else 0.0,
        )
        for machine in machines
        if dice.chance(0.85)
        for before in states
        for after in states
        if before.id != after.id and dice.chance(0.85)
    ]


def _edges(dice: _Dice, operations: Sequence[Operation]) -> list[PrecedenceEdge]:
    """Relations from an earlier to a later operation of another order."""
    edges: dict[tuple[UUID, UUID], PrecedenceEdge] = {}
    for _ in range(len(operations) // 4):
        i, j = sorted(dice.sample(range(len(operations)), 2))
        source, target = operations[i], operations[j]
        if source.order_id != target.order_id:
            edges[source.id, target.id] = PrecedenceEdge(
                src_op_id=source.id,
                dst_op_id=target.id,
                type=dice.choice(list(PrecedenceType)),
                min_lag=dice.randint(0, 40),
            )
    return list(edges.values())


def random_problem(seed: int, *, with_edges: bool = False) -> ScheduleProblem:
    """A shop drawn from ``seed``; calendars, pools and the rest come and go."""
    dice = _Dice(seed)
    n_orders, n_machines = dice.choice([4, 8, 14]), dice.choice([2, 4, 6])
    days = 6 + n_orders // 3
    minutes = days * 1440
    has_shifts, has_pools = dice.chance(0.4), dice.chance(0.6)
    has_windows, has_overrides = dice.chance(0.4), dice.chance(0.3)
    has_lanes = dice.chance(0.4)
    states = [State(id=dice.uid(), code=f"S{k}") for k in range(dice.randint(2, 6))]
    machines = [
        WorkCenter(
            id=dice.uid(),
            code=f"M{k}",
            capability_group="shop",
            speed_factor=dice.choice([1.0, 1.0, 1.3, 0.8]),
            max_parallel=dice.choice([1, 1, 2]) if has_lanes else 1,
            calendar=_shifts(dice, days, 0.6) if has_shifts else [],
        )
        for k in range(n_machines)
    ]
    resources = [
        AuxiliaryResource(
            id=dice.uid(),
            code=f"R{k}",
            resource_type="tool",
            pool_size=dice.randint(1, 2),
            calendar=_shifts(dice, days, 0.3) if has_shifts else [],
        )
        for k in range(dice.randint(1, 4) if has_pools else 0)
    ]
    orders: list[Order] = []
    operations: list[Operation] = []
    requirements: list[OperationAuxRequirement] = []
    for k in range(n_orders):
        order = Order(
            id=dice.uid(),
            external_ref=f"O{k}",
            due_date=ORIGIN
            + timedelta(minutes=dice.randint(60, minutes), seconds=dice.choice([0, 17])),
            priority=dice.choice([100, 500, 500, 900]),
            release_date=ORIGIN + timedelta(minutes=dice.randint(0, 900))
            if dice.chance(0.3)
            else None,
        )
        orders.append(order)
        before = None
        for position in range(dice.randint(1, 5)):
            offered = dice.sample(machines, dice.randint(1, n_machines))
            has_window = has_windows and dice.chance(0.3)
            operation = Operation(
                id=dice.uid(),
                order_id=order.id,
                seq_in_order=position,
                state_id=dice.choice(states).id,
                base_duration_min=dice.randint(5, 90),
                eligible_wc_ids=[machine.id for machine in offered] if dice.chance(0.8) else [],
                predecessor_op_id=before,
                earliest_start=ORIGIN + timedelta(minutes=dice.randint(0, 1500))
                if has_window
                else None,
                latest_finish=ORIGIN + timedelta(minutes=dice.randint(minutes // 2, minutes))
                if has_window
                else None,
                machine_duration_overrides={
                    machine.id: dice.randint(5, 90) for machine in offered if dice.chance(0.5)
                }
                if has_overrides
                else {},
            )
            operations.append(operation)
            before = operation.id
            requirements.extend(
                OperationAuxRequirement(
                    operation_id=operation.id,
                    aux_resource_id=resource.id,
                    quantity_needed=dice.randint(1, resource.pool_size),
                )
                for resource in resources
                if dice.chance(0.35)
            )
    return ScheduleProblem(
        states=states,
        orders=orders,
        operations=operations,
        work_centers=machines,
        setup_matrix=_setup_matrix(dice, machines, states),
        auxiliary_resources=resources,
        aux_requirements=requirements,
        precedence_edges=_edges(dice, operations) if with_edges else [],
        planning_horizon_start=ORIGIN,
        planning_horizon_end=ORIGIN + timedelta(minutes=minutes),
    )
