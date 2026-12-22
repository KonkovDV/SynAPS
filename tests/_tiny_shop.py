"""Tiny shops with every occupancy rule at once, judged minute by minute.

``tests/_fjsp_oracle.py`` proves optima of setups and lanes but refuses shifts,
pools and windows, so nothing independent of the solvers looked at those rules
together. Here a shop is a handful of integers and a plan is
``{operation: (machine, lane, start)}``. The judge and the search are written the
slow and obvious way and share no code with ``synaps``:

* an operation runs without a break for its duration on one lane of a machine;
* the changeover from the operation before it on that lane sits directly in
  front: the occupancy is ``[start - setup, end)`` and the lane is free for it;
* the whole occupancy lies in one shift of the machine and of every pool the
  operation draws from, and it holds the units for that long;
* it starts at its release or later and ends by its deadline and the horizon;
* its predecessor has ended.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from synaps.model import (
    Assignment,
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

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

H0 = datetime(2026, 3, 2, 6, 0, tzinfo=UTC)
#: Machine, lane and start minute of every operation, by index.
Plan = dict[int, tuple[int, int, int]]
#: Open spans in minutes; empty means around the clock.
Shifts = tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class Job:
    """One operation; ``minutes`` maps the machines it may use to its duration."""

    minutes: Mapping[int, int]
    state: int = 0
    needs: Mapping[int, int] = field(default_factory=dict)
    after: int | None = None
    order: int | None = None
    earliest: int = 0
    latest: int | None = None


@dataclass(frozen=True)
class Shop:
    """``machines`` are (lanes, shifts) and ``pools`` are (units, shifts)."""

    horizon: int
    jobs: tuple[Job, ...]
    machines: tuple[tuple[int, Shifts], ...]
    pools: tuple[tuple[int, Shifts], ...] = ()
    setups: Mapping[tuple[int, int, int], int] = field(default_factory=dict)
    releases: Mapping[int, int] = field(default_factory=dict)

    def order_of(self, index: int) -> int:
        """Jobs of one order are chained by the model, so by default each has its own."""
        order = self.jobs[index].order
        return 100 + index if order is None else order

    def opens(self, index: int) -> int:
        return max(self.jobs[index].earliest, self.releases.get(self.order_of(index), 0))

    def closes(self, index: int) -> int:
        latest = self.jobs[index].latest
        return self.horizon if latest is None else min(self.horizon, latest)


def _in_one_shift(shifts: Shifts, begin: int, end: int) -> bool:
    return not shifts or any(a <= begin and end <= b for a, b in shifts)


def why_illegal(shop: Shop, plan: Plan) -> str:
    """The first rule the plan breaks, or an empty string."""
    end = {i: start + shop.jobs[i].minutes[machine] for i, (machine, _, start) in plan.items()}
    begin = {}
    for i, (machine, lane, start) in plan.items():
        job = shop.jobs[i]
        if lane >= shop.machines[machine][0]:
            return f"job {i} is on a lane that does not exist"
        if start < shop.opens(i) or end[i] > shop.closes(i):
            return f"job {i} is outside its window"
        if job.after is not None and start < end[job.after]:
            return f"job {i} starts before job {job.after} has ended"
        on_lane = [j for j in plan if j != i and plan[j][:2] == (machine, lane)]
        if any(plan[j][2] < end[i] and start < end[j] for j in on_lane):
            return f"job {i} overlaps another one on its lane"
        before = [j for j in on_lane if end[j] <= start]
        begin[i] = start
        if before:
            last = max(before, key=end.__getitem__)
            setup = shop.setups.get((machine, shop.jobs[last].state, job.state), 0)
            begin[i] = start - setup
            if begin[i] < end[last]:
                return f"no room for the changeover from job {last} to job {i}"
        if not _in_one_shift(shop.machines[machine][1], begin[i], end[i]):
            return f"job {i} leaves the shift of machine {machine}"
        for pool in job.needs:
            if not _in_one_shift(shop.pools[pool][1], begin[i], end[i]):
                return f"job {i} leaves the shift of pool {pool}"
    for pool, (units, _) in enumerate(shop.pools):
        for minute in range(shop.horizon):
            held = sum(shop.jobs[i].needs.get(pool, 0) for i in plan if begin[i] <= minute < end[i])
            if held > units:
                return f"pool {pool} is overdrawn at minute {minute}"
    return ""


def _legal_plans(shop: Shop, makespan: int) -> Iterator[Plan]:
    """Every legal plan that ends by ``makespan``, lanes counted once.

    Jobs are laid down in order of their start, so the job before a new one on
    its lane is known, and with it the whole occupancy.
    """
    plan: Plan = {}
    spans: dict[int, tuple[int, int]] = {}
    tail: dict[tuple[int, int], int] = {}

    def occupancy(i: int, machine: int, lane: int, start: int) -> tuple[int, int] | None:
        job = shop.jobs[i]
        end = start + job.minutes[machine]
        begin = start
        last = tail.get((machine, lane))
        if last is not None:
            begin -= shop.setups.get((machine, shop.jobs[last].state, job.state), 0)
            if begin < spans[last][1]:
                return None
        owners = [shop.machines[machine], *(shop.pools[pool] for pool in job.needs)]
        if not all(_in_one_shift(shifts, begin, end) for _, shifts in owners):
            return None
        for pool, units in job.needs.items():
            for minute in range(max(begin, 0), end):
                held = sum(
                    shop.jobs[j].needs.get(pool, 0)
                    for j, (since, until) in spans.items()
                    if since <= minute < until
                )
                if held + units > shop.pools[pool][0]:
                    return None
        return begin, end

    def extend(since: tuple[int, int]) -> Iterator[Plan]:
        if len(plan) == len(shop.jobs):
            yield dict(plan)
            return
        for i, job in enumerate(shop.jobs):
            if i in plan or (job.after is not None and job.after not in plan):
                continue
            opens = max(shop.opens(i), since[0] + (i < since[1]))
            if job.after is not None:
                opens = max(opens, spans[job.after][1])
            for machine, minutes in job.minutes.items():
                lanes = [k for k in range(shop.machines[machine][0]) if (machine, k) in tail]
                if len(lanes) < shop.machines[machine][0]:
                    lanes.append(len(lanes))
                closes = min(makespan, shop.closes(i)) - minutes
                for lane, start in itertools.product(lanes, range(opens, closes + 1)):
                    span = occupancy(i, machine, lane, start)
                    if span is None:
                        continue
                    plan[i], spans[i] = (machine, lane, start), span
                    last = tail.get((machine, lane))
                    tail[(machine, lane)] = i
                    yield from extend((start, i))
                    del plan[i], spans[i], tail[(machine, lane)]
                    if last is not None:
                        tail[(machine, lane)] = last

    yield from extend((0, -1))


def shortest_plan(shop: Shop) -> Plan | None:
    """A legal plan with the least makespan, or ``None`` when no plan is legal."""
    for makespan in range(1, shop.horizon + 1):
        plan = next(_legal_plans(shop, makespan), None)
        if plan is not None:
            return plan
    return None


def makespan_of(shop: Shop, plan: Plan) -> int:
    return max(start + shop.jobs[i].minutes[machine] for i, (machine, _, start) in plan.items())


def _random_shifts(rng: random.Random, horizon: int) -> Shifts:
    spans = []
    at = rng.randint(0, 2)
    while at < horizon:
        end = at + rng.randint(4, 8)
        spans.append((at, end))
        at = end + rng.randint(0, 2)
    return tuple(spans)


def random_shop(seed: int) -> Shop:
    """A shop of two to four jobs; each rule is on in about half of the seeds.

    In a quarter of them the machines are alike except for their shifts.
    """
    rng = random.Random(seed)
    lanes, shifts, pools, pool_shifts, windows, releases = (rng.random() < 0.5 for _ in range(6))
    alike = rng.random() < 0.25
    horizon = rng.randint(9, 13)
    machines = tuple(
        (
            rng.randint(1, 2) if lanes and not alike else 1,
            _random_shifts(rng, horizon) if shifts else (),
        )
        for _ in range(2 if alike else rng.randint(1, 2))
    )
    stock = tuple(
        (rng.randint(1, 2), _random_shifts(rng, horizon) if pool_shifts else ())
        for _ in range(rng.randint(1, 2) if pools else 0)
    )
    jobs: list[Job] = []
    last_of: dict[int, int] = {}
    for index in range(rng.randint(2, 4)):
        order = rng.randrange(3)
        eligible = sorted(rng.sample(range(len(machines)), rng.randint(1, len(machines))))
        earliest = rng.randint(0, 4) if windows and rng.random() < 0.4 else 0
        latest = rng.randint(earliest + 5, horizon) if windows and rng.random() < 0.4 else None
        minutes = {machine: rng.randint(1, 4) for machine in eligible}
        if alike:
            minutes = dict.fromkeys(range(len(machines)), rng.randint(1, 4))
        jobs.append(
            Job(
                minutes=minutes,
                state=rng.randrange(3),
                needs={
                    pool: rng.randint(1, units)
                    for pool, (units, _) in enumerate(stock)
                    if rng.random() < 0.6
                },
                after=last_of.get(order),
                order=order,
                earliest=earliest,
                latest=latest,
            )
        )
        last_of[order] = index
    setups = {
        (machine, before, state): rng.randint(0, 4)
        for machine in range(len(machines))
        for before in range(3)
        for state in range(3)
        if rng.random() < (0.3 if before == state else 0.8)
    }
    if alike:
        first = {(a, b): minutes for (m, a, b), minutes in setups.items() if m == 0}
        setups = {(m, *pair): t for m in range(len(machines)) for pair, t in first.items()}
    return Shop(
        horizon=horizon,
        jobs=tuple(jobs),
        machines=machines,
        pools=stock,
        setups=setups,
        releases={order: rng.randint(0, 4) for order in range(3)} if releases else {},
    )


# ------------------------------------------------------------------ in synaps


def _uid(kind: int, index: int) -> UUID:
    return UUID(int=(kind << 64) + index + 1)


def _index(uid: UUID) -> int:
    return uid.int % (1 << 64) - 1


def job_id(index: int) -> UUID:
    return _uid(1, index)


def machine_id(index: int) -> UUID:
    return _uid(4, index)


def clock(minute: float) -> datetime:
    return H0 + timedelta(minutes=minute)


def as_problem(shop: Shop) -> ScheduleProblem:
    """The shop as a ``ScheduleProblem``."""
    orders = sorted({shop.order_of(i) for i in range(len(shop.jobs))})
    states = sorted({s for job in shop.jobs for s in [job.state]} | {0, 1, 2})
    seen: dict[int, int] = {}
    operations = []
    for index, job in enumerate(shop.jobs):
        order = shop.order_of(index)
        seen[order] = seen.get(order, 0) + 1
        operations.append(
            Operation(
                id=job_id(index),
                order_id=_uid(2, order),
                seq_in_order=seen[order],
                state_id=_uid(3, job.state),
                base_duration_min=max(job.minutes.values()),
                machine_duration_overrides={
                    machine_id(m): minutes
                    for m, minutes in job.minutes.items()
                    if minutes != max(job.minutes.values())
                },
                eligible_wc_ids=[machine_id(m) for m in job.minutes],
                predecessor_op_id=None if job.after is None else job_id(job.after),
                earliest_start=clock(job.earliest) if job.earliest else None,
                latest_finish=None if job.latest is None else clock(job.latest),
            )
        )

    def shifts(spans: Shifts) -> list[ShiftInterval]:
        return [ShiftInterval(start=clock(a), end=clock(b)) for a, b in spans]

    return ScheduleProblem(
        states=[State(id=_uid(3, s), code=f"s{s}") for s in states],
        orders=[
            Order(
                id=_uid(2, order),
                external_ref=f"order {order}",
                due_date=clock(shop.horizon),
                release_date=clock(shop.releases[order]) if order in shop.releases else None,
            )
            for order in orders
        ],
        operations=operations,
        work_centers=[
            WorkCenter(
                id=machine_id(m),
                code=f"machine {m}",
                capability_group="g",
                max_parallel=lanes,
                calendar=shifts(spans),
            )
            for m, (lanes, spans) in enumerate(shop.machines)
        ],
        setup_matrix=[
            SetupEntry(
                id=_uid(6, 100 * machine + 10 * before + state),
                work_center_id=machine_id(machine),
                from_state_id=_uid(3, before),
                to_state_id=_uid(3, state),
                setup_minutes=minutes,
            )
            for (machine, before, state), minutes in shop.setups.items()
        ],
        auxiliary_resources=[
            AuxiliaryResource(
                id=_uid(5, pool),
                code=f"pool {pool}",
                resource_type="tool",
                pool_size=units,
                calendar=shifts(spans),
            )
            for pool, (units, spans) in enumerate(shop.pools)
        ],
        aux_requirements=[
            OperationAuxRequirement(
                id=_uid(8, 10 * index + pool),
                operation_id=job_id(index),
                aux_resource_id=_uid(5, pool),
                quantity_needed=units,
            )
            for index, job in enumerate(shop.jobs)
            for pool, units in job.needs.items()
        ],
        planning_horizon_start=H0,
        planning_horizon_end=clock(shop.horizon),
    )


def as_rows(shop: Shop, plan: Plan, *, name_lanes: bool = True) -> list[Assignment]:
    """The plan as assignments, with the lanes named or left out."""
    return [
        Assignment(
            operation_id=job_id(index),
            work_center_id=machine_id(machine),
            start_time=clock(start),
            end_time=clock(start + shop.jobs[index].minutes[machine]),
            lane_id=_uid(7, 10 * machine + lane)
            if name_lanes and shop.machines[machine][0] > 1
            else None,
        )
        for index, (machine, lane, start) in sorted(plan.items())
    ]


def as_plan(shop: Shop, rows: Sequence[Assignment]) -> Plan:
    """Assignments read back.

    A machine on which no row names its lane gets lanes that make the plan legal,
    if there are any; that is all a solver claims by leaving them out.
    """
    names: dict[int, dict[Any, int]] = {}
    plan: Plan = {}
    for row in rows:
        index, machine = _index(row.operation_id), _index(row.work_center_id)
        named = names.setdefault(machine, {})
        lane = named.setdefault(row.lane_id, len(named)) if shop.machines[machine][0] > 1 else 0
        start = (row.start_time - H0) / timedelta(minutes=1)
        minutes = (row.end_time - row.start_time) / timedelta(minutes=1)
        assert start == int(start) and minutes == shop.jobs[index].minutes[machine], row
        plan[index] = (machine, lane, int(start))
    nameless = {
        machine
        for machine, named in names.items()
        if set(named) == {None} and shop.machines[machine][0] > 1
    }
    if len(plan) < len(shop.jobs) or not nameless:
        return plan
    options = other_lanes(shop, plan, nameless)
    return next((other for other in options if not why_illegal(shop, other)), plan)


def other_lanes(shop: Shop, plan: Plan, machines: set[int] | None = None) -> Iterator[Plan]:
    """The same starts on every choice of lanes, of all machines or of some."""
    jobs = [i for i in plan if machines is None or plan[i][0] in machines]
    choices = (range(shop.machines[plan[i][0]][0]) for i in jobs)
    for lanes in itertools.product(*choices):
        yield plan | {
            i: (plan[i][0], lane, plan[i][2]) for i, lane in zip(jobs, lanes, strict=True)
        }
