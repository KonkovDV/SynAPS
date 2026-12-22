"""Checker and solvers against an exhaustive search over tiny shops.

Lanes, changeovers, shifts, pools, windows and releases are each covered
elsewhere on their own. The defects of the 2026-12 audit sat where two of them
meet, so here every shop mixes them (``tests/_tiny_shop.py``) and the truth comes
from trying every start on every lane.
"""

from __future__ import annotations

import random
from functools import cache
from typing import Any

import pytest

from synaps.model import ScheduleResult, SolverStatus
from synaps.solvers.cpsat_solver import CpSatSolver
from synaps.solvers.feasibility_checker import FeasibilityChecker, proven_hard_violations
from synaps.solvers.incremental_repair import IncrementalRepair
from synaps.solvers.registry import create_solver
from tests._tiny_shop import (
    Plan,
    Shop,
    as_plan,
    as_problem,
    as_rows,
    job_id,
    makespan_of,
    other_lanes,
    random_shop,
    shortest_plan,
    why_illegal,
)

_PUBLISHED = {SolverStatus.OPTIMAL, SolverStatus.FEASIBLE}
#: Seeds in portions, so that a failure names a small one and xdist can spread them.
_PORTIONS = [range(first, first + 25) for first in range(0, 300, 25)]


@cache
def _shop(seed: int) -> tuple[Shop, Plan | None]:
    shop = random_shop(seed)
    return shop, shortest_plan(shop)


def _portion_id(seeds: range) -> str:
    return f"seeds {seeds.start}-{seeds.stop - 1}"


@pytest.mark.parametrize("symmetry", [False, True], ids=["plain", "symmetry-broken"])
@pytest.mark.parametrize("seeds", _PORTIONS, ids=_portion_id)
def test_the_exact_model_finds_every_optimum(seeds: range, symmetry: bool) -> None:
    for seed in seeds:
        shop, best = _shop(seed)
        result = CpSatSolver().solve(
            as_problem(shop), time_limit_s=20, num_workers=1, enable_symmetry_breaking=symmetry
        )
        if best is None:
            assert result.status == SolverStatus.INFEASIBLE, seed
            continue
        assert result.status == SolverStatus.OPTIMAL, seed
        plan = as_plan(shop, result.assignments)
        assert why_illegal(shop, plan) == "", seed
        assert makespan_of(shop, plan) == makespan_of(shop, best), seed
        assert result.objective.makespan_minutes == makespan_of(shop, best), seed


_SMALL_ALNS = {"max_iterations": 12, "min_destroy": 1, "max_destroy": 3, "time_limit_s": 10}
#: The global cover normally waits for 10 000 operations.
_SMALL_COVER = {"global_greedy_cover_min_ops": 1, "time_limit_s": 10}
#: Configuration, its settings for a tiny shop, number of shops, and the least
#: share of the solvable ones it has to solve.
_HEURISTICS: dict[str, tuple[str, dict[str, Any], int, float]] = {
    "greedy": ("GREED", {}, 300, 0.85),
    "beam": ("BEAM-3", {}, 200, 0.95),
    "alns-exact-repair": ("ALNS-300", _SMALL_ALNS, 100, 0.95),
    "alns-greedy-repair": ("ALNS-300", {**_SMALL_ALNS, "use_cpsat_repair": False}, 200, 0.95),
    "lbbd": ("LBBD-10", {"time_limit_s": 10}, 60, 0.95),
    "lbbd-hd": ("LBBD-5-HD", {"time_limit_s": 10, "num_workers": 1}, 60, 0.95),
    "rhc-greedy": ("RHC-GREEDY", {"time_limit_s": 10}, 300, 0.85),
    "rhc-alns": ("RHC-ALNS", {"time_limit_s": 10}, 200, 0.95),
    "rhc-cpsat": ("RHC-CPSAT", {"time_limit_s": 10}, 200, 1.0),
    "cover-fifo": ("RHC-GREEDY-COVER", _SMALL_COVER, 300, 0.85),
    "cover-atcs": ("RHC-GREEDY-COVER", {**_SMALL_COVER, "cover_ready_rule": "atcs"}, 300, 0.85),
}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("name", _HEURISTICS)
def test_what_a_heuristic_publishes_is_legal_and_it_rarely_gives_up(name: str) -> None:
    config, settings, count, share = _HEURISTICS[name]
    solvable = solved = 0
    for seed in range(count):
        shop, best = _shop(seed)
        solver, kwargs = create_solver(config)
        result = solver.solve(as_problem(shop), **{**kwargs, **settings})
        solvable += best is not None
        if result.status not in _PUBLISHED:
            continue
        solved += 1
        assert best is not None, f"seed {seed}: a plan where none exists"
        plan = as_plan(shop, result.assignments)
        assert len(plan) == len(shop.jobs), seed
        assert why_illegal(shop, plan) == "", seed
        assert makespan_of(shop, plan) >= makespan_of(shop, best), seed
        if result.status == SolverStatus.OPTIMAL:
            assert makespan_of(shop, plan) == makespan_of(shop, best), seed
    assert solved >= share * solvable, f"{solved} of {solvable} shops solved"


def _variations(shop: Shop, plan: Plan, rng: random.Random) -> list[Plan]:
    """The plan, and the plan with one or two jobs moved a little."""
    plans = [plan]
    for _ in range(12):
        other = dict(plan)
        for _ in range(rng.randint(1, 2)):
            job = rng.choice(list(other))
            machine, lane, start = other[job]
            if rng.random() < 0.3:
                machine = rng.choice(list(shop.jobs[job].minutes))
                lane = rng.randrange(shop.machines[machine][0])
            other[job] = (machine, lane, max(0, start + rng.randint(-2, 2)))
        plans.append(other)
    return plans


@pytest.mark.parametrize("seeds", _PORTIONS, ids=_portion_id)
def test_the_checker_gives_the_verdict_of_the_judge(seeds: range) -> None:
    checker = FeasibilityChecker()
    for seed in seeds:
        shop, best = _shop(seed)
        if best is None:
            continue
        problem = as_problem(shop)
        for plan in _variations(shop, best, random.Random(seed)):
            named = proven_hard_violations(
                checker.check(problem, as_rows(shop, plan), exhaustive=True)
            )
            assert bool(named) == bool(why_illegal(shop, plan)), (seed, plan, named)
            # Without lane names a plan is legal when some choice of lanes is.
            nameless = proven_hard_violations(
                checker.check(problem, as_rows(shop, plan, name_lanes=False), exhaustive=True)
            )
            lawful = any(why_illegal(shop, other) == "" for other in other_lanes(shop, plan))
            assert bool(nameless) != lawful, (seed, plan, nameless)


def _repair(shop: Shop, best: Plan, freed: set[int], **kwargs: Any) -> ScheduleResult:
    base = as_rows(shop, best, name_lanes=kwargs.pop("name_lanes", True))
    before = [row.model_copy() for row in base]
    result = IncrementalRepair().solve(
        as_problem(shop),
        base_assignments=base,
        disrupted_op_ids=[job_id(job) for job in freed],
        radius=0,
        **kwargs,
    )
    assert base == before, "the plan of the caller was modified"
    return result


@pytest.mark.parametrize("notary", ["exhaustive", "delta", "shadow"])
def test_a_repair_completes_what_can_be_completed(notary: str) -> None:
    for seed in range(120):
        shop, best = _shop(seed)
        if best is None:
            continue
        rng = random.Random(seed)
        freed = set(rng.sample(sorted(best), rng.randint(1, len(best))))
        result = _repair(shop, best, freed, notary=notary, name_lanes=seed % 2 == 0)
        assert result.status == SolverStatus.FEASIBLE, (seed, freed)
        assert not result.metadata["notary_mismatch"], (seed, freed)
        plan = as_plan(shop, result.assignments)
        assert why_illegal(shop, plan) == "", (seed, freed)
        for job in set(best) - freed:
            assert plan[job][0] == best[job][0] and plan[job][2] == best[job][2], (seed, freed)
