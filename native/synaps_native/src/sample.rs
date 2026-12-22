//! Small random shops for the tests, and a judge that shares nothing with the kernel.

use crate::occupancy::{Hold, Shifts, Tick, TICKS_PER_MINUTE};
use crate::plan::Placed;
use crate::shop::{Relation, Rows, Shop, NO_PREDECESSOR};

type Spans = Vec<(Tick, Tick)>;

pub struct Dice(u64);

impl Dice {
    pub fn new(seed: u64) -> Self {
        let mut dice = Self(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1);
        for _ in 0..4 {
            dice.below(2);
        }
        dice
    }

    pub fn below(&mut self, bound: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 >> 11) as usize % bound
    }

    /// Whole minutes in `low..high`, as ticks.
    fn minutes(&mut self, low: usize, high: usize) -> Tick {
        (low + self.below(high - low)) as Tick * TICKS_PER_MINUTE
    }

    fn chance(&mut self, percent: usize) -> bool {
        self.below(100) < percent
    }

    fn shifts(&mut self, rows: usize, is_on: bool) -> (Shifts, Vec<Spans>) {
        let mut spans = vec![Vec::new(); rows];
        for row in &mut spans {
            if is_on && self.chance(60) {
                let mut open = self.minutes(0, 20);
                for _ in 0..1 + self.below(4) {
                    let close = open + self.minutes(15, 60);
                    row.push((open, close));
                    open = close + self.minutes(1, 25);
                }
            }
        }
        let mut offsets = vec![0];
        for row in &spans {
            offsets.push(offsets.last().unwrap() + row.len());
        }
        let flat = || spans.iter().flatten();
        let (opens, closes) = (flat().map(|s| s.0).collect(), flat().map(|s| s.1).collect());
        (Shifts::new(offsets, opens, closes), spans)
    }
}

/// A shop with every kind of rule switched on in about half of the seeds.
pub struct Sample {
    pub shop: Shop,
    machine_spans: Vec<Spans>,
    resource_spans: Vec<Spans>,
}

impl Sample {
    pub fn new(seed: u64) -> Self {
        let mut dice = Dice::new(seed);
        let machines = 1 + dice.below(3);
        let states = 1 + dice.below(4);
        let has_windows = dice.chance(40);
        let mut order_of = Vec::new();
        for order in 0..2 + dice.below(4) {
            order_of.extend(vec![order; 1 + dice.below(4)]);
        }
        let n = order_of.len();
        let chained = |op: usize| op > 0 && order_of[op - 1] == order_of[op];
        let pool: Vec<i64> = match dice.below(2) {
            0 => Vec::new(),
            _ => vec![1 + dice.below(2) as i64; 1 + dice.below(2)],
        };
        let (mut choices, mut hold_rows, mut relation_rows) = (vec![0], vec![0], vec![0]);
        let (mut choice_machine, mut choice_length) = (Vec::new(), Vec::new());
        let (mut holds, mut relations, mut pairs) = (Vec::new(), Vec::new(), Vec::new());
        let mut shortest = Vec::new();
        for op in 0..n {
            let must = dice.below(machines);
            let first = choice_length.len();
            for machine in 0..machines {
                if machine == must || dice.chance(50) {
                    choice_machine.push(machine as u32);
                    choice_length.push(dice.minutes(1, 12));
                }
            }
            choices.push(choice_machine.len());
            shortest.push(*choice_length[first..].iter().min().unwrap());
            for (resource, &units) in pool.iter().enumerate() {
                if dice.chance(50) {
                    let units = 1 + dice.below(units as usize) as i64;
                    holds.push(Hold { resource, units });
                }
            }
            hold_rows.push(holds.len());
            if chained(op) {
                pairs.push((op - 1, op));
            }
            if op > 1 && dice.chance(15) {
                let source = dice.below(op - 1);
                pairs.push((source, op));
                relations.push(Relation {
                    source,
                    lag: dice.minutes(0, 9),
                    from_end: dice.chance(50),
                    to_end: dice.chance(50),
                });
            }
            relation_rows.push(relations.len());
        }
        let has_setups = dice.chance(60);
        let cells = states * states;
        let setup = (0..machines * cells)
            .map(|cell| {
                let is_change = cell % cells / states != cell % states;
                let minutes = dice.minutes(0, 9);
                Tick::from(has_setups && is_change) * minutes
            })
            .collect::<Vec<_>>();
        let (machine_shifts, machine_spans) = {
            let is_on = dice.chance(40);
            dice.shifts(machines, is_on)
        };
        let (resource_shifts, resource_spans) = {
            let is_on = dice.chance(30);
            dice.shifts(pool.len(), is_on)
        };
        let mut successors = vec![Vec::new(); n];
        for (source, op) in pairs {
            successors[source].push(op as u32);
        }
        let mut successor_rows = vec![0];
        for row in &successors {
            successor_rows.push(successor_rows.last().unwrap() + row.len());
        }
        let mut column = |low: usize, high: usize| -> Vec<Tick> {
            (0..n).map(|_| dice.minutes(low, high)).collect()
        };
        let shop = Shop {
            states: column(0, states)
                .iter()
                .map(|&t| (t / TICKS_PER_MINUTE) as u32)
                .collect(),
            predecessors: (0..n)
                .map(|op| {
                    if chained(op) {
                        op as i64 - 1
                    } else {
                        NO_PREDECESSOR
                    }
                })
                .collect(),
            earliest: column(0, if has_windows { 40 } else { 1 }),
            latest: column(if has_windows { 90 } else { 899 }, 900),
            append_only: vec![false; n],
            choices: Rows(choices),
            urgency: vec![0.0; choice_machine.len()],
            room: vec![50.0; choice_machine.len()],
            choice_machine,
            choice_length,
            hold_rows: Rows(hold_rows),
            holds,
            relation_rows: Rows(relation_rows),
            relations,
            shortest,
            successor_rows: Rows(successor_rows),
            successors: successors.concat(),
            n_states: states,
            table_of: (0..machines).collect(),
            material: setup
                .iter()
                .map(|&t| (t / TICKS_PER_MINUTE % 3) as f64)
                .collect(),
            setup,
            machine_shifts,
            resource_shifts,
            pool,
            machine_rank: (0..machines as u32).collect(),
            operation_rank: (0..n as u32).rev().collect(),
            base_minutes: column(1, 12)
                .iter()
                .map(|&t| t / TICKS_PER_MINUTE)
                .collect(),
            priority: column(0, 3),
            sequence: (0..n as i64).collect(),
        };
        Self {
            shop,
            machine_spans,
            resource_spans,
        }
    }

    /// What is wrong with a plan of some of the operations.
    pub fn fault(&self, latest: &[Tick], rows: &[Placed]) -> Option<&'static str> {
        let shop = &self.shop;
        let mut rows = rows.to_vec();
        rows.sort_by_key(|row| (row.machine, row.start));
        let in_one = |spans: &Spans, begin: Tick, end: Tick| {
            spans.is_empty()
                || spans
                    .iter()
                    .any(|&(open, close)| open <= begin && end <= close)
        };
        let find = |op: usize| rows.iter().find(|row| row.op as usize == op);
        let mut uses = Vec::new();
        for (k, row) in rows.iter().enumerate() {
            let (op, machine) = (row.op as usize, row.machine as usize);
            let state = shop.states[op] as usize;
            let before = k.checked_sub(1).map(|k| rows[k]);
            let before = before.filter(|before| before.machine == row.machine);
            let begin = before.map_or(row.start, |before| {
                let cells = shop.n_states * shop.n_states;
                let from = shop.states[before.op as usize] as usize;
                row.start - shop.setup[machine * cells + from * shop.n_states + state]
            });
            if before.is_some_and(|before| begin < before.end) {
                return Some("two operations at once on a machine");
            }
            let mut choices = shop.choices.of(op);
            let is_offered = choices.any(|c| {
                shop.choice_machine[c] == row.machine
                    && shop.choice_length[c] == row.end - row.start
            });
            if !is_offered {
                return Some("wrong machine or wrong length");
            }
            if row.start < shop.earliest[op] || row.end > latest[op] || begin < 0 {
                return Some("outside of its window");
            }
            if !in_one(&self.machine_spans[machine], begin, row.end) {
                return Some("outside of a shift of the machine");
            }
            if let Ok(source) = usize::try_from(shop.predecessors[op]) {
                if find(source).is_some_and(|source| source.end > row.start) {
                    return Some("before its predecessor");
                }
            }
            for index in shop.relation_rows.of(op) {
                let relation = &shop.relations[index];
                let anchor = |row: &Placed, is_end| if is_end { row.end } else { row.start };
                let is_early = find(relation.source).is_some_and(|source| {
                    anchor(source, relation.from_end) + relation.lag > anchor(row, relation.to_end)
                });
                if is_early {
                    return Some("too early after a relation");
                }
            }
            for index in shop.hold_rows.of(op) {
                let hold = shop.holds[index];
                if !in_one(&self.resource_spans[hold.resource], begin, row.end) {
                    return Some("outside of a shift of a resource");
                }
                uses.push((hold.resource, begin, row.end, hold.units));
            }
        }
        let is_over = uses.iter().any(|&(resource, moment, _, _)| {
            let out = uses.iter().filter(|&&(other, begin, end, _)| {
                other == resource && begin <= moment && moment < end
            });
            out.map(|row| row.3).sum::<i64>() > shop.pool[resource]
        });
        is_over.then_some("more units out than the pool has")
    }
}
