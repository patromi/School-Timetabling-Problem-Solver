"""Large Neighbourhood Search operator: destroy a fragment, rebuild it exactly.

The fragment is a set of solution events (chosen by a pluggable
`FragmentChooser`); the rebuild re-times all of them at once by depth-first
search with branch and bound, inside the days the fragment was taken from:

- a piece may only start where none of its resources is busy (the fixed part
  of the plan plus the pieces placed so far), so the rebuild never creates a
  resource clash;
- each complete placement is scored exactly by the solver's
  IncrementalEvaluator (`probe`), so the cost is the HSEval-compatible one;
- a branch is cut when a lower bound on its final cost exceeds the best
  cost found (see `_BusyTimeBound`), and the times of a piece are tried
  cheapest bound first.

The search is bounded by a node budget, not by a clock, so a run stays
reproducible from its seed (the project's rule). The operator returns the
best rebuilt plan whose cost is at most the current one (a neutral rebuild
keeps the search moving on plateaus) and raises ValueError when there is
none, like the other operators when they have no move. The solver's
acceptance criterion still decides whether to take it.

Probe on BR-SA-00 (data/results/lns_probe_2026-12-08, 08.12.2026): local
optima after 300k iterations that no move, swap or pair of swaps improves
went from 73/70/76/52 to 37/49/49/40 in 5 minutes with 4 teachers x 2 days;
at equal time solver + LNS reached a mean soft cost of 38 against 62 for the
solver alone (5 seeds).
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace

from src.construct import linked_event_groups
from src.cost import Cost
from src.evaluation_index import (
    EVENT,
    EVENT_GROUP,
    EVENT_PAIR,
    RESOURCE,
    ConstraintPoints,
    PointId,
)
from src.evaluator_ref._cache import (
    INFEASIBILITY_WEIGHT,
    _event_group_members,
    _referenced_ids,
    apply_cost_function,
    valid_start_time_ids,
)
from src.evaluator_ref.occurrences import _resource_point_counts
from src.heuristics import Heuristic
from src.incremental import IncrementalEvaluator
from src.llm.helpers import event_resource_ids, movable_event_indices
from src.model import Instance, Solution

# Rebuild budget, so one call stays cheap on every instance: DFS nodes (every
# start time whose bound is computed, every placement, every complete plan)
# and complete plans scored by the evaluator (~1 ms each). On BR-SA-00 a full
# search of 4 teachers x 2 days takes a few hundred nodes and 0-3 plans
# thanks to the bound. Where the bound cuts little (GR-PA-08: 40% of the soft
# cost is SpreadEvents, outside the bound; FI-MP-06: no class fills the week,
# so every lesson has many free slots) the first version (20 000 nodes, no
# limit on plans) scored 1300-4200 plans per call, 1.3-5.4 s, and starved
# the rest of the pool: 972 iterations in 600 s on GR-PA-08 instead of 250k
# (experiment of 08.12.2026, data/results/lns_eopt_2026-12-08).
DEFAULT_MAX_NODES = 5_000
DEFAULT_MAX_LEAVES = 50
DEFAULT_RESOURCES = 4
DEFAULT_DAYS = 2
# Larger fragments are cut down to a random subset of this size.
DEFAULT_MAX_FRAGMENT = 16

FragmentChooser = Callable[[Solution, Instance, random.Random], list[int]]

_BOUNDED_TYPES = ("ClusterBusyTimesConstraint", "LimitIdleTimesConstraint")


def _scalar(cost: Cost) -> int:
    return cost.infeasibility * INFEASIBILITY_WEIGHT + cost.objective


@dataclass(frozen=True)
class _Term:
    """One (constraint, resource) point of a bounded soft constraint."""

    kind: str
    weight: int  # constraint weight x how many times AppliesTo selects the resource
    cost_function: str
    minimum: int
    maximum: int
    groups: tuple[str, ...]


class _BusyTimeBound:
    """Exact cost and lower bound of the soft busy-time constraints.

    Covers soft ClusterBusyTimes (number of active time groups, e.g. days)
    and LimitIdleTimes (idle times inside each group): on BR-SA-00 they are
    the whole cost that time moves can change. For a partial placement:

    - ClusterBusyTimes: adding pieces only activates groups, so the excess
      over Maximum on the partial plan is a lower bound; the shortfall below
      Minimum is bounded by Minimum - active - pieces still to place;
    - LimitIdleTimes (Minimum 0 only): a piece of duration d fills at most d
      idle times, so idle - remaining hours bounds the idle count in the
      groups the fragment can still change; other groups are final.

    With every piece placed the bound equals the exact cost, which
    `exact_total` uses (tests compare it with the reference evaluator).
    """

    def __init__(self, instance: Instance) -> None:
        positions = {t.id: k for k, t in enumerate(instance.times)}
        self.group_index: dict[str, dict[int, int]] = {}
        for g in instance.time_groups:
            members = [positions[t.id] for t in instance.times if g.id in t.group_refs]
            self.group_index[g.id] = {p: i for i, p in enumerate(members)}
        self.terms: dict[str, list[_Term]] = {}
        for c in instance.constraints:
            if c.required or c.type not in _BOUNDED_TYPES:
                continue
            minimum = int(c.params.get("Minimum", 0))
            if c.type == "LimitIdleTimesConstraint" and minimum > 0:
                continue  # filling idle times could lower the cost: no bound
            term_groups = tuple(sorted(_referenced_ids(c.params.get("TimeGroups"))))
            maximum = int(c.params.get("Maximum", 10**9))
            for r, times in _resource_point_counts(instance, c.applies_to).items():
                self.terms.setdefault(r, []).append(
                    _Term(
                        c.type,
                        times * c.weight,
                        c.cost_function,
                        minimum,
                        maximum,
                        term_groups,
                    )
                )

    def resource_cost(
        self,
        resource: str,
        busy: set[int],
        remaining_hours: int = 0,
        remaining_pieces: int = 0,
        open_groups: frozenset[str] = frozenset(),
    ) -> int:
        """Lower bound for `resource` (exact when nothing remains to place)."""
        total = 0
        for term in self.terms.get(resource, ()):
            if term.kind == "ClusterBusyTimesConstraint":
                active = sum(
                    1
                    for g in term.groups
                    if any(p in busy for p in self.group_index[g])
                )
                deviation = max(0, active - term.maximum) + max(
                    0, term.minimum - active - remaining_pieces
                )
            else:
                final = changing = 0
                for g in term.groups:
                    idx = sorted(i for p, i in self.group_index[g].items() if p in busy)
                    idle = idx[-1] - idx[0] + 1 - len(idx) if len(idx) >= 2 else 0
                    if g in open_groups:
                        changing += idle
                    else:
                        final += idle
                idle_bound = final + max(0, changing - remaining_hours)
                deviation = max(0, idle_bound - term.maximum)
            total += term.weight * apply_cost_function(term.cost_function, deviation)
        return total

    def exact_total(self, busy_of: dict[str, set[int]]) -> int:
        """Exact cost of all bounded terms; busy_of maps resource -> busy positions."""
        return sum(self.resource_cost(r, busy_of.get(r, set())) for r in self.terms)


_BOUND_CACHE: dict[int, tuple[Instance, _BusyTimeBound]] = {}


def _bound_for(instance: Instance) -> _BusyTimeBound:
    # Keyed by id() but holding the instance, so the id cannot be reused.
    hit = _BOUND_CACHE.get(id(instance))
    if hit is None or hit[0] is not instance:
        hit = (instance, _BusyTimeBound(instance))
        _BOUND_CACHE[id(instance)] = hit
    return hit[1]


def _positions(instance: Instance) -> dict[str, int]:
    return {t.id: k for k, t in enumerate(instance.times)}


def _day_of(instance: Instance) -> dict[str, str]:
    """time id -> its Day group; instances without days count as one day."""
    days = {g.id for g in instance.time_groups if g.kind == "Day"}
    out = {}
    for t in instance.times:
        out[t.id] = next((g for g in t.group_refs if g in days), "")
    return out


def busy_positions(instance: Instance, solution: Solution) -> dict[str, set[int]]:
    """Resource id -> positions (in instance.times) where it is busy."""
    pos = _positions(instance)
    busy: dict[str, set[int]] = {}
    for se in solution.events:
        if se.time_ref is None:
            continue
        start = pos[se.time_ref]
        for r in event_resource_ids(instance, se):
            busy.setdefault(r, set()).update(range(start, start + (se.duration or 1)))
    return busy


def movable_events(instance: Instance, solution: Solution) -> list[int]:
    """Indices of solution events with a time that the instance does not fix."""
    return movable_event_indices(instance, solution)


def resource_day_fragment(
    n_resources: int = DEFAULT_RESOURCES,
    n_days: int = DEFAULT_DAYS,
    max_events: int = DEFAULT_MAX_FRAGMENT,
) -> FragmentChooser:
    """Default chooser: the movable pieces of `n_resources` resources in
    `n_days` days. Resources are drawn with weight (busy-time cost + 1), so
    the costliest teachers come up most often; days uniformly. More than
    `max_events` pieces are cut down to a random subset of that size."""

    def choose(solution: Solution, instance: Instance, rng: random.Random) -> list[int]:
        bound = _bound_for(instance)
        busy = busy_positions(instance, solution)
        candidates = sorted(bound.terms) or sorted(busy)
        if not candidates:
            return []
        weights = [bound.resource_cost(r, busy.get(r, set())) + 1 for r in candidates]
        chosen: set[str] = set()
        for _ in range(min(n_resources, len(candidates)) * 4):  # draws with replacement
            chosen.add(rng.choices(candidates, weights)[0])
            if len(chosen) == min(n_resources, len(candidates)):
                break
        day_of = _day_of(instance)
        all_days = sorted(set(day_of.values()))
        days = set(rng.sample(all_days, min(n_days, len(all_days))))
        fragment = [
            k
            for k in movable_events(instance, solution)
            if day_of[solution.events[k].time_ref] in days  # type: ignore[index]
            and chosen & set(event_resource_ids(instance, solution.events[k]))
        ]
        if len(fragment) > max_events:
            fragment = sorted(rng.sample(fragment, max_events))
        return fragment

    return choose


def grow_fragment(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    seeds: list[int],
    max_events: int = DEFAULT_MAX_FRAGMENT,
    max_days: int = DEFAULT_DAYS,
) -> list[int]:
    """Fragment grown around `seeds` by relatedness ("related removal",
    Shaw 1998): the days are those of the seeds (the first `max_days` of
    them, in seed order); lessons of those days are added one by one, the
    one sharing most resources with the fragment so far first (ties at
    random), until `max_events` or until nothing shares a resource.

    Seeds that are not movable, repeated, or in a later day are dropped, so
    any list of indices is a valid input -- the LLM seed chooser
    (src.llm.fragment, variant "seed") only points at the place."""
    day_of = _day_of(instance)
    movable = movable_events(instance, solution)
    movable_set = set(movable)
    days: list[str] = []
    picked: list[int] = []
    for k in seeds:
        if k not in movable_set or k in picked or len(picked) >= max_events:
            continue
        day = day_of[solution.events[k].time_ref]  # type: ignore[index]
        if day not in days:
            if len(days) >= max_days:
                continue
            days.append(day)
        picked.append(k)
    if not picked:
        return []
    shared: Counter[str] = Counter()
    for k in picked:
        shared.update(event_resource_ids(instance, solution.events[k]))
    pool = [
        k
        for k in movable
        if k not in set(picked) and day_of[solution.events[k].time_ref] in days  # type: ignore[index]
    ]
    res_of = {k: event_resource_ids(instance, solution.events[k]) for k in pool}
    while len(picked) < max_events and pool:
        scored = [(sum(shared[r] for r in res_of[k]), rng.random(), k) for k in pool]
        score, _, best = max(scored)
        if score == 0:
            break
        picked.append(best)
        pool.remove(best)
        shared.update(res_of[best])
    return picked


def related_fragment(
    n_days: int = DEFAULT_DAYS, max_events: int = DEFAULT_MAX_FRAGMENT
) -> FragmentChooser:
    """Seeds without an LLM: one resource drawn with weight (busy-time cost
    + 1), its lessons in `n_days` of the days it teaches; then grow_fragment."""

    def choose(solution: Solution, instance: Instance, rng: random.Random) -> list[int]:
        bound = _bound_for(instance)
        busy = busy_positions(instance, solution)
        candidates = sorted(bound.terms) or sorted(busy)
        if not candidates:
            return []
        weights = [bound.resource_cost(r, busy.get(r, set())) + 1 for r in candidates]
        r = rng.choices(candidates, weights)[0]
        day_of = _day_of(instance)
        own = [
            k
            for k in movable_events(instance, solution)
            if r in event_resource_ids(instance, solution.events[k])
        ]
        own_days = sorted({day_of[solution.events[k].time_ref] for k in own})  # type: ignore[index]
        if not own_days:
            return []
        days = set(rng.sample(own_days, min(n_days, len(own_days))))
        seeds = [k for k in own if day_of[solution.events[k].time_ref] in days]  # type: ignore[index]
        rng.shuffle(seeds)
        return grow_fragment(solution, instance, rng, seeds, max_events, n_days)

    return choose


@dataclass(frozen=True)
class Fragment:
    """Lessons to re-time and the days the rebuild may put them in (their
    own days plus target days that are free to receive them)."""

    events: list[int]
    days: frozenset[str]


def _point_events(instance: Instance, cp: ConstraintPoints, point: PointId) -> set[str]:
    """Event ids whose times the cost of one point of application depends on;
    empty for a resource point (its events are found through the resource)."""
    if cp.kind == EVENT:
        return {str(point)}
    if cp.kind == EVENT_GROUP:
        return set(_event_group_members(instance, str(point)))
    if cp.kind == EVENT_PAIR:
        pair = cp.constraint.applies_to.event_pairs[int(point)]
        return {pair.first_event, pair.second_event}
    return set()


def _linked_partners(
    instance: Instance, solution: Solution, picked: list[int]
) -> list[int]:
    """Pieces of LinkEvents partner events lined up with a picked piece (same
    start, same duration): a rebuild should be able to move them together."""
    groups = linked_event_groups(instance)
    if not groups:
        return []
    group_of = {e: g for g in groups for e in g}
    picked_set = set(picked)
    out: list[int] = []
    for k in picked:
        se = solution.events[k]
        group = group_of.get(se.event_ref)
        if group is None:
            continue
        for j, other in enumerate(solution.events):
            if (
                j not in picked_set
                and other.event_ref in group
                and other.event_ref != se.event_ref
                and other.time_ref == se.time_ref
                and other.duration == se.duration
            ):
                picked_set.add(j)
                out.append(j)
    return out


def violation_fragment(
    max_events: int = DEFAULT_MAX_FRAGMENT,
    max_days: int = DEFAULT_DAYS,
    target_days: int = 1,
) -> Callable[[Solution, Instance, random.Random, IncrementalEvaluator], Fragment]:
    """Chooser built around the cost itself (any soft constraint type).

    1. One point of application with a non-zero cost is drawn, with weight
       its cost (a resource for LimitIdle/LimitBusy/ClusterBusy/
       AvoidUnavailable, an event for PreferTimes, an event group for
       SpreadEvents/LinkEvents). Its movable lessons are the seeds, taken
       from at most `max_days` of their days.
    2. `target_days` more days are opened: those where the seeds' resources
       are least busy (ties at random), so a lesson can leave its day --
       what LimitBusy, SpreadEvents and AvoidUnavailable usually need and
       the same-day `resource_day_fragment` cannot do.
    3. LinkEvents partners lined up with a seed join it; then lessons of the
       open days sharing most resources with the fragment are added, as in
       `grow_fragment`, up to `max_events`.

    Points are read off the solver's IncrementalEvaluator (the per-point
    costs it keeps anyway), so a draw costs no evaluation.
    """

    def choose(
        solution: Solution,
        instance: Instance,
        rng: random.Random,
        evaluator: IncrementalEvaluator,
    ) -> Fragment:
        empty = Fragment([], frozenset())
        points = [
            (cp, p, c)
            for cp, p, c in evaluator.point_costs()
            if not cp.constraint.required
        ]
        if not points:
            return empty
        cp, point, _ = rng.choices(points, [c for _, _, c in points])[0]
        day_of = _day_of(instance)
        movable = movable_events(instance, solution)
        res_of = {k: event_resource_ids(instance, solution.events[k]) for k in movable}
        if cp.kind == RESOURCE:
            seeds = [k for k in movable if str(point) in res_of[k]]
        else:
            wanted = _point_events(instance, cp, point)
            seeds = [k for k in movable if solution.events[k].event_ref in wanted]
        if not seeds:
            return empty
        seed_days = sorted({day_of[solution.events[k].time_ref] for k in seeds})  # type: ignore[index]
        source = set(rng.sample(seed_days, min(max_days, len(seed_days))))
        seeds = [k for k in seeds if day_of[solution.events[k].time_ref] in source]  # type: ignore[index]
        rng.shuffle(seeds)
        picked = seeds[:max_events]
        picked += _linked_partners(instance, solution, picked)[
            : max_events - len(picked)
        ]

        # target days: least busy for the resources of the seeds
        seed_res = {r for k in picked for r in res_of[k]}
        load: Counter[str] = Counter()
        for k in movable:
            se = solution.events[k]
            if se.time_ref is not None and seed_res.intersection(res_of[k]):
                load[day_of[se.time_ref]] += se.duration or 1
        others = sorted(set(day_of.values()) - source)
        ranked = sorted(others, key=lambda d: (load[d], rng.random()))
        days = frozenset(source) | frozenset(ranked[:target_days])

        shared: Counter[str] = Counter(r for k in picked for r in res_of[k])
        chosen = set(picked)
        pool = [
            k
            for k in movable
            if k not in chosen and day_of[solution.events[k].time_ref] in days  # type: ignore[index]
        ]
        while len(picked) < max_events and pool:
            score, _, best = max(
                (sum(shared[r] for r in res_of[k]), rng.random(), k) for k in pool
            )
            if score == 0:
                break
            picked.append(best)
            pool.remove(best)
            shared.update(res_of[best])
        return Fragment(sorted(picked), days)

    return choose


def rebuild(  # noqa: C901 — one DFS with its bookkeeping
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    fragment: list[int],
    evaluator: IncrementalEvaluator,
    max_nodes: int = DEFAULT_MAX_NODES,
    stats: Counter[str] | None = None,
    prune: bool = True,
    max_leaves: int = DEFAULT_MAX_LEAVES,
    days: frozenset[str] | None = None,
) -> Solution | None:
    """Best re-timing of `fragment` (cost <= current), or None.

    `evaluator` must sit on `solution`; it is only probed, never committed.
    The pieces may start in `days` (Day group ids) together with the days
    they occupy now; by default only the latter. `prune=False` turns the
    bound off (for tests: the same best cost must come out, only slower).
    """
    if not fragment:
        return None
    stats = stats if stats is not None else Counter()
    bound = _bound_for(instance)
    pos = _positions(instance)
    day_of = _day_of(instance)
    times = [t.id for t in instance.times]
    frag_set = set(fragment)
    days = frozenset(day_of[solution.events[k].time_ref] for k in fragment) | (  # type: ignore[index]
        days or frozenset()
    )
    res = {k: event_resource_ids(instance, solution.events[k]) for k in fragment}
    dur = {k: solution.events[k].duration or 1 for k in fragment}

    busy: Counter[tuple[str, int]] = Counter()
    rbusy: dict[str, set[int]] = {}
    full_busy = busy_positions(instance, solution)
    for k, se in enumerate(solution.events):
        if k in frag_set or se.time_ref is None:
            continue
        start = pos[se.time_ref]
        for r in event_resource_ids(instance, se):
            for s in range(start, start + (se.duration or 1)):
                busy[r, s] += 1
                rbusy.setdefault(r, set()).add(s)
    touched = sorted({r for k in fragment for r in res[k] if r in bound.terms})
    remaining: Counter[str] = Counter()
    remaining_n: Counter[str] = Counter()
    for k in fragment:
        for r in res[k]:
            remaining[r] += dur[k]
            remaining_n[r] += 1
    for r in touched:
        rbusy.setdefault(r, set())

    current = _scalar(evaluator.cost)
    t_all = bound.exact_total(full_busy)
    t_touched = sum(bound.resource_cost(r, full_busy.get(r, set())) for r in touched)
    # Cost of everything the bound does not cover: it can drop at most to 0,
    # so it is the slack of the cut (on an infeasible plan it is huge and
    # the search runs unbounded, which the node budget still caps).
    slack = current - t_all
    contrib = {
        r: bound.resource_cost(r, rbusy[r], remaining[r], remaining_n[r], days)
        for r in touched
    }

    options: dict[int, list[str]] = {}
    for k in fragment:
        valid = set(valid_start_time_ids(instance, dur[k]))
        options[k] = [t for t in times if day_of[t] in days and t in valid]
    order = sorted(fragment, key=lambda k: (-dur[k], len(options[k]), k))

    best: list[Solution | int | None] = [None, current]
    assign: dict[int, str] = {}
    nodes = [0]
    leaves = [0]
    improved = [False]  # stats["improved"] counts rebuilds, not leaves

    def place(k: int, t: str, sign: int) -> None:
        start = pos[t]
        for r in res[k]:
            for s in range(start, start + dur[k]):
                busy[r, s] += sign
                if r in contrib:
                    if sign > 0:
                        rbusy[r].add(s)
                    else:
                        rbusy[r].discard(s)
            if r in contrib:
                remaining[r] -= sign * dur[k]
                remaining_n[r] -= sign
                contrib[r] = bound.resource_cost(
                    r, rbusy[r], remaining[r], remaining_n[r], days
                )

    def limit() -> int:
        # first a neutral plan is welcome, after that only strict improvement
        return int(best[1]) - (0 if best[0] is None else 1)  # type: ignore[arg-type]

    def cut(lb: int) -> bool:
        return prune and current - t_touched + lb - slack > limit()

    def dfs(n: int) -> bool:  # noqa: C901 — leaf scoring + branching in one place
        if nodes[0] >= max_nodes or leaves[0] >= max_leaves:
            return False
        if n == len(order):
            nodes[0] += 1
            if all(solution.events[k].time_ref == t for k, t in assign.items()):
                return True
            events = list(solution.events)
            for k, t in assign.items():
                events[k] = replace(events[k], time_ref=t)
            candidate = replace(solution, events=events)
            cost = _scalar(evaluator.probe(candidate))
            leaves[0] += 1
            stats["leaves"] += 1
            if cost <= limit():
                best[0], best[1] = candidate, cost
                stats["improved"] += int(cost < current) - int(improved[0])
                improved[0] = cost < current
            return True
        k = order[n]
        tries = []
        for t in options[k]:
            start = pos[t]
            if any(busy[r, s] for r in res[k] for s in range(start, start + dur[k])):
                continue
            nodes[0] += 1
            place(k, t, 1)
            tries.append((sum(contrib.values()), rng.random(), t))
            place(k, t, -1)
        tries.sort()
        for lb, _, t in tries:
            if cut(lb):
                stats["cuts"] += 1
                break  # sorted by bound: the rest is cut too
            nodes[0] += 1
            place(k, t, 1)
            assign[k] = t
            ok = dfs(n + 1)
            del assign[k]
            place(k, t, -1)
            if not ok:
                return False
        return True

    stats["complete"] += int(dfs(0))
    stats["rebuilds"] += 1
    stats["nodes"] += nodes[0]
    return best[0] if isinstance(best[0], Solution) else None


def lns_move(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    evaluator: IncrementalEvaluator | None = None,
    chooser: FragmentChooser | None = None,
    max_nodes: int = DEFAULT_MAX_NODES,
    feasible_only: bool = True,
    stats: Counter[str] | None = None,
) -> Solution:
    """One LNS step under the heuristic contract; ValueError when no move.

    With `feasible_only` the operator declines infeasible plans: the rebuild
    never creates a clash but cannot repair hard violations either, and
    without the bound the search is far slower (probe, 08.12.2026).
    """
    ev = (
        evaluator if evaluator is not None else IncrementalEvaluator(instance, solution)
    )
    if feasible_only and ev.cost.infeasibility > 0:
        raise ValueError("lns: plan is infeasible")
    fragment = (chooser or resource_day_fragment())(solution, instance, rng)
    result = rebuild(
        solution, instance, rng, fragment, ev, max_nodes=max_nodes, stats=stats
    )
    if result is None:
        raise ValueError("lns: no rebuild at most as good as the current plan")
    return result


def make_lns_heuristic(
    chooser: FragmentChooser | None = None,
    heuristic_id: str = "lns_repair",
    max_nodes: int = DEFAULT_MAX_NODES,
    source: str = "manual",
) -> Heuristic:
    """Wrap lns_move with a given fragment chooser as a pool Heuristic."""
    pick = chooser or resource_day_fragment()
    return Heuristic(
        id=heuristic_id,
        name=f"LNS: rebuild a fragment by branch and bound ({max_nodes} nodes)",
        protected=source == "manual",
        apply=lambda sol, inst, rng: lns_move(
            sol, inst, rng, chooser=pick, max_nodes=max_nodes
        ),
        incremental_safe=True,
        apply_with_evaluator=lambda sol, inst, rng, ev: lns_move(
            sol, inst, rng, evaluator=ev, chooser=pick, max_nodes=max_nodes
        ),
        source=source,
    )


LNS_HEURISTIC: Heuristic = make_lns_heuristic()


def violation_lns_move(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    evaluator: IncrementalEvaluator | None = None,
    max_nodes: int = DEFAULT_MAX_NODES,
    stats: Counter[str] | None = None,
) -> Solution:
    """lns_move with `violation_fragment`: the fragment comes from a point of
    the soft cost and may move to other days. Feasible plans only, as
    lns_move; ValueError when there is no move."""
    ev = (
        evaluator if evaluator is not None else IncrementalEvaluator(instance, solution)
    )
    if ev.cost.infeasibility > 0:
        raise ValueError("lns: plan is infeasible")
    fragment = _VIOLATION_CHOOSER(solution, instance, rng, ev)
    result = rebuild(
        solution,
        instance,
        rng,
        fragment.events,
        ev,
        max_nodes=max_nodes,
        stats=stats,
        days=fragment.days,
    )
    if result is None:
        raise ValueError("lns: no rebuild at most as good as the current plan")
    return result


_VIOLATION_CHOOSER = violation_fragment()

VIOLATION_LNS_HEURISTIC = Heuristic(
    id="lns_violation",
    name="LNS: fragment around a soft violation, rebuilt by branch and bound",
    protected=True,
    apply=lambda sol, inst, rng: violation_lns_move(sol, inst, rng),
    incremental_safe=True,
    apply_with_evaluator=lambda sol, inst, rng, ev: violation_lns_move(
        sol, inst, rng, evaluator=ev
    ),
    source="manual",
)


class AdaptiveSize:
    """Fragment size that adapts during a run (Ye et al., ICML 2025, sec. 3.2).

    `k` caps the lessons of a fragment. After `patience` rebuilds in a row
    without a strict improvement the fragment is too small to free anything:
    k grows by `step`. A rebuild that runs out of its node or leaf budget was
    too large: k shrinks by `step`. Bounds [k_min, k_max]. Driven only by
    search outcomes counted in nodes, so a run stays reproducible from its
    seed. One object per run (it holds the state): see make_adaptive_lns_heuristic.
    """

    def __init__(
        self,
        k: int = DEFAULT_MAX_FRAGMENT,
        k_min: int = 8,
        k_max: int = 24,
        step: int = 2,
        patience: int = 50,
    ) -> None:
        self.k, self.k_min, self.k_max = k, k_min, k_max
        self.step, self.patience = step, patience
        self.fails = 0
        self.history: list[int] = [k]  # k after each change, for logs

    def update(self, improved: bool, exhausted: bool) -> None:
        old = self.k
        if improved:
            self.fails = 0
        else:
            self.fails += 1
        if exhausted:
            self.k = max(self.k_min, self.k - self.step)
            self.fails = 0
        elif self.fails >= self.patience:
            self.k = min(self.k_max, self.k + self.step)
            self.fails = 0
        if self.k != old:
            self.history.append(self.k)


def adaptive_lns_move(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    size: AdaptiveSize,
    evaluator: IncrementalEvaluator | None = None,
) -> Solution:
    """lns_move with the default chooser cut to `size.k` lessons; the outcome
    of every search that ran updates `size`."""
    stats: Counter[str] = Counter()
    chooser = resource_day_fragment(max_events=size.k)
    try:
        return lns_move(
            solution, instance, rng, evaluator=evaluator, chooser=chooser, stats=stats
        )
    finally:
        if stats["rebuilds"]:  # no search (infeasible plan, empty fragment): no signal
            size.update(bool(stats["improved"]), exhausted=not stats["complete"])


def make_adaptive_lns_heuristic(
    size: AdaptiveSize | None = None, heuristic_id: str = "lns_adaptive"
) -> Heuristic:
    """A fresh adaptive LNS heuristic; create one per run (state in `size`)."""
    state = size if size is not None else AdaptiveSize()
    return Heuristic(
        id=heuristic_id,
        name="LNS with adaptive fragment size",
        protected=True,
        apply=lambda sol, inst, rng: adaptive_lns_move(sol, inst, rng, state),
        incremental_safe=True,
        apply_with_evaluator=lambda sol, inst, rng, ev: adaptive_lns_move(
            sol, inst, rng, state, evaluator=ev
        ),
        source="manual",
    )
