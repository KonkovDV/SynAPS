"""Lanes of a parallel machine for a schedule that does not name them.

A machine with ``max_parallel = L`` is ``L`` identical lanes, and the changeover
before an operation depends on what ran before it on the same lane. A schedule
without ``lane_id`` is therefore legal when SOME split into lanes keeps every
rule that reads the setup window ``[start - setup, start)``:

* it begins after the previous operation of the lane has ended;
* together with the processing it sits in one shift of the machine and of every
  resource held;
* the units held during it keep every pool within its size.

The first two concern one pair of neighbours, so machines are searched one by
one. Pools tie the machines together: when the lanes found first overload one,
all of these machines are searched at once.

The search is exhaustive (F7, audit v4): no split means that none exists, unless
a bound stopped the search, and then the result says so.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from synaps.calendar import processing_fits_calendar

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from synaps.model import Assignment, ScheduleProblem

    #: Setup of a job behind another one that left the lane in a state;
    #: ``None`` when the job may not follow it.
    SetupBehind = Callable[[Any, int], timedelta | None]

#: Lane ends one search may look at before it gives up without a verdict.
LOOK_BUDGET = 400_000
#: A job placed costs at least this many looks: its dead end may stay in memory.
_LOOKS_PER_JOB = 8

_NO_TIME = timedelta(0)


class LaneSearchBudgetExceeded(Exception):  # noqa: N818
    """Internal control flow: the exact lane search hit its budget (F7)."""


@dataclass(frozen=True, slots=True)
class LaneSplit:
    """What is known about the lanes of one machine.

    ``lanes`` is ``None`` when no split leaves room for the setups, and
    ``lawful`` is ``False`` when the split breaks a rule. ``proven`` is ``False``
    when a bound stopped the search: neither of the two proves anything then.
    """

    lanes: list[list[Assignment]] | None
    lawful: bool = True
    proven: bool = True


class _LaneSearch:
    """Depth-first search for the lane of every job, in (start, end) order.

    Two facts keep it short without losing a split. Lanes left in the same
    state differ only in when they ended, and what follows their last jobs can
    change places without changing any setup, so only the one that ended last
    is tried. And the jobs still to come see of a lane its state and its end,
    of an end only whether it is within ``longest``, the longest setup, of
    their start: a position that failed once is not entered again.
    """

    def __init__(
        self,
        jobs: Sequence[Assignment],
        lanes: Mapping[Any, int],
        states: Sequence[Any],
        setup_behind: SetupBehind,
        longest: timedelta,
        carries: Callable[[int, Sequence[timedelta]], bool] | None = None,
    ) -> None:
        numbers: dict[Any, int] = {}
        self.jobs = jobs
        #: State each job leaves a lane in, by its number in ``labels``.
        self.states = [numbers.setdefault(state, len(numbers)) for state in states]
        self.labels = list(numbers)
        self.setup_behind = setup_behind
        self.longest = longest
        #: Adds a rule over the setups chosen up to a job, e.g. the pools.
        self.carries = carries
        self.setups = [_NO_TIME] * len(jobs)
        self.tails = {machine: [-1] * count for machine, count in lanes.items()}

    def run(self, budget: int = LOOK_BUDGET) -> list[int] | None:
        """Lane index of every job, or ``None`` when no split exists."""
        jobs, tails = self.jobs, self.tails
        lane_of = [-1] * len(jobs)
        replaced = [-1] * len(jobs)
        dead: set[tuple[Any, ...]] = set()
        looks = 0
        untried = [self._options(0)] if jobs else []
        while untried:
            i = len(untried) - 1
            row = tails[jobs[i].work_center_id]
            if lane_of[i] >= 0:
                row[lane_of[i]], lane_of[i] = replaced[i], -1
            if not untried[-1]:
                dead.add(self._position(i))
                untried.pop()
                continue
            lane, self.setups[i] = untried[-1].pop()
            if self.carries is not None and not self.carries(i, self.setups):
                continue
            lane_of[i], replaced[i] = lane, row[lane]
            row[lane] = i
            if i + 1 == len(jobs):
                return lane_of
            if dead and self._position(i + 1) in dead:
                continue
            looks += max(len(tails[jobs[i + 1].work_center_id]), _LOOKS_PER_JOB)
            if looks > budget:
                raise LaneSearchBudgetExceeded
            untried.append(self._options(i + 1))
        return None if jobs else []

    def _options(self, i: int) -> list[tuple[int, timedelta]]:
        """Lanes worth trying for job ``i``, the one that would idle least at the end."""
        job, jobs = self.jobs[i], self.jobs
        unused = None
        last: dict[int, tuple[datetime, int]] = {}
        behind: dict[int, timedelta | None] = {}
        for lane, tail in enumerate(self.tails[job.work_center_id]):
            if tail < 0:
                unused = lane
                continue
            state, end = self.states[tail], jobs[tail].end_time
            if state in last and end < last[state][0]:
                continue
            if state not in behind:
                behind[state] = self.setup_behind(self.labels[state], i)
            setup = behind[state]
            if setup is not None and end + setup <= job.start_time:
                last[state] = (end, lane)
        found = []
        for state, (end, lane) in last.items():
            setup = behind[state] or _NO_TIME
            found.append((end + setup, lane, setup))
        options = [(lane, setup) for _ready, lane, setup in sorted(found)]
        # Without a rule on the setups an unused lane is worth more later on.
        if unused is not None and (self.carries is not None or not options):
            options.insert(0, (unused, _NO_TIME))
        return options

    def _position(self, i: int) -> tuple[Any, ...]:
        """All that the jobs from ``i`` on can tell about the ones before."""
        settled = self.jobs[i].start_time - self.longest
        seen: list[Any] = [i]
        for row in self.tails.values():
            used = [tail for tail in row if tail >= 0]
            seen.append(
                tuple(sorted((self.states[t], max(self.jobs[t].end_time, settled)) for t in used))
            )
        if self.carries is not None:
            for j in range(i - 1, -1, -1):
                if self.jobs[j].start_time <= settled:
                    break
                seen.append(self.setups[j])
        return tuple(seen)


def infer_lanes(
    problem: ScheduleProblem,
    assignments: Sequence[Assignment],
    *,
    strict_setup_matrix: bool = False,
    max_ops: int | None = None,
    max_lanes: int | None = None,
) -> dict[Any, LaneSplit]:
    """The split a schedule is judged by, for the machines that name no lanes.

    A machine appears here when it is parallel and at least one of its
    assignments has no ``lane_id``. Beyond ``max_ops`` assignments or
    ``max_lanes`` lanes it is not searched.
    """
    parallel = {machine.id for machine in problem.work_centers if machine.max_parallel > 1}
    if not any(row.lane_id is None and row.work_center_id in parallel for row in assignments):
        return {}
    rules = _LaneRules(problem, assignments, strict_setup_matrix=strict_setup_matrix)
    splits: dict[Any, LaneSplit] = {}
    for machine, jobs in rules.open_machines().items():
        if (max_ops is not None and len(jobs) > max_ops) or (
            max_lanes is not None and rules.lane_count(machine) > max_lanes
        ):
            splits[machine] = LaneSplit(None, lawful=False, proven=False)
            continue
        try:
            lane_of = rules.search(jobs).run()
            lawful = lane_of is not None
            if lane_of is None:
                # No split keeps the setups in a shift: the calendar check says where.
                lane_of = rules.search(jobs, in_shift=False).run()
        except LaneSearchBudgetExceeded:
            splits[machine] = LaneSplit(None, lawful=False, proven=False)
            continue
        lanes = None if lane_of is None else _grouped(jobs, lane_of)[machine]
        splits[machine] = LaneSplit(lanes, lawful)
    return _within_pools(rules, splits)


def lanes_by_setup(
    jobs: Sequence[Assignment],
    count: int,
    state_of: Callable[[Assignment], Any],
    setup_minutes: Mapping[tuple[Any, Any, Any], float],
) -> list[list[Assignment]] | None:
    """Split of one machine that leaves room for the setups, or ``None``."""
    ordered = sorted(jobs, key=_time_order)
    machine = ordered[0].work_center_id
    states = [state_of(job) for job in ordered]

    def behind(state: Any, i: int) -> timedelta:
        return timedelta(minutes=setup_minutes.get((machine, state, states[i]), 0))

    longest = max((m for key, m in setup_minutes.items() if key[0] == machine), default=0)
    search = _LaneSearch(ordered, {machine: count}, states, behind, timedelta(minutes=longest))
    try:
        lane_of = search.run()
    except LaneSearchBudgetExceeded:
        return None
    return None if lane_of is None else _grouped(ordered, lane_of)[machine]


def _time_order(assignment: Assignment) -> tuple[datetime, datetime]:
    return assignment.start_time, assignment.end_time


def _grouped(
    jobs: Sequence[Assignment], lane_of: Sequence[int]
) -> dict[Any, list[list[Assignment]]]:
    """The lanes in use by machine, each in time order."""
    lanes: dict[Any, dict[int, list[Assignment]]] = {}
    for job, lane in zip(jobs, lane_of, strict=True):
        lanes.setdefault(job.work_center_id, {}).setdefault(lane, []).append(job)
    return {machine: [row[lane] for lane in sorted(row)] for machine, row in lanes.items()}


class _LaneRules:
    """The rules of one schedule that read a setup window."""

    def __init__(
        self,
        problem: ScheduleProblem,
        assignments: Sequence[Assignment],
        *,
        strict_setup_matrix: bool,
    ) -> None:
        self._strict = strict_setup_matrix
        self._operations = {operation.id: operation for operation in problem.operations}
        self._machines = {machine.id: machine for machine in problem.work_centers}
        self._resources = {resource.id: resource for resource in problem.auxiliary_resources}
        self._setups = {
            (entry.work_center_id, entry.from_state_id, entry.to_state_id): entry.setup_minutes
            for entry in problem.setup_matrix
        }
        self._requirements: dict[Any, list[Any]] = {}
        for item in problem.aux_requirements:
            self._requirements.setdefault(item.operation_id, []).append(item)
        self.by_machine: dict[Any, list[Assignment]] = {}
        for assignment in sorted(assignments, key=_time_order):
            if assignment.operation_id in self._operations:
                self.by_machine.setdefault(assignment.work_center_id, []).append(assignment)

    def lane_count(self, machine: Any) -> int:
        work_center = self._machines.get(machine)
        return 1 if work_center is None else int(work_center.max_parallel)

    def open_machines(self) -> dict[Any, list[Assignment]]:
        """Parallel machines on which some assignment does not name its lane."""
        return {
            machine: jobs
            for machine, jobs in self.by_machine.items()
            if self.lane_count(machine) > 1 and any(job.lane_id is None for job in jobs)
        }

    def holds(self, job: Assignment) -> dict[Any, int]:
        """Units of each resource held in the mode of the assignment."""
        items: Sequence[Any] = self._requirements.get(job.operation_id, [])
        for mode in self._operations[job.operation_id].modes:
            if mode.code == job.mode_code:
                items = mode.requirements
        held: dict[Any, int] = {}
        for item in items:
            held[item.aux_resource_id] = held.get(item.aux_resource_id, 0) + item.quantity_needed
        return held

    def pool_size(self, resource: Any) -> float:
        found = self._resources.get(resource)
        return float("inf") if found is None else found.pool_size

    def search(
        self,
        jobs: Sequence[Assignment],
        carries: Callable[[int, Sequence[timedelta]], bool] | None = None,
        *,
        in_shift: bool = True,
    ) -> _LaneSearch:
        """Search over the lanes of these jobs; ``in_shift`` applies the calendars."""

        def behind(state: Any, i: int) -> timedelta | None:
            setup = self.setup_behind(state, jobs[i])
            return None if in_shift and setup and self._leaves_shift(jobs[i], setup) else setup

        machines = dict.fromkeys(job.work_center_id for job in jobs)
        longest = max((m for key, m in self._setups.items() if key[0] in machines), default=0)
        return _LaneSearch(
            jobs,
            {machine: self.lane_count(machine) for machine in machines},
            [self.state(job) for job in jobs],
            behind,
            timedelta(minutes=longest),
            carries,
        )

    def state(self, job: Assignment) -> Any:
        return self._operations[job.operation_id].state_id

    def setup_behind(self, state: Any, job: Assignment) -> timedelta | None:
        """Setup on a lane left in this state; ``None`` for a hole in a strict matrix."""
        minutes = self._setups.get((job.work_center_id, state, self.state(job)))
        if minutes is None and self._strict and state != self.state(job):
            return None
        return timedelta(minutes=minutes or 0)

    def _leaves_shift(self, job: Assignment, setup: timedelta) -> bool:
        """True when the setup takes the job out of a shift that holds it otherwise."""
        owners: list[Any] = [self._machines.get(job.work_center_id)]
        owners += [
            self._resources.get(resource) for resource in {*self.holds(job), *job.aux_resource_ids}
        ]
        stamped = job.start_time - timedelta(minutes=job.setup_minutes)
        begin = min(stamped, job.start_time - setup)
        return any(
            processing_fits_calendar(stamped, job.end_time, owner.calendar)
            and not processing_fits_calendar(begin, job.end_time, owner.calendar)
            for owner in owners
            if owner is not None
        )

    def settled_setups(self, splits: Mapping[Any, LaneSplit]) -> dict[Any, timedelta]:
        """Setup before every operation, each machine read lane by lane."""
        setups: dict[Any, timedelta] = {}
        for machine, jobs in self.by_machine.items():
            if machine in splits:
                lanes = splits[machine].lanes or []
            elif self.lane_count(machine) > 1:
                named: dict[Any, list[Assignment]] = {}
                for job in jobs:
                    named.setdefault(job.lane_id, []).append(job)
                lanes = list(named.values())
            else:
                lanes = [jobs]
            for lane in lanes:
                for before, job in pairwise(lane):
                    setup = self.setup_behind(self.state(before), job)
                    setups[job.operation_id] = setup or _NO_TIME
        return setups


class _PoolLoad:
    """Units of one pool in use over time, as a step function."""

    def __init__(self, size: float, uses: Sequence[tuple[datetime, datetime, int]]) -> None:
        change: dict[datetime, int] = {}
        for start, end, units in uses:
            change[start] = change.get(start, 0) + units
            change[end] = change.get(end, 0) - units
        self.size = size
        self.moments = sorted(change)
        self.levels: list[int] = []
        for moment in self.moments:
            self.levels.append(change[moment] + (self.levels[-1] if self.levels else 0))

    def fits(self) -> bool:
        return max(self.levels, default=0) <= self.size

    def fits_with(self, start: datetime, end: datetime, units: int, others: Sequence[Any]) -> bool:
        """True when ``units`` more fit from start to end, next to the ``others``."""
        rises = [begin for begin, _until, _held in others if start < begin < end]
        inside = self.moments[bisect_right(self.moments, start) : bisect_left(self.moments, end)]
        for moment in (start, *inside, *rises):
            index = bisect_right(self.moments, moment) - 1
            level = self.levels[index] if index >= 0 else 0
            level += sum(held for begin, until, held in others if begin <= moment < until)
            if level + units > self.size:
                return False
        return True


def _pool_loads(rules: _LaneRules, setups: Mapping[Any, timedelta]) -> dict[Any, _PoolLoad]:
    """Load of every pool when each operation begins with the given setup."""
    uses: dict[Any, list[tuple[datetime, datetime, int]]] = {}
    for jobs in rules.by_machine.values():
        for job in jobs:
            start = job.start_time - setups.get(job.operation_id, _NO_TIME)
            for resource, units in rules.holds(job).items():
                uses.setdefault(resource, []).append((start, job.end_time, units))
    return {resource: _PoolLoad(rules.pool_size(resource), row) for resource, row in uses.items()}


def _within_pools(rules: _LaneRules, splits: dict[Any, LaneSplit]) -> dict[Any, LaneSplit]:
    """Other lanes for the machines whose setups overload a pool, if there are any."""
    found = {machine: split.lanes for machine, split in splits.items() if split.lanes}
    setups = rules.settled_setups(splits)
    if not found or all(load.fits() for load in _pool_loads(rules, setups).values()):
        return splits
    overloading = {machine: replace(split, lawful=False) for machine, split in splits.items()}
    jobs = sorted(
        (job for lanes in found.values() for lane in lanes for job in lane), key=_time_order
    )
    settled = {job.operation_id: _NO_TIME for job in jobs}
    loads = _pool_loads(rules, setups | settled)
    if not all(load.fits() for load in loads.values()):
        return overloading  # whatever the lanes are
    holds = [rules.holds(job) for job in jobs]

    def carries(i: int, chosen: Sequence[timedelta]) -> bool:
        """Every pool still fits when job ``i`` begins with the setup chosen for it.

        ``loads`` has the processing of all jobs, so only the setups chosen for
        the jobs before ``i`` are missing. The last setup chosen over a moment
        thus sees its whole load.
        """
        end = jobs[i].start_time
        begin = end - chosen[i]
        for resource, units in holds[i].items() if chosen[i] else ():
            others = []
            for j in range(i - 1, -1, -1):
                if jobs[j].start_time <= begin:
                    break
                if chosen[j] and resource in holds[j]:
                    start = jobs[j].start_time
                    others.append((start - chosen[j], start, holds[j][resource]))
            if not loads[resource].fits_with(begin, end, units, others):
                return False
        return True

    try:
        lane_of = rules.search(jobs, carries).run()
    except LaneSearchBudgetExceeded:
        return overloading | {
            machine: replace(overloading[machine], proven=False) for machine in found
        }
    if lane_of is None:
        return overloading
    return splits | {machine: LaneSplit(rows) for machine, rows in _grouped(jobs, lane_of).items()}


__all__ = ["LaneSplit", "infer_lanes", "lanes_by_setup"]
