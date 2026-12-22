//! When a machine and everything an operation holds are free.
//!
//! An occupancy `[begin, begin + length)` is setup and processing together. It
//! sits in one shift of the machine and of each resource held, and every pool
//! has the units for all of it (ADR-0005). Every native kernel asks here; the
//! Python twin is `_dispatch_support.earliest_legal_occupancy`.
//!
//! Time is in whole microseconds from the start of the horizon, the resolution
//! of the published datetimes, so nothing is compared with a tolerance.

pub type Tick = i64;

pub const TICKS_PER_MINUTE: Tick = 60_000_000;

/// Open spans of machines or resources, one row each.
///
/// A row without spans is open 24/7. Both bounds increase along a row, as
/// `synaps.calendar.open_shift_spans` returns them; whatever is never open has
/// one span that nothing can reach.
#[derive(Clone, Default)]
pub struct Shifts {
    off: Vec<usize>,
    open: Vec<Tick>,
    close: Vec<Tick>,
}

impl Shifts {
    /// `off` has one entry more than there are rows and ends with the number of spans.
    pub fn new(off: Vec<usize>, open: Vec<Tick>, close: Vec<Tick>) -> Self {
        Self { off, open, close }
    }

    /// Earliest `t >= from` whose `[t, t + length]` sits in one span of `row`.
    #[inline]
    pub fn earliest(&self, row: usize, from: Tick, length: Tick) -> Option<Tick> {
        let (first, last) = (self.off[row], self.off[row + 1]);
        if first == last {
            return Some(from);
        }
        let over = self.close[first..last].partition_point(|&close| close < from + length);
        (first + over..last)
            .map(|k| (from.max(self.open[k]), self.close[k]))
            .find(|&(begin, close)| begin + length <= close)
            .map(|(begin, _)| begin)
    }
}

/// Units of a resource one operation holds for as long as it occupies a machine.
#[derive(Clone, Copy)]
pub struct Hold {
    pub resource: usize,
    pub units: i64,
}

/// What others give back from `from` on if the occupancy asked about is taken.
#[derive(Clone, Copy)]
pub struct Credit<'a> {
    pub from: Tick,
    pub holds: &'a [Hold],
}

impl Credit<'_> {
    fn units(&self, resource: usize) -> i64 {
        self.holds
            .iter()
            .filter(|hold| hold.resource == resource)
            .map(|hold| hold.units)
            .sum()
    }
}

/// Units of one resource in use over time: `level[k]` on `[at[k], at[k + 1])`.
pub struct Profile {
    at: Vec<Tick>,
    level: Vec<i64>,
}

impl Clone for Profile {
    fn clone(&self) -> Self {
        Self {
            at: self.at.clone(),
            level: self.level.clone(),
        }
    }

    fn clone_from(&mut self, source: &Self) {
        self.at.clone_from(&source.at);
        self.level.clone_from(&source.level);
    }
}

impl Profile {
    pub fn new() -> Self {
        Self {
            at: vec![Tick::MIN],
            level: vec![0],
        }
    }

    /// Profile of many `(begin, end, units)` at once.
    pub fn of(uses: &[(Tick, Tick, i64)]) -> Self {
        let mut events: Vec<(Tick, i64)> = uses
            .iter()
            .filter(|&&(begin, end, _)| begin < end)
            .flat_map(|&(begin, end, units)| [(begin, units), (end, -units)])
            .collect();
        events.sort_unstable();
        let mut profile = Self::new();
        for (time, units) in events {
            let last = profile.at.len() - 1;
            let level = profile.level[last] + units;
            if profile.at[last] == time {
                profile.level[last] = level;
            } else {
                profile.at.push(time);
                profile.level.push(level);
            }
        }
        profile
    }

    /// Segment that begins at `time`; the one `time` falls into is cut in two.
    fn cut(&mut self, time: Tick) -> usize {
        let k = self.at.partition_point(|&at| at < time);
        if k == self.at.len() || self.at[k] > time {
            self.at.insert(k, time);
            self.level.insert(k, self.level[k - 1]);
        }
        k
    }

    /// Take `units` over `[begin, end)`, or give them back when negative.
    pub fn take(&mut self, begin: Tick, end: Tick, units: i64) {
        if begin >= end {
            return;
        }
        let first = self.cut(begin);
        let last = self.cut(end);
        for level in &mut self.level[first..last] {
            *level += units;
        }
    }

    /// Most units in use at one moment of `[begin, end)`.
    pub fn peak(&self, begin: Tick, end: Tick) -> i64 {
        if begin >= end {
            return 0;
        }
        let first = self.at.partition_point(|&at| at <= begin) - 1;
        let last = self.at.partition_point(|&at| at < end);
        self.level[first..last].iter().copied().max().unwrap_or(0)
    }

    /// Earliest `t >= from` with at most `spare` units out over `[t, t + length)`.
    ///
    /// From `given.0` on, `given.1` units of what is out do not count. They were
    /// taken at that moment, so a segment begins there.
    pub fn earliest(
        &self,
        from: Tick,
        length: Tick,
        spare: i64,
        given: (Tick, i64),
    ) -> Option<Tick> {
        if spare < 0 {
            return None;
        }
        let mut begin = from;
        let mut k = self.at.partition_point(|&at| at <= from) - 1;
        while k < self.at.len() && self.at[k] < begin + length {
            let back = if self.at[k] >= given.0 { given.1 } else { 0 };
            if self.level[k] - back > spare {
                // Nothing is out after the last cut, so a busy segment has an end.
                begin = *self.at.get(k + 1)?;
            }
            k += 1;
        }
        Some(begin)
    }
}

/// The shop floor as an occupancy meets it: shifts, pools and what is taken.
#[derive(Clone, Copy)]
pub struct Site<'a> {
    pub machine_shifts: &'a Shifts,
    pub resource_shifts: &'a Shifts,
    pub pool: &'a [i64],
    pub used: &'a [Profile],
}

impl Site<'_> {
    /// Earliest begin `>= from` of an occupancy of `length`, None if it would end after `limit`.
    ///
    /// An illegal begin with a legal one behind it breaks a rule at its left
    /// end: a shift has not opened yet, or a unit is still out. Every step
    /// moves the begin to a bound each legal begin respects, so the first one
    /// that nothing moves is the least.
    pub fn earliest_begin(
        &self,
        machine: usize,
        holds: &[Hold],
        from: Tick,
        length: Tick,
        limit: Tick,
        credit: Option<Credit<'_>>,
    ) -> Option<Tick> {
        let mut begin = from;
        loop {
            let mut next = self.machine_shifts.earliest(machine, begin, length)?;
            for hold in holds {
                let given = credit.map_or((0, 0), |c| (c.from, c.units(hold.resource)));
                let spare = self.pool[hold.resource] - hold.units;
                next = self.resource_shifts.earliest(hold.resource, next, length)?;
                next = self.used[hold.resource].earliest(next, length, spare, given)?;
            }
            if next + length > limit {
                return None;
            }
            if next == begin {
                return Some(begin);
            }
            begin = next;
        }
    }

    /// May an occupancy that is legal from `held` on begin at `begin` already?
    pub fn may_begin_earlier(
        &self,
        machine: usize,
        holds: &[Hold],
        begin: Tick,
        held: Tick,
        end: Tick,
    ) -> bool {
        let length = end - begin;
        self.machine_shifts.earliest(machine, begin, length) == Some(begin)
            && holds.iter().all(|hold| {
                self.resource_shifts.earliest(hold.resource, begin, length) == Some(begin)
                    && self.used[hold.resource].peak(begin, held) + hold.units
                        <= self.pool[hold.resource]
            })
    }
}

#[cfg(test)]
mod tests {
    use super::{Profile, Shifts, Tick};
    use crate::sample::Dice;

    #[test]
    fn a_span_has_to_hold_all_of_it() {
        let shifts = Shifts::new(vec![0, 2, 2], vec![0, 480], vec![60, 960]);
        assert_eq!(shifts.earliest(0, 0, 60), Some(0));
        assert_eq!(shifts.earliest(0, 0, 70), Some(480));
        assert_eq!(shifts.earliest(0, 900, 60), Some(900));
        assert_eq!(shifts.earliest(0, 901, 60), None);
        assert_eq!(shifts.earliest(1, 12, 15), Some(12));
    }

    #[test]
    fn a_profile_equals_a_count_of_every_moment() {
        const LAST: usize = 90;
        for seed in 0..400 {
            let mut dice = Dice::new(seed);
            let mut levels = [0i64; LAST];
            let mut uses = Vec::new();
            for _ in 0..dice.below(12) {
                let begin = dice.below(50);
                let end = begin + dice.below(20);
                let units = 1 + dice.below(3) as i64;
                uses.push((begin as Tick, end as Tick, units));
                levels[begin..end]
                    .iter_mut()
                    .for_each(|level| *level += units);
            }
            let mut profile = Profile::of(&uses);
            for _ in 0..4 {
                let begin = dice.below(50);
                let end = begin + dice.below(20);
                let units = dice.below(5) as i64 - 2;
                profile.take(begin as Tick, end as Tick, units);
                levels[begin..end]
                    .iter_mut()
                    .for_each(|level| *level += units);
            }
            let from = dice.below(60);
            let length = 1 + dice.below(12);
            let peak = levels[from..from + length].iter().max();
            assert_eq!(
                Some(&profile.peak(from as Tick, (from + length) as Tick)),
                peak
            );
            let cut = profile.at[dice.below(profile.at.len())].max(0) as usize;
            let given = (cut, dice.below(3) as i64);
            let spare = dice.below(5) as i64;
            let out = |at: usize| {
                let level = levels.get(at).copied().unwrap_or(0);
                level - if at >= given.0 { given.1 } else { 0 }
            };
            let is_free = |begin: usize| (begin..begin + length).all(|at| out(at) <= spare);
            let expected = (from..LAST + 1).find(|&begin| is_free(begin));
            let found = profile.earliest(
                from as Tick,
                length as Tick,
                spare,
                (given.0 as Tick, given.1),
            );
            assert_eq!(found, expected.map(|begin| begin as Tick), "seed {seed}");
        }
    }
}
