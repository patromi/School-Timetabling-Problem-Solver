"""LNS whose rebuild is a mixed-integer program (HiGHS).

`src.lns` rebuilds ~16 lessons inside two days by branch and bound. On the
NL-KP-* instances most of the remaining cost is how teachers' lessons are
spread over the week, which such a fragment cannot change. Here a fragment is
~50-200 lessons over the whole week; the rest of the plan stays fixed.

Model of one fragment:
- x[u, t] = 1 if unit u starts at time t. A unit is a lesson together with its
  LinkEvents partners. Starts that clash with a fixed lesson, or that a hard
  constraint forbids, get no variable.
- p[r, d, m] = 1 if resource r is busy exactly in the slots of mask m on day
  d. All costs that depend on one day are the objective coefficient of p.
- one deviation per resource and weekly constraint (days taught, idle times
  in the week); its quadratic cost is a set of tangents, exact at integers.
- rooms count as a capacity per kind of room and time; the actual rooms are
  matched afterwards (src.rooms.match_resources).

An infeasible plan is handled by taking the lessons that break hard rules out
of it (`unscheduled_lessons`): each costs UNSCHEDULED until a fragment finds it
a time, so the same search first completes the plan and then polishes it.

The model is exact on the constraint types below and refuses others. Optional
dependency: `uv sync --extra mip`.
"""

import random
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import numpy as np

from src.evaluator_ref._cache import (
    _day_group_ref,
    _event_group_members,
    _referenced_ids,
    _shortfall_or_excess,
    apply_cost_function,
    valid_start_time_ids,
)
from src.evaluator_ref.constraints import _preferred_time_ids, _unavailable_time_ids
from src.evaluator_ref.occurrences import _event_point_counts, _resource_point_counts
from src.model import Constraint, Instance, Solution
from src.rooms import _room_data, match_resources

_CLUSTER = "ClusterBusyTimesConstraint"
_IDLE = "LimitIdleTimesConstraint"
_BUSY = "LimitBusyTimesConstraint"
_UNAVAILABLE = "AvoidUnavailableTimesConstraint"
_SOFT_TYPES = {_CLUSTER, _IDLE, _BUSY, _UNAVAILABLE}
_HARD_TYPES = {
    "AssignTimeConstraint",
    "SplitEventsConstraint",  # pieces are never split or joined here
    "AssignResourceConstraint",  # room matching
    "PreferResourcesConstraint",  # room matching
    "AvoidClashesConstraint",
    _UNAVAILABLE,
    "PreferTimesConstraint",
    "SpreadEventsConstraint",
    "LinkEventsConstraint",
}
_NO_LIMIT = 10**9
_INF = float("inf")
UNSCHEDULED = 100_000  # cost of a unit without a time


@dataclass(frozen=True)
class _Point:
    """One busy-time constraint applied to one resource."""

    kind: str
    weight: int  # constraint weight times the number of selections
    cost_function: str
    minimum: int
    maximum: int
    days: frozenset[int]
    unavailable: tuple[int, ...]  # mask per day, AvoidUnavailableTimes only

    def on_day(self, day: int, mask: int) -> int:
        """What a day with busy slots `mask` adds to the constraint's count."""
        if self.kind == _UNAVAILABLE:
            return (mask & self.unavailable[day]).bit_count()
        if day not in self.days or mask == 0:
            return 0
        if self.kind == _CLUSTER:
            return 1
        if self.kind == _BUSY:
            return _shortfall_or_excess(mask.bit_count(), self.minimum, self.maximum)
        low = (mask & -mask).bit_length() - 1
        return mask.bit_length() - low - mask.bit_count()  # idle times

    @property
    def thresholded(self) -> bool:
        """Minimum/Maximum bound the count itself (else it is a deviation)."""
        return self.kind in (_CLUSTER, _IDLE)

    def deviation(self, count: int) -> int:
        if self.thresholded:
            return _shortfall_or_excess(count, self.minimum, self.maximum)
        return count

    def cost(self, count: int) -> int:
        return self.weight * apply_cost_function(
            self.cost_function, self.deviation(count)
        )

    @property
    def active_days(self) -> list[int]:
        if self.kind == _UNAVAILABLE:
            return [d for d, m in enumerate(self.unavailable) if m]
        return sorted(self.days)

    @property
    def by_day(self) -> bool:
        """The cost is a sum of costs of single days."""
        additive = self.cost_function == "Linear" and not self.thresholded
        return additive or len(self.active_days) <= 1


class MipIndex:
    """Static facts of an instance; build once per run."""

    def __init__(self, instance: Instance) -> None:
        self.instance = instance
        self.times = [t.id for t in instance.times]
        self.position = {t: k for k, t in enumerate(self.times)}
        day_refs = [_day_group_ref(instance, t) for t in self.times]
        names = list(dict.fromkeys(day_refs))
        if None in names:
            raise NotImplementedError("lns_mip: a time without a Day group")
        self.day_index = {str(name): k for k, name in enumerate(names)}
        self.n_days = len(names)
        self.day_of = [names.index(d) for d in day_refs]
        first = [self.day_of.index(d) for d in range(self.n_days)]
        self.slot_of = [k - first[d] for k, d in enumerate(self.day_of)]

        self.points: dict[str, list[_Point]] = defaultdict(list)
        self.hard_unavailable: dict[str, set[int]] = defaultdict(set)
        # (event, duration or 0 for any) -> forbidden starts
        self.forbidden: dict[tuple[str, int], set[int]] = defaultdict(set)
        # (members, {day: maximum number of starts})
        self.spread: list[tuple[frozenset[str], dict[int, int]]] = []
        self.links: list[frozenset[str]] = []
        for c in instance.constraints:
            if c.required and c.type in _HARD_TYPES:
                self._add_hard(c)
            elif not c.required and c.type in _SOFT_TYPES:
                self._add_soft(c)
            else:
                level = "Required" if c.required else "soft"
                raise NotImplementedError(f"lns_mip: {level} {c.type}")
        self.preassigned = {
            e.id: tuple(
                dict.fromkeys(er.resource_ref for er in e.resources if er.resource_ref)
            )
            for e in instance.events
        }

    def _add_hard(self, c: Constraint) -> None:
        instance = self.instance
        if c.type == _UNAVAILABLE:
            closed = {self.position[t] for t in _unavailable_time_ids(instance, c)}
            for r in _resource_point_counts(instance, c.applies_to):
                self.hard_unavailable[r] |= closed
        elif c.type == "PreferTimesConstraint":
            preferred = {self.position[t] for t in _preferred_time_ids(instance, c)}
            bad = set(range(len(self.times))) - preferred
            duration = int(c.params.get("Duration") or 0)
            for e in _event_point_counts(instance, c.applies_to):
                self.forbidden[e, duration] |= bad
        elif c.type == "SpreadEventsConstraint":
            limits = self._spread_limits(c)
            for g in c.applies_to.event_groups:
                self.spread.append((_event_group_members(instance, g), limits))
        elif c.type == "LinkEventsConstraint":
            for g in c.applies_to.event_groups:
                self.links.append(_event_group_members(instance, g))

    def _spread_limits(self, c: Constraint) -> dict[int, int]:
        limits = {}
        for entry in c.params.get("TimeGroups", []):
            if int(entry.get("Minimum", 0)) > 0:
                raise NotImplementedError("lns_mip: SpreadEvents with a Minimum")
            if entry["reference"] not in self.day_index:
                raise NotImplementedError("lns_mip: SpreadEvents over a non-day")
            day = self.day_index[entry["reference"]]
            limits[day] = int(entry.get("Maximum", _NO_LIMIT))
        return limits

    def _add_soft(self, c: Constraint) -> None:
        if c.cost_function not in ("Linear", "Quadratic"):
            raise NotImplementedError(f"lns_mip: cost function {c.cost_function}")
        days: frozenset[int] = frozenset()
        unavailable = [0] * self.n_days
        if c.type == _UNAVAILABLE:
            for t in _unavailable_time_ids(self.instance, c):
                k = self.position[t]
                unavailable[self.day_of[k]] |= 1 << self.slot_of[k]
        else:
            refs = _referenced_ids(c.params.get("TimeGroups"))
            if not refs <= self.day_index.keys():
                raise NotImplementedError(f"lns_mip: {c.type} over a non-day group")
            days = frozenset(self.day_index[g] for g in refs)
        for r, n in _resource_point_counts(self.instance, c.applies_to).items():
            self.points[r].append(
                _Point(
                    kind=c.type,
                    weight=c.weight * n,
                    cost_function=c.cost_function,
                    minimum=int(c.params.get("Minimum", 0)),
                    maximum=int(c.params.get("Maximum", _NO_LIMIT)),
                    days=days,
                    unavailable=tuple(unavailable),
                )
            )


class Plan:
    """A solution as integers: start, duration and resources of every lesson,
    and the units that LinkEvents ties together.

    Lessons in `unscheduled` take part in nothing (their time in `solution` is
    only a placeholder); without the others' hard violations the plan is
    feasible except for them."""

    def __init__(
        self,
        index: MipIndex,
        solution: Solution,
        unscheduled: frozenset[int] = frozenset(),
    ) -> None:
        self.index = index
        self.solution = solution
        total = {e.id: e.duration for e in index.instance.events}
        self.start: list[int] = []
        self.duration: list[int] = []
        self.by_event: dict[str, list[int]] = defaultdict(list)
        for k, se in enumerate(solution.events):
            if se.time_ref is None:
                raise ValueError("lns_mip: a lesson without a time")
            self.start.append(index.position[se.time_ref])
            self.duration.append(se.duration or total[se.event_ref])
            self.by_event[se.event_ref].append(k)
        self.resources = [index.preassigned[se.event_ref] for se in solution.events]
        self.out = set(unscheduled)
        self.units = self._units()
        self.unscheduled = frozenset(self.out)
        self.unit_of = {k: u for u, unit in enumerate(self.units) for k in unit}
        self.busy = self.busy_masks(set())
        self.room_kinds = self._room_kinds()

    @property
    def cost(self) -> int:
        """Soft cost of the scheduled lessons + UNSCHEDULED per missing unit."""
        missing = {self.unit_of[k] for k in self.unscheduled}
        soft = sum(self.resource_cost(r) for r in self.index.points)
        return UNSCHEDULED * len(missing) + soft

    def _room_kinds(self) -> list[tuple[list[int], list[int]]]:
        """For each kind of room (a set of rooms allowed for some slot): how
        many each lesson needs, and how many exist at each time. A lesson
        counts for every kind that contains its own."""
        data = _room_data(self.index.instance)
        slots: dict[str, list[frozenset[str]]] = defaultdict(list)
        for (event, _), rooms in data.allowed.items():
            slots[event].append(frozenset(rooms))
        kinds = []
        for kind in dict.fromkeys(frozenset(r) for r in data.allowed.values()):
            need = [
                sum(rooms <= kind for rooms in slots[se.event_ref])
                + sum(r in kind for r in self.resources[k])
                for k, se in enumerate(self.solution.events)
            ]
            existing = [
                sum((r, t) not in data.unavailable for r in kind)
                for t in range(len(self.index.times))
            ]
            kinds.append((need, existing))
        return kinds

    def mark(self, masks: list[int], k: int) -> None:
        """Add the slots of lesson k to the busy masks (one per day)."""
        for t in range(self.start[k], self.start[k] + self.duration[k]):
            masks[self.index.day_of[t]] |= 1 << self.index.slot_of[t]

    def busy_masks(self, without: set[int]) -> dict[str, list[int]]:
        busy: dict[str, list[int]] = defaultdict(lambda: [0] * self.index.n_days)
        for k, resources in enumerate(self.resources):
            if k not in without and k not in self.unscheduled:
                for r in resources:
                    self.mark(busy[r], k)
        return busy

    def _units(self) -> list[list[int]]:  # noqa: C901
        parent = list(range(len(self.start)))

        def find(k: int) -> int:
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        for members in self.index.links:
            pieces = [self.by_event.get(e, []) for e in sorted(members)]
            if all(len(p) == 1 for p in pieces):
                same = [p[0] for p in pieces]
                if len({self.duration[k] for k in same}) > 1:
                    raise ValueError("lns_mip: linked lessons of unequal length")
                for k in same[1:]:
                    parent[find(k)] = find(same[0])
                continue
            cells: dict[tuple[int, int], list[int]] = defaultdict(list)
            for e in sorted(members):
                for k in self.by_event.get(e, []):
                    cells[self.start[k], self.duration[k]].append(k)
            for same in cells.values():
                if {self.solution.events[k].event_ref for k in same} != set(members):
                    raise ValueError("lns_mip: linked lessons are not lined up")
                for k in same[1:]:
                    parent[find(k)] = find(same[0])
        groups: dict[int, list[int]] = defaultdict(list)
        for k in range(len(parent)):
            groups[find(k)].append(k)
        for lessons in groups.values():
            apart = len({self.start[k] for k in lessons}) > 1
            if apart or any(k in self.out for k in lessons):
                self.out.update(lessons)  # a unit is scheduled as a whole
        return list(groups.values())

    def resource_cost(self, r: str) -> int:
        masks = self.busy.get(r, [0] * self.index.n_days)
        return sum(
            pt.cost(sum(pt.on_day(d, m) for d, m in enumerate(masks)))
            for pt in self.index.points.get(r, [])
        )

    def units_with(self) -> dict[str, list[int]]:
        """Resource -> units it takes part in."""
        units: dict[str, list[int]] = defaultdict(list)
        for u, lessons in enumerate(self.units):
            for r in sorted({r for k in lessons for r in self.resources[k]}):
                units[r].append(u)
        return units


def unscheduled_lessons(index: MipIndex, solution: Solution) -> frozenset[int]:
    """Lessons to take out so that the rest breaks no hard rule: repeatedly
    the unit with the most violations. Empty for a feasible plan."""
    plan = Plan(index, solution)
    out = set(plan.unscheduled)
    while blame := _violations(plan, out):
        worst = max(blame, key=lambda u: (blame[u], -u))
        out.update(plan.units[worst])
    return frozenset(out)


def _violations(plan: Plan, out: set[int]) -> Counter[int]:  # noqa: C901 — one branch per hard rule
    """Unit -> number of hard violations it takes part in, without `out`."""
    index = plan.index
    blame: Counter[int] = Counter()
    inside = [k for k in range(len(plan.start)) if k not in out]
    cells: dict[tuple[str, int], list[int]] = defaultdict(list)
    for k in inside:
        u, now, duration = plan.unit_of[k], plan.start[k], plan.duration[k]
        ref = plan.solution.events[k].event_ref
        for key in ((ref, duration), (ref, 0)):
            blame[u] += now in index.forbidden.get(key, ())
        for r in plan.resources[k]:
            closed = index.hard_unavailable.get(r, ())
            for t in range(now, now + duration):
                blame[u] += t in closed
                cells[r, t].append(u)
    for users in cells.values():
        if len(users) > 1:
            blame.update(users)
    for members, limits in index.spread:
        days: dict[int, list[int]] = defaultdict(list)
        for e in sorted(members):
            for k in plan.by_event.get(e, []):
                if k not in out:
                    days[index.day_of[plan.start[k]]].append(plan.unit_of[k])
        for day, users in days.items():
            if len(users) > limits.get(day, _NO_LIMIT):
                blame.update(users)
    for need, rooms in plan.room_kinds:
        used = [0] * len(rooms)
        for k in inside:
            for t in range(plan.start[k], plan.start[k] + plan.duration[k]):
                used[t] += need[k]
        over = {t for t, n in enumerate(used) if n > rooms[t]}
        for k in inside:
            if need[k]:
                span = range(plan.start[k], plan.start[k] + plan.duration[k])
                blame[plan.unit_of[k]] += any(t in over for t in span)
    return +blame


class _Rows:
    """Columns and sparse rows of a model, handed to HiGHS at once. `initial`
    holds the current plan, which is the first feasible solution."""

    def __init__(self) -> None:
        self.cost: list[float] = []
        self.upper: list[float] = []
        self.integer: list[bool] = []
        self.initial: list[float] = []
        self.row_lower: list[float] = []
        self.row_upper: list[float] = []
        self.starts = [0]
        self.cols: list[int] = []
        self.values: list[float] = []

    def column(
        self, cost: float, upper: float, initial: float, integer: bool = False
    ) -> int:
        self.cost.append(cost)
        self.upper.append(upper)
        self.initial.append(initial)
        self.integer.append(integer)
        return len(self.cost) - 1

    def row(self, terms: dict[int, float], lower: float, upper: float) -> None:
        self.cols += terms.keys()
        self.values += terms.values()
        self.starts.append(len(self.cols))
        self.row_lower.append(lower)
        self.row_upper.append(upper)


@dataclass
class MipResult:
    solution: Solution | None  # None: no change worth taking
    unscheduled: frozenset[int]  # lessons still without a time in `solution`
    status: str  # "optimal", "limit" or "infeasible"
    gain: int  # cost decrease according to the model (< 0 only with `stay`)
    bound: float  # no re-timing of the fragment can gain more than this
    columns: int
    rows: int
    nodes: int


class _Fragment:
    """The model of one fragment."""

    def __init__(self, plan: Plan, units: list[int], stay: float) -> None:
        self.plan = plan
        self.stay: dict[int, float] = {}  # column of a current start -> penalty
        self.units = units
        self.free = {k for u in units for k in plan.units[u]}
        self.kept = set(range(len(plan.start))) - self.free - plan.unscheduled
        self.fixed = plan.busy_masks(self.free)
        self.model = _Rows()
        self.resources = {
            u: sorted({r for k in plan.units[u] for r in plan.resources[k]})
            for u in units
        }
        # unit -> start -> column; unit -> occupied time -> columns
        self.x: dict[int, dict[int, int]] = {}
        self.covering: dict[int, dict[int, list[int]]] = {}
        for u in units:
            self._add_unit(u, stay)
        self._add_resources()
        self._add_spread()
        self._add_rooms()

    def _add_unit(self, u: int, stay: float) -> None:
        plan, index = self.plan, self.plan.index
        lessons = plan.units[u]
        duration = plan.duration[lessons[0]]
        missing = lessons[0] in plan.unscheduled
        now = None if missing else plan.start[lessons[0]]
        closed: set[int] = set()
        for k in lessons:
            ref = plan.solution.events[k].event_ref
            for key in ((ref, duration), (ref, 0)):
                closed |= index.forbidden.get(key, set())
        starts = {}
        covering: dict[int, list[int]] = defaultdict(list)
        for tid in valid_start_time_ids(index.instance, duration):
            t = index.position[tid]
            if t != now and (t in closed or self._blocked(u, t, duration)):
                continue
            col = self.model.column(0.0, 1.0, float(t == now), integer=True)
            starts[t] = col
            for s in range(t, t + duration):
                covering[s].append(col)
        self.x[u] = starts
        self.covering[u] = covering
        if now is not None and stay:
            self.stay[starts[now]] = stay
        choice = dict.fromkeys(starts.values(), 1.0)
        if missing:
            choice[self.model.column(float(UNSCHEDULED), 1.0, 1.0)] = 1.0
        self.model.row(choice, 1.0, 1.0)

    def _blocked(self, u: int, t: int, duration: int) -> bool:
        index = self.plan.index
        day = index.day_of[t]
        mask = ((1 << duration) - 1) << index.slot_of[t]
        span = range(t, t + duration)
        for r in self.resources[u]:
            if r in self.fixed and self.fixed[r][day] & mask:
                return True
            closed = index.hard_unavailable.get(r)
            if closed and any(s in closed for s in span):
                return True
        return False

    def _add_resources(self) -> None:
        """No clashes and the soft cost. Resources with equal lessons and
        equal rules (students of one class) become one, weighted."""
        index = self.plan.index
        own: dict[str, list[int]] = defaultdict(list)
        for u in self.units:
            for r in self.resources[u]:
                own[r].append(u)
        empty = [0] * index.n_days
        merged: dict[
            tuple[tuple[int, ...], tuple[int, ...], tuple[_Point, ...]], int
        ] = defaultdict(int)
        clashes: dict[tuple[int, ...], None] = {}
        for r, units in own.items():
            fixed = tuple(self.fixed.get(r, empty))
            points = tuple(index.points.get(r, ()))
            if points:
                merged[tuple(units), fixed, points] += 1
                continue
            for t in range(len(index.times)):
                cols = tuple(c for u in units for c in self.covering[u].get(t, ()))
                if len(cols) > 1:
                    clashes[cols] = None
        for cols in clashes:
            self.model.row(dict.fromkeys(cols, 1.0), -_INF, 1.0)
        for (units_, fixed, points), count in merged.items():
            self._add_resource(units_, fixed, points, count)

    def _add_resource(
        self,
        units: tuple[int, ...],
        fixed: tuple[int, ...],
        points: tuple[_Point, ...],
        count: int,
    ) -> None:
        plan, index = self.plan, self.plan.index
        current = list(fixed)
        for u in units:
            if plan.units[u][0] not in plan.unscheduled:
                plan.mark(current, plan.units[u][0])
        by_slot: list[dict[int, list[int]]] = [{} for _ in range(index.n_days)]
        for t, day in enumerate(index.day_of):
            cols = [c for u in units for c in self.covering[u].get(t, ())]
            if cols:
                by_slot[day][index.slot_of[t]] = cols
        weekly: list[tuple[_Point, dict[int, float]]] = [
            (pt, {}) for pt in points if not pt.by_day
        ]
        daily = [pt for pt in points if pt.by_day]
        for d, slots in enumerate(by_slot):
            self._add_day(d, slots, fixed[d], current[d], daily, weekly, count)
        for pt, terms in weekly:
            now = sum(pt.on_day(d, m) for d, m in enumerate(current))
            self._add_weekly(pt, terms, now, count)

    def _add_day(
        self,
        day: int,
        slots: dict[int, list[int]],
        fixed: int,
        current: int,
        daily: list[_Point],
        weekly: list[tuple[_Point, dict[int, float]]],
        count: int,
    ) -> None:
        """One column per set of slots the resource may be busy in."""
        reachable = sum(1 << s for s in slots)
        choose: dict[int, float] = {}
        links = {s: dict.fromkeys(cols, -1.0) for s, cols in slots.items()}
        sub = reachable
        while True:
            mask = fixed | sub
            cost = sum(
                pt.cost(pt.on_day(day, mask)) for pt in daily if day in pt.active_days
            )
            col = self.model.column(float(count * cost), 1.0, float(mask == current))
            choose[col] = 1.0
            for s, terms in links.items():
                if sub >> s & 1:
                    terms[col] = 1.0
            for pt, terms in weekly:
                if add := pt.on_day(day, mask):
                    terms[col] = float(add)
            if sub == 0:
                break
            sub = (sub - 1) & reachable
        self.model.row(choose, 1.0, 1.0)
        for terms in links.values():
            self.model.row(terms, 0.0, 0.0)

    def _add_weekly(
        self, pt: _Point, terms: dict[int, float], now: int, count: int
    ) -> None:
        index, model = self.plan.index, self.model
        low, high = (pt.minimum, pt.maximum) if pt.thresholded else (0, 0)
        weight = float(pt.weight * count)
        linear = pt.cost_function == "Linear"
        dev_now = pt.deviation(now)
        dev = model.column(weight if linear else 0.0, _INF, float(dev_now))
        if high < _NO_LIMIT:
            model.row({**terms, dev: -1.0}, -_INF, float(high))
        if low > 0:
            model.row({**terms, dev: 1.0}, float(low), _INF)
        if linear:
            return
        most = index.n_days if pt.kind == _CLUSTER else len(index.times)
        square = model.column(weight, _INF, float(dev_now**2))
        for k in range(1, max(low, most - high, 1) + 1):
            # line through (k-1, (k-1)^2) and (k, k^2)
            model.row({square: 1.0, dev: -(2.0 * k - 1)}, float(-k * (k - 1)), _INF)

    def _add_spread(self) -> None:
        plan, index = self.plan, self.plan.index
        for members, limits in index.spread:
            lessons = [k for e in sorted(members) for k in plan.by_event.get(e, [])]
            loose = [k for k in lessons if k in self.free]
            if not loose:
                continue
            days = [index.day_of[plan.start[k]] for k in lessons if k in self.kept]
            for day, maximum in limits.items():
                room = maximum - days.count(day)
                terms: dict[int, float] = defaultdict(float)
                for k in loose:
                    for t, col in self.x[plan.unit_of[k]].items():
                        if index.day_of[t] == day:
                            terms[col] += 1.0
                if sum(terms.values()) > room:
                    self.model.row(dict(terms), -_INF, float(room))

    def _add_rooms(self) -> None:
        """Rooms of each kind suffice at every time. The matching afterwards
        has the last word."""
        plan = self.plan
        for need, rooms in plan.room_kinds:
            left = list(rooms)
            for k in self.kept:
                for t in range(plan.start[k], plan.start[k] + plan.duration[k]):
                    left[t] -= need[k]
            for t, room in enumerate(left):
                terms = {
                    col: float(n)
                    for u in self.units
                    if (n := sum(need[k] for k in plan.units[u]))
                    for col in self.covering[u].get(t, ())
                }
                if sum(terms.values()) > room:
                    self.model.row(terms, -_INF, float(room))


def rebuild_mip(
    plan: Plan,
    units: list[int],
    time_limit: float = 20.0,
    max_nodes: int = 2_000,
    seed: int = 0,
    stay: float = 0.0,
) -> MipResult:
    """Best re-timing of `units` (indices into plan.units), others fixed.

    Without `stay` only strict improvements are returned. `stay` > 0 is a way
    out of a local optimum: leaving a lesson where it is costs that much, so
    the result differs from the plan and is worse by less than
    stay * number of units. `max_nodes` bounds the search
    reproducibly; `time_limit` is a safety net on top of it.
    """
    import highspy

    fragment = _Fragment(plan, units, stay)
    model = fragment.model
    n, m = len(model.cost), len(model.row_lower)
    lp = highspy.HighsLp()
    lp.num_col_, lp.num_row_ = n, m
    cost = np.array(model.cost)
    penalised = cost.copy()
    for column, penalty in fragment.stay.items():
        penalised[column] += penalty
    lp.col_cost_ = penalised
    lp.col_lower_ = np.zeros(n)
    lp.col_upper_ = np.array(model.upper)
    lp.row_lower_ = np.array(model.row_lower)
    lp.row_upper_ = np.array(model.row_upper)
    lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
    lp.a_matrix_.start_ = np.array(model.starts, dtype=np.int32)
    lp.a_matrix_.index_ = np.array(model.cols, dtype=np.int32)
    lp.a_matrix_.value_ = np.array(model.values)
    kinds = (highspy.HighsVarType.kContinuous, highspy.HighsVarType.kInteger)
    lp.integrality_ = [kinds[i] for i in model.integer]

    solver = highspy.Highs()  # type: ignore[no-untyped-call]
    options = {
        "output_flag": False,
        "threads": 1,
        "random_seed": seed,
        "time_limit": time_limit,
        "mip_max_nodes": max_nodes,
        "mip_rel_gap": 0.0,
        "mip_abs_gap": 0.99,  # costs are integers
    }
    for option, setting in options.items():
        solver.setOptionValue(option, setting)
    solver.passModel(lp)
    start = highspy.HighsSolution()
    start.col_value = model.initial
    solver.setSolution(start)
    solver.run()

    before = float(np.dot(penalised, model.initial))
    info = solver.getInfo()
    status = {
        highspy.HighsModelStatus.kOptimal: "optimal",
        highspy.HighsModelStatus.kInfeasible: "infeasible",
    }.get(solver.getModelStatus(), "limit")
    found = (
        info.primal_solution_status == highspy.SolutionStatus.kSolutionStatusFeasible
    )
    result = MipResult(
        solution=None,
        unscheduled=plan.unscheduled,
        status=status,
        gain=0,
        bound=before - info.mip_dual_bound,
        columns=n,
        rows=m,
        nodes=info.mip_node_count,
    )
    better = found and before - info.objective_function_value > 0.5
    if better:
        values = list(solver.getSolution().col_value)
        result.gain = round(float(np.dot(cost, np.subtract(model.initial, values))))
        result.solution, result.unscheduled = _with_times(plan, fragment, values)
    return result


def _with_times(
    plan: Plan, fragment: _Fragment, values: Sequence[float]
) -> tuple[Solution, frozenset[int]]:
    events = list(plan.solution.events)
    out = set(plan.unscheduled)
    for u, starts in fragment.x.items():
        t = max(starts, key=lambda t: values[starts[t]], default=None)
        if t is None or values[starts[t]] < 0.5:
            continue  # still without a time
        out.difference_update(plan.units[u])
        for k in plan.units[u]:
            events[k] = replace(events[k], time_ref=plan.index.times[t])
    solution = replace(plan.solution, events=events)
    if not out:
        solution = match_resources(plan.index.instance, solution)
    return solution, frozenset(out)


# --------------------------------------------------------------- fragments

UnitChooser = Callable[[Plan, random.Random, int], list[int]]


def _draw_costly(plan: Plan, rng: random.Random) -> str:
    """A resource drawn with weight (its soft cost + 1); while lessons are
    missing, mostly one of theirs."""
    if plan.unscheduled and rng.random() < 0.8:
        missing = rng.choice(sorted(plan.unscheduled))
        if plan.resources[missing]:
            return rng.choice(plan.resources[missing])
    names = sorted(plan.index.points)
    return rng.choices(names, [plan.resource_cost(r) + 1 for r in names])[0]


def _take(plan: Plan, picked: dict[int, None], units: list[int], size: int) -> None:
    """Add units while the fragment stays within `size` lessons."""
    lessons = sum(len(plan.units[u]) for u in picked)
    for u in units:
        if u not in picked and lessons + len(plan.units[u]) <= size:
            picked[u] = None
            lessons += len(plan.units[u])


def whole_weeks(plan: Plan, rng: random.Random, size: int) -> list[int]:
    """All lessons of costly resources, one resource after another."""
    units_with = plan.units_with()
    picked: dict[int, None] = {}
    for _ in range(50):
        _take(plan, picked, units_with[_draw_costly(plan, rng)], size)
        if sum(len(plan.units[u]) for u in picked) >= 0.9 * size:
            break
    return list(picked)


def related_weeks(plan: Plan, rng: random.Random, size: int) -> list[int]:
    """The week of one costly resource, then of resources that share most
    lessons with the fragment: those are what blocks its lessons."""
    units_with = plan.units_with()
    picked: dict[int, None] = {}
    done: set[str] = set()
    r = _draw_costly(plan, rng)
    while True:
        done.add(r)
        _take(plan, picked, units_with[r], size)
        shared: dict[str, int] = defaultdict(int)
        for u in picked:
            for q in sorted({q for k in plan.units[u] for q in plan.resources[k]}):
                if q not in done:
                    shared[q] += 1
        full = sum(len(plan.units[u]) for u in picked) >= 0.9 * size
        if full or not shared or len(done) > 100:
            return list(picked)
        r = rng.choices(list(shared), [n**2 for n in shared.values()])[0]


def some_days(plan: Plan, rng: random.Random, size: int) -> list[int]:
    """Lessons of two days, from a wide related fragment."""
    index = plan.index
    days = set(rng.sample(range(index.n_days), min(2, index.n_days)))
    wide = [
        u
        for u in related_weeks(plan, rng, 3 * size)
        if plan.units[u][0] in plan.unscheduled
        or index.day_of[plan.start[plan.units[u][0]]] in days
    ]
    picked: dict[int, None] = {}
    _take(plan, picked, wide, size)
    return list(picked)


CHOOSERS: dict[str, UnitChooser] = {
    "whole_weeks": whole_weeks,
    "related_weeks": related_weeks,
    "some_days": some_days,
}
