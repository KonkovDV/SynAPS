//! Serial dispatch: one ready operation at a time goes to its earliest legal place.
//!
//! Native twin of the loops in `GreedyDispatch`, `BeamSearchDispatch` and
//! `IncrementalRepair`. The Python loops look at every ready operation on every
//! machine after each insertion. An insertion changes one machine and the pools
//! two operations hold, the new one and the one behind it. The kernel keeps what
//! it found and looks again only where the answer may have changed:
//!
//! * more units in use cannot make an earlier begin legal, and the begin found
//!   stays legal unless the new use meets it;
//! * a shorter setup behind the new operation returns units earlier, so all
//!   that depends on those pools is searched anew.

use std::cmp::Ordering;
use std::time::Instant;

use rayon::prelude::*;

use crate::occupancy::{Tick, TICKS_PER_MINUTE};
use crate::plan::{Change, Placed, Plan, Spot, Work};
use crate::shop::{Shop, NO_PREDECESSOR};

pub const DONE: i32 = 0;
pub const NOTHING_READY: i32 = 1;
pub const NO_SLOT: i32 = 2;
pub const TIMED_OUT: i32 = 3;

/// A place found for a ready operation and what its score needs.
#[derive(Clone, Copy)]
struct Slot {
    spot: Spot,
    /// Material lost by the setup, and minutes left to the due date.
    loss: f64,
    slack: f64,
}

impl Slot {
    const NONE: Slot = Slot {
        spot: Spot::NONE,
        loss: 0.0,
        slack: 0.0,
    };
}

/// What a change of the pools does to a spot found before.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Effect {
    None,
    /// Units it needs are taken: this begin may be gone, an earlier one is not back.
    Taken,
    /// Units come back earlier: an earlier begin may have become legal.
    Eased,
}

/// A plan in the making and the best spot of every ready operation per machine.
#[derive(Clone)]
pub struct Dispatch<'a> {
    shop: &'a Shop,
    plan: Plan<'a>,
    /// Operations of a machine that hold a resource: `[machine * resources + resource]`.
    holders: Vec<u32>,
    /// Sources an operation still waits for; none of its business if not on offer.
    waits: Vec<u32>,
    on_offer: Vec<bool>,
    ready: Vec<u32>,
    floors: Vec<Tick>,
    slots: Vec<Slot>,
    /// Setups above zero among the slots of the ready operations: total minutes
    /// and number per machine. Then the slots with a loss and all base durations.
    setups: Vec<(i64, i64)>,
    n_losses: i64,
    base_total: i64,
    pub order: Vec<Placed>,
}

impl<'a> Dispatch<'a> {
    /// The plan `fixed` with the operations of `todo` still to be placed.
    pub fn new(
        shop: &'a Shop,
        latest: &'a [Tick],
        fixed: &[Placed],
        todo: impl Iterator<Item = usize>,
    ) -> Self {
        let n = shop.n_ops();
        let mut dispatch = Self {
            shop,
            plan: Plan::new(shop, latest, fixed),
            holders: vec![0; shop.n_machines() * shop.pool.len()],
            waits: vec![0; n],
            on_offer: vec![false; n],
            ready: Vec::new(),
            floors: vec![0; n],
            slots: vec![Slot::NONE; shop.choice_machine.len()],
            setups: vec![(0, 0); shop.n_machines()],
            n_losses: 0,
            base_total: 0,
            order: Vec::new(),
        };
        for row in fixed {
            dispatch.note_holder(row.op as usize, row.machine as usize);
        }
        for op in todo {
            dispatch.on_offer[op] = true;
            dispatch.waits[op] = dispatch.open_sources(op);
        }
        for op in 0..n {
            if dispatch.on_offer[op] && dispatch.waits[op] == 0 {
                dispatch.offer(op);
            }
        }
        dispatch
    }

    fn note_holder(&mut self, op: usize, machine: usize) {
        for hold in self.shop.holds_of(op) {
            self.holders[machine * self.shop.pool.len() + hold.resource] += 1;
        }
    }

    fn open_sources(&self, op: usize) -> u32 {
        let predecessor = self.shop.predecessors[op];
        let waits_for_chain = predecessor != NO_PREDECESSOR
            && !usize::try_from(predecessor).is_ok_and(|source| self.plan.is_placed(source));
        let relations = self.shop.relations_of(op).iter();
        let open = relations.filter(|relation| !self.plan.is_placed(relation.source));
        u32::from(waits_for_chain) + open.count() as u32
    }

    /// Put `op` on the ready list and find its spot on every machine.
    fn offer(&mut self, op: usize) {
        self.floors[op] = self.plan.floor(op);
        let position = self.ready.partition_point(|&other| (other as usize) < op);
        self.ready.insert(position, op as u32);
        self.base_total += self.shop.base_minutes[op];
        for choice in self.shop.choices.of(op) {
            self.put(op, choice, self.search(op, choice, 0));
        }
    }

    #[inline]
    fn search(&self, op: usize, choice: usize, gap: usize) -> Spot {
        self.plan.search(op, choice, self.floors[op], gap)
    }

    /// Write a spot and keep the totals behind the ATCS scales.
    fn put(&mut self, op: usize, choice: usize, spot: Spot) {
        let shop = self.shop;
        let machine = shop.choice_machine[choice] as usize;
        let slot = if spot.found() {
            let before = self.plan.state_before(machine, spot.gap);
            let cell = shop.cell(machine, before, shop.states[op]);
            Slot {
                spot,
                loss: cell.map_or(0.0, |cell| shop.material[cell]),
                slack: (shop.room[choice] - minutes(spot.start())).max(0.0),
            }
        } else {
            Slot::NONE
        };
        let held = std::mem::replace(&mut self.slots[choice], slot);
        if held.spot.setup != spot.setup {
            let entry = &mut self.setups[machine];
            entry.0 += (spot.setup - held.spot.setup) / TICKS_PER_MINUTE;
            entry.1 += i64::from(spot.setup > 0) - i64::from(held.spot.setup > 0);
        }
        self.n_losses += i64::from(slot.loss > 0.0) - i64::from(held.loss > 0.0);
    }

    /// Place `op` where it was found and look again where the answer may have changed.
    fn place(&mut self, op: usize, choice: usize, changes: &mut Vec<Change>) {
        let shop = self.shop;
        let spot = self.slots[choice].spot;
        let machine = shop.choice_machine[choice] as usize;
        self.plan.insert(op, choice, spot, changes);
        self.note_holder(op, machine);
        self.order.push(Placed {
            op: op as u32,
            machine: machine as u32,
            start: self.plan.starts[op],
            end: self.plan.ends[op],
        });
        self.on_offer[op] = false;
        let position = self.ready.partition_point(|&other| (other as usize) < op);
        self.ready.remove(position);
        self.base_total -= shop.base_minutes[op];
        for choice in shop.choices.of(op) {
            self.put(op, choice, Spot::NONE);
        }
        for index in 0..self.ready.len() {
            let other = self.ready[index] as usize;
            for choice in shop.choices.of(other) {
                let is_split = shop.choice_machine[choice] as usize == machine;
                if is_split || !changes.is_empty() {
                    let split = is_split.then_some(spot.gap);
                    if let Some(spot) = self.revised(other, choice, split, changes) {
                        self.put(other, choice, spot);
                    }
                }
            }
        }
        for index in shop.successor_rows.of(op) {
            let successor = shop.successors[index] as usize;
            if self.on_offer[successor] {
                self.waits[successor] -= 1;
                if self.waits[successor] == 0 {
                    self.offer(successor);
                }
            }
        }
    }

    /// The spot of `choice` after an insertion, into gap `split` if it was on this
    /// machine; `None` if it stays.
    ///
    /// Gaps before the spot had no place for `op`. They still have none, unless
    /// one of them was split or units came back earlier.
    fn revised(
        &self,
        op: usize,
        choice: usize,
        split: Option<usize>,
        changes: &[Change],
    ) -> Option<Spot> {
        let mut spot = self.slots[choice].spot;
        let floor = self.floors[op];
        let mut has_moved = false;
        // Gaps from here on still have to be asked.
        let mut open = None;
        if let Some(split) = split.filter(|&split| !spot.found() || spot.gap >= split) {
            if spot.gap == split || self.shop.append_only[op] {
                open = Some(split);
            } else {
                let mut halves = [split, split + 1].into_iter();
                if let Some(spot) = halves.find_map(|gap| self.plan.fit(op, choice, floor, gap)) {
                    open = Some(spot.gap);
                }
                spot.gap += 1;
                has_moved = true;
            }
        }
        match self.effect_on(op, choice, spot, changes) {
            Effect::Eased => Some(self.search(op, choice, 0)),
            Effect::Taken => Some(self.search(op, choice, open.unwrap_or(spot.gap))),
            Effect::None => open
                .map(|gap| self.search(op, choice, gap))
                .or(has_moved.then_some(spot)),
        }
    }

    /// What the changes of the pools mean for the spot of `op` on one machine.
    fn effect_on(&self, op: usize, choice: usize, spot: Spot, changes: &[Change]) -> Effect {
        if changes.is_empty() {
            return Effect::None;
        }
        let shop = self.shop;
        let machine = shop.choice_machine[choice] as usize;
        let holds = |op: usize, resource: usize| {
            let mut holds = shop.holds_of(op).iter();
            holds.any(|hold| hold.resource == resource)
        };
        let end = spot.start() + shop.choice_length[choice];
        let next = self.plan.lanes[machine].get(spot.gap);
        let mut effect = Effect::None;
        for change in changes {
            if change.eased {
                if holds(op, change.resource)
                    || self.holders[machine * shop.pool.len() + change.resource] > 0
                {
                    return Effect::Eased;
                }
                continue;
            }
            if !spot.found() || effect == Effect::Taken {
                continue;
            }
            let is_met = spot.begin < change.to && change.from < end && holds(op, change.resource);
            let is_next_met = || {
                next.is_some_and(|next| {
                    holds(next.op as usize, change.resource)
                        && self.next_meets(op, machine, next, change)
                })
            };
            if is_met || is_next_met() {
                effect = Effect::Taken;
            }
        }
        effect
    }

    /// Would a longer setup of the operation behind `spot` need units now taken?
    fn next_meets(&self, op: usize, machine: usize, next: &Work, change: &Change) -> bool {
        let shop = self.shop;
        let begin = next.start - shop.setup_between(machine, Some(shop.states[op]), next.state);
        begin < change.to && change.from < next.begin
    }

    #[inline]
    fn end_of(&self, choice: usize) -> Tick {
        self.slots[choice].spot.start() + self.shop.choice_length[choice]
    }

    /// Machine on which `op` ends first; then the shorter setup, the lower loss, the id.
    fn best_choice(&self, op: usize) -> Option<usize> {
        let shop = self.shop;
        let choices = shop.choices.of(op);
        let found = choices.filter(|&choice| self.slots[choice].spot.found());
        found.min_by(|&a, &b| {
            let rank = |c: usize| shop.machine_rank[shop.choice_machine[c] as usize];
            let (slot_a, slot_b) = (&self.slots[a], &self.slots[b]);
            self.end_of(a)
                .cmp(&self.end_of(b))
                .then_with(|| slot_a.spot.setup.cmp(&slot_b.spot.setup))
                .then_with(|| slot_a.loss.total_cmp(&slot_b.loss))
                .then_with(|| rank(a).cmp(&rank(b)))
        })
    }

    /// Scales of the ATCS terms over the slots given: look-ahead, setup per machine, loss.
    fn atcs_scales(
        &self,
        rule: &AtcsRule,
        setups: &[(i64, i64)],
        losses: impl Iterator<Item = f64>,
    ) -> AtcsScales {
        let p_bar = (self.base_total as f64 / self.ready.len().max(1) as f64).max(1.0);
        let mut total = NeumaierSum::default();
        let mut count = 0u32;
        for loss in losses.filter(|&loss| loss > 0.0) {
            total.add(loss);
            count += 1;
        }
        let mean = |&(total, count): &(i64, i64)| (total as f64 / count.max(1) as f64).max(1.0);
        AtcsScales {
            slack: rule.k1 * p_bar,
            setup: setups.iter().map(|entry| rule.k2 * mean(entry)).collect(),
            loss: rule.k3 * (total.total() / f64::from(count.max(1))).max(1.0),
        }
    }

    #[inline]
    fn atcs_score(&self, choice: usize, scales: &AtcsScales) -> f64 {
        let shop = self.shop;
        let slot = &self.slots[choice];
        let mut score = shop.urgency[choice] - slot.slack / scales.slack;
        if slot.spot.setup > 0 {
            let machine = shop.choice_machine[choice] as usize;
            score -= (slot.spot.setup / TICKS_PER_MINUTE) as f64 / scales.setup[machine];
        }
        if slot.loss > 0.0 {
            score -= slot.loss / scales.loss;
        }
        score
    }

    fn ready_choices(&self) -> impl Iterator<Item = (usize, usize)> + '_ {
        let ops = self.ready.iter().map(|&op| op as usize);
        ops.flat_map(|op| self.shop.choices.of(op).map(move |choice| (op, choice)))
    }

    /// ATCS says which operation is next, the earliest completion on which machine.
    pub fn pick_by_atcs(&self, rule: &AtcsRule) -> Option<(usize, usize)> {
        let with_loss = if self.n_losses > 0 { usize::MAX } else { 0 };
        let losses = self.ready_choices().take(with_loss);
        let losses = losses.map(|(_, choice)| self.slots[choice].loss);
        let scales = self.atcs_scales(rule, &self.setups, losses);
        let mut best = f64::NEG_INFINITY;
        let mut chosen = None;
        for (op, choice) in self.ready_choices() {
            if self.slots[choice].spot.found() {
                let score = self.atcs_score(choice, &scales);
                if score > best || chosen.is_none() {
                    (best, chosen) = (score, Some(op));
                }
            }
        }
        let op = chosen?;
        self.best_choice(op).map(|choice| (op, choice))
    }

    /// Up to `width` operations by ATCS, each on the machine where it ends first.
    fn top_children(&self, rule: &AtcsRule, width: usize) -> Vec<(usize, usize)> {
        let shop = self.shop;
        let ops = self.ready.iter().map(|&op| op as usize);
        let slots: Vec<(usize, usize)> = ops
            .filter_map(|op| self.best_choice(op).map(|choice| (op, choice)))
            .collect();
        let mut setups = vec![(0, 0); shop.n_machines()];
        for &(_, choice) in &slots {
            let setup = self.slots[choice].spot.setup / TICKS_PER_MINUTE;
            let entry = &mut setups[shop.choice_machine[choice] as usize];
            entry.0 += setup;
            entry.1 += i64::from(setup > 0);
        }
        let losses = slots.iter().map(|&(_, choice)| self.slots[choice].loss);
        let scales = self.atcs_scales(rule, &setups, losses);
        let mut ranked: Vec<(f64, usize, usize)> = slots
            .iter()
            .map(|&(op, choice)| (self.atcs_score(choice, &scales), op, choice))
            .collect();
        ranked.sort_by(|a, b| {
            let by_score = b.0.partial_cmp(&a.0).unwrap_or(Ordering::Equal);
            by_score.then_with(|| shop.operation_rank[a.1].cmp(&shop.operation_rank[b.1]))
        });
        ranked.truncate(width);
        ranked.iter().map(|&(_, op, choice)| (op, choice)).collect()
    }

    /// The spot that ends first over everything ready.
    fn pick_earliest(&self) -> Option<(usize, usize)> {
        let shop = self.shop;
        let mut best: Option<((Tick, Tick, u32, u32), (usize, usize))> = None;
        for (op, choice) in self.ready_choices() {
            let spot = self.slots[choice].spot;
            if !spot.found() {
                continue;
            }
            let key = (
                self.end_of(choice),
                spot.setup,
                shop.machine_rank[shop.choice_machine[choice] as usize],
                shop.operation_rank[op],
            );
            if best.is_none_or(|(held, _)| key < held) {
                best = Some((key, (op, choice)));
            }
        }
        best.map(|(_, pick)| pick)
    }

    /// The most urgent order first, then the spot that ends first.
    pub fn pick_by_priority(&self) -> Option<(usize, usize)> {
        let shop = self.shop;
        let rank = |c: usize| shop.machine_rank[shop.choice_machine[c] as usize];
        let compare = |a: (usize, usize), b: (usize, usize)| -> Ordering {
            let (slot_a, slot_b) = (&self.slots[a.1], &self.slots[b.1]);
            shop.priority[b.0]
                .cmp(&shop.priority[a.0])
                .then_with(|| self.end_of(a.1).cmp(&self.end_of(b.1)))
                .then_with(|| slot_a.loss.total_cmp(&slot_b.loss))
                .then_with(|| slot_a.spot.start().cmp(&slot_b.spot.start()))
                .then_with(|| shop.sequence[a.0].cmp(&shop.sequence[b.0]))
                .then_with(|| a.0.cmp(&b.0))
                .then_with(|| rank(a.1).cmp(&rank(b.1)))
        };
        let mut best: Option<(usize, usize)> = None;
        for pick in self.ready_choices() {
            if self.slots[pick.1].spot.found()
                && best.is_none_or(|held| compare(pick, held) == Ordering::Less)
            {
                best = Some(pick);
            }
        }
        best
    }

    /// Place operations until none is left, stuck or out of time.
    pub fn run(
        &mut self,
        goal: usize,
        deadline: Option<Instant>,
        pick: impl Fn(&Self) -> Option<(usize, usize)>,
    ) -> i32 {
        let mut changes = Vec::new();
        while self.order.len() < goal {
            if deadline.is_some_and(|deadline| Instant::now() > deadline) {
                return TIMED_OUT;
            }
            if self.ready.is_empty() {
                return NOTHING_READY;
            }
            let Some((op, choice)) = pick(self) else {
                return NO_SLOT;
            };
            self.place(op, choice, &mut changes);
        }
        DONE
    }

    /// Identity of a partial plan, comparable between beams of any width.
    fn fingerprint(&self) -> Vec<(u32, Tick, u32)> {
        let shop = self.shop;
        let rows = self.order.iter().map(|row| {
            let machine = shop.machine_rank[row.machine as usize];
            (machine, row.start, shop.operation_rank[row.op as usize])
        });
        let mut rows: Vec<_> = rows.collect();
        rows.sort_unstable();
        rows
    }
}

/// Weights of slack, setup and material loss in the ATCS index.
pub struct AtcsRule {
    pub k1: f64,
    pub k2: f64,
    pub k3: f64,
}

/// Divisors of the three ATCS penalties at one step.
struct AtcsScales {
    slack: f64,
    setup: Vec<f64>,
    loss: f64,
}

/// Compensated sum, the one behind `sum()` of floats in Python 3.12 and later.
#[derive(Default)]
struct NeumaierSum {
    sum: f64,
    lost: f64,
}

impl NeumaierSum {
    fn add(&mut self, value: f64) {
        let next = self.sum + value;
        self.lost += if self.sum.abs() >= value.abs() {
            (self.sum - next) + value
        } else {
            (value - next) + self.sum
        };
        self.sum = next;
    }

    fn total(&self) -> f64 {
        if self.lost.is_finite() {
            self.sum + self.lost
        } else {
            self.sum
        }
    }
}

/// Best completed plan of a beam search and how the search ended.
pub struct BeamOutcome {
    pub best: Vec<Placed>,
    pub makespan: Tick,
    pub status: i32,
}

/// Filtered beam search (Ow & Morton 1989) of one width.
///
/// ATCS proposes up to `width` children per beam, a greedy completion of each
/// one ranks them by the makespan it reaches, the best `width` survive. The
/// incumbent is the best completion seen anywhere.
pub fn beam_search(
    shop: &Shop,
    width: usize,
    rule: &AtcsRule,
    deadline: Option<Instant>,
) -> BeamOutcome {
    let n = shop.n_ops();
    let mut beams = vec![Dispatch::new(shop, &shop.latest, &[], 0..n)];
    let mut outcome = BeamOutcome {
        best: Vec::new(),
        makespan: Tick::MAX,
        status: DONE,
    };
    for _ in 0..n {
        let children: Vec<(usize, usize, usize)> = beams
            .iter()
            .enumerate()
            .flat_map(|(beam, plan)| {
                let picks = plan.top_children(rule, width);
                picks
                    .into_iter()
                    .map(move |(op, choice)| (beam, op, choice))
            })
            .collect();
        let completed: Vec<_> = children
            .par_iter()
            .map(|&(beam, op, choice)| {
                let mut child = beams[beam].clone();
                child.place(op, choice, &mut Vec::new());
                let mut rollout = child.clone();
                let status = rollout.run(n, deadline, Dispatch::pick_earliest);
                (child, rollout.order, status)
            })
            .collect();
        let is_late = completed.iter().any(|row| row.2 == TIMED_OUT);
        let mut candidates = Vec::with_capacity(completed.len());
        for (child, order, status) in completed {
            if status != DONE {
                continue;
            }
            let makespan = order.iter().map(|row| row.end).max().unwrap_or(0);
            if makespan < outcome.makespan {
                outcome.makespan = makespan;
                outcome.best = order;
            }
            candidates.push((makespan, child.fingerprint(), child));
        }
        if is_late {
            outcome.status = TIMED_OUT;
            if outcome.best.is_empty() {
                outcome.best = beams.swap_remove(0).order;
            }
            return outcome;
        }
        if candidates.is_empty() {
            break;
        }
        candidates.sort_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)));
        candidates.truncate(width);
        beams = candidates.into_iter().map(|(_, _, child)| child).collect();
    }
    if outcome.best.is_empty() && n > 0 {
        outcome.status = NO_SLOT;
    }
    outcome
}

fn minutes(ticks: Tick) -> f64 {
    ticks as f64 / TICKS_PER_MINUTE as f64
}

#[cfg(test)]
mod tests {
    use super::{beam_search, AtcsRule, Dispatch, DONE};
    use crate::plan::Placed;
    use crate::sample::Sample;

    const RULE: AtcsRule = AtcsRule {
        k1: 2.0,
        k2: 0.5,
        k3: 0.5,
    };

    #[test]
    fn a_kept_spot_equals_a_fresh_search() {
        for seed in 0..600 {
            let sample = Sample::new(seed);
            let shop = &sample.shop;
            let mut dispatch = Dispatch::new(shop, &shop.latest, &[], 0..shop.n_ops());
            let mut changes = Vec::new();
            loop {
                for (op, choice) in dispatch.ready_choices() {
                    let kept = dispatch.slots[choice].spot;
                    let fresh = dispatch.search(op, choice, 0);
                    assert_eq!(kept.begin, fresh.begin, "seed {seed} operation {op}");
                    assert_eq!((kept.setup, kept.gap), (fresh.setup, fresh.gap));
                }
                let pick = match seed % 3 {
                    0 => dispatch.pick_by_atcs(&RULE),
                    1 => dispatch.pick_by_priority(),
                    _ => dispatch.pick_earliest(),
                };
                let Some((op, choice)) = pick else {
                    break;
                };
                dispatch.place(op, choice, &mut changes);
            }
            let fault = sample.fault(&shop.latest, &dispatch.order);
            assert_eq!(fault, None, "seed {seed}");
        }
    }

    #[test]
    fn work_goes_back_around_the_rows_that_stay() {
        let mut repaired = 0;
        for seed in 0..600 {
            let sample = Sample::new(seed);
            let shop = &sample.shop;
            let n = shop.n_ops();
            let mut whole = Dispatch::new(shop, &shop.latest, &[], 0..n);
            if whole.run(n, None, Dispatch::pick_earliest) != DONE {
                continue;
            }
            // The last operations of every chain leave the plan and come back.
            let (fixed, gone): (Vec<Placed>, Vec<Placed>) = whole
                .order
                .iter()
                .copied()
                .partition(|row| !shop.successor_rows.of(row.op as usize).is_empty());
            let todo = gone.iter().map(|row| row.op as usize);
            let mut dispatch = Dispatch::new(shop, &shop.latest, &fixed, todo);
            let status = dispatch.run(gone.len(), None, Dispatch::pick_by_priority);
            let mut rows = fixed.clone();
            rows.extend(&dispatch.order);
            assert_eq!(sample.fault(&shop.latest, &rows), None, "seed {seed}");
            repaired += i32::from(status == DONE);
        }
        assert!(repaired > 300, "{repaired}");
    }

    #[test]
    fn a_beam_keeps_every_rule() {
        for seed in 0..120 {
            let sample = Sample::new(seed);
            let shop = &sample.shop;
            for width in 1..4 {
                let outcome = beam_search(shop, width, &RULE, None);
                assert_eq!(
                    sample.fault(&shop.latest, &outcome.best),
                    None,
                    "seed {seed}"
                );
                if outcome.status == DONE {
                    assert_eq!(outcome.best.len(), shop.n_ops());
                }
            }
        }
    }
}
