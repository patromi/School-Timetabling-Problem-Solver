"""Numba kernel of the LNS rebuild (src/lns.py).

Same search as the Python `rebuild`, node for node: same order of pieces and
times, same bound, same node and leaf budgets, same draws from `rng`. Only
the speed differs; tests/test_lns_numba.py compares the two, and the Python
version stays the readable reference.

The depth-first search is a state machine (`_search`) that stops in two
cases and is resumed by `rebuild_numba`:

- LEAF: a complete placement, to be scored by the solver's evaluator. The
  cost rules therefore stay in one place;
- NEED_RANDOM: the buffer of `rng.random()` values (ties between times) is
  used up.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

import numba
import numpy as np
from numpy.typing import NDArray

from src.evaluator_ref._cache import INFEASIBILITY_WEIGHT, valid_start_time_ids
from src.llm.helpers import event_resource_ids
from src.model import Instance, Solution, SolutionEvent

if TYPE_CHECKING:
    from src.lns import _BusyTimeBound
    from src.numba_eval import NumbaIncrementalEvaluator

IntArray = NDArray[np.int64]

_COST_FUNCTIONS = {"Linear": 0, "Quadratic": 1, "Step": 2}

# results of _search
_DONE, _STOPPED, _LEAF, _NEED_RANDOM = 0, 1, 2, 3
# phases of _search
_ENTER, _NEXT, _RETURN = 0, 1, 2
# slots of the state vector
_DEPTH, _PHASE, _NODES, _LEAVES, _CUTS, _RAND, _TOTAL = 0, 1, 2, 3, 4, 5, 6
_STATE_SIZE = 7

_RANDOM_CHUNK = 256


# ---------------------------------------------------------------- kernels


@numba.njit(cache=True)
def _resource_cost(  # noqa: C901 — one kernel, split only by phase
    r: int,
    busy: IntArray,
    remaining_hours: int,
    remaining_pieces: int,
    open_groups: NDArray[np.bool_],
    terms: tuple[IntArray, ...],
) -> int:
    """_BusyTimeBound.resource_cost on arrays."""
    term_off, term_data, tg_off, tg_flat, group_off, group_pos = terms
    total = 0
    for k in range(term_off[r], term_off[r + 1]):
        is_cluster = term_data[k, 0] == 1
        minimum, maximum = term_data[k, 3], term_data[k, 4]
        if is_cluster:
            active = 0
            for j in range(tg_off[k], tg_off[k + 1]):
                g = tg_flat[j]
                for i in range(group_off[g], group_off[g + 1]):
                    if busy[r, group_pos[i]] > 0:
                        active += 1
                        break
            deviation = max(0, active - maximum) + max(
                0, minimum - active - remaining_pieces
            )
        else:
            final = 0
            changing = 0
            for j in range(tg_off[k], tg_off[k + 1]):
                g = tg_flat[j]
                first = -1
                last = -1
                count = 0
                for i in range(group_off[g], group_off[g + 1]):
                    if busy[r, group_pos[i]] > 0:
                        if first < 0:
                            first = i
                        last = i
                        count += 1
                idle = last - first + 1 - count if count >= 2 else 0
                if open_groups[g]:
                    changing += idle
                else:
                    final += idle
            deviation = max(0, final + max(0, changing - remaining_hours) - maximum)
        if term_data[k, 2] == 1:
            deviation = deviation * deviation
        elif term_data[k, 2] == 2:
            deviation = 1 if deviation != 0 else 0
        total += term_data[k, 1] * deviation
    return total


@numba.njit(cache=True)
def _all_costs(
    busy: IntArray, open_groups: NDArray[np.bool_], terms: tuple[IntArray, ...]
) -> IntArray:
    n = len(terms[0]) - 1
    out = np.zeros(n, dtype=np.int64)
    for r in range(n):
        out[r] = _resource_cost(r, busy, 0, 0, open_groups, terms)
    return out


@numba.njit(cache=True)
def _add_events(
    busy: IntArray,
    events: IntArray,
    start: IntArray,
    dur: IntArray,
    res_off: IntArray,
    res_flat: IntArray,
    sign: int,
) -> None:
    for k in events:
        if start[k] < 0:
            continue
        for i in range(res_off[k], res_off[k + 1]):
            for s in range(start[k], start[k] + dur[k]):
                busy[res_flat[i], s] += sign


@numba.njit(cache=True)
def _select_events(
    start: IntArray,
    movable: NDArray[np.bool_],
    res_off: IntArray,
    res_flat: IntArray,
    time_ok: NDArray[np.bool_],
    res_ok: NDArray[np.bool_],
) -> IntArray:
    """Movable events at a chosen time with at least one chosen resource."""
    out = np.empty(len(start), dtype=np.int64)
    n = 0
    for k in range(len(start)):
        if start[k] < 0 or not movable[k] or not time_ok[start[k]]:
            continue
        for i in range(res_off[k], res_off[k + 1]):
            if res_ok[res_flat[i]]:
                out[n] = k
                n += 1
                break
    return out[:n]


@numba.njit(cache=True)
def _place(
    n: int,
    t: int,
    sign: int,
    state: IntArray,
    pieces: tuple[IntArray, ...],
    busy: IntArray,
    remaining: IntArray,
    contrib: IntArray,
    open_groups: NDArray[np.bool_],
    terms: tuple[IntArray, ...],
) -> None:
    """Put piece `n` at time `t` (sign 1) or take it back (sign -1)."""
    dur, res_off, res, mult = pieces[0], pieces[1], pieces[2], pieces[3]
    for i in range(res_off[n], res_off[n + 1]):
        r = res[i]
        for s in range(t, t + dur[n]):
            busy[r, s] += sign
        remaining[r, 0] -= sign * dur[n] * mult[i]
        remaining[r, 1] -= sign * mult[i]
        cost = _resource_cost(
            r, busy, remaining[r, 0], remaining[r, 1], open_groups, terms
        )
        state[_TOTAL] += cost - contrib[r]
        contrib[r] = cost


@numba.njit(cache=True)
def _expand(  # noqa: C901 — one kernel, split only by phase
    n: int,
    state: IntArray,
    pieces: tuple[IntArray, ...],
    options: IntArray,
    tries: IntArray,
    keys: NDArray[np.float64],
    n_tries: IntArray,
    busy: IntArray,
    remaining: IntArray,
    contrib: IntArray,
    open_groups: NDArray[np.bool_],
    terms: tuple[IntArray, ...],
    rand: NDArray[np.float64],
) -> None:
    """Bounds of every free time of piece `n`, sorted by (bound, random)."""
    dur, res_off, res, mult, n_options = pieces
    lo, hi = res_off[n], res_off[n + 1]
    rest = state[_TOTAL]
    for i in range(lo, hi):
        rest -= contrib[res[i]]
    m = 0
    for o in range(n_options[n]):
        t = options[n, o]
        free = True
        for i in range(lo, hi):
            for s in range(t, t + dur[n]):
                if busy[res[i], s] > 0:
                    free = False
                    break
            if not free:
                break
        if not free:
            continue
        state[_NODES] += 1
        bound = rest
        for i in range(lo, hi):
            r = res[i]
            for s in range(t, t + dur[n]):
                busy[r, s] += 1
            bound += _resource_cost(
                r,
                busy,
                remaining[r, 0] - dur[n] * mult[i],
                remaining[r, 1] - mult[i],
                open_groups,
                terms,
            )
            for s in range(t, t + dur[n]):
                busy[r, s] -= 1
        key = rand[state[_RAND]]
        state[_RAND] += 1
        j = m
        while j > 0 and (
            tries[n, j - 1, 0] > bound
            or (tries[n, j - 1, 0] == bound and keys[n, j - 1] > key)
        ):
            tries[n, j, 0] = tries[n, j - 1, 0]
            tries[n, j, 1] = tries[n, j - 1, 1]
            keys[n, j] = keys[n, j - 1]
            j -= 1
        tries[n, j, 0] = bound
        tries[n, j, 1] = t
        keys[n, j] = key
        m += 1
    n_tries[n] = m


@numba.njit(cache=True)
def _search(  # noqa: C901 — one kernel, split only by phase
    state: IntArray,
    limit: int,
    base: int,
    prune: bool,
    max_nodes: int,
    max_leaves: int,
    pieces: tuple[IntArray, ...],
    options: IntArray,
    original: IntArray,
    assign: IntArray,
    tries: IntArray,
    keys: NDArray[np.float64],
    n_tries: IntArray,
    cursor: IntArray,
    busy: IntArray,
    remaining: IntArray,
    contrib: IntArray,
    open_groups: NDArray[np.bool_],
    terms: tuple[IntArray, ...],
    rand: NDArray[np.float64],
) -> int:
    """Run the search until it ends or needs the caller (see module doc)."""
    n_pieces = len(assign)
    n_options = pieces[4]
    while True:
        n = state[_DEPTH]
        phase = state[_PHASE]
        if phase == _ENTER:
            if state[_NODES] >= max_nodes or state[_LEAVES] >= max_leaves:
                return _STOPPED
            if n == n_pieces:
                state[_NODES] += 1
                state[_PHASE] = _RETURN
                for i in range(n_pieces):
                    if assign[i] != original[i]:
                        state[_LEAVES] += 1
                        return _LEAF
                continue
            if state[_RAND] + n_options[n] > len(rand):
                return _NEED_RANDOM
            _expand(
                n,
                state,
                pieces,
                options,
                tries,
                keys,
                n_tries,
                busy,
                remaining,
                contrib,
                open_groups,
                terms,
                rand,
            )
            cursor[n] = 0
            state[_PHASE] = _NEXT
        elif phase == _NEXT:
            c = cursor[n]
            if c >= n_tries[n]:
                state[_PHASE] = _RETURN
            elif prune and base + tries[n, c, 0] > limit:
                state[_CUTS] += 1  # sorted by bound: the rest is cut too
                state[_PHASE] = _RETURN
            else:
                state[_NODES] += 1
                t = tries[n, c, 1]
                assign[n] = t
                _place(
                    n,
                    t,
                    1,
                    state,
                    pieces,
                    busy,
                    remaining,
                    contrib,
                    open_groups,
                    terms,
                )
                state[_DEPTH] = n + 1
                state[_PHASE] = _ENTER
        else:
            if n == 0:
                return _DONE
            n -= 1
            _place(
                n,
                assign[n],
                -1,
                state,
                pieces,
                busy,
                remaining,
                contrib,
                open_groups,
                terms,
            )
            cursor[n] += 1
            state[_DEPTH] = n
            state[_PHASE] = _NEXT


# ----------------------------------------------------- instance and plan data


class LnsIndex:
    """An instance's times, groups, resources and bounded terms as arrays."""

    def __init__(self, instance: Instance, bound: _BusyTimeBound) -> None:
        self.instance = instance
        self.bound = bound
        self.time_ids = [t.id for t in instance.times]
        self.pos = {t: k for k, t in enumerate(self.time_ids)}
        day_groups = {g.id for g in instance.time_groups if g.kind == "Day"}
        self.time_day = [
            next((g for g in t.group_refs if g in day_groups), "")
            for t in instance.times
        ]
        self.days = sorted(set(self.time_day))
        self._time_ok: dict[frozenset[str], NDArray[np.bool_]] = {}
        self._options: dict[tuple[int, frozenset[str]], IntArray] = {}

        self.res_ids = [r.id for r in instance.resources]
        self.res_index = {r: k for k, r in enumerate(self.res_ids)}
        self.fixed_time = {ev.id for ev in instance.events if ev.time_ref is not None}
        self.candidates = sorted(bound.terms)
        self.candidate_index = [self.res_index[r] for r in self.candidates]

        self.group_ids = list(bound.group_index)
        group_no = {g: k for k, g in enumerate(self.group_ids)}
        group_off, group_pos = [0], []
        for g in self.group_ids:
            group_pos += list(bound.group_index[g])  # in time order
            group_off.append(len(group_pos))
        term_off, data, tg_off, tg_flat = [0], [], [0], []
        for r in self.res_ids:
            for term in bound.terms.get(r, ()):
                data.append(
                    (
                        int(term.kind == "ClusterBusyTimesConstraint"),
                        term.weight,
                        _COST_FUNCTIONS[term.cost_function],
                        term.minimum,
                        term.maximum,
                    )
                )
                tg_flat += [group_no[g] for g in term.groups]
                tg_off.append(len(tg_flat))
            term_off.append(len(data))
        self.terms: tuple[IntArray, ...] = (
            np.array(term_off, dtype=np.int64),
            np.array(data, dtype=np.int64).reshape(-1, 5),
            np.array(tg_off, dtype=np.int64),
            np.array(tg_flat, dtype=np.int64),
            np.array(group_off, dtype=np.int64),
            np.array(group_pos, dtype=np.int64),
        )
        self.no_open = np.zeros(len(self.group_ids), dtype=np.bool_)
        self.plan: PlanArrays | None = None

    def open_groups(self, days: frozenset[str]) -> NDArray[np.bool_]:
        return np.array([g in days for g in self.group_ids], dtype=np.bool_)

    def time_ok(self, days: frozenset[str]) -> NDArray[np.bool_]:
        hit = self._time_ok.get(days)
        if hit is None:
            hit = np.array([d in days for d in self.time_day], dtype=np.bool_)
            self._time_ok[days] = hit
        return hit

    def options(self, duration: int, days: frozenset[str]) -> IntArray:
        """Start times (in time order) of a piece of `duration` in `days`."""
        key = (duration, days)
        hit = self._options.get(key)
        if hit is None:
            valid = set(valid_start_time_ids(self.instance, duration))
            ok = self.time_ok(days)
            hit = np.array(
                [k for k, t in enumerate(self.time_ids) if ok[k] and t in valid],
                dtype=np.int64,
            )
            self._options[key] = hit
        return hit


class PlanArrays:
    """A solution as arrays, with the busy matrix and the bounded costs.

    The next solution of a run usually differs in a few events, so `move_to`
    updates only those (events are compared by identity: operators never
    modify a SolutionEvent, they replace it)."""

    def __init__(self, index: LnsIndex, solution: Solution) -> None:
        self.index = index
        self._build(solution)

    def _build(self, solution: Solution) -> None:
        index = self.index
        self.solution = solution
        self.events: list[SolutionEvent] = list(solution.events)
        n = len(self.events)
        self.start = np.full(n, -1, dtype=np.int64)
        self.dur = np.ones(n, dtype=np.int64)
        self.movable = np.zeros(n, dtype=np.bool_)
        res_off, res_flat = [0], []
        for k, se in enumerate(self.events):
            if se.time_ref is not None:
                self.start[k] = index.pos[se.time_ref]
            self.dur[k] = se.duration or 1
            self.movable[k] = se.event_ref not in index.fixed_time
            res_flat += [
                index.res_index[r] for r in event_resource_ids(index.instance, se)
            ]
            res_off.append(len(res_flat))
        self.res_off = np.array(res_off, dtype=np.int64)
        self.res_flat = np.array(res_flat, dtype=np.int64)
        width = len(index.time_ids) + int(self.dur.max(initial=1))
        self.busy = np.zeros((len(index.res_ids), width), dtype=np.int64)
        self._add(range(n), 1)
        self._costs: IntArray | None = None

    def _add(self, events: Sequence[int], sign: int) -> None:
        _add_events(
            self.busy,
            np.array(events, dtype=np.int64),
            self.start,
            self.dur,
            self.res_off,
            self.res_flat,
            sign,
        )

    def move_to(self, solution: Solution) -> None:
        old, new = self.events, solution.events
        if len(old) != len(new):
            self._build(solution)
            return
        changed = [
            k for k, (a, b) in enumerate(zip(old, new, strict=True)) if a is not b
        ]
        if any(
            old[k].event_ref != new[k].event_ref
            or old[k].duration != new[k].duration
            or old[k].resources != new[k].resources
            for k in changed
        ):
            self._build(solution)
            return
        self.solution = solution
        if not changed:
            return
        self._add(changed, -1)
        for k in changed:
            ref = new[k].time_ref
            self.start[k] = -1 if ref is None else self.index.pos[ref]
        self._add(changed, 1)
        self.events = list(new)
        self._costs = None

    @property
    def costs(self) -> IntArray:
        """Exact bounded cost of every resource."""
        if self._costs is None:
            self._costs = _all_costs(self.busy, self.index.no_open, self.index.terms)
        return self._costs


_INDEX_CACHE: dict[int, LnsIndex] = {}


def plan_arrays(
    instance: Instance, solution: Solution, bound: _BusyTimeBound
) -> PlanArrays:
    index = _INDEX_CACHE.get(id(instance))
    if index is None or index.instance is not instance:
        index = _INDEX_CACHE[id(instance)] = LnsIndex(instance, bound)
    if index.plan is None:
        index.plan = PlanArrays(index, solution)
    else:
        index.plan.move_to(solution)
    return index.plan


# ---------------------------------------------------------------- operators


def choose_resource_day_fragment(
    plan: PlanArrays,
    rng: random.Random,
    n_resources: int,
    n_days: int,
    max_events: int,
) -> list[int]:
    """The default chooser of src.lns (`resource_day_fragment`) on arrays."""
    index = plan.index
    if index.candidates:
        candidates, numbers = index.candidates, index.candidate_index
        weights = (plan.costs[numbers] + 1).tolist()
    else:
        used = plan.busy.any(axis=1)
        candidates = sorted(r for k, r in enumerate(index.res_ids) if used[k])
        if not candidates:
            return []
        weights = [1] * len(candidates)
    size = min(n_resources, len(candidates))
    chosen: set[str] = set()
    for _ in range(size * 4):  # draws with replacement
        chosen.add(rng.choices(candidates, weights)[0])
        if len(chosen) == size:
            break
    days = frozenset(rng.sample(index.days, min(n_days, len(index.days))))
    res_ok = np.zeros(len(index.res_ids), dtype=np.bool_)
    res_ok[[index.res_index[r] for r in chosen]] = True
    fragment: list[int] = _select_events(
        plan.start,
        plan.movable,
        plan.res_off,
        plan.res_flat,
        index.time_ok(days),
        res_ok,
    ).tolist()
    if len(fragment) > max_events:
        fragment = sorted(rng.sample(fragment, max_events))
    return fragment


def rebuild_numba(
    solution: Solution,
    rng: random.Random,
    fragment: list[int],
    evaluator: NumbaIncrementalEvaluator,
    plan: PlanArrays,
    max_nodes: int,
    max_leaves: int,
    stats: Counter[str],
    prune: bool,
    days: frozenset[str],
) -> Solution | None:
    """src.lns.rebuild with the search in machine code; `days` are the extra
    target days and `plan` must hold `solution`."""
    index = plan.index
    days = days | {index.time_day[plan.start[k]] for k in fragment}
    options_of = {k: index.options(int(plan.dur[k]), days) for k in fragment}
    order = sorted(fragment, key=lambda k: (-plan.dur[k], len(options_of[k]), k))
    n = len(order)

    options = np.zeros((n, max(len(o) for o in options_of.values()) or 1), np.int64)
    n_options = np.zeros(n, dtype=np.int64)
    res_off, res, mult = [0], [], []
    remaining = np.zeros((len(index.res_ids), 2), dtype=np.int64)
    for i, k in enumerate(order):
        own = options_of[k]
        options[i, : len(own)] = own
        n_options[i] = len(own)
        # a resource listed twice counts twice in what remains to be placed
        counts = Counter(plan.res_flat[plan.res_off[k] : plan.res_off[k + 1]].tolist())
        for r, times in counts.items():
            res.append(r)
            mult.append(times)
            remaining[r] += (plan.dur[k] * times, times)
        res_off.append(len(res))
    pieces = (
        plan.dur[order],
        np.array(res_off, dtype=np.int64),
        np.array(res, dtype=np.int64),
        np.array(mult, dtype=np.int64),
        n_options,
    )
    original = plan.start[order]

    busy = plan.busy.copy()
    _add_events(
        busy,
        np.array(fragment, dtype=np.int64),
        plan.start,
        plan.dur,
        plan.res_off,
        plan.res_flat,
        -1,
    )
    open_groups = index.open_groups(days)
    contrib = np.zeros(len(index.res_ids), dtype=np.int64)
    touched = sorted(set(res))
    for r in touched:
        contrib[r] = _resource_cost(
            r, busy, remaining[r, 0], remaining[r, 1], open_groups, index.terms
        )
    # bound of a whole plan = base + bounds of the touched resources: base is
    # everything else in the current cost that a re-timing could remove at most
    # (current - t_touched - slack in src.lns.rebuild)
    base = int(plan.costs.sum() - plan.costs[touched].sum())

    cost = evaluator.cost
    current = cost.infeasibility * INFEASIBILITY_WEIGHT + cost.objective
    best: Solution | None = None
    best_cost = current
    improved = False

    state = np.zeros(_STATE_SIZE, dtype=np.int64)
    state[_TOTAL] = contrib.sum()
    assign = np.full(n, -1, dtype=np.int64)
    tries = np.zeros((*options.shape, 2), dtype=np.int64)
    keys = np.zeros(options.shape)
    n_tries = np.zeros(n, dtype=np.int64)
    cursor = np.zeros(n, dtype=np.int64)
    rng_state = rng.getstate()
    chunk = max(_RANDOM_CHUNK, options.shape[1])
    rand = np.array([rng.random() for _ in range(chunk)])
    while True:
        result = _search(
            state,
            # first a neutral plan is welcome, then only strict improvement
            best_cost - (0 if best is None else 1),
            base,
            prune,
            max_nodes,
            max_leaves,
            pieces,
            options,
            original,
            assign,
            tries,
            keys,
            n_tries,
            cursor,
            busy,
            remaining,
            contrib,
            open_groups,
            index.terms,
            rand,
        )
        if result == _NEED_RANDOM:
            fresh = [rng.random() for _ in range(chunk)]
            rand = np.concatenate([rand, np.array(fresh)])
        elif result == _LEAF:
            events = list(solution.events)
            for k, t in zip(order, assign.tolist(), strict=True):
                events[k] = replace(events[k], time_ref=index.time_ids[t])
            candidate = replace(solution, events=events)
            probed = evaluator.probe(candidate)
            value = probed.infeasibility * INFEASIBILITY_WEIGHT + probed.objective
            if value <= best_cost - (0 if best is None else 1):
                best, best_cost = candidate, value
                # stats["improved"] counts rebuilds, not leaves
                stats["improved"] += int(value < current) - int(improved)
                improved = value < current
        else:
            break
    # leave rng as if only the values the search used had been drawn
    rng.setstate(rng_state)
    for _ in range(int(state[_RAND])):
        rng.random()

    stats["leaves"] += int(state[_LEAVES])
    stats["cuts"] += int(state[_CUTS])
    stats["complete"] += int(result == _DONE)
    stats["rebuilds"] += 1
    stats["nodes"] += int(state[_NODES])
    return best
