//! Parallel (non-delay) list-schedule cover for GREEDY_COVER.
//!
//! Academic basis: Kolisch (1996) parallel SGS / Pinedo list scheduling.
//! At 100k–500k ops the serial insertion SGS fragments the calendar; this
//! kernel appends to machine tails (ready heap by earliest floor). When an
//! append may begin is one question with one answer, `earliest_legal_begin`:
//! the shifts of the machine and of the resources held, and the pools.
//!
//! Sequential main loop (precedence).
//! Target ISA: AVX2+FMA3. Do not emit AVX-512 (Raptor Lake hybrid).

use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::ops::Range;

use numpy::{PyArray1, PyArrayMethods, PyReadonlyArray1};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

const EPS: f64 = 1e-9;
const READY_ATCS: i32 = 1;

#[derive(Clone, Copy, Eq, PartialEq, Ord, PartialOrd)]
struct ReadyKey {
    floor_us: i64,
    seq: i32,
    uuid_rank: i32,
    idx: u32,
}

#[inline(always)]
fn floor_key(minutes: f64) -> i64 {
    (minutes * 1_000_000.0).round() as i64
}

/// Absolute grain tolerance in minutes. Must equal Python
/// `synaps.timegrain.GRAIN_EPSILON_MIN` (float division noise: 21 / 0.7 is
/// 30.000000000000004 and a bare ceil reserved 31 minutes; audit 2026-10 A-01).
const GRAIN_EPSILON_MIN: f64 = 1e-9;

/// Canonical reservation grain: max(1, ceil(base / speed - eps)). Matches Python timegrain.
#[inline(always)]
fn grain_duration(base: f64, speed: f64) -> f64 {
    let speed = if speed > 0.0 { speed } else { 1.0 };
    (base / speed - GRAIN_EPSILON_MIN).ceil().max(1.0)
}

/// Open spans of machines or resources in CSR form (ADR-0005).
///
/// An empty table or an empty row is 24/7. Both bounds increase along a row,
/// as `synaps.calendar.open_shift_spans` returns them.
#[derive(Clone, Copy, Default)]
struct Shifts<'a> {
    off: &'a [i64],
    open: &'a [f64],
    close: &'a [f64],
}

impl Shifts<'_> {
    /// Earliest `t >= from` whose `[t, t + length]` sits in one span of `row`.
    #[inline]
    fn earliest(&self, row: usize, from: f64, length: f64) -> Option<f64> {
        if row + 1 >= self.off.len() {
            return Some(from);
        }
        let (first, last) = (self.off[row] as usize, self.off[row + 1] as usize);
        if first == last {
            return Some(from);
        }
        let over = self.close[first..last].partition_point(|&close| close + EPS < from + length);
        (first + over..last)
            .map(|k| (from.max(self.open[k]), self.close[k]))
            .find(|&(begin, close)| begin + length <= close + EPS)
            .map(|(begin, _)| begin)
    }
}

/// Units of one resource in use over time: `level[k]` on `[at[k], at[k + 1])`.
struct Profile {
    at: Vec<f64>,
    level: Vec<i64>,
}

impl Profile {
    fn new() -> Self {
        Self {
            at: vec![f64::NEG_INFINITY],
            level: vec![0],
        }
    }

    /// Segment that begins at `time`; the one `time` falls into is cut in two.
    fn cut(&mut self, time: f64) -> usize {
        let k = self.at.partition_point(|&at| at < time);
        if k == self.at.len() || self.at[k] > time {
            self.at.insert(k, time);
            self.level.insert(k, self.level[k - 1]);
        }
        k
    }

    fn occupy(&mut self, begin: f64, end: f64, units: i64) {
        let first = self.cut(begin);
        let last = self.cut(end);
        for level in &mut self.level[first..last] {
            *level += units;
        }
    }

    /// Earliest `t >= from` with at most `spare` units out over `[t, t + length)`.
    fn earliest(&self, from: f64, length: f64, spare: i64) -> Option<f64> {
        if spare < 0 {
            return None;
        }
        let mut begin = from;
        let mut k = self.at.partition_point(|&at| at <= from) - 1;
        while k < self.at.len() && self.at[k] < begin + length {
            if self.level[k] > spare {
                // Nothing is out after the last cut, so a busy segment has an end.
                begin = self.at[k + 1];
            }
            k += 1;
        }
        Some(begin)
    }
}

/// Earliest begin `>= from` of the occupancy `[begin, begin + length)` of `op`
/// on `machine`, or None when it would not end by `cap`.
///
/// An illegal begin with a legal one behind it breaks a rule at its left end:
/// a shift has not opened yet, or a unit is still out. Every step moves the
/// begin to a bound each legal begin respects, so the first one that nothing
/// moves is the least. Python twin: `_dispatch_support.earliest_legal_occupancy`.
fn earliest_legal_begin(
    a: &CoverArrays<'_>,
    op: usize,
    machine: usize,
    from: f64,
    length: f64,
    cap: f64,
    profiles: &[Profile],
) -> Option<f64> {
    let mut begin = from;
    loop {
        let mut next = a.machine_shifts.earliest(machine, begin, length)?;
        for k in a.aux_row(op) {
            let resource = a.aux_res[k] as usize;
            let spare = i64::from(a.pools[resource]) - i64::from(a.aux_qty[k]);
            next = a.resource_shifts.earliest(resource, next, length)?;
            next = profiles[resource].earliest(next, length, spare)?;
        }
        if next + length > cap + EPS {
            return None;
        }
        if next == begin {
            return Some(begin);
        }
        begin = next;
    }
}

struct CoverArrays<'a> {
    durations: &'a [f64],
    preds: &'a [i64],
    seq: &'a [i32],
    uuid_rank: &'a [i32],
    earliest: &'a [f64],
    latest: &'a [f64],
    elig_off: &'a [i64],
    elig_idx: &'a [i64],
    states: &'a [i64],
    sdst: &'a [f64],
    speeds: &'a [f64],
    aux_off: &'a [i64],
    aux_res: &'a [i64],
    aux_qty: &'a [i32],
    pools: &'a [i32],
    n_wc: usize,
    n_states: usize,
    horizon: f64,
    ready_rule: i32,
    weights: &'a [f64],
    material: &'a [f64],
    k1: f64,
    k2: f64,
    k3: f64,
    floor_window: f64,
    exhaust_window: f64,
    machine_shifts: Shifts<'a>,
    resource_shifts: Shifts<'a>,
}

impl CoverArrays<'_> {
    /// Machines the operation may run on.
    fn eligible(&self, op: usize) -> impl Iterator<Item = usize> + '_ {
        self.elig_idx[self.elig_off[op] as usize..self.elig_off[op + 1] as usize]
            .iter()
            .map(|&machine| machine as usize)
    }

    /// Rows of the resources the operation holds.
    fn aux_row(&self, op: usize) -> Range<usize> {
        if self.aux_off.is_empty() {
            return 0..0;
        }
        self.aux_off[op] as usize..self.aux_off[op + 1] as usize
    }

    /// End of the predecessor, or the published earliest start if that is later.
    fn floor(&self, op: usize, ends: &[f64]) -> f64 {
        let pred = self.preds[op];
        if pred < 0 {
            return self.earliest[op];
        }
        ends[pred as usize].max(self.earliest[op])
    }

    /// Cell of `sdst` and `material` for a changeover; None on a fresh machine.
    fn changeover(&self, op: usize, machine: usize, last_state: i64) -> Option<usize> {
        let row = machine * self.n_states + usize::try_from(last_state).ok()?;
        Some(row * self.n_states + self.states[op] as usize)
    }

    fn setup(&self, op: usize, machine: usize, last_state: i64) -> f64 {
        self.changeover(op, machine, last_state)
            .map_or(0.0, |cell| self.sdst[cell])
    }
}

/// What has been placed so far, and where the next append on a machine goes.
struct Cover {
    starts: Vec<f64>,
    ends: Vec<f64>,
    machines: Vec<i64>,
    setups: Vec<i64>,
    tail: Vec<f64>,
    last_state: Vec<i64>,
    profiles: Vec<Profile>,
}

impl Cover {
    fn new(a: &CoverArrays<'_>) -> Self {
        let n = a.durations.len();
        Self {
            starts: vec![0.0; n],
            ends: vec![0.0; n],
            machines: vec![-1; n],
            setups: vec![0; n],
            tail: vec![0.0; a.n_wc],
            last_state: vec![-1; a.n_wc],
            profiles: a.pools.iter().map(|_| Profile::new()).collect(),
        }
    }

    /// Append `op` to the machine where it ends first. False if none takes it.
    fn place(&mut self, a: &CoverArrays<'_>, op: usize) -> bool {
        let floor = a.floor(op, &self.ends);
        let cap = a.horizon.min(a.latest[op]);
        let mut best: Option<(f64, f64, usize)> = None;
        for machine in a.eligible(op) {
            let setup = a.setup(op, machine, self.last_state[machine]);
            let length = setup + grain_duration(a.durations[op], a.speeds[machine]);
            let from = self.tail[machine].max(floor - setup);
            // Waiting only makes the end later: a machine that loses without it is out.
            if from + length > cap + EPS
                || !best.is_none_or(|held| wins_slot(a, (from + length, setup, machine), held))
            {
                continue;
            }
            let Some(begin) =
                earliest_legal_begin(a, op, machine, from, length, cap, &self.profiles)
            else {
                continue;
            };
            let slot = (begin + length, setup, machine);
            if best.is_none_or(|held| wins_slot(a, slot, held)) {
                best = Some(slot);
            }
        }
        let Some((end, setup, machine)) = best else {
            return false;
        };
        let start = end - grain_duration(a.durations[op], a.speeds[machine]);
        self.starts[op] = start;
        self.ends[op] = end;
        self.machines[op] = machine as i64;
        self.setups[op] = setup.round() as i64;
        self.tail[machine] = end;
        self.last_state[machine] = a.states[op];
        for k in a.aux_row(op) {
            self.profiles[a.aux_res[k] as usize].occupy(start - setup, end, a.aux_qty[k].into());
        }
        true
    }
}

/// Is the slot `(end, setup, machine)` better than the one held?
fn wins_slot(a: &CoverArrays<'_>, slot: (f64, f64, usize), held: (f64, f64, usize)) -> bool {
    // Exhaustive family stay (Mahmoodi/Dooley; Flynn repetitive lots): a
    // zero-setup machine beats a colder earlier-end when exhaust is on.
    if a.exhaust_window > 0.0 {
        let stays = slot.1 <= EPS;
        if stays != (held.1 <= EPS) {
            return stays;
        }
    }
    slot.0 < held.0 || (slot.0 == held.0 && slot.2 < held.2)
}

/// Operations grouped by their predecessor, in CSR form.
struct Successors {
    off: Vec<usize>,
    idx: Vec<u32>,
}

impl Successors {
    fn new(preds: &[i64]) -> Self {
        let mut off = vec![0usize; preds.len() + 1];
        for &pred in preds.iter().filter(|&&pred| pred >= 0) {
            off[pred as usize + 1] += 1;
        }
        for i in 0..preds.len() {
            off[i + 1] += off[i];
        }
        let mut cursor = off.clone();
        let mut idx = vec![0u32; off[preds.len()]];
        for (op, &pred) in preds.iter().enumerate() {
            if pred >= 0 {
                idx[cursor[pred as usize]] = op as u32;
                cursor[pred as usize] += 1;
            }
        }
        Self { off, idx }
    }

    fn of(&self, op: usize) -> &[u32] {
        &self.idx[self.off[op]..self.off[op + 1]]
    }
}

fn run_list_schedule(a: &CoverArrays<'_>) -> Cover {
    let mut cover = Cover::new(a);
    let successors = Successors::new(a.preds);
    let first = (0..a.durations.len() as u32).filter(|&op| a.preds[op as usize] < 0);
    if a.ready_rule == READY_ATCS {
        run_atcs_cover(a, &successors, first.collect(), &mut cover);
        return cover;
    }
    let key = |op: u32, ends: &[f64]| {
        let i = op as usize;
        Reverse(ReadyKey {
            floor_us: floor_key(a.floor(i, ends)),
            seq: a.seq[i],
            uuid_rank: a.uuid_rank[i],
            idx: op,
        })
    };
    let mut heap: BinaryHeap<Reverse<ReadyKey>> = first.map(|op| key(op, &cover.ends)).collect();
    while let Some(Reverse(ready)) = heap.pop() {
        if cover.place(a, ready.idx as usize) {
            for &next in successors.of(ready.idx as usize) {
                heap.push(key(next, &cover.ends));
            }
        }
    }
    cover
}

fn op_weight(a: &CoverArrays<'_>, i: usize) -> f64 {
    if i < a.weights.len() {
        a.weights[i].max(1e-9)
    } else {
        1.0
    }
}

/// Shortest setup over the machines of an operation, with the processing time
/// and the material loss on the machine that offers it.
fn cheapest_changeover(a: &CoverArrays<'_>, i: usize, last_state: &[i64]) -> (f64, f64, f64) {
    let mut best_setup = f64::INFINITY;
    let mut best_p = a.durations[i];
    let mut best_material = 0.0;
    for machine in a.eligible(i) {
        let cell = a.changeover(i, machine, last_state[machine]);
        let setup = cell.map_or(0.0, |cell| a.sdst[cell]);
        if setup < best_setup {
            best_setup = setup;
            best_p = grain_duration(a.durations[i], a.speeds[machine]);
            best_material = cell
                .and_then(|cell| a.material.get(cell))
                .copied()
                .unwrap_or(0.0);
        }
    }
    if best_setup.is_finite() {
        (best_setup, best_p, best_material)
    } else {
        (0.0, best_p, 0.0)
    }
}

fn pick_atcs_ready(ready: &[u32], a: &CoverArrays<'_>, cover: &Cover) -> Option<usize> {
    if ready.is_empty() {
        return None;
    }
    let mut p_sum = 0.0;
    let mut setup_sum = 0.0;
    let mut setup_n = 0.0;
    let mut mat_sum = 0.0;
    let mut mat_n = 0.0;
    let mut stats = Vec::with_capacity(ready.len());
    for &idx in ready {
        let i = idx as usize;
        let floor = a.floor(i, &cover.ends);
        let (setup, p, material) = cheapest_changeover(a, i, &cover.last_state);
        p_sum += p;
        if setup > 0.0 {
            setup_sum += setup;
            setup_n += 1.0;
        }
        if material > 0.0 {
            mat_sum += material;
            mat_n += 1.0;
        }
        stats.push((floor, setup, p, material));
    }
    let p_bar = (p_sum / ready.len() as f64).max(0.1);
    let s_bar = if setup_n > 0.0 {
        (setup_sum / setup_n).max(1.0)
    } else {
        1.0
    };
    let m_bar = if mat_n > 0.0 {
        (mat_sum / mat_n).max(1.0)
    } else {
        1.0
    };
    let min_floor = stats.iter().map(|row| row.0).fold(f64::INFINITY, f64::min);
    let has_continuation = a.exhaust_window > 0.0
        && stats.iter().any(|(floor, setup, ..)| {
            *setup <= EPS && *floor <= min_floor + a.exhaust_window + EPS
        });
    let floor_cap = if has_continuation {
        min_floor + a.exhaust_window
    } else {
        min_floor + a.floor_window
    };
    let mut best_i = 0usize;
    let mut best_score = f64::NEG_INFINITY;
    let mut best_floor = f64::INFINITY;
    let mut best_seq = i32::MAX;
    let mut best_rank = i32::MAX;
    for (slot, &idx) in ready.iter().enumerate() {
        let i = idx as usize;
        let (floor, setup, p, material) = stats[slot];
        if floor > floor_cap + EPS {
            continue;
        }
        if has_continuation && setup > EPS {
            continue;
        }
        let cap = a.horizon.min(a.latest[i]);
        let slack = (cap - p - floor).max(0.0);
        let mut score = op_weight(a, i).ln() - p.max(0.1).ln() - slack / (a.k1 * p_bar);
        if setup > 0.0 {
            score -= setup / (a.k2 * s_bar);
        }
        if material > 0.0 {
            score -= material / (a.k3 * m_bar);
        }
        let better = score > best_score
            || (score == best_score
                && (floor < best_floor
                    || (floor == best_floor
                        && (a.seq[i] < best_seq
                            || (a.seq[i] == best_seq && a.uuid_rank[i] < best_rank)))));
        if better {
            best_score = score;
            best_floor = floor;
            best_seq = a.seq[i];
            best_rank = a.uuid_rank[i];
            best_i = slot;
        }
    }
    Some(best_i)
}

fn run_atcs_cover(
    a: &CoverArrays<'_>,
    successors: &Successors,
    mut ready: Vec<u32>,
    cover: &mut Cover,
) {
    while let Some(slot) = pick_atcs_ready(&ready, a, cover) {
        let op = ready.swap_remove(slot) as usize;
        if cover.place(a, op) {
            ready.extend_from_slice(successors.of(op));
        }
    }
}

/// Refuse a CSR table that does not cover `rows` rows of `len` entries in order.
fn check_offsets(name: &str, off: &[i64], rows: usize, len: usize) -> PyResult<()> {
    let increasing = off.windows(2).all(|pair| pair[0] <= pair[1]);
    if off.len() != rows + 1 || off[0] != 0 || off[rows] != len as i64 || !increasing {
        return Err(PyValueError::new_err(format!(
            "list_schedule_cover: {name} must rise from 0 to {len} over {rows} rows"
        )));
    }
    Ok(())
}

/// Refuse an index outside `lowest..limit` (`lowest` is -1 where -1 means "none").
fn check_indices(name: &str, values: &[i64], lowest: i64, limit: usize) -> PyResult<()> {
    if values.iter().any(|&v| v < lowest || v >= limit as i64) {
        return Err(PyValueError::new_err(format!(
            "list_schedule_cover: {name} must lie in {lowest}..{limit}"
        )));
    }
    Ok(())
}

fn check_shifts(name: &str, shifts: Shifts<'_>, rows: usize) -> PyResult<()> {
    if shifts.off.is_empty() {
        return Ok(());
    }
    if shifts.open.len() != shifts.close.len() {
        return Err(PyValueError::new_err(format!(
            "list_schedule_cover: {name}_open and {name}_close must match"
        )));
    }
    check_offsets(
        &format!("{name}_offsets"),
        shifts.off,
        rows,
        shifts.open.len(),
    )
}

#[pyfunction]
#[pyo3(signature = (
    base_durations,
    predecessor_indices,
    seq_in_order,
    uuid_rank,
    earliest,
    latest_finish,
    eligible_offsets,
    eligible_indices,
    state_ids,
    sdst_setup_flat,
    n_wc,
    n_states,
    speed_factors,
    horizon_minutes,
    aux_offsets,
    aux_resource_indices,
    aux_quantities,
    aux_pool_sizes,
    ready_rule=0,
    weights=None,
    material_loss=None,
    k1=2.0,
    k2=0.5,
    k3=0.5,
    floor_window=0.0,
    exhaust_window=0.0,
    calendar_offsets=None,
    calendar_open=None,
    calendar_close=None,
    aux_calendar_offsets=None,
    aux_calendar_open=None,
    aux_calendar_close=None
))]
pub fn list_schedule_cover<'py>(
    py: Python<'py>,
    base_durations: PyReadonlyArray1<'py, f64>,
    predecessor_indices: PyReadonlyArray1<'py, i64>,
    seq_in_order: PyReadonlyArray1<'py, i32>,
    uuid_rank: PyReadonlyArray1<'py, i32>,
    earliest: PyReadonlyArray1<'py, f64>,
    latest_finish: PyReadonlyArray1<'py, f64>,
    eligible_offsets: PyReadonlyArray1<'py, i64>,
    eligible_indices: PyReadonlyArray1<'py, i64>,
    state_ids: PyReadonlyArray1<'py, i64>,
    sdst_setup_flat: PyReadonlyArray1<'py, f64>,
    n_wc: usize,
    n_states: usize,
    speed_factors: PyReadonlyArray1<'py, f64>,
    horizon_minutes: f64,
    aux_offsets: PyReadonlyArray1<'py, i64>,
    aux_resource_indices: PyReadonlyArray1<'py, i64>,
    aux_quantities: PyReadonlyArray1<'py, i32>,
    aux_pool_sizes: PyReadonlyArray1<'py, i32>,
    ready_rule: i32,
    weights: Option<PyReadonlyArray1<'py, f64>>,
    material_loss: Option<PyReadonlyArray1<'py, f64>>,
    k1: f64,
    k2: f64,
    k3: f64,
    floor_window: f64,
    exhaust_window: f64,
    calendar_offsets: Option<PyReadonlyArray1<'py, i64>>,
    calendar_open: Option<PyReadonlyArray1<'py, f64>>,
    calendar_close: Option<PyReadonlyArray1<'py, f64>>,
    aux_calendar_offsets: Option<PyReadonlyArray1<'py, i64>>,
    aux_calendar_open: Option<PyReadonlyArray1<'py, f64>>,
    aux_calendar_close: Option<PyReadonlyArray1<'py, f64>>,
) -> PyResult<(
    Py<PyArray1<f64>>,
    Py<PyArray1<f64>>,
    Py<PyArray1<i64>>,
    Py<PyArray1<i64>>,
)> {
    let durations = base_durations.as_slice()?;
    let preds = predecessor_indices.as_slice()?;
    let seq = seq_in_order.as_slice()?;
    let uuid_rank = uuid_rank.as_slice()?;
    let earliest = earliest.as_slice()?;
    let latest = latest_finish.as_slice()?;
    let elig_off = eligible_offsets.as_slice()?;
    let elig_idx = eligible_indices.as_slice()?;
    let states = state_ids.as_slice()?;
    let sdst = sdst_setup_flat.as_slice()?;
    let speeds = speed_factors.as_slice()?;
    let aux_off = aux_offsets.as_slice()?;
    let aux_res = aux_resource_indices.as_slice()?;
    let aux_qty = aux_quantities.as_slice()?;
    let pools = aux_pool_sizes.as_slice()?;

    let n = durations.len();
    if preds.len() != n
        || seq.len() != n
        || uuid_rank.len() != n
        || earliest.len() != n
        || latest.len() != n
        || states.len() != n
    {
        return Err(PyValueError::new_err(
            "list_schedule_cover: per-op arrays must have identical length N",
        ));
    }
    check_offsets("eligible_offsets", elig_off, n, elig_idx.len())?;
    check_indices("eligible_indices", elig_idx, 0, n_wc)?;
    check_indices("predecessor_indices", preds, -1, n)?;
    check_indices("state_ids", states, 0, n_states)?;
    if speeds.len() != n_wc {
        return Err(PyValueError::new_err(
            "list_schedule_cover: speed_factors must have length n_wc",
        ));
    }
    let expected_sdst = n_wc.saturating_mul(n_states).saturating_mul(n_states);
    if sdst.len() != expected_sdst {
        return Err(PyValueError::new_err(
            "list_schedule_cover: sdst_setup_flat must have length n_wc * n_states * n_states",
        ));
    }
    if aux_res.len() != aux_qty.len() {
        return Err(PyValueError::new_err(
            "list_schedule_cover: aux_resource_indices and aux_quantities must match",
        ));
    }
    if !aux_off.is_empty() {
        check_offsets("aux_offsets", aux_off, n, aux_res.len())?;
        check_indices("aux_resource_indices", aux_res, 0, pools.len())?;
    }

    let empty_f64: [f64; 0] = [];
    let weights_use: &[f64] = match &weights {
        Some(array) => array.as_slice()?,
        None => &empty_f64,
    };
    let material_use: &[f64] = match &material_loss {
        Some(array) => array.as_slice()?,
        None => &empty_f64,
    };
    if !weights_use.is_empty() && weights_use.len() != n {
        return Err(PyValueError::new_err(
            "list_schedule_cover: weights must be empty or length N",
        ));
    }
    if !material_use.is_empty() && material_use.len() != expected_sdst {
        return Err(PyValueError::new_err(
            "list_schedule_cover: material_loss must be empty or shaped like sdst_setup_flat",
        ));
    }

    let machine_shifts = read_shifts(&calendar_offsets, &calendar_open, &calendar_close)?;
    check_shifts("calendar", machine_shifts, n_wc)?;
    let resource_shifts = read_shifts(
        &aux_calendar_offsets,
        &aux_calendar_open,
        &aux_calendar_close,
    )?;
    check_shifts("aux_calendar", resource_shifts, pools.len())?;

    let out_starts = PyArray1::<f64>::zeros(py, n, false);
    let out_ends = PyArray1::<f64>::zeros(py, n, false);
    let out_machines = PyArray1::<i64>::zeros(py, n, false);
    let out_setups = PyArray1::<i64>::zeros(py, n, false);
    let starts_slice = unsafe { out_starts.as_slice_mut()? };
    let ends_slice = unsafe { out_ends.as_slice_mut()? };
    let machines_slice = unsafe { out_machines.as_slice_mut()? };
    let setups_slice = unsafe { out_setups.as_slice_mut()? };

    py.allow_threads(|| {
        let cover = run_list_schedule(&CoverArrays {
            durations,
            preds,
            seq,
            uuid_rank,
            earliest,
            latest,
            elig_off,
            elig_idx,
            states,
            sdst,
            speeds,
            aux_off,
            aux_res,
            aux_qty,
            pools,
            n_wc,
            n_states,
            horizon: horizon_minutes,
            ready_rule,
            weights: weights_use,
            material: material_use,
            k1,
            k2,
            k3,
            floor_window,
            exhaust_window,
            machine_shifts,
            resource_shifts,
        });
        starts_slice.copy_from_slice(&cover.starts);
        ends_slice.copy_from_slice(&cover.ends);
        machines_slice.copy_from_slice(&cover.machines);
        setups_slice.copy_from_slice(&cover.setups);
    });

    Ok((
        out_starts.into(),
        out_ends.into(),
        out_machines.into(),
        out_setups.into(),
    ))
}

type OptionalArray<'py, T> = Option<PyReadonlyArray1<'py, T>>;

fn read_shifts<'a>(
    off: &'a OptionalArray<'_, i64>,
    open: &'a OptionalArray<'_, f64>,
    close: &'a OptionalArray<'_, f64>,
) -> PyResult<Shifts<'a>> {
    let (Some(off), Some(open), Some(close)) = (off, open, close) else {
        return Ok(Shifts::default());
    };
    Ok(Shifts {
        off: off.as_slice()?,
        open: open.as_slice()?,
        close: close.as_slice()?,
    })
}

#[cfg(test)]
mod tests {
    use super::{grain_duration, Profile, Shifts};

    #[test]
    fn grain_matches_python_ceil() {
        assert_eq!(grain_duration(10.0, 3.0), 4.0);
        assert_eq!(grain_duration(0.0, 1.0), 1.0);
        assert_eq!(grain_duration(10.0, 0.0), 10.0);
        // Float division noise must not inflate an exact quotient (A-01).
        assert_eq!(grain_duration(21.0, 0.7), 30.0);
        assert_eq!(grain_duration(42.0, 1.4), 30.0);
    }

    #[test]
    fn occupancy_jumps_to_shift_open() {
        let shifts = Shifts {
            off: &[0, 2],
            open: &[0.0, 480.0],
            close: &[60.0, 960.0],
        };
        assert_eq!(shifts.earliest(0, 0.0, 60.0), Some(0.0));
        assert_eq!(shifts.earliest(0, 0.0, 70.0), Some(480.0));
        assert_eq!(shifts.earliest(0, 900.0, 60.0), Some(900.0));
        assert_eq!(shifts.earliest(0, 901.0, 60.0), None);
    }

    #[test]
    fn empty_calendar_is_open() {
        assert_eq!(Shifts::default().earliest(0, 12.0, 15.0), Some(12.0));
        let mixed = Shifts {
            off: &[0, 0, 1],
            open: &[480.0],
            close: &[960.0],
        };
        assert_eq!(mixed.earliest(0, 12.0, 15.0), Some(12.0));
        assert_eq!(mixed.earliest(1, 12.0, 15.0), Some(480.0));
    }

    #[test]
    fn profile_waits_for_the_last_unit_that_blocks() {
        let mut pool_of_two = Profile::new();
        pool_of_two.occupy(0.0, 10.0, 1);
        pool_of_two.occupy(5.0, 20.0, 1);
        // One more unit fits before 5 and after 10.
        assert_eq!(pool_of_two.earliest(0.0, 5.0, 1), Some(0.0));
        assert_eq!(pool_of_two.earliest(0.0, 6.0, 1), Some(10.0));
        // Two more only once both came back; three never.
        assert_eq!(pool_of_two.earliest(0.0, 1.0, 0), Some(20.0));
        assert_eq!(pool_of_two.earliest(0.0, 1.0, -1), None);
    }

    #[test]
    fn profile_equals_a_minute_by_minute_count() {
        let mut rng: u64 = 7;
        let mut draw = |bound: u64| {
            rng = rng.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            (rng >> 33) % bound
        };
        for _ in 0..300 {
            let mut profile = Profile::new();
            let mut minutes = [0i64; 80];
            for _ in 0..draw(12) {
                let begin = draw(40) as usize;
                let end = begin + 1 + draw(20) as usize;
                let units = 1 + draw(3) as i64;
                profile.occupy(begin as f64, end as f64, units);
                minutes[begin..end]
                    .iter_mut()
                    .for_each(|used| *used += units);
            }
            let (from, length) = (draw(50) as usize, 1 + draw(15) as usize);
            let spare = draw(4) as i64;
            let want = (from..).find(|&t| {
                (t..t + length).all(|m| minutes.get(m).is_none_or(|&used| used <= spare))
            });
            let got = profile.earliest(from as f64, length as f64, spare);
            assert_eq!(got, want.map(|t| t as f64));
        }
    }
}
