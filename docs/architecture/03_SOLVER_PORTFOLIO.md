# 03 — Hybrid Solver Portfolio

> **Scope**: Current deterministic solver portfolio, dispatch regimes, LBBD decomposition, bounded repair, and explicitly marked target ML/XAI layers.

<details><summary>🇷🇺 Краткое описание</summary>

Детерминированный портфель решателей: от жадных эвристик (миллисекунды) до точных CP-SAT и LBBD/LBBD-HD решателей (секунды-минуты). Портфель автоматически выбирает стратегию в зависимости от режима и масштаба задачи. Logic-Based Benders Decomposition (LBBD) разделяет глобальное назначение и точное секвенсирование узких мест. ML-advisory, XAI и model-governance слои ниже описаны только как target architecture и не являются текущим runtime в этом репозитории.
</details>

---

## 1. Architectural Principle: Deterministic Kernel + Explicit Roadmap Boundary

```
┌─────────────────────────────────────────────────┐
│        [Target] Operator UX / Human Override     │
│      (review, edit, and accept returned diff)    │
├─────────────────────────────────────────────────┤
│      [Target] Explanation and audit surfaces     │
│   (routing reasons, diffs, richer future XAI)    │
├─────────────────────────────────────────────────┤
│        [Target] Advisory ML / RL hints           │
│   (ranking, parameter hints, bounded guidance)   │
├─────────────────────────────────────────────────┤
│             Incremental Repair Engine            │
│     (local subgraph repair, freeze unaffected)   │
├─────────────────────────────────────────────────┤
│                Exact Solver Layer                │
│      (CP-SAT, LBBD, LBBD-HD, Pareto Slice)      │
├─────────────────────────────────────────────────┤
│           Constructive Heuristic Layer           │
│     (GREED/ATCS dispatching, serial SGS)        │
└─────────────────────────────────────────────────┘
```

Current repository truth: the standalone runtime ships the constructive heuristic layer, the exact solver layer, bounded repair, the independent feasibility validator, and a thin TypeScript contract BFF. Sections 6-9 describe target or research surfaces and are not live runtime claims.

**Iron rule**: any future ML surface may only advise; deterministic solvers execute. No advisory output may bypass the feasibility checker.

---

## 2. Solver Portfolio — Operational Regimes

The **Solver Router** selects one standalone solver configuration based on operational context, size, and latency budget. Incremental repair is a separate runtime surface used when an existing schedule is already available.

| Regime | Trigger | Solver Chain | Latency | Quality |
|--------|---------|-------------|---------|---------|
| **NOMINAL** | Default planning cycle | `CPSAT-10`→`CPSAT-30`→`LBBD-10`→`ALNS-300`/`ALNS-500` (≤10K with latency)→`RHC-GREEDY-COVER` (>10K, including 50K+/100K with 10+ min) | 10–1800 s | exact-first below 10K; rolling-horizon coverage above |
| **RUSH_ORDER** | Priority order injection | `CPSAT-10` for small windows, otherwise `GREED`; repair API handles schedule-aware patching | < 1–10 s | bounded |
| **BREAKDOWN** | Machine failure event | `CPSAT-10` for small windows, otherwise `GREED`; repair API handles local repair | < 1–10 s | bounded |
| **MATERIAL_SHORTAGE** | Inventory alarm | `CPSAT-30`, `LBBD-5`, or `LBBD-10-HD` | 30–300 s | exact on constrained subproblems |
| **INTERACTIVE** | Low-latency operator feedback | `GREED` | < 1 s | feasible-first |
| **WHAT_IF** | Scenario analysis, no commit | `CPSAT-EPS-SETUP-110`, `CPSAT-30`, `LBBD-10`, or `LBBD-10-HD` depending on size and setup sensitivity | 30–300 s | trade-off exploration |

---


### 2.1. Implementation Evidence — Code Line Counts

Measured line counts, 2026-10-25 snapshot after T-05 / T-06 (`wc -l`; regenerate rather than hand-edit).

| Component | Source File | LOC | Primary Algorithm |
|-----------|------------|-----|-------------------|
| **CP-SAT Exact Solver** | `synaps/solvers/cpsat_solver.py` | 1 889 | Optional intervals + `AddCircuit` (SDST) + NoOverlap/Cumulative (ARC); modes; calendars |
| **LBBD Decomposition** | `synaps/solvers/lbbd_solver.py` | 1 392 | HiGHS MIP master (unique assignment + capacity relaxation with a safe transition floor) + CP-SAT subproblems + full-assignment no-goods (only when every cluster subproblem reached optimality status). The setup-cost / machine-TSP / load-balance / critical-path cuts were REMOVED in 2026-07 (S1/S3 invalid-bound findings); `_LbbdRun` engine. Opt-in `sound_cuts` (T-06, `_lbbd_sound.py`): valid master rows — chains, anchored head/tail energy, state entry/exit setups, metric-closure state paths — so the no-good-free master bound is a valid lower bound. Master pieces shared with LBBD-HD in `_lbbd_master.py`; a merged schedule becomes the incumbent only when the notary reports `proven_hard_violations = ∅` |
| **LBBD-HD (Parallel)** | `synaps/solvers/lbbd_hd_solver.py` | 1 602 | Hierarchical LBBD + process-pool subproblems + topological post-assembly; after that pass, occupancy that left a published shift is moved into the next shift that holds it (`seal_post_assembly_calendar`). Empty calendars are not retimed. `_LbbdHdRun` engine |
| **Greedy ATCS / Beam** | `synaps/solvers/greedy_dispatch.py` | 1 087 | Log-space ATCS priority index; serial schedule generation. Each step rebuilds the ready set and scores every (ready op × eligible machine) pair, so the worst case is $O(N^2 \bar{E})$ slot searches, not $O(N \log N)$ |
| **Pareto Slice** | `synaps/solvers/pareto_slice_solver.py` | 294 | Two-stage $\varepsilon$-constraint (makespan-then-secondary) |
| **Incremental Repair** | `synaps/solvers/incremental_repair.py` | 527 | Neighbourhood radius + greedy fallback + micro-CP-SAT |
| **Portfolio Router** | `synaps/solvers/router.py` | 517 | Deterministic regime×size→config decision tree |
| **FeasibilityChecker** | `synaps/solvers/feasibility_checker.py` | 1 423 | Independent notary (10 constraint classes); since 2026-10 the calendar checks derive setup windows and held aux resources instead of trusting solver stamps |
| **RHC Solver** | `synaps/solvers/rhc/` package | 7 834 | Rolling-horizon decomposition; `_RhcRun` engine + typed `RhcRunConfig` |
| **ALNS Solver** | `synaps/solvers/alns_solver.py` (+ `_alns_config.py`) | 4 779 | 7 destroy operators (random / worst / related / machine_segment / precedence_chain / critical_path / due_pressure) + greedy or micro-CP-SAT repair + SA + roulette or UCB1 selection; `_AlnsRun` engine. `critical_path` is the realized disjunctive graph in Canonical Form (zero-slack chain, then other critical activities, then a same-lane neighbour); it is not the processing-time chain inside the makespan lower bound |
| **Graph Partitioning** | `synaps/solvers/partitioning.py` | 268 | Coarsening (BFS ARC-affinity) + FFD bin packing + refinement |
| **Solver Registry** | `synaps/solvers/registry.py` | 456 | 25 named solver configs |
| **Data Model** | `synaps/model.py` | 655 | Pydantic v2 schema + cross-reference validator |
| **Control-Plane BFF** | `control-plane/src/*.ts` | 4 015 | Fastify + OpenAPI/AJV + Python bridge (TypeScript) |

### 2.2. Solver Registry — 25 named solver configs (registry.py)

The `SolverRegistry` (`registry.py`) provides named profiles used by the Portfolio Router:

| Profile | Solver Class | Time Limit | Iterations | Use Case |
|---------|-------------|------------|------------|----------|
| `GREED` | GreedyDispatch | 120 s | — | Instant constructive plan (fail-closed time box; was unbounded, KI-N2) |
| `GREED-K1-3` | GreedyDispatch | 120 s | — | Constructive heuristic with longer tardiness look-ahead |
| `BEAM-3` | BeamSearchDispatch | — | width=3 | Filtered beam search for SDST-sensitive instances |
| `BEAM-5` | BeamSearchDispatch | — | width=5 | Extended beam search for complex SDST matrices |
| `CPSAT-10` | CpSatSolver | 10 s | — | Small instances ($\leq 20$ ops) |
| `CPSAT-30` | CpSatSolver | 30 s | — | Medium instances ($\leq 120$ ops) |
| `CPSAT-120` | CpSatSolver | 120 s | — | Long-budget exact |
| `CPSAT-EPS-SETUP-110` | ParetoSliceCpSat | 30 s | stage1=10 s | $\varepsilon$-constraint on setup cost |
| `CPSAT-EPS-TARD-110` | ParetoSliceCpSat | 30 s | stage1=10 s | $\varepsilon$-constraint on tardiness |
| `CPSAT-EPS-MATERIAL-110` | ParetoSliceCpSat | 30 s | stage1=10 s | $\varepsilon$-constraint on material loss |
| `LBBD-5` | LbbdSolver | 30 s | 5 | Medium decomposition |
| `LBBD-10` | LbbdSolver | 60 s | 10 | Full decomposition |
| `LBBD-5-HD` | LbbdHdSolver | 120 s | 5 | Industrial ($\leq 50$K ops) |
| `LBBD-10-HD` | LbbdHdSolver | 300 s | 10 | Large factory |
| `LBBD-20-HD` | LbbdHdSolver | 600 s | 20 | Extreme (50K+ ops, experimental — use RHC-GREEDY-COVER as the validated coverage path) |
| `ALNS-300` | AlnsSolver | 120 s | 300 | Metaheuristic for 1K–10K ops |
| `ALNS-500` | AlnsSolver | 300 s | 500 | Metaheuristic for ≤10K ops with a 5+ minute budget. **Not** a coverage route when the instance has per-op windows or a machine calendar (KI-N1: 5k night analog scheduled 0 ops). |
| `ALNS-1000` | AlnsSolver | 600 s | 1000 | Extended ALNS for 50K+ ops |
| `RHC-ALNS` | RhcSolver (ALNS inner) | 600 s | 8h windows | Explicit refine profile; not the auto-route at 50K–100K+ |
| `RHC-CPSAT` | RhcSolver (CP-SAT inner) | 300 s | 8h windows | Temporal decomposition with exact per-window solve |
| `RHC-GREEDY` | RhcSolver (Greedy inner) | 120 s | 8h windows | Fast temporal decomposition baseline for 100K+ ops |
| `RHC-GREEDY-COVER` | RhcSolver (coverage preset) | 1800 s | global list schedule | Validated coverage path for 10K–500K ops (see the hashed COVER ladder evidence) |
| `RHC-ALNS-100K` | RhcSolver (ALNS inner, search-entry) | 600 s | 5h windows | Explicit 100K search-entry profile |
| `RHC-ALNS-SEARCH-COVER` | RhcSolver (ALNS inner + pace guard) | 600 s | 6h windows | Search-active geometry with a deterministic coverage-pace guard |
| `CPSAT-PARETO-SKETCH-SETUP` | ParetoSliceCpSat | — | adaptive slices | Small setup-sensitive what-if Pareto sketch |

### 2.3. Portfolio Router — Deterministic Solver Selection Logic

The **Portfolio Router** (`router.py`) selects the solver profile using three inputs: **operational regime**, **time budget** (`preferred_max_latency_s`), and **instance size** ($N$ = number of operations).

```
Routing Decision Tree (simplified):

If latency ≤ 1 s                  → GREED
If regime == INTERACTIVE           → GREED
If regime == BREAKDOWN or RUSH_ORDER:
    If N ≤ 30                      → CPSAT-10
    Else                           → GREED
If regime == MATERIAL_SHORTAGE:
    If N ≤ 120                     → CPSAT-30
    If N ≤ 500                     → LBBD-5
    Else                           → LBBD-10-HD
If regime == WHAT_IF or exact_required:
    If N ≤ 40                      → CPSAT-10 or CPSAT-EPS-*
    If N ≤ 500                     → LBBD-10
    If N ≤ 50K                     → LBBD-10-HD
    Else                           → LBBD-20-HD
Default (NOMINAL):
    If N ≤ 20                      → CPSAT-10
    If N ≤ 120                     → CPSAT-30
    If N ≤ 500                     → LBBD-10
    If latency > 120s and N ≤ 10K  → ALNS-300
    If latency > 300s and N ≤ 10K  → ALNS-500
      (skipped when the instance has per-op windows or WorkCenter.calendar;
       those route to RHC-GREEDY — KI-N1)
    If N > 10K and N ≤ 50K         → RHC-GREEDY-COVER
      (with or without latency > 300s; rolling-horizon coverage)
    If latency > 600s and N > 50K  → RHC-GREEDY-COVER
      (`RHC-ALNS` / `RHC-ALNS-100K` remain explicit registry profiles)
    If N > 10K                     → RHC-GREEDY-COVER
      (native parallel SGS at ≥10k ops; model cap 500k operations)
    Else                           → LBBD-10-HD
      (`LBBD-20-HD` remains exact_required-only at 50K+; unvalidated as default)
```

The router is **deterministic** — same inputs always produce the same solver choice. No ML, no randomness. ALNS/RHC routes are only activated when the latency budget is generous and `exact_required` is not set; otherwise LBBD-HD remains the default large-scale path.


## 3. Logic-Based Benders Decomposition (LBBD)

Greedy heuristics based on priority rules (ATCS) are blind to bottlenecks. LBBD splits the problem into two cooperating layers:

```mermaid
flowchart LR
    MP["Master Problem<br/>(HiGHS MIP)<br/>Global assignment +<br/>energy tariff balancing"]
    SP["Sub-Problem<br/>(CP-SAT)<br/>Exact sequencing of<br/>2–3 bottleneck WCs"]
    MP -- "assignment decisions" --> SP
    SP -- "Benders cuts<br/>(infeasibility / optimality)" --> MP
    MP -- "iterate until<br/>convergence" --> SP
```

### Master Problem (Global Assignment)
- **Solver**: HiGHS v1.8+ (LP/MIP)
- **Decides**: Operation → WorkCenter assignment with relaxed timing and capacity bounds
- **Objective**: Minimize relaxed makespan and tighten lower bounds before exact sequencing
- **Scale**: All $N$ operations, all $M$ work centers — but relaxed (no sequencing detail)

### Sub-Problem (Bottleneck Sequencing)
- **Solver**: Google OR-Tools CP-SAT v9.10+
- **Decides**: Exact operation order on 2–3 bottleneck work centers
- **Constraints**: `NO_OVERLAP` intervals with SDST transition matrix, plus auxiliary resource capacity across setup and processing windows
- **Complexity reduction**: From $O((M!)^N)$ for the full operating network to solvable clusters of 50–200 operations

### Benders Cut Protocol
1. Master produces global assignment
2. Sub-problem attempts exact sequencing on bottleneck WCs
3. If infeasible → sub-problem generates a **no-good cut** (Benders cut) sent back to Master
4. If feasible but suboptimal → **capacity cuts** (Hooker & Ottosson 2003) tighten the makespan lower bound on the bottleneck machine
5. **Setup-cost cuts** propagate actual SDST costs from detailed sequencing back to the master relaxation
6. **Load-balance cuts** enforce $C_{\max} \geq \sum P / \text{cap}$ as a relaxation-free bound
7. Master re-solves with additional constraints
8. Iterate until convergence (typically 3–8 iterations, 1% optimality gap)

**Formal cut families:**

| # | Cut Family | Formal Expression | Trigger |
|---|-----------|-------------------|---------|
| 1 | Nogood | $\sum_{i \in S} (1 - x_{i,k_i}) \geq 1$ | Subproblem infeasible |
| 2 | Capacity | $C_{\max} \geq \text{LB}_k + \Delta_k$ | Local makespan exceeds relaxation |
| 3 | Setup-Cost | $\text{Setup}_{\text{total}} \geq \sum_{(i,j)} s_{ij}^k$ | Master missed actual SDST |
| 4 | Load-Balance | $C_{\max} \geq \sum_i P_{ik} \cdot x_{ik} / \text{cap}_k$ | Load imbalance |

> **Implemented status (2026-10)**: `LBBD-5` and `LBBD-10` ship with a HiGHS master (assignment + capacity relaxation), CP-SAT subproblems and no-goods emitted only after optimal-status subproblems; the setup-cost and load-balance cuts were removed in 2026-07 as invalid bounds (S1/S3). Verified on `medium_stress_20x4.json` (181 min LBBD vs 289 min GREED). See `synaps/solvers/lbbd_solver.py`.

---


### 3.1. LBBD-HD: Parallel Benders for Industrial Scale (10K–50K+ Operations)

For instances exceeding 500 operations, the standard LBBD hits memory and time limits due to $O(N^2)$ circuit constraints per cluster. `lbbd_hd_solver.py` extends LBBD with **five engineering measures**:

#### Five Engineering Measures

| # | Measure | Description | Complexity Impact |
|---|---------|-------------|-------------------|
| 1 | **Balanced ARC-Aware Partitioning** | Graph coarsening (BFS on shared ARC edges) → FFD bin-packing → refinement splits | $O(N)$ partitioning vs $O(N^2)$ per cluster |
| 2 | **Precedence-Aware Master** | Continuous timing variables `start[i], end[i]` + full DAG edges in HiGHS MIP | Order-of-magnitude tighter relaxation bound |
| 3 | **Greedy ATCS Warm-Start** | GreedyDispatch seeds the first upper bound before LBBD iterations begin | Faster first feasible incumbent |
| 4 | **Parallel Subproblem Execution** | `ProcessPoolExecutor(max_workers=8)` with JSON-serialized problem data | Reduces wall-clock time once cluster count is large enough |
| 5 | **Accelerated Post-Assembly** | Topological sort (Kahn's algorithm) + per-machine heaps for cascade propagation | $O(|O| \log |O| + |\text{DAG}|)$ vs $O(N^3)$ |

#### Master Problem Formulation (LBBD-HD)

$$\min C_{\max}$$
$$\text{s.t.} \quad \sum_{k} x_{ik} = 1 \quad \forall i$$
$$\text{end}[i] = \text{start}[i] + \sum_{k} P_{ik} \cdot x_{ik} \quad \forall i$$
$$\text{start}[j] \geq \text{end}[i] \quad \forall (i,j) \in \text{DAG}$$
$$\sum_{i} P_{ik} \cdot x_{ik} \leq C_{\max} \quad \forall k$$
$$C_{\max} \geq \text{end}[i] \quad \forall i$$
$$+ \text{Benders cuts (capacity, setup, load-balance, critical-path)}$$

#### Parallel Execution Model

```python
# lbbd_hd_solver.py — parallel subproblem dispatch
with ProcessPoolExecutor(max_workers=num_workers) as pool:
    futures = {
        pool.submit(_solve_subproblem, cluster, time_limit): cid
        for cid, cluster in clusters.items()
    }
    for future in as_completed(futures):
        sub_result = future.result()
        if sub_result.makespan > master_cmax:
            cuts.append(generate_capacity_cut(sub_result))
```

Each subproblem is a **full CP-SAT instance** with NoOverlap + Circuit (SDST) + ARC cumulative constraints. Problems are serialized via `model_dump(mode="json")` for process isolation. Falls back to sequential if $\leq 3$ clusters (avoids multiprocessing overhead).

> **Implemented status (2026-04)**: `LBBD-5-HD`, `LBBD-10-HD`, and `LBBD-20-HD` profiles ship with full parallel execution, balanced ARC-aware partitioning, and topological post-assembly. See `synaps/solvers/lbbd_hd_solver.py`, `synaps/solvers/partitioning.py`.


## 4. Constructive Heuristic: GREED / ATCS Dispatch

For the initial schedule and non-bottleneck work centers, the system uses an Apparent Tardiness Cost with Setups (ATCS) composite priority rule (Lee, Bhaskaran & Pinedo 1997):

$$I_j = \frac{w_j}{p_j} \cdot \exp\!\Bigl(-\frac{\max(d_j - p_j - t, 0)}{K_1 \bar{p}}\Bigr) \cdot \exp\!\Bigl(-\frac{s_{lj}}{K_2 \bar{s}}\Bigr)$$

Where:
- $w_j$ — job weight (priority)
- $p_j$ — processing time
- $d_j$ — due date
- $t$ — current time
- $s_{lj}$ — setup time from last completed job $l$ to candidate $j$
- $K_1, K_2$ — look-ahead parameters chosen by fixed defaults, offline tuning, or replay analysis
- $\bar{p}, \bar{s}$ — average processing time and average setup time

**Properties**: one serial schedule-generation step scores every ready (operation × eligible machine) pair (no $O(n \log n)$ claim), deterministic, explainable, produces feasible schedules immediately. Serves as warm-start for exact solvers.

> **Implemented status (2026-04)**: Log-space ATCS scoring (avoids float underflow), queue-local setup scale, speed-factor-aware durations. See `synaps/solvers/greedy_dispatch.py`.

---

## 5. Incremental Repair Engine

When disruptions occur (machine breakdown, rush order, material shortage), the system avoids full re-planning:

```
1. DETECT   → Event triggers repair (breakdown, rush order, delay)
2. ISOLATE  → Identify affected subgraph (operations + dependencies)
3. FREEZE   → Lock all unaffected assignments (stability guarantee)
4. REPAIR   → Re-solve only the affected subgraph (CP-SAT or greedy)
5. DIFF     → Generate human-readable diff (moved operations, new times)
6. REVIEW   → Dispatcher or caller reviews the returned diff and accepts or edits it
7. RETURN   → Standalone runtime returns the delta and metadata; persistence or publication belongs to the integration layer outside this repo
```

### Repair Radius Policy

| Disruption Type | Typical Radius | Strategy |
|----------------|---------------|----------|
| Single machine breakdown | 1-hop neighbors | Greedy reallocation |
| Rush order injection | Affected WC + downstream | CP-SAT on subgraph |
| Material shortage | All ops requiring material | Constraint tightening + greedy |
| Quality hold | Batch + successor ops | Freeze + reschedule successors |

> **Implemented status (2026-04)**: `IncrementalRepair` engine with priority-aware greedy redispatch, correct per-order tardiness computation, and post-hoc setup recomputation. The shared dispatch path and `FeasibilityChecker` now reserve auxiliary resources across setup and processing windows, matching CP-SAT semantics. Horizon-bound validation is also enforced. See `synaps/solvers/incremental_repair.py`, `synaps/solvers/_dispatch_support.py`, `synaps/solvers/feasibility_checker.py`.
>
> **Since 2026-12**: an operation that stays where it is bounds the repair on both sides, as a release for its successors and as a deadline for its predecessors. When the greedy pass cannot finish, the same neighbourhood (up to 100 operations) is solved exactly; the base plan is one of its solutions, so a legal base plan can be completed. The base plan passed in is never modified.

For parallel work centers, lane virtualization now triggers whenever any sequence-dependent transition cost is non-zero, not only when `setup_minutes > 0`. That means material-loss-only or energy-only transitions still receive exact lane ordering in CP-SAT.

**Stability metric**: $\text{Nervousness} = \frac{|\text{moved operations}|}{|\text{total operations}|}$ — target $< 5\%$ per repair cycle.

---


### 5.1. Pareto Slice Solver ($\varepsilon$-Constraint Multi-Objective)

For decision-makers who need to explore trade-offs between competing objectives (Makespan vs. Setup Cost vs. Material Loss vs. Tardiness), the **Pareto Slice Solver** (`pareto_slice_solver.py`) implements a two-stage $\varepsilon$-constraint approach:

**Stage 1 — Baseline:** Full CP-SAT solve to find the incumbent Makespan $C_{\max}^*$.

**Stage 2 — Epsilon-Primary:** Fix makespan within a $(1 + \varepsilon)$ envelope and minimize a secondary objective:

$$\min f_{\text{secondary}} \quad \text{s.t.} \quad C_{\max} \leq (1 + \varepsilon) \cdot C_{\max}^*$$

Three pre-configured profiles:
- `CPSAT-EPS-SETUP-110`: minimize total setup time with a 10% makespan slack envelope
- `CPSAT-EPS-TARD-110`: minimize total tardiness with a 10% makespan slack envelope
- `CPSAT-EPS-MATERIAL-110`: minimize total material loss with a 10% makespan slack envelope

**Business effect:** The production director gets a quantified lever: "+1 day delivery slack = -2M ₽ setup savings". This is not a black box — it's a **measurable trade-off**.

> **Implemented status (2026-04)**: Three $\varepsilon$-constraint profiles registered in solver portfolio. Verified via cross-solver consistency tests. See `synaps/solvers/pareto_slice_solver.py`.

### 5.2. Feasibility Checker — Independent Notary (10 constraint classes)

Every schedule — whether from GREED, CP-SAT, LBBD, or Repair — passes through an **independent post-solve validator** before reaching the shop floor. This is architecturally critical: no solver is trusted implicitly.

| Validation Class | Checks | Violation Type |
|-----------------|--------|---------------|
| **Completeness** | All operations assigned exactly once | `DUPLICATE_ASSIGNMENT`, `MISSING_ASSIGNMENT` |
| **Eligibility** | Assigned machine in operation's eligible set | `INELIGIBLE_MACHINE` |
| **Precedence** | Successors start $\geq$ predecessor end | `PRECEDENCE_VIOLATION` |
| **Machine Capacity** | NoOverlap (single) / Cumulative (parallel) | `MACHINE_OVERLAP`, `MACHINE_CAPACITY` |
| **Setup Gaps** | Consecutive ops respect SDST matrix | `SETUP_GAP_VIOLATION` |
| **Auxiliary Resources** | Event-sweep: $\text{in\_use}(r,t) \leq \text{cap}(r)$ | `AUX_RESOURCE_CAPACITY` |
| **Horizon Bounds** | $0 \leq s_{jk},\; s_{jk} + p_{jk} \leq H$ | `HORIZON_BOUND` |

The checker uses an **event-sweep algorithm** for capacity validation: events (start/end of processing, start/end of setup) are sorted by time, and a running counter tracks concurrent resource usage. Complexity: $O(A \cdot E \log E)$ where $A$ = auxiliary resources and $E$ = total events.


## 6. Target ML Advisory Layer (Roadmap)

The standalone repository does **not** ship a runtime HGAT, RL policy, or learned weight predictor today. This section captures the bounded advisory layer that could be added later above the deterministic kernel.

Potential advisory surfaces under evaluation:

| Surface | Intended role | Current status |
|---------|---------------|----------------|
| **Weight prediction** | Suggest ATCS or multi-objective weights | roadmap only |
| **Bottleneck ranking** | Prioritise candidate work centers for deeper exact solving | roadmap only |
| **Setup aggregation hints** | Suggest batching candidates before solving | roadmap only |
| **Duration estimation** | Learn better processing-time priors from history | roadmap only |
| **Disruption classification** | Classify repair triggers from telemetry | roadmap only |

Any future advisory layer remains subordinate to the deterministic solver stack and the feasibility checker.

## 7. Target Governance and Promotion Gates (Roadmap)

No MLflow registry, shadow deployment lane, canary rollout, or automatic rollback pipeline is shipped in the current repository. If learned advisory models are added later, they should stay behind explicit replay validation, shadow-mode evidence, bounded rollout, and rollback criteria.

Suggested gate sequence for a future advisory surface:

1. replay-corpus improvement over a deterministic baseline;
2. shadow-mode logging with no operator-facing effect;
3. bounded canary rollout with deterministic fallback;
4. rollback on any measured KPI regression.

## 8. Target Explainability Contract (Roadmap)

The current repository returns solver metadata, routing reasons, repair diffs, and replay artifacts. Rich SHAP-based explanation layers, before/after Gantt diffs, and operator-facing XAI UI surfaces remain target architecture rather than present runtime.

Current explainability surfaces already shipped in-repo:

| Surface | Available today |
|---------|-----------------|
| **Routing reason** | yes — deterministic router returns an explicit reason string |
| **Repair diff metadata** | yes — repair and replay surfaces return delta-oriented metadata |
| **Replay artifacts** | yes — benchmark/runtime replay artifacts are documented and emitted |
| **SHAP / learned attribution** | no — roadmap only |
| **Operator-facing XAI UI** | no — outside the standalone repo |

---

## 8.1 Execution Language Boundary

The solver portfolio is intentionally polyglot:

1. control-plane orchestration and operator-facing APIs belong outside the hot path;
2. Python remains the canonical proof surface for exact solving and any future advisory experiments;
3. Rust is the target for measured hot-path kernels such as feasibility and ALNS operators.

See [Language & Runtime Strategy](06_LANGUAGE_AND_RUNTIME_STRATEGY.md) for the explicit boundary contract.

---

## 9. Solver Interface Specification (Target: Rust)

If hot-path kernels are later moved to Rust for performance and safety, the Python prototype can map to interfaces like these:

```rust
/// Core solver trait — all solvers implement this
pub trait ScheduleSolver {
    fn solve(&self, problem: &Problem, params: &SolverParams) -> Result<Solution, SolverError>;
    fn name(&self) -> &str;
    fn supports_incremental(&self) -> bool;
}

/// Feasibility verification — separate from solving
pub trait FeasibilityEngine {
    fn check(&self, solution: &Solution, problem: &Problem) -> Vec<Violation>;
    fn is_feasible(&self, solution: &Solution, problem: &Problem) -> bool;
}

/// Repair engine — incremental schedule repair
pub trait RepairEngine {
    fn repair(
        &self,
        current: &Solution,
        disruption: &Disruption,
        problem: &Problem,
    ) -> Result<RepairDelta, RepairError>;
}
```

---

## 10. Determinism & Replay Budget

All solvers must be **deterministic** given the same input:

| Component | Determinism Guarantee |
|-----------|----------------------|
| GREED/ATCS heuristic | Fully deterministic (same seed → same output) |
| CP-SAT | Deterministic with `num_workers=1` and fixed seed |
| HiGHS MIP | Deterministic with single thread + fixed seed |
| NSGA-III | Deterministic with fixed random seed |
| GNN inference | Deterministic (PyTorch `torch.use_deterministic_algorithms(True)`) |

**Replay harness**: Every schedule run is logged with full input snapshot (problem state, solver params, random seed). Any historical schedule can be exactly reproduced for audit and debugging.

---

## References

- Ozolins, E. (2023). Improved ATCS Rules for FJSP with SDST. *European Journal of Operational Research*.
- Ku, W.-Y. & Beck, J.C. (2016). Mixed Integer Programming Models for JSSP. *Computers & Operations Research*.
- Park, J. et al. (2021). Learning to Schedule with GNNs. *NeurIPS*.
- Deb, K. & Jain, H. (2014). NSGA-III for Many-Objective Optimization. *IEEE Transactions on Evolutionary Computation*.
- Hooker, J.N. & Ottosson, G. (2003). Logic-Based Benders Decomposition. *Mathematical Programming*.
