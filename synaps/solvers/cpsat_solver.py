"""CP-SAT Solver — OR-Tools Constraint Programming solver for MO-FJSP-SDST."""

from __future__ import annotations

import itertools
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_DNS, UUID, uuid5

from ortools.sat.python import cp_model

from synaps.calendar import open_shift_spans
from synaps.model import (
    Assignment,
    ObjectiveValues,
    ScheduleProblem,
    ScheduleResult,
    SolverErrorCategory,
    SolverStatus,
)
from synaps.precedence import add_precedence_edge_constraints
from synaps.solvers import BaseSolver
from synaps.solvers._time_windows import (
    operation_earliest_offset_minutes,
    operation_latest_finish_offset_minutes,
)
from synaps.solvers._virtual_lanes import operation_on_lanes
from synaps.solvers.coverage_outcome import stamp_honest_coverage
from synaps.solvers.mode_choice import build_presence_intervals, mode_assignment
from synaps.timegrain import duration_minutes_for

if TYPE_CHECKING:
    from synaps.model import OperationMode

#: Setup minutes, scaled material loss and scaled energy by
#: ``(work_center_id, from_state_id, to_state_id)``.
_TransitionLookups = tuple[
    dict[tuple[Any, Any, Any], int],
    dict[tuple[Any, Any, Any], int],
    dict[tuple[Any, Any, Any], int],
]

# N3 (audit v3): time limits are owned by ``time_limit_s`` and may not be set
# through ``sat_parameters`` — doing so silently defeats the timebox (D3).
_TIMEBOX_PARAMETERS = frozenset({"max_time_in_seconds", "max_deterministic_time"})

# F9 / C7: in strict determinism the single-worker invariant and the solve()
# random_seed are what make a run reproducible; overriding either via
# sat_parameters silently races the portfolio or swaps the published seed.
# Reject both in strict mode, same as the timebox keys (N3).
_STRICT_MODE_DENIED_PARAMETERS = frozenset({"num_workers", "num_search_workers", "random_seed"})

# N1 (audit v3, ADR-0001): strict determinism runs CP-SAT single-threaded and
# stops on MACHINE-INDEPENDENT deterministic time — the SOLE binding limit — so
# a fixed seed yields a byte-identical schedule regardless of host speed or CPU
# load. The wall clock is only a loose runaway safety (2x the budget); if it,
# rather than the deterministic stop, ends the search, metadata records
# determinism_violated. The deterministic budget is a fraction of time_limit_s
# so that, at the measured single-thread wall/deterministic ratio (~1.1-1.5,
# rising under load), the run still finishes within ~1.2x the wall budget; 0.5
# holds for ratios up to ~2.4. The lost ~50% of the search budget is the
# documented price of reproducibility. A pure wall-clock stop, or a wall cap
# tight enough to pre-empt the deterministic stop, is inherently
# non-reproducible under variable load (the original D1/D3 collision).
_STRICT_DETERMINISTIC_FRACTION = 0.5
#: Modes whose binding stop is ``max_deterministic_time`` (reproducible runs).
_DETERMINISTIC_MODES = ("strict", "strict-parallel")
_STRICT_WALL_SAFETY_FACTOR = 2.0

# P1-1: the default hierarchical objective is a big-M scalarization
# ``makespan * secondary_bound + secondary_terms``. At the model's stated scale
# (MAX_SCHEDULE_OPERATIONS = 500_000) ``(horizon + 1) * secondary_bound`` can
# exceed the CP-SAT int64 objective domain, corrupting the solve. When the big-M
# would overflow this safe ceiling we degrade to a PURE lexicographic objective
# (minimize makespan alone — the dominant term — leaving the secondary terms as a
# reported, non-minimized residual) rather than overflowing silently. 2**62
# leaves headroom below the int64 max (2**63 - 1) for CP-SAT's internal sums.
_SAFE_OBJECTIVE_MAX = 2**62


def _add_calendar_shift_literals(
    model: cp_model.CpModel,
    problem: ScheduleProblem,
    starts: dict[tuple[Any, Any], Any],
    ends: dict[tuple[Any, Any], Any],
    presences: dict[tuple[Any, Any], Any],
    mode_choices: Mapping[tuple[Any, Any], Sequence[tuple[OperationMode, Any]]] | None = None,
) -> dict[tuple[Any, Any], list[tuple[int, int, Any]]]:
    """Force processing into one published shift. Empty calendar is 24/7.

    The shifts of the machine and of every auxiliary resource the operation
    holds are chosen independently; an operation with modes holds the resources
    of the selected mode only. A calendar without one whole open minute leaves
    no shift to choose, so nothing can use its owner.

    Occupancy including setup is tightened on SDST arcs via ``su_start >= open``.
    """

    by_pair: dict[tuple[Any, Any], list[tuple[int, int, Any]]] = {}
    horizon_start = problem.planning_horizon_start

    def choose_shift(
        key: tuple[Any, Any], held: Any, spans: list[tuple[int, int]], prefix: str
    ) -> None:
        choices = by_pair.setdefault(key, [])
        lits: list[Any] = []
        for index, (open_m, close_m) in enumerate(spans):
            lit = model.new_bool_var(f"{prefix}_{key[0]}_{key[1]}_{index}")
            model.add(starts[key] >= open_m).only_enforce_if(lit)
            model.add(ends[key] <= close_m).only_enforce_if(lit)
            lits.append(lit)
            choices.append((open_m, close_m, lit))
        model.add(sum(lits) == held)

    for work_center in problem.work_centers:
        spans = open_shift_spans(work_center.calendar, horizon_start)
        if spans is None:
            continue
        for operation in problem.operations:
            key = (operation.id, work_center.id)
            if key in presences:
                choose_shift(key, presences[key], spans, "cal")

    required: dict[Any, set[Any]] = {}
    for requirement in problem.aux_requirements:
        required.setdefault(requirement.operation_id, set()).add(requirement.aux_resource_id)
    for resource in problem.auxiliary_resources:
        spans = open_shift_spans(resource.calendar, horizon_start)
        if spans is None:
            continue
        for operation in problem.operations:
            for work_center in problem.work_centers:
                key = (operation.id, work_center.id)
                if key not in presences:
                    continue
                if operation.modes:
                    holding = [
                        flag
                        for mode, flag in (mode_choices or {}).get(key, ())
                        if any(item.aux_resource_id == resource.id for item in mode.requirements)
                    ]
                elif resource.id in required.get(operation.id, set()):
                    holding = [presences[key]]
                else:
                    holding = []
                if holding:
                    choose_shift(key, sum(holding), spans, f"auxcal_{resource.id}")
    return by_pair


def _objective_product_overflows(term_bound: int, multiplier_bound: int) -> bool:
    """True if ``term * (multiplier_bound + 1)`` can exceed the safe int64 ceiling.

    Unified guard (audit v4, F5): the same product shape appears in the default
    big-M objective (``makespan * secondary_bound``, makespan ≤ horizon) and in
    ``epsilon_primary`` with a non-makespan primary
    (``primary * (horizon + 1)``, primary ≤ primary_bound).
    """
    return term_bound * (multiplier_bound + 1) > _SAFE_OBJECTIVE_MAX


_WEIGHT_DECIMAL_SCALES = tuple(10**exponent for exponent in range(7))


def _integer_secondary_weights(
    objective_weights: Mapping[str, Any] | None,
) -> tuple[dict[str, int], int]:
    """Exact integer coefficients for the hierarchical secondary objective.

    Audit 2026-10 (A-04): CP-SAT objectives are integral and the previous
    ``int(weight)`` silently truncated ``{"setup": 0.5}`` to 0 (the cable
    domain worked around it with ``round(w * 100)``). The weights are now
    multiplied by the smallest decimal scale ``K in {1, 10, ..., 10^6}`` that
    makes all of them integral (rounding at ``10^6`` otherwise). ``K`` only
    rescales the secondary sum, and ``secondary_bound`` is built from the
    scaled coefficients, so makespan dominance is unchanged. Integer inputs
    give ``K == 1`` — bit-for-bit the historical model.

    Negative (or NaN) weights are rejected: a negative coefficient breaks the
    ``0 <= secondary < secondary_bound`` invariant behind the lexicographic
    big-M decomposition and the ``floor(bound / S)`` makespan dual bound.
    """
    if not objective_weights:
        return {"setup": 1, "material_loss": 1, "tardiness": 1, "energy": 0}, 1
    raw = {
        "setup": float(objective_weights.get("setup", 0)),
        "material_loss": float(
            objective_weights.get("material", objective_weights.get("material_loss", 0))
        ),
        "tardiness": float(objective_weights.get("tardiness", 0)),
        "energy": float(objective_weights.get("energy", objective_weights.get("energy_kwh", 0))),
    }
    checked = {**raw, "makespan": float(objective_weights.get("makespan", 0))}
    invalid = sorted(key for key, value in checked.items() if not value >= 0)
    if invalid:
        raise ValueError(f"CP-SAT objective weights must be non-negative and finite: {invalid}")
    for scale in _WEIGHT_DECIMAL_SCALES:
        scaled = {key: value * scale for key, value in raw.items()}
        if all(abs(v - round(v)) <= 1e-9 * max(1.0, abs(v)) for v in scaled.values()):
            return {key: round(v) for key, v in scaled.items()}, scale
    scale = _WEIGHT_DECIMAL_SCALES[-1]
    return {key: round(value * scale) for key, value in raw.items()}, scale


def _wall_cap_ended_search(solver: cp_model.CpSolver, effective: Mapping[str, Any]) -> bool:
    """True when the wall-clock safety, not the deterministic stop, ended the search.

    Two signals, either suffices:

    * the deterministic budget was not consumed (single-thread ``strict``:
      deterministic time is that one worker's clock);
    * the wall clock reached the runaway cap. Audit 2026-10: under
      ``interleave_search`` the reported deterministic time is aggregated over
      the interleaved batches (measured 9.47 for a 3.0 stop), so the first test
      alone never fired even when the 2x wall cap cut an overloaded run.
    """
    deterministic_stop = float(effective["max_deterministic_time"])
    wall_cap = float(effective["max_time_in_seconds"])
    budget_unused = float(solver.deterministic_time) < deterministic_stop * 0.99
    wall_capped = float(solver.wall_time) >= wall_cap * 0.99
    return budget_unused or wall_capped


def _bigm_objective_overflows(horizon: int, secondary_bound: int) -> bool:
    """True if the big-M objective coefficient product exceeds the safe int64 ceiling."""
    return _objective_product_overflows(secondary_bound, horizon)


def _add_operation_time_bounds(
    model: cp_model.CpModel,
    problem: ScheduleProblem,
    selected_starts: dict[Any, Any],
    selected_ends: dict[Any, Any],
    *,
    frozen_predecessor_end_offsets: dict[Any, int],
    release_offset_by_op: dict[Any, int],
) -> None:
    """Chain precedence, frozen predecessor ends, release, latest finish, edges."""
    for operation in problem.operations:
        if operation.predecessor_op_id is not None:
            model.add(selected_starts[operation.id] >= selected_ends[operation.predecessor_op_id])
        frozen_predecessor_end_offset = frozen_predecessor_end_offsets.get(operation.id)
        if frozen_predecessor_end_offset is not None:
            model.add(selected_starts[operation.id] >= frozen_predecessor_end_offset)
        release_offset = release_offset_by_op.get(operation.id)
        if release_offset is not None:
            model.add(selected_starts[operation.id] >= release_offset)
        latest_offset = operation_latest_finish_offset_minutes(
            operation, problem.planning_horizon_start
        )
        if latest_offset is not None:
            model.add(selected_ends[operation.id] <= int(latest_offset))
    add_precedence_edge_constraints(model, problem.precedence_edges, selected_starts, selected_ends)


def _build_tardiness_terms(
    model: cp_model.CpModel,
    problem: ScheduleProblem,
    horizon: int,
    selected_ends: dict[Any, Any],
) -> tuple[Any, int]:
    """Per-order completion/tardiness vars and the total tardiness var."""
    # F8 (audit v4): due offsets deliberately FLOOR to the integer-minute
    # grid. Operation ends are integral on this grid, so floor is exact for
    # the feasibility question: an integer end e is tardy vs a real due d
    # iff e > floor(d). (Contrast with release offsets, which must CEIL —
    # a floor there would admit starts before the release.)
    # Audit 2026-10 (A-05): math.floor, not int(): int() truncates toward zero,
    # which is a CEIL for past-due orders (due before the horizon start) and
    # understated their tardiness by up to one minute.
    due_offsets = {
        order.id: math.floor(
            (order.due_date - problem.planning_horizon_start).total_seconds() / 60.0
        )
        for order in problem.orders
    }

    tardiness_terms: list[Any] = []
    tardiness_ub = 0
    for order in problem.orders:
        order_operations = [
            operation for operation in problem.operations if operation.order_id == order.id
        ]
        completion = model.new_int_var(0, horizon, f"completion_{order.id}")
        for operation in order_operations:
            model.add(completion >= selected_ends[operation.id])
        if not order_operations:
            # F10: ``objective.evaluate`` lets such an order end with the horizon.
            model.add(completion == horizon)

        due_offset = due_offsets[order.id]
        order_tardiness_ub = max(0, horizon + max(0, -due_offset))
        tardiness = model.new_int_var(0, order_tardiness_ub, f"tardiness_{order.id}")
        model.add(tardiness >= completion - due_offset)
        tardiness_terms.append(tardiness)
        tardiness_ub += order_tardiness_ub

    total_tardiness = model.new_int_var(0, max(1, tardiness_ub), "total_tardiness_minutes")
    if tardiness_terms:
        model.add(total_tardiness == sum(tardiness_terms))
    else:
        model.add(total_tardiness == 0)
    return total_tardiness, tardiness_ub


def _minimize_scalarized_objective(
    model: cp_model.CpModel,
    *,
    objective_mode: str,
    epsilon_constraints: dict[str, int] | None,
    primary_objective: str,
    makespan: Any,
    total_setup: Any,
    total_material_scaled: Any,
    total_tardiness: Any,
    total_energy_scaled: Any,
    horizon: int,
    setup_ub: int,
    material_ub: int,
    tardiness_ub: int,
    energy_ub: int,
    weights: dict[str, int],
    secondary_bound: int,
) -> bool:
    """Install the scalarized objective; returns True when overflow-degraded."""
    if objective_mode == "epsilon_primary":
        targets = {
            "makespan": makespan,
            "setup": total_setup,
            "material_loss": total_material_scaled,
            "tardiness": total_tardiness,
            "energy": total_energy_scaled,
        }
        bounds = {
            "makespan": horizon,
            "setup": setup_ub,
            "material_loss": material_ub,
            "tardiness": max(1, tardiness_ub),
            "energy": energy_ub,
        }
        if primary_objective not in targets:
            raise ValueError(
                f"Unsupported primary_objective '{primary_objective}'. "
                f"Expected one of: {', '.join(sorted(targets))}"
            )
        primary = targets[primary_objective]
        if primary_objective == "makespan":
            model.minimize(primary)
            return False
        if _objective_product_overflows(bounds[primary_objective], bounds["makespan"]):
            model.minimize(makespan)
            return True
        model.minimize(primary * (bounds["makespan"] + 1) + makespan)
        return False

    if epsilon_constraints:
        model.minimize(makespan)
        return False

    if _bigm_objective_overflows(horizon, secondary_bound):
        model.minimize(makespan)
        return True
    model.minimize(
        makespan * secondary_bound
        + weights["setup"] * total_setup
        + weights["material_loss"] * total_material_scaled
        + weights["tardiness"] * total_tardiness
        + weights["energy"] * total_energy_scaled
    )
    return False


def _scaled_transition_lookups(
    problem: ScheduleProblem,
    *,
    material_loss_scale: int,
    energy_kwh_scale: int,
) -> _TransitionLookups:
    """Build minute / scaled-material / scaled-energy lookups for circuit arcs."""
    minutes = {
        (e.work_center_id, e.from_state_id, e.to_state_id): e.setup_minutes
        for e in problem.setup_matrix
    }
    material = {
        (e.work_center_id, e.from_state_id, e.to_state_id): round(
            e.material_loss * material_loss_scale
        )
        for e in problem.setup_matrix
    }
    energy = {
        (e.work_center_id, e.from_state_id, e.to_state_id): round(e.energy_kwh * energy_kwh_scale)
        for e in problem.setup_matrix
    }
    return minutes, material, energy


def _configure_determinism(
    solver: cp_model.CpSolver, *, determinism: str, time_limit_s: float, num_workers: int
) -> int:
    """Install the deterministic stop for strict modes; return the worker count."""
    if determinism not in _DETERMINISTIC_MODES:
        return num_workers
    # N1 (audit v3, ADR-0001): single-threaded search has a deterministic
    # order; stopping on deterministic time (machine-independent) as the
    # SOLE binding limit makes a fixed seed reproducible regardless of host
    # speed or CPU load. The original fix left max_time_in_seconds at the
    # budget, so under load (where the wall/deterministic ratio rises) the
    # wall cap cut before the deterministic stop and reproducibility was
    # lost (measured: 4/4 distinct schedules). The wall clock is therefore
    # relaxed to a loose runaway safety; the deterministic stop binds first.
    # determinism="fast" keeps the multi-threaded portfolio for throughput.
    #
    # Audit 2026-10: "strict-parallel" keeps the same contract with
    # ``num_workers`` subsolvers under CP-SAT ``interleave_search``, whose
    # batches are scheduled and synchronized deterministically, so a run is
    # reproducible whenever the deterministic stop (not the wall safety) ends
    # it; see the ADR-0001 addendum and tests/test_cpsat_strict_parallel.py.
    if determinism == "strict":
        num_workers = 1
    else:
        num_workers = max(1, num_workers)
        solver.parameters.interleave_search = True
    solver.parameters.num_workers = num_workers
    deterministic_stop = float(time_limit_s) * _STRICT_DETERMINISTIC_FRACTION
    solver.parameters.max_deterministic_time = deterministic_stop
    solver.parameters.max_time_in_seconds = float(time_limit_s) * _STRICT_WALL_SAFETY_FACTOR
    return num_workers


def _apply_sat_parameter_overrides(
    solver: cp_model.CpSolver,
    *,
    time_limit_s: float,
    random_seed: int,
    num_workers: int,
    determinism: str,
    overrides: Any,
) -> dict[str, Any]:
    """Apply explicit SatParameters overrides and return the effective audit snapshot.

    ``determinism`` (D1):

    * ``"strict"`` (default) makes a fixed ``random_seed`` reproducible. OR-Tools
      portfolio workers race under a wall-clock limit, and a wall stop is
      inherently non-deterministic, so ``strict`` runs SINGLE-THREADED and stops
      on ``max_deterministic_time`` (machine-independent) as the sole binding
      limit; the wall clock is only a loose runaway safety. See ADR-0001.
    * ``"fast"`` keeps the multi-threaded wall-clock portfolio, which is faster
      but not reproducible with more than one worker.

    Explicit ``overrides`` win except time limits (N3) and, in ``strict``,
    worker count / ``random_seed`` (F9/C7). Timebox keys always raise;
    strict identity keys raise unless the caller uses ``determinism="fast"``.
    """

    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.random_seed = random_seed
    solver.parameters.num_workers = num_workers

    num_workers = _configure_determinism(
        solver, determinism=determinism, time_limit_s=time_limit_s, num_workers=num_workers
    )

    effective_parameters: dict[str, Any] = {
        "max_time_in_seconds": float(solver.parameters.max_time_in_seconds),
        "random_seed": int(solver.parameters.random_seed),
        "num_workers": int(solver.parameters.num_workers),
        "determinism": determinism,
    }
    if determinism in _DETERMINISTIC_MODES:
        # Recorded only in deterministic modes, where it is the binding stop (N1).
        effective_parameters["max_deterministic_time"] = float(
            solver.parameters.max_deterministic_time
        )
        if determinism == "strict-parallel":
            effective_parameters["interleave_search"] = bool(solver.parameters.interleave_search)
    if not isinstance(overrides, Mapping):
        return effective_parameters

    for key, raw_value in overrides.items():
        if key in _TIMEBOX_PARAMETERS:
            # N3 (audit v3): the timebox is set solely through ``time_limit_s``.
            # Allowing a caller to raise ``max_time_in_seconds`` /
            # ``max_deterministic_time`` via ``sat_parameters`` let a solve run
            # ~3x its budget (8s budget -> 24s wall), silently defeating D3.
            raise ValueError(
                f"Cannot override CP-SAT time limit {key!r} via sat_parameters; "
                f"the search budget is controlled only by time_limit_s."
            )
        if determinism in _DETERMINISTIC_MODES and key in _STRICT_MODE_DENIED_PARAMETERS:
            # F9/C7: strict mode is reproducible because it is single-threaded
            # and seeded only via solve(random_seed=). Use determinism="fast"
            # to opt out.
            raise ValueError(
                f"Cannot override CP-SAT parameter {key!r} via sat_parameters "
                f"in determinism='strict' (workers and random_seed are "
                f"reproducibility invariants, ADR-0001); use determinism='fast' to opt out."
            )
        if not hasattr(solver.parameters, key):
            raise ValueError(f"Unknown CP-SAT parameter override: {key}")
        try:
            setattr(solver.parameters, key, raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid CP-SAT parameter override {key}={raw_value!r}") from exc

        applied_value = getattr(solver.parameters, key)
        if isinstance(applied_value, bool | int | float | str):
            effective_parameters[key] = applied_value
        elif isinstance(raw_value, bool | int | float | str):
            effective_parameters[key] = raw_value
        else:
            effective_parameters[key] = str(applied_value)

    effective_parameters["max_time_in_seconds"] = float(solver.parameters.max_time_in_seconds)
    effective_parameters["random_seed"] = int(solver.parameters.random_seed)
    effective_parameters["num_workers"] = int(solver.parameters.num_workers)
    return effective_parameters


class _SdstTerms:
    """Objective terms and setup intervals collected while building circuits."""

    __slots__ = (
        "energy",
        "frozen_setup_intervals_by_op",
        "material",
        "sequenced_frozen",
        "setup",
        "setup_intervals_by_op",
    )

    def __init__(self) -> None:
        self.setup: list[Any] = []
        self.material: list[Any] = []
        self.energy: list[Any] = []
        # operation_id -> [(setup_interval, arc_literal, minutes)]
        self.setup_intervals_by_op: dict[Any, list[tuple[Any, Any, int]]] = {}
        # The same for frozen operations, whose changeover depends on what is
        # placed in front of them, and the ids of those whose circuit says so.
        self.frozen_setup_intervals_by_op: dict[Any, list[tuple[Any, Any, int]]] = {}
        self.sequenced_frozen: set[Any] = set()

    def setup_before(self, operation_id: Any, solver: cp_model.CpSolver) -> int:
        """Changeover in front of an operation in the solution.

        Read off the circuit: two operations may share a start when one of them
        takes no time, and start times alone do not tell which comes first.
        """
        return sum(
            minutes
            for _interval, lit, minutes in self.setup_intervals_by_op.get(operation_id, ())
            if solver.value(lit)
        )


@dataclass(frozen=True, slots=True)
class _Stop:
    """One operation of a machine sequence: free (variables) or frozen (minutes)."""

    operation: Any
    start: Any
    end: Any
    #: Presence literal, or ``None`` for frozen work, which is always there.
    presence: Any
    #: Least processing minutes on this machine.
    minutes: int
    #: Open spans of the machine and of each resource held, frozen work only.
    calendars: tuple[list[tuple[int, int]], ...] = ()
    #: Changeover stamped on frozen work, for a predecessor outside the context.
    stamped_setup: int = 0
    #: Given times of frozen work in minutes, not rounded to the grid.
    given: tuple[float, float] = (0.0, 0.0)

    @property
    def frozen(self) -> bool:
        return self.presence is None


@dataclass(frozen=True, slots=True)
class _SequenceModel:
    """What every arc of one machine's circuit needs."""

    model: cp_model.CpModel
    work_center_id: Any
    lookups: _TransitionLookups
    horizon: int
    calendar_shifts: Mapping[tuple[Any, Any], Sequence[tuple[int, int, Any]]]
    terms: _SdstTerms

    def setup_minutes(self, before: _Stop, after: _Stop) -> int:
        key = (self.work_center_id, before.operation.state_id, after.operation.state_id)
        return self.lookups[0].get(key, 0)


def _add_sdst_circuit(sequence: _SequenceModel, free: list[_Stop], frozen: list[_Stop]) -> None:
    """One machine's circuit: depot arcs, transition arcs, self-loops, unused depot.

    Frozen work takes part as fixed stops, so a changeover is charged and timed
    between real neighbours only. Frozen stops follow one another in time order;
    a free operation goes into a gap between two of them if it is long enough.
    """
    model, work_center_id = sequence.model, sequence.work_center_id
    stops = free + frozen
    depot = len(stops)  # virtual depot node
    arcs: list[tuple[int, int, Any]] = []

    # Depot → operation (operation is first on machine)
    for index, stop in enumerate(stops):
        if stop.frozen and stop is not frozen[0]:
            continue
        lit = model.new_bool_var(f"arc_depot_{stop.operation.id}_{work_center_id}")
        arcs.append((depot, index, lit))
        if stop.presence is not None:
            model.add_implication(lit, stop.presence)
        elif stop.stamped_setup:
            _reserve_setup(sequence, stop, stop.stamped_setup, lit)

    # Operation → depot (operation is last on machine)
    for index, stop in enumerate(stops):
        if stop.frozen and stop is not frozen[-1]:
            continue
        lit = model.new_bool_var(f"arc_{stop.operation.id}_depot_{work_center_id}")
        arcs.append((index, depot, lit))
        if stop.presence is not None:
            model.add_implication(lit, stop.presence)

    # Operation → operation arcs (the second directly follows the first)
    gaps = _frozen_gaps(frozen, sequence.horizon)
    for i, before in enumerate(stops):
        for j, after in enumerate(stops):
            if i == j or not _may_follow(
                sequence, before, after, i - len(free), j - len(free), gaps
            ):
                continue
            lit = model.new_bool_var(
                f"arc_{before.operation.id}_{after.operation.id}_{work_center_id}"
            )
            arcs.append((i, j, lit))
            _add_transition_arc(sequence, before, after, lit)

    # Self-loops for absent operations (not assigned to this machine)
    for index, stop in enumerate(free):
        arcs.append((index, index, stop.presence.negated()))

    # Self-loop for depot when machine is completely unused
    if not frozen:
        presences = [stop.presence for stop in free]
        unused = model.new_bool_var(f"unused_{work_center_id}")
        model.add(sum(presences) == 0).only_enforce_if(unused)
        model.add(sum(presences) >= 1).only_enforce_if(unused.negated())
        arcs.append((depot, depot, unused))

    model.add_circuit(arcs)


def _frozen_gaps(frozen: list[_Stop], horizon: int) -> list[int]:
    """Free minutes in front of each frozen stop, then behind the last one."""
    starts = [stop.start for stop in frozen] + [horizon]
    ends = [0] + [stop.end for stop in frozen]
    return [start - end for start, end in zip(starts, ends, strict=True)]


def _may_follow(
    sequence: _SequenceModel, before: _Stop, after: _Stop, i: int, j: int, gaps: list[int]
) -> bool:
    """False when ``after`` can never directly follow ``before``.

    ``i`` and ``j`` count frozen stops from 0; a negative one is a free
    operation. Work next to a frozen stop has to fit into the gap beside it.
    Two frozen stops too close for their changeover may not stay neighbours:
    what stood between them has been freed, and something has to stand there.
    """
    if not before.frozen and not after.frozen:
        return True
    setup = sequence.setup_minutes(before, after)
    if before.frozen and after.frozen:
        if j != i + 1 or after.given[0] - before.given[1] < setup - 1e-9:
            return False
    elif before.frozen:
        return setup + after.minutes <= gaps[i + 1]
    elif before.minutes + setup > gaps[j]:
        return False
    start, end = after.given
    return all(
        any(open_m <= start - setup and end <= close_m for open_m, close_m in spans)
        for spans in after.calendars
    )


def _reserve_setup(
    sequence: _SequenceModel, stop: _Stop, minutes: int, lit: Any, *, not_before: Any = None
) -> Any:
    """Optional window ``[start - minutes, start)`` in front of a stop; its start.

    Its own start variable is constrained only under ``lit``: passing the end
    of the previous operation instead would weld the two together, since an
    interval enforces start + size == end, and forbid machine idle time (P0-1).
    The window feeds the aux-resource cumulatives and matches the checker's
    setup-window semantics.
    """
    model, terms = sequence.model, sequence.terms
    name = lit.name.removeprefix("arc_")
    su_start = model.new_int_var(0, sequence.horizon, f"su_start_{name}")
    model.add(su_start == stop.start - minutes).only_enforce_if(lit)
    if not_before is not None:
        model.add(su_start >= not_before).only_enforce_if(lit)
    interval = model.new_optional_interval_var(
        su_start, minutes, stop.start, lit, f"setup_interval_{name}"
    )
    by_op = terms.frozen_setup_intervals_by_op if stop.frozen else terms.setup_intervals_by_op
    by_op.setdefault(stop.operation.id, []).append((interval, lit, minutes))
    return su_start


def _add_transition_arc(sequence: _SequenceModel, before: _Stop, after: _Stop, lit: Any) -> None:
    """Arc ``before → after``: timing with setup, setup window, objective terms."""
    model, terms = sequence.model, sequence.terms
    for stop in (before, after):
        if stop.presence is not None:
            model.add_implication(lit, stop.presence)

    # Timing: after starts once before ends + setup from its state. For two
    # frozen stops ``_may_follow`` has checked it.
    setup_minutes = sequence.setup_minutes(before, after)
    timed = not (before.frozen and after.frozen)
    if timed:
        model.add(after.start >= before.end + setup_minutes).only_enforce_if(lit)
    if setup_minutes:
        terms.setup.append(setup_minutes * lit)
        su_start = _reserve_setup(
            sequence, after, setup_minutes, lit, not_before=before.end if timed else None
        )
        shift_key = (after.operation.id, sequence.work_center_id)
        shifts = () if after.frozen else sequence.calendar_shifts.get(shift_key, ())
        for open_m, _close_m, shift_lit in shifts:
            model.add(su_start >= open_m).only_enforce_if([lit, shift_lit])

    state_key = (sequence.work_center_id, before.operation.state_id, after.operation.state_id)
    _minutes, material_lookup, energy_lookup = sequence.lookups
    material_loss = material_lookup.get(state_key, 0)
    if material_loss:
        terms.material.append(material_loss * lit)
    energy_scaled = energy_lookup.get(state_key, 0)
    if energy_scaled:
        terms.energy.append(energy_scaled * lit)


class _FrozenWork:
    """Assignments that stay where they are: their place, neighbours and holdings."""

    def __init__(
        self, problem: ScheduleProblem, cfg: _CpSatSolveConfig, operations: Mapping[Any, Any]
    ) -> None:
        self.assignments = cfg.frozen_assignments
        self._operations = operations
        self._horizon_start = problem.planning_horizon_start
        self._requirements_by_op: dict[Any, list[Any]] = {}
        for requirement in cfg.frozen_aux_requirements or problem.aux_requirements:
            self._requirements_by_op.setdefault(requirement.operation_id, []).append(requirement)
        self._shifts = {
            owner_id: open_shift_spans(calendar, self._horizon_start)
            for owner_id, calendar in (
                *((machine.id, machine.calendar) for machine in problem.work_centers),
                *((resource.id, resource.calendar) for resource in problem.auxiliary_resources),
            )
        }
        self._by_machine: dict[Any, list[Assignment]] = {}
        for assignment in self.assignments:
            self._by_machine.setdefault(assignment.work_center_id, []).append(assignment)

    def _mode(self, assignment: Assignment) -> OperationMode | None:
        operation = self._operations[assignment.operation_id]
        chosen = (mode for mode in operation.modes if mode.code == assignment.mode_code)
        return next(chosen, None)

    def _requirements(self, assignment: Assignment) -> list[Any]:
        """What the assignment holds: the demand of its mode when it has one."""
        mode = self._mode(assignment)
        if mode is not None:
            return list(mode.requirements)
        return self._requirements_by_op.get(assignment.operation_id, [])

    def _span(self, assignment: Assignment, horizon: int) -> tuple[int, int]:
        """Whole minutes the assignment touches, inside the horizon."""
        start = self._minutes(assignment.start_time)
        end = self._minutes(assignment.end_time)
        mode = self._mode(assignment)
        takes_no_time = mode is not None and mode.duration_min == 0
        # Wave 12 / C12-4: refuse silently dropped frozen intervals.
        if start < 0 or end > horizon or end < start or (end == start and not takes_no_time):
            raise ValueError(
                "frozen_assignment collapses or clamps outside the CP-SAT horizon "
                f"(op={assignment.operation_id}, start={start:g}, end={end:g}, "
                f"horizon={horizon}); refuse loudly (Wave 12 / C12-4)."
            )
        return math.floor(start), math.ceil(end)

    def stops_on(self, work_center_id: Any, horizon: int) -> list[_Stop]:
        """The frozen work of one machine as fixed stops, in time order.

        The stops lie on whole minutes. A minute shared by two neighbours (one
        ends at 10:30.5, the next starts there) stays with the first, so given
        facts never overlap each other.
        """
        stops: list[_Stop] = []
        ordered = sorted(
            self._by_machine.get(work_center_id, []),
            key=lambda item: (item.start_time, item.end_time),
        )
        busy_until = None
        for assignment in ordered:
            first, last = self._span(assignment, horizon)
            if busy_until is not None and assignment.start_time >= busy_until:
                first = max(first, stops[-1].end)
            busy_until = assignment.end_time
            held = [work_center_id, *(r.aux_resource_id for r in self._requirements(assignment))]
            spans = [self._shifts.get(owner_id) for owner_id in held]
            stops.append(
                _Stop(
                    operation=self._operations[assignment.operation_id],
                    start=first,
                    end=max(first, last),
                    presence=None,
                    minutes=max(0, last - first),
                    calendars=tuple(item for item in spans if item is not None),
                    stamped_setup=int(assignment.setup_minutes or 0),
                    given=(
                        self._minutes(assignment.start_time),
                        self._minutes(assignment.end_time),
                    ),
                )
            )
        return stops

    def hold(self, load: _PoolLoad, resource_id: Any, terms: _SdstTerms) -> None:
        """Charge a pool with the frozen work, wherever it runs.

        The changeover in front of a frozen operation belongs to the circuit
        that decides what stands there; elsewhere the stamp of the assignment
        is all there is.
        """
        uses: list[tuple[float, float, int]] = []
        for assignment in self.assignments:
            demand = _quantity_of(resource_id, self._requirements(assignment))
            if demand <= 0:
                continue
            start = self._minutes(assignment.start_time)
            occupied_from = start
            if assignment.operation_id not in terms.sequenced_frozen:
                occupied_from -= int(assignment.setup_minutes or 0)
            if occupied_from < 0:
                raise ValueError(
                    f"frozen aux setup window starts before horizon (op={assignment.operation_id})"
                )
            uses.append((occupied_from, self._minutes(assignment.end_time), demand))
            for interval, _lit, _minutes in terms.frozen_setup_intervals_by_op.get(
                assignment.operation_id, []
            ):
                load.hold(interval, demand)
        for start, end, level in _step_profile(uses):
            load.hold_always(start, end, level)

    def _minutes(self, moment: Any) -> float:
        return float((moment - self._horizon_start).total_seconds()) / 60.0


class _PoolLoad:
    """Intervals and demands of one auxiliary resource."""

    def __init__(self, model: cp_model.CpModel, resource: Any) -> None:
        self._model = model
        self._resource = resource
        self._intervals: list[Any] = []
        self._demands: list[Any] = []

    def hold(self, interval: Any, demand: Any) -> None:
        self._intervals.append(interval)
        self._demands.append(demand)

    def hold_always(self, start: int, end: int, demand: int) -> None:
        name = f"frozen_aux_{self._resource.id}_{len(self._intervals)}"
        self.hold(self._model.new_fixed_size_interval_var(start, end - start, name), demand)

    def close(self) -> None:
        """Post the capacity of the pool over everything held."""
        if self._intervals:
            self._model.add_cumulative(self._intervals, self._demands, self._resource.pool_size)


def _quantity_of(resource_id: Any, requirements: Sequence[Any]) -> int:
    return sum(item.quantity_needed for item in requirements if item.aux_resource_id == resource_id)


def _least_minutes(operation: Any, work_center: Any) -> int:
    """Shortest processing of the operation on this machine over its modes."""
    if operation.modes:
        return min(int(mode.duration_min) for mode in operation.modes)
    return duration_minutes_for(operation, work_center)


def _step_profile(uses: list[tuple[float, float, int]]) -> list[tuple[int, int, int]]:
    """Total of ``(start, end, quantity)`` uses as ``(start, end, level)`` steps.

    The steps lie on whole minutes; a minute the level changes in keeps its
    highest level.
    """
    changes: dict[float, int] = {}
    for start, end, quantity in uses:
        if end > start:
            changes[start] = changes.get(start, 0) + quantity
            changes[end] = changes.get(end, 0) - quantity
    steps: list[tuple[int, int, int]] = []
    level = 0
    for moment, following in itertools.pairwise(sorted(changes)):
        level += changes[moment]
        low, high = math.floor(moment), math.ceil(following)
        if level <= 0:
            continue
        if steps and low < steps[-1][1]:
            start, end, before = steps[-1]
            if level <= before:
                low = end
            elif start < low:
                steps[-1] = (start, low, before)
            else:
                steps.pop()
        if steps and steps[-1][1:] == (low, level):
            steps[-1] = (steps[-1][0], high, level)
        elif low < high:
            steps.append((low, high, level))
    return steps


class CpSatSolver(BaseSolver):
    """Exact / time-boxed CP-SAT solver for flexible job-shop with SDST."""

    supports_precedence_edges = True
    supports_modes = True

    def _virtualize_parallel_work_centers(
        self,
        problem: ScheduleProblem,
    ) -> tuple[ScheduleProblem, dict[UUID, UUID]]:
        """Expand parallel work centers into exact disjunctive lanes when ordering matters.

        `AddCircuit` models sequence-dependent transitions exactly only for
        disjunctive resources. When a work center has `max_parallel > 1` and any
        non-zero sequence-dependent transition cost (setup time, material loss,
        or energy) is present, we split it into identical virtual lanes, each
        with `max_parallel = 1`. This preserves exact lane sequencing while
        still allowing the original amount of concurrency overall. A mode that
        takes no time needs lanes as well: a cumulative constraint would let it
        run while every lane is busy.
        """
        needs_lanes = {
            entry.work_center_id
            for entry in problem.setup_matrix
            if entry.setup_minutes > 0 or entry.material_loss > 0 or entry.energy_kwh > 0
        }
        for operation in problem.operations:
            if any(mode.duration_min == 0 for mode in operation.modes):
                needs_lanes.update(
                    operation.eligible_wc_ids or (machine.id for machine in problem.work_centers)
                )

        expandable = {
            work_center.id: work_center
            for work_center in problem.work_centers
            if work_center.max_parallel > 1 and work_center.id in needs_lanes
        }
        if not expandable:
            return problem, {}

        virtual_to_original: dict[UUID, UUID] = {}
        expanded_ids: dict[UUID, list[UUID]] = {}
        new_work_centers = []
        for work_center in problem.work_centers:
            if work_center.id not in expandable:
                new_work_centers.append(work_center)
                continue

            lane_ids: list[UUID] = []
            for lane in range(1, work_center.max_parallel + 1):
                lane_id = uuid5(NAMESPACE_DNS, f"{work_center.id}:lane:{lane}")
                lane_ids.append(lane_id)
                virtual_to_original[lane_id] = work_center.id
                new_work_centers.append(
                    work_center.model_copy(
                        update={
                            "id": lane_id,
                            "code": f"{work_center.code}::L{lane}",
                            "max_parallel": 1,
                            "domain_attributes": {
                                **work_center.domain_attributes,
                                "virtualized_from": str(work_center.id),
                                "virtual_lane": lane,
                            },
                        }
                    )
                )
            expanded_ids[work_center.id] = lane_ids

        default_eligible = [work_center.id for work_center in problem.work_centers]
        new_operations = [
            operation_on_lanes(operation, expanded_ids, default_eligible)
            for operation in problem.operations
        ]

        new_setup_matrix = []
        for entry in problem.setup_matrix:
            entry_lane_ids = expanded_ids.get(entry.work_center_id)
            if not entry_lane_ids:
                new_setup_matrix.append(entry)
                continue
            for lane_id in entry_lane_ids:
                new_setup_matrix.append(entry.model_copy(update={"work_center_id": lane_id}))

        transformed_problem = ScheduleProblem(
            states=problem.states,
            orders=problem.orders,
            operations=new_operations,
            work_centers=new_work_centers,
            setup_matrix=new_setup_matrix,
            auxiliary_resources=problem.auxiliary_resources,
            aux_requirements=problem.aux_requirements,
            precedence_edges=problem.precedence_edges,
            planning_horizon_start=problem.planning_horizon_start,
            planning_horizon_end=problem.planning_horizon_end,
        )
        return transformed_problem, virtual_to_original

    @property
    def name(self) -> str:
        return "cpsat"

    def _add_machine_sequences(
        self,
        build: _CpSatBuild,
        lookups: _TransitionLookups,
        frozen_work: _FrozenWork,
    ) -> _SdstTerms:
        """Model SDST via AddCircuit (O(N²) arcs per machine, not O(N³) booleans).

        Uses a virtual depot node per machine.  Self-loops model absent operations.
        Arc literals carry both the setup-time implication and the objective terms.

        Per machine, in model-building order (the order is part of the CP-SAT
        search path): frozen intervals, no-overlap / cumulative capacity, then —
        single-lane machines only — the circuit over free and frozen work.
        """
        model, problem = build.model, build.solve_problem
        terms = _SdstTerms()
        for work_center in problem.work_centers:
            free = [
                _Stop(
                    operation=operation,
                    start=build.starts[(operation.id, work_center.id)],
                    end=build.ends[(operation.id, work_center.id)],
                    presence=build.presences[(operation.id, work_center.id)],
                    minutes=_least_minutes(operation, work_center),
                )
                for operation in problem.operations
                if (operation.id, work_center.id) in build.intervals
            ]
            if not free:
                continue
            frozen = frozen_work.stops_on(work_center.id, build.horizon)
            intervals = [build.intervals[(stop.operation.id, work_center.id)] for stop in free]
            for index, stop in enumerate(frozen):
                name = f"frozen_interval_{work_center.id}_{index}"
                intervals.append(
                    model.new_fixed_size_interval_var(stop.start, stop.end - stop.start, name)
                )
            if work_center.max_parallel > 1:
                model.add_cumulative(intervals, [1] * len(intervals), work_center.max_parallel)
                continue
            model.add_no_overlap(intervals)
            terms.sequenced_frozen.update(stop.operation.id for stop in frozen)
            sequence = _SequenceModel(
                model, work_center.id, lookups, build.horizon, build.calendar_shifts, terms
            )
            _add_sdst_circuit(sequence, free, frozen)
        return terms

    def _add_aux_pools(
        self, build: _CpSatBuild, terms: _SdstTerms, frozen_work: _FrozenWork
    ) -> None:
        """Every pool covers the setup and the processing of free and frozen work."""
        problem = build.solve_problem
        requirements_by_op: dict[Any, list[Any]] = {}
        for requirement in problem.aux_requirements:
            requirements_by_op.setdefault(requirement.operation_id, []).append(requirement)

        for resource in problem.auxiliary_resources:
            load = _PoolLoad(build.model, resource)
            for operation in problem.operations:
                setups = terms.setup_intervals_by_op.get(operation.id, [])
                if operation.modes:
                    demand = self._hold_by_mode(build, load, operation, resource.id, bool(setups))
                else:
                    demand = _quantity_of(resource.id, requirements_by_op.get(operation.id, []))
                    if demand <= 0:
                        continue
                    for work_center_id in build.eligible_by_op[operation.id]:
                        load.hold(build.intervals[(operation.id, work_center_id)], demand)
                # Setup intervals preceding this operation also reserve the resource
                if demand is not None:
                    for setup_interval, _lit, _minutes in setups:
                        load.hold(setup_interval, demand)
            # Wave 12 / C12-2: reserve aux capacity held by frozen work.
            frozen_work.hold(load, resource.id, terms)
            load.close()

    @staticmethod
    def _hold_by_mode(
        build: _CpSatBuild, load: _PoolLoad, operation: Any, resource_id: Any, has_setups: bool
    ) -> Any:
        """Charge the selected mode; return its demand for the changeover, if any."""
        for interval, mode in build.mode_load.get(operation.id, []):
            needed = _quantity_of(resource_id, mode.requirements)
            if needed > 0:
                load.hold(interval, needed)
        quantities = {
            mode.code: _quantity_of(resource_id, mode.requirements) for mode in operation.modes
        }
        low, high = min(quantities.values()), max(quantities.values())
        if high <= 0 or not has_setups:
            return None
        if low == high:
            return high
        demand = build.model.new_int_var(low, high, f"mode_demand_{resource_id}_{operation.id}")
        build.model.add(
            demand == sum(quantities[code] * flag for code, flag in build.mode_vars[operation.id])
        )
        return demand

    def _build_weighted_objective(
        self,
        model: cp_model.CpModel,
        problem: ScheduleProblem,
        horizon: int,
        makespan: Any,
        terms: _SdstTerms,
        selected_ends: dict[Any, Any],
        objective_weights: dict[str, int],
        material_loss_scale: int,
        energy_kwh_scale: int,
        epsilon_constraints: dict[str, int] | None = None,
        objective_mode: str = "weighted_sum",
        primary_objective: str = "makespan",
    ) -> tuple[Any, Any, Any, Any, int, dict[str, int], int, int, bool, int]:
        max_setup = max((entry.setup_minutes for entry in problem.setup_matrix), default=0)
        max_material_scaled = max(
            (round(entry.material_loss * material_loss_scale) for entry in problem.setup_matrix),
            default=0,
        )
        max_energy_scaled = max(
            (round(entry.energy_kwh * energy_kwh_scale) for entry in problem.setup_matrix),
            default=0,
        )
        # Every operation, free or frozen, has at most one changeover before it.
        n_ops = max(len(problem.operations) + len(terms.sequenced_frozen), 1)
        setup_ub = max(1, max_setup * n_ops)
        material_ub = max(1, max_material_scaled * n_ops)
        energy_ub = max(1, max_energy_scaled * n_ops)

        total_setup = model.new_int_var(0, setup_ub, "total_setup_minutes")
        total_material_scaled = model.new_int_var(0, material_ub, "total_material_loss_scaled")
        total_energy_scaled = model.new_int_var(0, energy_ub, "total_energy_kwh_scaled")
        model.add(total_setup == (sum(terms.setup) if terms.setup else 0))
        model.add(total_material_scaled == (sum(terms.material) if terms.material else 0))
        model.add(total_energy_scaled == (sum(terms.energy) if terms.energy else 0))

        total_tardiness, tardiness_ub = _build_tardiness_terms(
            model, problem, horizon, selected_ends
        )

        # When weights are omitted, keep historical CP-SAT hierarchical secondary
        # defaults (setup/material/tardiness = 1, energy = 0). When provided,
        # accept canonical `material` alias and default missing keys to 0 to
        # match DEFAULT_WEIGHTS (Wave 12 / H12-2). Fractional weights are scaled
        # to exact integers instead of truncated (A-04).
        weights, weight_scale = _integer_secondary_weights(objective_weights)
        secondary_bound = (
            weights["setup"] * setup_ub
            + weights["material_loss"] * material_ub
            + weights["tardiness"] * max(1, tardiness_ub)
            + weights["energy"] * energy_ub
            + 1
        )

        if epsilon_constraints:
            caps = {
                "max_makespan_minutes": makespan,
                "max_setup_minutes": total_setup,
                "max_tardiness_minutes": total_tardiness,
                "max_material_loss_scaled": total_material_scaled,
                "max_energy_kwh_scaled": total_energy_scaled,
            }
            for key, var in caps.items():
                if key in epsilon_constraints:
                    model.add(var <= int(epsilon_constraints[key]))

        bigm_degraded = _minimize_scalarized_objective(
            model,
            objective_mode=objective_mode,
            epsilon_constraints=epsilon_constraints,
            primary_objective=primary_objective,
            makespan=makespan,
            total_setup=total_setup,
            total_material_scaled=total_material_scaled,
            total_tardiness=total_tardiness,
            total_energy_scaled=total_energy_scaled,
            horizon=horizon,
            setup_ub=setup_ub,
            material_ub=material_ub,
            tardiness_ub=tardiness_ub,
            energy_ub=energy_ub,
            weights=weights,
            secondary_bound=secondary_bound,
        )

        return (
            total_setup,
            total_material_scaled,
            total_tardiness,
            total_energy_scaled,
            secondary_bound,
            weights,
            material_loss_scale,
            energy_kwh_scale,
            bigm_degraded,
            weight_scale,
        )

    def _extract_solution_and_objective(
        self,
        problem: ScheduleProblem,
        solver: cp_model.CpSolver,
        result_status: SolverStatus,
        eligible_by_op: dict[Any, list[Any]],
        starts: dict[tuple[Any, Any], Any],
        ends: dict[tuple[Any, Any], Any],
        presences: dict[tuple[Any, Any], Any],
        terms: _SdstTerms,
        makespan: Any,
        total_setup: Any,
        total_material_scaled: Any,
        total_tardiness: Any,
        total_energy_scaled: Any,
        weights: dict[str, int],
        material_loss_scale: int,
        energy_kwh_scale: int,
        secondary_bound: int,
        makespan_bound_divisor: float = 1.0,
        bound_is_makespan: bool = True,
        mode_vars: dict[Any, list[tuple[str, Any]]] | None = None,
    ) -> tuple[list[Assignment], ObjectiveValues, dict[str, Any]]:
        assignments: list[Assignment] = []
        metadata: dict[str, Any] = {
            "objective_weights": weights,
            "material_loss_scale": material_loss_scale,
            "energy_kwh_scale": energy_kwh_scale,
            "makespan_secondary_bound": secondary_bound,
        }
        objective = ObjectiveValues()

        if result_status in {SolverStatus.OPTIMAL, SolverStatus.FEASIBLE}:
            requirements_by_op: dict[Any, list[Any]] = {}
            for requirement in problem.aux_requirements:
                requirements_by_op.setdefault(requirement.operation_id, []).append(requirement)

            for operation in problem.operations:
                for work_center_id in eligible_by_op[operation.id]:
                    if not solver.value(presences[(operation.id, work_center_id)]):
                        continue
                    start_offset = solver.value(starts[(operation.id, work_center_id)])
                    end_offset = solver.value(ends[(operation.id, work_center_id)])
                    assignment = mode_assignment(
                        problem,
                        operation,
                        work_center_id,
                        start_offset,
                        end_offset,
                        requirements_by_op,
                        solver,
                        mode_vars or {},
                    )
                    assignment.setup_minutes = terms.setup_before(operation.id, solver)
                    assignments.append(assignment)
                    break

            objective = ObjectiveValues(
                makespan_minutes=float(solver.value(makespan)),
                total_setup_minutes=float(solver.value(total_setup)),
                total_material_loss=float(solver.value(total_material_scaled))
                / material_loss_scale,
                total_tardiness_minutes=float(solver.value(total_tardiness)),
                total_energy_kwh=float(solver.value(total_energy_scaled)) / energy_kwh_scale,
                weighted_sum=float(solver.objective_value),
            )
            # Q3: solver.best_objective_bound is the dual bound of the scalarized
            # (big-M) objective, in big-M units. Publish it verbatim under its
            # own key, and report best_objective_bound in makespan minutes by
            # dividing out the makespan coefficient (secondary_bound for the
            # default weighted-sum objective; 1 when makespan is minimized
            # directly). This is a valid makespan lower bound (<= achieved).
            scalarized_bound = float(solver.best_objective_bound)
            divisor = makespan_bound_divisor if makespan_bound_divisor > 0 else 1.0
            # Floor: in the weighted-sum objective C_max*S + secondary (with
            # 0 <= secondary < S), floor(bound / S) is a valid makespan lower
            # bound (integer minutes); the fractional part is the secondary
            # terms, which must not inflate the makespan bound above C_max.
            makespan_bound = (
                float(math.floor(scalarized_bound / divisor)) if divisor > 1.0 else scalarized_bound
            )
            # Q3: only claim makespan-minute units when the minimized objective
            # actually bounds makespan (weighted-sum, or makespan minimized
            # directly). In epsilon_primary mode with a non-makespan primary the
            # objective is primary*(H+1)+makespan, so the dual bound is in
            # scalarized units, not minutes — label it honestly and do not
            # expose a spurious best_objective_bound as a makespan bound.
            metadata["objective_components"] = {
                "makespan_minutes": objective.makespan_minutes,
                "total_setup_minutes": objective.total_setup_minutes,
                "total_material_loss": objective.total_material_loss,
                "total_tardiness_minutes": objective.total_tardiness_minutes,
            }
            metadata["scalarized_objective_bound"] = scalarized_bound
            if bound_is_makespan:
                metadata["best_objective_bound"] = makespan_bound
                metadata["objective_bound_units"] = "makespan_minutes"
            else:
                metadata["best_objective_bound"] = scalarized_bound
                metadata["objective_bound_units"] = "scalarized_objective"

        return assignments, objective, metadata

    def solve(self, problem: ScheduleProblem, **kwargs: Any) -> ScheduleResult:
        """Build, solve and extract one CP-SAT model (pipeline below)."""
        cfg = _CpSatSolveConfig.from_kwargs(kwargs)
        t0 = time.monotonic()
        build = self._build_model(problem, cfg)
        if cfg.enable_symmetry_breaking:
            _add_machine_symmetry_breaking(build, cfg.frozen_assignments)
        warm_start = self._warm_start_assignments(problem, build, cfg)
        hint_count = _add_warm_start_hints(problem, build, warm_start)
        solver = cp_model.CpSolver()
        effective_sat_parameters = _apply_sat_parameter_overrides(
            solver,
            time_limit_s=cfg.time_limit_s,
            random_seed=cfg.random_seed,
            num_workers=cfg.num_workers,
            determinism=cfg.determinism,
            overrides=cfg.sat_parameter_overrides,
        )
        status_code = solver.solve(build.model)
        result_status = _STATUS_MAP.get(status_code, SolverStatus.TIMEOUT)
        # N1 (audit v3): under a deterministic mode the search must stop on the
        # machine-independent deterministic budget, not on the wall cap. If the
        # result was not proven (OPTIMAL/INFEASIBLE) and the wall safety ended
        # the search, the schedule is NOT reproducible on this host: surface it.
        determinism_violated = False
        if cfg.determinism in _DETERMINISTIC_MODES and result_status not in (
            SolverStatus.OPTIMAL,
            SolverStatus.INFEASIBLE,
        ):
            determinism_violated = _wall_cap_ended_search(solver, effective_sat_parameters)
        assignments, objective, metadata = self._extract_build_solution(
            build, solver, result_status, cfg
        )
        metadata.update(
            _run_metadata(
                build,
                cfg,
                solver,
                warm_started=warm_start is not None and not build.virtual_to_original,
                hint_count=hint_count,
                determinism_violated=determinism_violated,
                effective_sat_parameters=effective_sat_parameters,
            )
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return stamp_honest_coverage(
            problem,
            ScheduleResult(
                solver_name=self.name,
                status=result_status,
                error_category=(
                    SolverErrorCategory.INTERNAL_ERROR
                    if status_code == cp_model.MODEL_INVALID
                    else SolverErrorCategory.NONE
                ),
                assignments=assignments,
                objective=objective,
                duration_ms=elapsed_ms,
                random_seed=int(effective_sat_parameters["random_seed"]),
                metadata=metadata,
            ),
        )

    def _build_model(self, problem: ScheduleProblem, cfg: _CpSatSolveConfig) -> _CpSatBuild:
        """Variables, temporal bounds, machine/aux resources and the objective."""
        model = cp_model.CpModel()
        solve_problem, virtual_to_original = self._virtualize_parallel_work_centers(problem)
        # P1-4: frozen assignments reference ORIGINAL work centers, not the
        # virtual lanes created for max_parallel > 1 — refuse instead of
        # silently dropping them (a lane mapping is a future enhancement).
        if cfg.frozen_assignments and virtual_to_original:
            raise ValueError(
                "frozen_assignments are not supported together with max_parallel>1 "
                "work-center lane virtualization: the frozen intervals reference the "
                "original work centers, not the virtual lanes. Provide a single-lane "
                "instance or omit frozen_assignments (P1-4)."
            )
        context_ops_by_id = _frozen_context_ops(solve_problem, cfg)
        # F8 (audit v4): floor is the CONSERVATIVE direction — every start/end
        # var is bounded by `horizon`, so extracted datetimes never exceed
        # planning_horizon_end (the checker's HORIZON_BOUND stays safe).
        horizon = int(
            (
                solve_problem.planning_horizon_end - solve_problem.planning_horizon_start
            ).total_seconds()
            / 60
        )
        build = _CpSatBuild(
            model=model,
            solve_problem=solve_problem,
            virtual_to_original=virtual_to_original,
            horizon=horizon,
            eligible_by_op={
                operation.id: (
                    operation.eligible_wc_ids
                    if operation.eligible_wc_ids
                    else [work_center.id for work_center in solve_problem.work_centers]
                )
                for operation in solve_problem.operations
            },
        )
        build.mode_vars, build.mode_load, build.mode_choices = build_presence_intervals(
            model,
            solve_problem,
            build.eligible_by_op,
            {work_center.id: work_center for work_center in solve_problem.work_centers},
            horizon,
            build.starts,
            build.ends,
            build.intervals,
            build.presences,
            build.selected_starts,
            build.selected_ends,
        )
        _add_operation_time_bounds(
            model,
            solve_problem,
            build.selected_starts,
            build.selected_ends,
            frozen_predecessor_end_offsets=cfg.frozen_predecessor_end_offsets,
            release_offset_by_op=_release_offsets(solve_problem),
        )
        self._add_resources(build, cfg, context_ops_by_id)
        return build

    def _add_resources(
        self, build: _CpSatBuild, cfg: _CpSatSolveConfig, context_ops_by_id: dict[Any, Any]
    ) -> None:
        """Calendars, machine sequencing (SDST circuit), aux cumulatives, objective."""
        model, solve_problem = build.model, build.solve_problem
        lookups = _scaled_transition_lookups(
            solve_problem,
            material_loss_scale=cfg.material_loss_scale,
            energy_kwh_scale=cfg.energy_kwh_scale,
        )
        build.calendar_shifts = _add_calendar_shift_literals(
            model, solve_problem, build.starts, build.ends, build.presences, build.mode_choices
        )
        frozen_work = _FrozenWork(solve_problem, cfg, context_ops_by_id)
        terms = self._add_machine_sequences(build, lookups, frozen_work)
        build.terms = terms
        self._add_aux_pools(build, terms, frozen_work)
        build.makespan = model.new_int_var(0, build.horizon, "makespan")
        for operation in solve_problem.operations:
            model.add(build.makespan >= build.selected_ends[operation.id])
        build.objective = self._build_weighted_objective(
            model,
            solve_problem,
            build.horizon,
            build.makespan,
            terms,
            build.selected_ends,
            cfg.objective_weights,
            cfg.material_loss_scale,
            cfg.energy_kwh_scale,
            epsilon_constraints=cfg.epsilon_constraints,
            objective_mode=cfg.objective_mode,
            primary_objective=cfg.primary_objective,
        )

    @staticmethod
    def _warm_start_assignments(
        problem: ScheduleProblem, build: _CpSatBuild, cfg: _CpSatSolveConfig
    ) -> list[Assignment] | None:
        """Caller warm start, else an automatic greedy seed when it is sound."""
        if (
            cfg.auto_greedy_warm_start
            and cfg.warm_start_assignments is None
            and cfg.time_limit_s >= 5
            and not build.virtual_to_original
            and not any(operation.modes for operation in build.solve_problem.operations)
        ):
            from synaps.solvers.greedy_dispatch import GreedyDispatch

            greedy_result = GreedyDispatch().solve(problem)
            if greedy_result.assignments:
                return list(greedy_result.assignments)
        return cfg.warm_start_assignments

    def _extract_build_solution(
        self,
        build: _CpSatBuild,
        solver: cp_model.CpSolver,
        result_status: SolverStatus,
        cfg: _CpSatSolveConfig,
    ) -> tuple[list[Assignment], ObjectiveValues, dict[str, Any]]:
        objective_terms = build.objective
        assert objective_terms is not None
        (
            total_setup,
            total_material,
            total_tardiness,
            total_energy,
            secondary_bound,
            weights,
            scale,
            energy_scale,
        ) = objective_terms[:8]
        assignments, objective, metadata = self._extract_solution_and_objective(
            build.solve_problem,
            solver,
            result_status,
            build.eligible_by_op,
            build.starts,
            build.ends,
            build.presences,
            build.terms,
            build.makespan,
            total_setup,
            total_material,
            total_tardiness,
            total_energy,
            weights,
            scale,
            energy_scale,
            secondary_bound,
            # Q3: the default weighted-sum objective scales makespan by
            # secondary_bound; epsilon modes minimize makespan (or the primary)
            # directly, so the bound is already in its own units.
            makespan_bound_divisor=(
                float(secondary_bound)
                if cfg.objective_mode == "weighted_sum" and not cfg.epsilon_constraints
                else 1.0
            ),
            # The dual bound is a makespan bound only when the minimized
            # objective is makespan (weighted-sum, epsilon-constraint, or
            # epsilon_primary with primary == makespan).
            bound_is_makespan=(
                cfg.objective_mode != "epsilon_primary" or cfg.primary_objective == "makespan"
            ),
            mode_vars=build.mode_vars,
        )
        for assignment in assignments:
            # Only a machine that was split has lanes to name: work side by
            # side on one that was not would all claim the same lane.
            original = build.virtual_to_original.get(assignment.work_center_id)
            if original is not None:
                assignment.lane_id = assignment.work_center_id
                assignment.work_center_id = original
        return assignments, objective, metadata


_STATUS_MAP = {
    cp_model.OPTIMAL: SolverStatus.OPTIMAL,
    cp_model.FEASIBLE: SolverStatus.FEASIBLE,
    cp_model.INFEASIBLE: SolverStatus.INFEASIBLE,
    cp_model.MODEL_INVALID: SolverStatus.ERROR,
}


@dataclass(frozen=True, slots=True)
class _CpSatSolveConfig:
    """Typed view of the ``CpSatSolver.solve`` keyword surface (historical defaults)."""

    time_limit_s: float
    random_seed: int
    num_workers: int
    determinism: str
    sat_parameter_overrides: Any
    auto_greedy_warm_start: bool
    objective_weights: dict[str, Any]
    material_loss_scale: int
    energy_kwh_scale: int
    epsilon_constraints: dict[str, int] | None
    objective_mode: str
    primary_objective: str
    warm_start_assignments: list[Assignment] | None
    frozen_assignments: list[Assignment]
    frozen_predecessor_end_offsets: dict[Any, int]
    frozen_context_operations: list[Any]
    frozen_aux_requirements: list[Any]
    enable_symmetry_breaking: bool

    @classmethod
    def from_kwargs(cls, kwargs: dict[str, Any]) -> _CpSatSolveConfig:
        determinism = str(kwargs.get("determinism", "strict"))
        if determinism not in (*_DETERMINISTIC_MODES, "fast"):
            raise ValueError(
                f"determinism must be 'strict', 'strict-parallel' or 'fast', got {determinism!r}"
            )
        return cls(
            # Audit 2026-10 (A-10): float, not int — int(0.5) == 0 stopped the
            # search before it started (and a 2.7 s budget became 2 s).
            time_limit_s=float(kwargs.get("time_limit_s", 30)),
            random_seed=int(kwargs.get("random_seed", 42)),
            num_workers=int(kwargs.get("num_workers", 8)),
            determinism=determinism,
            sat_parameter_overrides=kwargs.get("sat_parameters"),
            auto_greedy_warm_start=bool(kwargs.get("auto_greedy_warm_start", True)),
            objective_weights=dict(kwargs.get("objective_weights", {})),
            material_loss_scale=int(kwargs.get("material_loss_scale", 1000)),
            energy_kwh_scale=int(kwargs.get("energy_kwh_scale", 1000)),
            epsilon_constraints=kwargs.get("epsilon_constraints"),
            objective_mode=str(kwargs.get("objective_mode", "weighted_sum")),
            primary_objective=str(kwargs.get("primary_objective", "makespan")),
            warm_start_assignments=kwargs.get("warm_start_assignments"),
            frozen_assignments=list(kwargs.get("frozen_assignments") or []),
            frozen_predecessor_end_offsets={
                op_id: int(offset)
                for op_id, offset in dict(kwargs.get("frozen_predecessor_end_offsets", {})).items()
            },
            frozen_context_operations=list(kwargs.get("frozen_context_operations") or []),
            frozen_aux_requirements=list(kwargs.get("frozen_aux_requirements") or []),
            enable_symmetry_breaking=bool(kwargs.get("enable_symmetry_breaking", False)),
        )


@dataclass
class _CpSatBuild:
    """Model handles shared by the build, hint, solve and extraction steps."""

    model: cp_model.CpModel
    solve_problem: ScheduleProblem
    virtual_to_original: dict[UUID, UUID]
    horizon: int
    eligible_by_op: dict[Any, list[Any]]
    starts: dict[tuple[Any, Any], Any] = field(default_factory=dict)
    ends: dict[tuple[Any, Any], Any] = field(default_factory=dict)
    intervals: dict[tuple[Any, Any], Any] = field(default_factory=dict)
    presences: dict[tuple[Any, Any], Any] = field(default_factory=dict)
    selected_starts: dict[Any, Any] = field(default_factory=dict)
    selected_ends: dict[Any, Any] = field(default_factory=dict)
    mode_vars: dict[Any, list[tuple[str, Any]]] = field(default_factory=dict)
    mode_load: dict[Any, list[tuple[Any, OperationMode]]] = field(default_factory=dict)
    mode_choices: dict[tuple[Any, Any], list[tuple[OperationMode, Any]]] = field(
        default_factory=dict
    )
    calendar_shifts: dict[tuple[Any, Any], list[tuple[int, int, Any]]] = field(default_factory=dict)
    terms: _SdstTerms = field(default_factory=_SdstTerms)
    makespan: Any = None
    objective: tuple[Any, ...] | None = None


def _frozen_context_ops(solve_problem: ScheduleProblem, cfg: _CpSatSolveConfig) -> dict[Any, Any]:
    """Operations visible to frozen SDST arcs; refuse frozen work without context."""
    context_ops_by_id: dict[Any, Any] = {op.id: op for op in solve_problem.operations}
    for operation in cfg.frozen_context_operations:
        context_ops_by_id.setdefault(operation.id, operation)
    missing = [
        assignment.operation_id
        for assignment in cfg.frozen_assignments
        if assignment.operation_id not in context_ops_by_id
    ]
    if missing:
        raise ValueError(
            "frozen_assignments require frozen_context_operations covering "
            f"missing ops {missing[:5]}"
            f"{'...' if len(missing) > 5 else ''} "
            "(Wave 12 / C12-1)."
        )
    return context_ops_by_id


def _release_offsets(solve_problem: ScheduleProblem) -> dict[Any, int]:
    """M1 / F8: CEIL release + earliest-start offsets on the integer-minute grid.

    ``int()`` admitted starts up to 59.999 s before the release (release at
    H0+1.5 min -> offset 1 -> RELEASE_DATE_VIOLATION); ceil lands on the first
    grid point that is not before the release.
    """
    orders_by_id = {order.id: order for order in solve_problem.orders}
    release_offset_by_op: dict[Any, int] = {}
    for operation in solve_problem.operations:
        order = orders_by_id.get(operation.order_id)
        offset = math.ceil(
            operation_earliest_offset_minutes(
                operation, order, solve_problem.planning_horizon_start
            )
        )
        if offset > 0:
            release_offset_by_op[operation.id] = offset
    return release_offset_by_op


def _machine_symmetry_classes(
    solve_problem: ScheduleProblem,
    eligible_ops_by_wc: dict[Any, frozenset[Any]],
    frozen_assignments: list[Assignment],
) -> list[list[Any]]:
    """Groups of genuinely interchangeable machines (P0-2 / H4).

    Identical capability group, speed, lanes, shift calendar, setup rows,
    eligible-operation sets and per-machine duration overrides; machines
    carrying frozen work are never interchangeable.
    """
    setup_rows_by_wc: dict[Any, list[tuple[Any, Any, int, float, float]]] = {}
    for entry in solve_problem.setup_matrix:
        setup_rows_by_wc.setdefault(entry.work_center_id, []).append(
            (
                entry.from_state_id,
                entry.to_state_id,
                entry.setup_minutes,
                entry.material_loss,
                entry.energy_kwh,
            )
        )
    frozen_wc_ids = {assignment.work_center_id for assignment in frozen_assignments}
    classes: dict[tuple[Any, ...], list[Any]] = {}
    for work_center in solve_problem.work_centers:
        if work_center.id in frozen_wc_ids:
            continue
        override_signature = tuple(
            sorted(
                (str(operation.id), int(minutes))
                for operation in solve_problem.operations
                for minutes in (operation.machine_duration_overrides.get(work_center.id),)
                if minutes is not None
            )
        )
        setup_signature = tuple(
            sorted(setup_rows_by_wc.get(work_center.id, []), key=lambda r: (str(r[0]), str(r[1])))
        )
        class_key = (
            work_center.capability_group,
            work_center.speed_factor,
            work_center.max_parallel,
            tuple(
                open_shift_spans(work_center.calendar, solve_problem.planning_horizon_start) or ()
            )
            if work_center.calendar
            else None,
            setup_signature,
            eligible_ops_by_wc[work_center.id],
            override_signature,
        )
        classes.setdefault(class_key, []).append(work_center)
    return [members for members in classes.values() if len(members) >= 2]


def _add_machine_symmetry_breaking(
    build: _CpSatBuild, frozen_assignments: list[Assignment]
) -> None:
    """Load-ordering cut ``sum(presence_A) >= sum(presence_B)`` within each class.

    Sound only between genuinely interchangeable machines: any schedule of A
    must be transferable wholesale onto B (the old (group, speed) grouping cut
    the optimum whenever an op was eligible on A but not B — P0-2).
    """
    solve_problem, presences = build.solve_problem, build.presences
    eligible_ops_by_wc: dict[Any, frozenset[Any]] = {
        work_center.id: frozenset(
            operation.id
            for operation in solve_problem.operations
            if work_center.id in build.eligible_by_op[operation.id]
        )
        for work_center in solve_problem.work_centers
    }
    for members in _machine_symmetry_classes(solve_problem, eligible_ops_by_wc, frozen_assignments):
        for work_center_a, work_center_b in itertools.pairwise(members):
            # Eligible sets are identical within a class.
            presences_a = [
                presences[(op_id, work_center_a.id)]
                for op_id in eligible_ops_by_wc[work_center_a.id]
                if (op_id, work_center_a.id) in presences
            ]
            presences_b = [
                presences[(op_id, work_center_b.id)]
                for op_id in eligible_ops_by_wc[work_center_b.id]
                if (op_id, work_center_b.id) in presences
            ]
            if presences_a and presences_b:
                build.model.add(sum(presences_a) >= sum(presences_b))


def _add_warm_start_hints(
    problem: ScheduleProblem, build: _CpSatBuild, warm_start: list[Assignment] | None
) -> int:
    """Presence + start hints from a warm start (skipped on virtual lanes)."""
    if not warm_start or build.virtual_to_original:
        return 0
    hint_count = 0
    hint_by_operation = {assignment.operation_id: assignment for assignment in warm_start}
    for operation in build.solve_problem.operations:
        hint = hint_by_operation.get(operation.id)
        if hint is None:
            continue
        start_offset = int(
            (hint.start_time - problem.planning_horizon_start).total_seconds() / 60.0
        )
        start_offset = max(0, min(start_offset, build.horizon))
        for work_center_id in build.eligible_by_op[operation.id]:
            is_assigned = work_center_id == hint.work_center_id
            build.model.add_hint(build.presences[(operation.id, work_center_id)], int(is_assigned))
            hint_count += 1
            if is_assigned:
                build.model.add_hint(build.starts[(operation.id, work_center_id)], start_offset)
                hint_count += 1
    return hint_count


def _run_metadata(
    build: _CpSatBuild,
    cfg: _CpSatSolveConfig,
    solver: cp_model.CpSolver,
    *,
    warm_started: bool,
    hint_count: int,
    determinism_violated: bool,
    effective_sat_parameters: dict[str, Any],
) -> dict[str, Any]:
    objective_terms = build.objective
    assert objective_terms is not None
    bigm_degraded, weight_scale = objective_terms[8], objective_terms[9]
    virtual = build.virtual_to_original
    return {
        "objective_mode": cfg.objective_mode,
        "primary_objective": cfg.primary_objective,
        "epsilon_constraints": dict(cfg.epsilon_constraints or {}),
        "auto_greedy_warm_start": cfg.auto_greedy_warm_start,
        "warm_started": warm_started,
        "hint_count": hint_count,
        "symmetry_breaking": cfg.enable_symmetry_breaking,
        "determinism": cfg.determinism,
        "determinism_violated": determinism_violated,
        # Audit 2026-10: raw stop telemetry so a reader can see WHICH limit
        # ended the search (deterministic vs wall) without re-running.
        "cpsat_deterministic_time": round(float(solver.deterministic_time), 6),
        "cpsat_wall_time_s": round(float(solver.wall_time), 6),
        "objective_bigm_overflow_degraded": bigm_degraded,
        **({"objective_weight_scale": weight_scale} if weight_scale != 1 else {}),
        "calendar_encoded": bool(build.calendar_shifts),
        "sat_parameters": effective_sat_parameters,
        "parallel_virtualization": {
            "enabled": bool(virtual),
            "virtual_lane_count": len(virtual),
            "original_parallel_work_centers": len(set(virtual.values())),
        },
    }
