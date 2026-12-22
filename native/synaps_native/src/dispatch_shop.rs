//! `DispatchShop`: one problem on the native side and what Python may ask of it.
//!
//! Every number is checked on the way in. A panic aborts the interpreter in
//! release builds, so nothing behind this file may meet a bad index.

use std::time::{Duration, Instant};

use numpy::{PyArray1, PyReadonlyArray1};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

use crate::dispatch::{beam_search, AtcsRule, BeamOutcome, Dispatch};
use crate::occupancy::{Hold, Shifts, Tick, TICKS_PER_MINUTE};
use crate::plan::Placed;
use crate::shop::{Relation, Rows, Shop};

/// Placed operations as `(status, operations, machines, starts, ends, setups)`.
type PlacedArrays = (
    i32,
    Py<PyArray1<i64>>,
    Py<PyArray1<i64>>,
    Py<PyArray1<i64>>,
    Py<PyArray1<i64>>,
    Py<PyArray1<i64>>,
);

/// `(operations, machines, starts, ends)` of work that is already in the plan.
type FixedRows = (Vec<i64>, Vec<i64>, Vec<i64>, Vec<i64>);

type SpanColumns = (Vec<i64>, Vec<i64>, Vec<i64>);

fn check(holds: bool, what: &str) -> PyResult<()> {
    if holds {
        Ok(())
    } else {
        Err(PyValueError::new_err(format!("dispatch shop: {what}")))
    }
}

fn rows(offsets: &[i64], n_rows: usize, n_items: usize, what: &str) -> PyResult<Rows> {
    let grows = offsets.windows(2).all(|pair| pair[0] <= pair[1]);
    let ends = offsets.first() == Some(&0) && offsets.last() == Some(&(n_items as i64));
    check(offsets.len() == n_rows + 1 && grows && ends, what)?;
    Ok(Rows(
        offsets.iter().map(|&offset| offset as usize).collect(),
    ))
}

fn indices(values: &[i64], bound: usize, what: &str) -> PyResult<Vec<u32>> {
    check(
        values.iter().all(|&v| v >= 0 && (v as usize) < bound) && bound <= u32::MAX as usize,
        what,
    )?;
    Ok(values.iter().map(|&value| value as u32).collect())
}

/// Whole minutes to ticks; the bound keeps every later sum inside 64 bits.
fn ticks(minutes: &[i64], what: &str) -> PyResult<Vec<Tick>> {
    const FAR: i64 = 10_000_000_000;
    check(minutes.iter().all(|value| value.abs() <= FAR), what)?;
    Ok(minutes.iter().map(|&m| m * TICKS_PER_MINUTE).collect())
}

fn shifts((offsets, open, close): &SpanColumns, n_rows: usize, what: &str) -> PyResult<Shifts> {
    check(open.len() == close.len(), what)?;
    let rows = rows(offsets, n_rows, open.len(), what)?;
    Ok(Shifts::new(rows.0, ticks(open, what)?, ticks(close, what)?))
}

/// Pairs `(source, target)` grouped by source.
fn grouped(pairs: &[(usize, usize)], n: usize) -> (Rows, Vec<u32>) {
    let mut offsets = vec![0usize; n + 1];
    for &(source, _) in pairs {
        offsets[source + 1] += 1;
    }
    for k in 0..n {
        offsets[k + 1] += offsets[k];
    }
    let mut cursor = offsets.clone();
    let mut targets = vec![0u32; pairs.len()];
    for &(source, target) in pairs {
        targets[cursor[source]] = target as u32;
        cursor[source] += 1;
    }
    (Rows(offsets), targets)
}

fn deadline_after(seconds: Option<f64>) -> Option<Instant> {
    let seconds = seconds.filter(|s| s.is_finite())?;
    Some(Instant::now() + Duration::from_secs_f64(seconds.clamp(0.0, 1e9)))
}

#[pyclass(frozen)]
pub struct DispatchShop {
    shop: Shop,
}

impl DispatchShop {
    /// Setup of every row after its real neighbour in the finished sequence.
    fn stamps(&self, placed: &[Placed], fixed: &[Placed]) -> Vec<i64> {
        let shop = &self.shop;
        let mut lanes: Vec<Vec<(Tick, usize, u32)>> = vec![Vec::new(); shop.n_machines()];
        for (index, row) in placed.iter().chain(fixed).enumerate() {
            lanes[row.machine as usize].push((row.start, index, row.op));
        }
        let mut stamps = vec![0; placed.len()];
        for (machine, lane) in lanes.iter_mut().enumerate() {
            lane.sort_unstable();
            let mut before = None;
            for &(_, index, op) in lane.iter() {
                let state = shop.states[op as usize];
                if let Some(stamp) = stamps.get_mut(index) {
                    *stamp = shop.setup_between(machine, before, state) / TICKS_PER_MINUTE;
                }
                before = Some(state);
            }
        }
        stamps
    }

    fn arrays(
        &self,
        py: Python<'_>,
        status: i32,
        placed: &[Placed],
        fixed: &[Placed],
    ) -> PlacedArrays {
        let column = |value: fn(&Placed) -> i64| -> Py<PyArray1<i64>> {
            PyArray1::from_iter(py, placed.iter().map(value)).unbind()
        };
        (
            status,
            column(|row| i64::from(row.op)),
            column(|row| i64::from(row.machine)),
            column(|row| row.start),
            column(|row| row.end),
            PyArray1::from_vec(py, self.stamps(placed, fixed)).unbind(),
        )
    }

    fn fixed_rows(&self, rows: &FixedRows) -> PyResult<Vec<Placed>> {
        let (ops, machines, starts, ends) = rows;
        let n = ops.len();
        check(
            machines.len() == n && starts.len() == n && ends.len() == n,
            "fixed rows differ in length",
        )?;
        let ops = indices(ops, self.shop.n_ops(), "fixed operation out of range")?;
        let machines = indices(
            machines,
            self.shop.n_machines(),
            "fixed machine out of range",
        )?;
        let row = |k: usize| Placed {
            op: ops[k],
            machine: machines[k],
            start: starts[k],
            end: ends[k],
        };
        Ok((0..n).map(row).collect())
    }

    /// Latest ends after the moments by which some operations have to be done.
    fn latest_with(&self, closes: &[(i64, i64)]) -> PyResult<Vec<Tick>> {
        let mut latest = self.shop.latest.clone();
        for &(op, moment) in closes {
            let op = indices(&[op], self.shop.n_ops(), "operation out of range")?[0] as usize;
            latest[op] = latest[op].min(moment);
        }
        Ok(latest)
    }
}

#[pymethods]
impl DispatchShop {
    /// All times are whole minutes from the start of the horizon.
    ///
    /// * `operations`: state, predecessor (-1 none, -2 never placed), earliest
    ///   start, latest end, shortest reservation, "append only" per operation;
    /// * `ranking`: weight, due date, base duration, priority, position in the
    ///   order, rank of the id;
    /// * `choices`: offsets, machine, reservation, physical processing time;
    /// * `holds`: offsets, resource, units;
    /// * `relations`: offsets, source, lag, "from end", "to end";
    /// * `tables`: number of states, setups and losses, `[table][from][to]`;
    /// * `machines`: table and rank of the id per machine;
    /// * `shifts`: offsets, opens and closes, for machines and for resources.
    #[new]
    #[pyo3(signature = (*, operations, ranking, choices, holds, relations, tables, machines, pools, shifts))]
    fn new(
        operations: (Vec<i64>, Vec<i64>, Vec<i64>, Vec<i64>, Vec<i64>, Vec<bool>),
        ranking: (Vec<f64>, Vec<f64>, Vec<i64>, Vec<i64>, Vec<i64>, Vec<i64>),
        choices: (Vec<i64>, Vec<i64>, Vec<i64>, Vec<f64>),
        holds: SpanColumns,
        relations: (Vec<i64>, Vec<i64>, Vec<i64>, Vec<bool>, Vec<bool>),
        tables: (usize, PyReadonlyArray1<'_, i64>, PyReadonlyArray1<'_, f64>),
        machines: (Vec<i64>, Vec<i64>),
        pools: Vec<i64>,
        shifts: [SpanColumns; 2],
    ) -> PyResult<Self> {
        let (states, predecessors, earliest, latest, shortest, append_only) = operations;
        let (weights, due, base_minutes, priority, sequence, operation_rank) = ranking;
        let (n, m) = (states.len(), machines.0.len());
        let columns = [
            predecessors.len(),
            earliest.len(),
            latest.len(),
            shortest.len(),
            append_only.len(),
            weights.len(),
            due.len(),
            base_minutes.len(),
            priority.len(),
            sequence.len(),
            operation_rank.len(),
        ];
        check(columns.iter().all(|&len| len == n), "operation columns")?;
        check(
            predecessors.iter().all(|&op| op < n as i64),
            "predecessor out of range",
        )?;
        let choice_rows = rows(&choices.0, n, choices.1.len(), "choice offsets")?;
        check(
            choices.2.len() == choices.1.len() && choices.3.len() == choices.1.len(),
            "choice columns",
        )?;
        let hold_rows = rows(&holds.0, n, holds.1.len(), "hold offsets")?;
        check(holds.2.len() == holds.1.len(), "hold columns")?;
        let resources = indices(&holds.1, pools.len(), "held resource out of range")?;
        let (relation_offsets, sources, lags, from_end, to_end) = relations;
        let relation_rows = rows(&relation_offsets, n, sources.len(), "relation offsets")?;
        check(
            [lags.len(), from_end.len(), to_end.len()] == [sources.len(); 3],
            "relation columns",
        )?;
        let sources = indices(&sources, n, "relation source out of range")?;
        let lags = ticks(&lags, "relation lag")?;
        let (n_states, setup, material) = tables;
        let (setup, material) = (setup.as_slice()?, material.as_slice()?);
        let cells = (n_states * n_states).max(1);
        check(
            setup.len() == material.len() && setup.len() % cells == 0,
            "setup tables",
        )?;
        let table_of = indices(&machines.0, setup.len() / cells, "setup table out of range")?;
        let mut pairs = Vec::new();
        for (op, &predecessor) in predecessors.iter().enumerate() {
            if let Ok(predecessor) = usize::try_from(predecessor) {
                pairs.push((predecessor, op));
            }
            pairs.extend(relation_rows.of(op).map(|k| (sources[k] as usize, op)));
        }
        let (successor_rows, successors) = grouped(&pairs, n);
        let mut urgency = Vec::with_capacity(choices.1.len());
        let mut room = Vec::with_capacity(choices.1.len());
        for op in 0..n {
            for choice in choice_rows.of(op) {
                let processing = choices.3[choice];
                urgency.push(weights[op].max(1e-9).ln() - processing.max(0.1).ln());
                room.push(due[op] - processing);
            }
        }
        let hold = |k: usize| Hold {
            resource: resources[k] as usize,
            units: holds.2[k],
        };
        let relation = |k: usize| Relation {
            source: sources[k] as usize,
            lag: lags[k],
            from_end: from_end[k],
            to_end: to_end[k],
        };
        let shop = Shop {
            states: indices(&states, n_states, "state out of range")?,
            predecessors,
            earliest: ticks(&earliest, "earliest start")?,
            latest: ticks(&latest, "latest end")?,
            append_only,
            choice_machine: indices(&choices.1, m, "machine out of range")?,
            choice_length: ticks(&choices.2, "reservation")?,
            choices: choice_rows,
            holds: (0..resources.len()).map(hold).collect(),
            hold_rows,
            relations: (0..sources.len()).map(relation).collect(),
            relation_rows,
            shortest: ticks(&shortest, "shortest reservation")?,
            successor_rows,
            successors,
            n_states,
            table_of: table_of.iter().map(|&table| table as usize).collect(),
            setup: ticks(setup, "setup")?,
            material: material.to_vec(),
            machine_shifts: self::shifts(&shifts[0], m, "machine shifts")?,
            resource_shifts: self::shifts(&shifts[1], pools.len(), "resource shifts")?,
            pool: pools,
            machine_rank: indices(&machines.1, m, "machine rank")?,
            operation_rank: indices(&operation_rank, n, "operation rank")?,
            base_minutes,
            priority,
            sequence,
            urgency,
            room,
        };
        Ok(Self { shop })
    }

    /// ATCS dispatch of the whole problem.
    #[pyo3(signature = (k1, k2, k3, time_limit_s=None))]
    fn greedy(
        &self,
        py: Python<'_>,
        k1: f64,
        k2: f64,
        k3: f64,
        time_limit_s: Option<f64>,
    ) -> PlacedArrays {
        let (shop, rule) = (&self.shop, AtcsRule { k1, k2, k3 });
        let deadline = deadline_after(time_limit_s);
        let (status, placed) = py.allow_threads(|| {
            let mut dispatch = Dispatch::new(shop, &shop.latest, &[], 0..shop.n_ops());
            let status = dispatch.run(shop.n_ops(), deadline, |plan| plan.pick_by_atcs(&rule));
            (status, dispatch.order)
        });
        self.arrays(py, status, &placed, &[])
    }

    /// One beam search per width from 1 to `max_width`, side by side.
    #[pyo3(signature = (max_width, k1, k2, k3, time_limit_s=None))]
    fn beam(
        &self,
        py: Python<'_>,
        max_width: usize,
        k1: f64,
        k2: f64,
        k3: f64,
        time_limit_s: Option<f64>,
    ) -> Vec<PlacedArrays> {
        let (shop, rule) = (&self.shop, AtcsRule { k1, k2, k3 });
        let deadline = deadline_after(time_limit_s);
        let outcomes: Vec<BeamOutcome> = py.allow_threads(|| {
            let widths = (1..=max_width).into_par_iter();
            widths
                .map(|width| beam_search(shop, width, &rule, deadline))
                .collect()
        });
        let rows = outcomes.iter();
        rows.map(|outcome| self.arrays(py, outcome.status, &outcome.best, &[]))
            .collect()
    }

    /// Put the operations of `todo` back around `fixed`, the most urgent first.
    ///
    /// Fixed starts and ends are microseconds; `closes` gives the moment by
    /// which an operation has to end because of a fixed successor.
    #[pyo3(signature = (fixed, todo, closes, time_limit_s=None))]
    fn repair(
        &self,
        py: Python<'_>,
        fixed: FixedRows,
        todo: Vec<i64>,
        closes: Vec<(i64, i64)>,
        time_limit_s: Option<f64>,
    ) -> PyResult<PlacedArrays> {
        let shop = &self.shop;
        let fixed = self.fixed_rows(&fixed)?;
        let todo = indices(&todo, shop.n_ops(), "operation out of range")?;
        let latest = self.latest_with(&closes)?;
        let deadline = deadline_after(time_limit_s);
        let (status, placed) = py.allow_threads(|| {
            let ops = todo.iter().map(|&op| op as usize);
            let mut dispatch = Dispatch::new(shop, &latest, &fixed, ops);
            let status = dispatch.run(todo.len(), deadline, Dispatch::pick_by_priority);
            (status, dispatch.order)
        });
        Ok(self.arrays(py, status, &placed, &fixed))
    }
}
