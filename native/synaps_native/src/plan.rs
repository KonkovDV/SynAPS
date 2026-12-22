//! A plan in the making: who is on which machine when, and what the pools have left.

use crate::occupancy::{Credit, Hold, Profile, Site, Tick};
use crate::shop::Shop;

/// Start and end of an operation that has not been placed.
pub const UNPLACED: Tick = Tick::MIN;

/// One operation on a machine. The lane of a machine is its work in time order.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Work {
    /// Begin of the setup.
    pub begin: Tick,
    pub start: Tick,
    pub end: Tick,
    pub op: u32,
    pub state: u32,
}

/// Where an operation would go on one machine; `begin` includes the setup.
#[derive(Clone, Copy)]
pub struct Spot {
    pub begin: Tick,
    pub setup: Tick,
    pub gap: usize,
}

impl Spot {
    pub const NONE: Spot = Spot {
        begin: UNPLACED,
        setup: 0,
        gap: 0,
    };

    #[inline]
    pub fn found(&self) -> bool {
        self.begin != UNPLACED
    }

    #[inline]
    pub fn start(&self) -> Tick {
        self.begin + self.setup
    }
}

/// One row of a finished plan.
#[derive(Clone, Copy)]
pub struct Placed {
    pub op: u32,
    pub machine: u32,
    pub start: Tick,
    pub end: Tick,
}

/// Pool usage changed over `[from, to)`: more of it, or less.
#[derive(Clone, Copy)]
pub struct Change {
    pub resource: usize,
    pub from: Tick,
    pub to: Tick,
    pub eased: bool,
}

pub struct Plan<'a> {
    pub shop: &'a Shop,
    /// Moment by which an operation has to end.
    pub latest: &'a [Tick],
    pub lanes: Vec<Vec<Work>>,
    pub used: Vec<Profile>,
    pub starts: Vec<Tick>,
    pub ends: Vec<Tick>,
}

impl Clone for Plan<'_> {
    fn clone(&self) -> Self {
        Self {
            shop: self.shop,
            latest: self.latest,
            lanes: self.lanes.clone(),
            used: self.used.clone(),
            starts: self.starts.clone(),
            ends: self.ends.clone(),
        }
    }

    fn clone_from(&mut self, source: &Self) {
        self.lanes.clone_from(&source.lanes);
        self.used.clone_from(&source.used);
        self.starts.clone_from(&source.starts);
        self.ends.clone_from(&source.ends);
    }
}

impl<'a> Plan<'a> {
    /// The plan that holds the rows of `fixed` and nothing else.
    pub fn new(shop: &'a Shop, latest: &'a [Tick], fixed: &[Placed]) -> Self {
        let n = shop.n_ops();
        let mut plan = Self {
            shop,
            latest,
            lanes: vec![Vec::new(); shop.n_machines()],
            used: Vec::new(),
            starts: vec![UNPLACED; n],
            ends: vec![UNPLACED; n],
        };
        let mut rows = fixed.to_vec();
        rows.sort_by_key(|row| row.start);
        let mut uses: Vec<Vec<(Tick, Tick, i64)>> = vec![Vec::new(); shop.pool.len()];
        for row in &rows {
            let (op, machine) = (row.op as usize, row.machine as usize);
            let begin = row.start - plan.setup_at(machine, plan.lanes[machine].len(), op);
            for hold in shop.holds_of(op) {
                uses[hold.resource].push((begin, row.end, hold.units));
            }
            plan.lanes[machine].push(Work {
                begin,
                start: row.start,
                end: row.end,
                op: row.op,
                state: shop.states[op],
            });
            plan.starts[op] = row.start;
            plan.ends[op] = row.end;
        }
        plan.used = uses.iter().map(|rows| Profile::of(rows)).collect();
        plan
    }

    /// State the machine is in before the work at `gap`.
    #[inline]
    pub fn state_before(&self, machine: usize, gap: usize) -> Option<u32> {
        Some(self.lanes[machine].get(gap.checked_sub(1)?)?.state)
    }

    /// Setup of `op` if it stood at `gap`.
    #[inline]
    pub fn setup_at(&self, machine: usize, gap: usize, op: usize) -> Tick {
        let state = self.shop.states[op];
        self.shop
            .setup_between(machine, self.state_before(machine, gap), state)
    }

    pub fn is_placed(&self, op: usize) -> bool {
        self.ends[op] != UNPLACED
    }

    /// Earliest start its release, its predecessor and its relations leave to `op`.
    #[inline]
    pub fn floor(&self, op: usize) -> Tick {
        let shop = self.shop;
        let mut floor = shop.earliest[op];
        if let Ok(predecessor) = usize::try_from(shop.predecessors[op]) {
            floor = floor.max(self.ends[predecessor]);
        }
        for relation in shop.relations_of(op) {
            let anchors = if relation.from_end {
                &self.ends
            } else {
                &self.starts
            };
            let reserved = if relation.to_end {
                shop.shortest[op]
            } else {
                0
            };
            floor = floor.max(anchors[relation.source] + relation.lag - reserved);
        }
        floor
    }

    fn site(&self) -> Site<'_> {
        Site {
            machine_shifts: &self.shop.machine_shifts,
            resource_shifts: &self.shop.resource_shifts,
            pool: &self.shop.pool,
            used: &self.used,
        }
    }

    /// Earliest legal place of `op` on the machine of `choice`, from `gap` on.
    pub fn search(&self, op: usize, choice: usize, floor: Tick, gap: usize) -> Spot {
        let shop = self.shop;
        let length = shop.choice_length[choice];
        let lane = &self.lanes[shop.choice_machine[choice] as usize];
        // The operation ends before the next one starts.
        let reach = floor + length;
        let is_last = shop.append_only[op] || lane.last().is_none_or(|work| work.start < reach);
        let mut gap = if is_last {
            lane.len()
        } else {
            gap + lane[gap..].partition_point(|work| work.start < reach)
        };
        loop {
            if gap > 0 && lane[gap - 1].start + length > self.latest[op] {
                return Spot::NONE;
            }
            if let Some(spot) = self.fit(op, choice, floor, gap) {
                return spot;
            }
            if gap == lane.len() {
                return Spot::NONE;
            }
            gap += 1;
        }
    }

    /// Earliest legal place between two neighbours of a machine sequence.
    #[inline]
    pub fn fit(&self, op: usize, choice: usize, floor: Tick, gap: usize) -> Option<Spot> {
        let shop = self.shop;
        let machine = shop.choice_machine[choice] as usize;
        let length = shop.choice_length[choice];
        let lane = &self.lanes[machine];
        let state = shop.states[op];
        let before = gap.checked_sub(1).map(|k| lane[k]);
        let state_before = before.map(|work| work.state);
        let setup = shop.setup_between(machine, state_before, state);
        let from = before.map_or(0, |work| work.end).max(floor - setup);
        let holds = shop.holds_of(op);
        let site = self.site();
        let Some(&next) = lane.get(gap) else {
            let limit = self.latest[op];
            let begin = site.earliest_begin(machine, holds, from, setup + length, limit, None)?;
            return Some(Spot { begin, setup, gap });
        };
        let asked = next.start - shop.setup_between(machine, Some(state), next.state);
        let limit = self.latest[op].min(asked);
        if from + setup + length > limit {
            return None;
        }
        let next_holds = shop.holds_of(next.op as usize);
        let credit = (asked > next.begin).then_some(Credit {
            from: next.begin,
            holds: next_holds,
        });
        let begin = site.earliest_begin(machine, holds, from, setup + length, limit, credit)?;
        if asked < next.begin
            && !site.may_begin_earlier(machine, next_holds, asked, next.begin, next.end)
        {
            return None;
        }
        Some(Spot { begin, setup, gap })
    }

    /// Put `op` where it was found; `changes` gets what that does to the pools.
    pub fn insert(&mut self, op: usize, choice: usize, spot: Spot, changes: &mut Vec<Change>) {
        let shop = self.shop;
        let machine = shop.choice_machine[choice] as usize;
        let work = Work {
            begin: spot.begin,
            start: spot.start(),
            end: spot.start() + shop.choice_length[choice],
            op: op as u32,
            state: shop.states[op],
        };
        changes.clear();
        let lane = &mut self.lanes[machine];
        let mut next_before = None;
        if let Some(next) = lane.get_mut(spot.gap) {
            next_before = Some(*next);
            next.begin = next.start - shop.setup_between(machine, Some(work.state), next.state);
        }
        lane.insert(spot.gap, work);
        self.starts[op] = work.start;
        self.ends[op] = work.end;
        if shop.pool.is_empty() {
            return;
        }
        if let Some(next) = next_before {
            let begin = self.lanes[machine][spot.gap + 1].begin;
            let eased = next.begin < begin;
            let span = (next.begin.min(begin), next.begin.max(begin));
            for hold in shop.holds_of(next.op as usize) {
                self.take(*hold, span, eased, changes);
            }
        }
        for hold in shop.holds_of(op) {
            self.take(*hold, (work.begin, work.end), false, changes);
        }
    }

    /// Book the units of `hold` over `[from, to)`, or give them back.
    fn take(
        &mut self,
        hold: Hold,
        (from, to): (Tick, Tick),
        eased: bool,
        changes: &mut Vec<Change>,
    ) {
        if from == to {
            return;
        }
        let units = if eased { -hold.units } else { hold.units };
        self.used[hold.resource].take(from, to, units);
        changes.push(Change {
            resource: hold.resource,
            from,
            to,
            eased,
        });
    }
}

#[cfg(test)]
mod tests {
    use super::{Placed, Plan};
    use crate::occupancy::{Tick, TICKS_PER_MINUTE};
    use crate::sample::{Dice, Sample};

    /// The search against a trial of every minute, judged by the sample.
    #[test]
    fn the_first_lawful_start_is_found() {
        let mut found = 0;
        for seed in 0..500 {
            let sample = Sample::new(seed);
            let shop = &sample.shop;
            let mut dice = Dice::new(seed);
            let mut plan = Plan::new(shop, &shop.latest, &[]);
            let mut rows: Vec<Placed> = Vec::new();
            for op in 0..shop.n_ops() {
                let choices = shop.choices.of(op);
                let choice = choices.start + dice.below(choices.len());
                let machine = shop.choice_machine[choice];
                let length = shop.choice_length[choice];
                let floor = plan.floor(op);
                let row = |start: Tick| Placed {
                    op: op as u32,
                    machine,
                    start,
                    end: start + length,
                };
                let expected = (0..900)
                    .map(|minute| minute * TICKS_PER_MINUTE)
                    .find(|&start| {
                        let mut trial = rows.clone();
                        trial.push(row(start));
                        start >= floor && sample.fault(&shop.latest, &trial).is_none()
                    });
                let spot = plan.search(op, choice, floor, 0);
                let start = spot.found().then(|| spot.start());
                assert_eq!(start, expected, "seed {seed} operation {op}");
                let Some(start) = start else {
                    break;
                };
                plan.insert(op, choice, spot, &mut Vec::new());
                rows.push(row(start));
                found += 1;
            }
        }
        assert!(found > 2000, "{found}");
    }
}
