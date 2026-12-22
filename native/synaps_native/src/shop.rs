//! One problem as arrays. Nothing in here changes during a search.

use std::ops::Range;

use crate::occupancy::{Hold, Shifts, Tick};

/// Predecessor of an operation that starts a chain; any other negative one is
/// an operation nobody will place.
pub const NO_PREDECESSOR: i64 = -1;

/// Rows of a table in CSR form.
#[derive(Default)]
pub struct Rows(pub Vec<usize>);

impl Rows {
    #[inline]
    pub fn of(&self, row: usize) -> Range<usize> {
        self.0[row]..self.0[row + 1]
    }
}

/// A generalized precedence relation, seen from its target.
pub struct Relation {
    pub source: usize,
    pub lag: Tick,
    pub from_end: bool,
    pub to_end: bool,
}

pub struct Shop {
    pub states: Vec<u32>,
    pub predecessors: Vec<i64>,
    pub earliest: Vec<Tick>,
    pub latest: Vec<Tick>,
    pub append_only: Vec<bool>,
    /// Machines an operation may run on, with the minutes reserved there.
    pub choices: Rows,
    pub choice_machine: Vec<u32>,
    pub choice_length: Vec<Tick>,
    pub hold_rows: Rows,
    pub holds: Vec<Hold>,
    pub relation_rows: Rows,
    pub relations: Vec<Relation>,
    pub shortest: Vec<Tick>,
    /// Operations that wait for an operation, one entry per reason.
    pub successor_rows: Rows,
    pub successors: Vec<u32>,
    pub n_states: usize,
    pub table_of: Vec<usize>,
    pub setup: Vec<Tick>,
    pub material: Vec<f64>,
    pub machine_shifts: Shifts,
    pub resource_shifts: Shifts,
    pub pool: Vec<i64>,
    pub machine_rank: Vec<u32>,
    pub operation_rank: Vec<u32>,
    pub base_minutes: Vec<i64>,
    pub priority: Vec<i64>,
    pub sequence: Vec<i64>,
    /// `ln(weight) - ln(processing)` and `due - processing` of every choice.
    pub urgency: Vec<f64>,
    pub room: Vec<f64>,
}

impl Shop {
    pub fn n_ops(&self) -> usize {
        self.states.len()
    }

    pub fn n_machines(&self) -> usize {
        self.table_of.len()
    }

    #[inline]
    pub fn holds_of(&self, op: usize) -> &[Hold] {
        &self.holds[self.hold_rows.of(op)]
    }

    #[inline]
    pub fn relations_of(&self, op: usize) -> &[Relation] {
        &self.relations[self.relation_rows.of(op)]
    }

    #[inline]
    pub fn cell(&self, machine: usize, before: Option<u32>, state: u32) -> Option<usize> {
        let row = self.table_of[machine] * self.n_states + before? as usize;
        Some(row * self.n_states + state as usize)
    }

    #[inline]
    pub fn setup_between(&self, machine: usize, before: Option<u32>, state: u32) -> Tick {
        self.cell(machine, before, state)
            .map_or(0, |cell| self.setup[cell])
    }
}
