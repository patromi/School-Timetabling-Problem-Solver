"""Assignment of free resource slots (in practice: rooms) at fixed times.

Most in-scope instances preassign every resource, so nothing here applies to
them. The NL-KP-* instances leave the room of ~800-1200 lessons open, and a
Required PreferResourcesConstraint says which rooms suit each lesson.

Two uses of the same rules:
- `match_resources` -- all free slots at once, by augmenting paths (Kuhn's
  bipartite matching), for the initial solution,
- `repair_resource` -- a pool heuristic that fixes one badly assigned slot.

Neither changes any time or duration."""

import random
import threading
from dataclasses import dataclass, replace

from src.evaluator_ref import _events_in_applies_to, _resources_in_applies_to
from src.evaluator_ref.constraints import (
    _preferred_resource_ids,
    _unavailable_time_ids,
)
from src.model import Instance, Solution, SolutionEvent, SolutionEventResource

_Cell = tuple[str, int]  # (resource id, time index)


@dataclass(frozen=True)
class _RoomData:
    """Static facts about the free resource slots of one instance."""

    # (event id, role) -> every resource of the slot's type, instance order
    candidates: dict[tuple[str, str], tuple[str, ...]]
    # (event id, role) -> those no Required PreferResources forbids
    allowed: dict[tuple[str, str], tuple[str, ...]]
    # event id -> its preassigned resources that a free slot could also use
    fixed: dict[str, tuple[str, ...]]
    # event id -> (preassigned time or None, total duration)
    timing: dict[str, tuple[str | None, int]]
    # cells a Required AvoidUnavailableTimes forbids
    unavailable: frozenset[_Cell]
    position: dict[str, int]


_DATA_CACHE: dict[int, tuple[Instance, _RoomData]] = {}


def _room_data(instance: Instance) -> _RoomData:
    cached = _DATA_CACHE.get(id(instance))
    if cached is not None and cached[0] is instance:
        return cached[1]

    by_type: dict[str, list[str]] = {}
    for r in instance.resources:
        by_type.setdefault(r.resource_type_ref, []).append(r.id)
    candidates = {
        (e.id, er.role): tuple(by_type[er.resource_type_ref])
        for e in instance.events
        for er in e.resources
        if er.resource_ref is None and er.resource_type_ref is not None
    }

    allowed = dict(candidates)
    for c in instance.constraints:
        if c.type != "PreferResourcesConstraint" or not c.required:
            continue
        preferred = _preferred_resource_ids(instance, c)
        for event_id in _events_in_applies_to(instance, c.applies_to):
            key = (event_id, str(c.params.get("Role")))
            if key in allowed:
                allowed[key] = tuple(r for r in allowed[key] if r in preferred)
    # No resource satisfies every constraint: all are equally good.
    allowed = {key: rs or candidates[key] for key, rs in allowed.items()}

    usable = {r for rs in candidates.values() for r in rs}
    position = {t.id: k for k, t in enumerate(instance.times)}
    unavailable = {
        (r, position[t])
        for c in instance.constraints
        if c.type == "AvoidUnavailableTimesConstraint" and c.required
        for r in _resources_in_applies_to(instance, c.applies_to)
        if r in usable
        for t in _unavailable_time_ids(instance, c)
    }
    data = _RoomData(
        candidates=candidates,
        allowed=allowed,
        fixed={
            e.id: tuple(
                er.resource_ref for er in e.resources if er.resource_ref in usable
            )
            for e in instance.events
        },
        timing={e.id: (e.time_ref, e.duration) for e in instance.events},
        unavailable=frozenset(unavailable),
        position=position,
    )
    _DATA_CACHE[id(instance)] = (instance, data)
    return data


def has_free_resources(instance: Instance) -> bool:
    """True if there is a resource slot to assign and pieces of one event may
    take different resources -- AvoidSplitAssignments (AU-*) forbids that,
    and this module chooses per piece."""
    if any(c.type == "AvoidSplitAssignmentsConstraint" for c in instance.constraints):
        return False
    return bool(_room_data(instance).candidates)


def _span(data: _RoomData, event: SolutionEvent) -> range:
    """Indices of the times the piece occupies (empty if it has no time)."""
    fixed_time, total = data.timing[event.event_ref]
    time_ref = event.time_ref or fixed_time
    if time_ref is None:
        return range(0)
    start = data.position[time_ref]
    duration = event.duration if event.duration is not None else total
    return range(start, min(start + duration, len(data.position)))


def _fixed_cells(data: _RoomData, solution: Solution) -> list[_Cell]:
    """Cells taken by preassigned resources, which no slot choice can move."""
    cells = [
        (r, t)
        for se in solution.events
        for r in data.fixed[se.event_ref]
        for t in _span(data, se)
    ]
    present = {se.event_ref for se in solution.events}
    for event_id, resources in data.fixed.items():
        if resources and event_id not in present:  # fully preassigned event
            whole = SolutionEvent(event_ref=event_id)
            cells += [(r, t) for r in resources for t in _span(data, whole)]
    return cells


def _with_resource(
    event: SolutionEvent, resource_index: int, resource: str
) -> SolutionEvent:
    resources = list(event.resources)
    resources[resource_index] = SolutionEventResource(
        role=resources[resource_index].role, resource_ref=resource
    )
    return replace(event, resources=resources)


class _Matching:
    """Slots matched to allowed resources so that no two share a cell."""

    def __init__(
        self, spans: list[range], allowed: list[tuple[str, ...]], blocked: set[_Cell]
    ) -> None:
        self.spans = spans
        self.allowed = allowed
        self.blocked = blocked
        self.owner: dict[_Cell, int] = {}
        self.chosen: dict[int, str] = {}

    def assign(self, slot: int, visited: set[str]) -> bool:
        """Kuhn's step: give `slot` a free resource, or one whose only holder
        can move elsewhere. For one-period pieces this is exact maximum
        matching; with longer pieces it is a heuristic, because one resource
        may then have several holders in the span."""
        for r in self.allowed[slot]:
            cells = [(r, t) for t in self.spans[slot]]
            if r in visited or any(cell in self.blocked for cell in cells):
                continue
            visited.add(r)
            holders = {self.owner[cell] for cell in cells if cell in self.owner}
            if len(holders) > 1:
                continue
            if holders and not self._relocate(holders.pop(), visited):
                continue
            for cell in cells:
                self.owner[cell] = slot
            self.chosen[slot] = r
            return True
        return False

    def _relocate(self, slot: int, visited: set[str]) -> bool:
        cells = [(self.chosen[slot], t) for t in self.spans[slot]]
        for cell in cells:
            del self.owner[cell]
        if self.assign(slot, visited):
            return True
        for cell in cells:
            self.owner[cell] = slot
        return False


def match_resources(instance: Instance, solution: Solution) -> Solution:
    """`solution` with every free resource slot reassigned: an allowed
    resource, free over the whole piece, wherever the matching finds one.
    A slot left over gets the allowed resource with the fewest clashes.

    Deterministic; the input is untouched. Returned as is where
    `has_free_resources` is false."""
    if not has_free_resources(instance):
        return solution
    data = _room_data(instance)
    slots = [
        (i, k)
        for i, se in enumerate(solution.events)
        for k, sr in enumerate(se.resources)
        if (se.event_ref, sr.role) in data.allowed and _span(data, se)
    ]
    spans = [_span(data, solution.events[i]) for i, _ in slots]
    allowed = [
        data.allowed[solution.events[i].event_ref, solution.events[i].resources[k].role]
        for i, k in slots
    ]
    matching = _Matching(
        spans, allowed, set(data.unavailable).union(_fixed_cells(data, solution))
    )
    # Hardest first: long pieces, then those with the fewest resources.
    order = sorted(range(len(slots)), key=lambda s: (-len(spans[s]), len(allowed[s])))
    left = [s for s in order if not matching.assign(s, set())]

    taken = dict.fromkeys(matching.blocked | matching.owner.keys(), 1)
    for s in left:
        best = min(
            allowed[s], key=lambda r: sum(taken.get((r, t), 0) for t in spans[s])
        )
        matching.chosen[s] = best
        for t in spans[s]:
            taken[best, t] = taken.get((best, t), 0) + 1

    events = list(solution.events)
    for s, (i, k) in enumerate(slots):
        events[i] = _with_resource(events[i], k, matching.chosen[s])
    return replace(solution, events=events)


_Slot = tuple[int, int, range]  # (piece index, resource index, its times)


def _book_slots(
    data: _RoomData, solution: Solution
) -> tuple[list[_Slot], dict[_Cell, int]]:
    """Every free slot, and how many claims each cell has: the slots' current
    resources, preassigned ones, and one for being unavailable."""
    slots: list[_Slot] = []
    booked: dict[_Cell, int] = dict.fromkeys(data.unavailable, 1)
    cells = _fixed_cells(data, solution)
    for i, se in enumerate(solution.events):
        span = _span(data, se)
        for k, sr in enumerate(se.resources):
            if (se.event_ref, sr.role) in data.candidates:
                slots.append((i, k, span))
                cells += [(sr.resource_ref, t) for t in span]
    for cell in cells:
        booked[cell] = booked.get(cell, 0) + 1
    return slots, booked


class _Booking:
    """Cell claims of one plan, kept between calls of `repair_resource`.

    Row i describes exactly the object `encoded[i]`: its free slots, which
    cells they and the event's preassigned resources take. A move shares every
    solution event it does not change, so on the next call an identity check
    finds the few rows to redo (holding the object keeps its id from being
    reused). The counts then equal what `_book_slots` gives for the plan."""

    def __init__(self, data: _RoomData) -> None:
        self.data = data
        self.encoded: list[SolutionEvent | None] = []
        self.rows: list[tuple[list[tuple[int, list[_Cell]]], list[_Cell]]] = []
        self.booked: dict[_Cell, int] = dict.fromkeys(data.unavailable, 1)
        self.owners: dict[_Cell, set[tuple[int, int]]] = {}
        self.over: set[_Cell] = {c for c, n in self.booked.items() if n > 1}
        self.unsuitable: set[tuple[int, int]] = set()
        self.absent: frozenset[str] = frozenset()

    def _claim(self, cell: _Cell, step: int) -> None:
        n = self.booked.get(cell, 0) + step
        self.booked[cell] = n
        if n > 1:
            self.over.add(cell)
        else:
            self.over.discard(cell)

    def _set_row(self, i: int, se: SolutionEvent | None) -> None:
        slots, fixed = self.rows[i]
        for k, cells in slots:
            self.unsuitable.discard((i, k))
            for cell in cells:
                self._claim(cell, -1)
                self.owners[cell].discard((i, k))
        for cell in fixed:
            self._claim(cell, -1)
        self.encoded[i] = se
        self.rows[i] = ([], [])
        if se is None:
            return
        data = self.data
        span = _span(data, se)
        fixed = [(r, t) for r in data.fixed[se.event_ref] for t in span]
        slots = []
        for k, sr in enumerate(se.resources):
            key = (se.event_ref, sr.role)
            if key not in data.candidates:
                continue
            cells = [(sr.resource_ref, t) for t in span]
            slots.append((k, cells))
            for cell in cells:
                self._claim(cell, 1)
                self.owners.setdefault(cell, set()).add((i, k))
            if span and sr.resource_ref not in data.allowed[key]:
                self.unsuitable.add((i, k))
        for cell in fixed:
            self._claim(cell, 1)
        self.rows[i] = (slots, fixed)

    def _set_absent(self, absent: frozenset[str]) -> None:
        """Fully preassigned events have no solution entry, so they take
        their cells for the whole plan."""
        for step, events in ((-1, self.absent - absent), (1, absent - self.absent)):
            for event_id in events:
                whole = SolutionEvent(event_ref=event_id)
                for r in self.data.fixed[event_id]:
                    for t in _span(self.data, whole):
                        self._claim((r, t), step)
        self.absent = absent

    def update(self, solution: Solution) -> None:
        events = solution.events
        n = len(events)
        while len(self.encoded) > n:
            self._set_row(len(self.encoded) - 1, None)
            self.encoded.pop()
            self.rows.pop()
        while len(self.encoded) < n:
            self.encoded.append(None)
            self.rows.append(([], []))
        changed = False
        for i, se in enumerate(events):
            if self.encoded[i] is not se:
                self._set_row(i, se)
                changed = True
        if changed or not self.encoded:
            present = {se.event_ref for se in events}
            self._set_absent(
                frozenset(
                    e for e, rs in self.data.fixed.items() if rs and e not in present
                )
            )

    def wrong(self) -> list[tuple[int, int]]:
        """The slots `_repair_resource_reference` finds wrong, in its order."""
        found = set(self.unsuitable)
        for cell in self.over:
            found |= self.owners.get(cell, set())
        return sorted(found)


_BOOKING = threading.local()


def _booking(data: _RoomData) -> _Booking:
    booking: _Booking | None = getattr(_BOOKING, "booking", None)
    if booking is None or booking.data is not data:
        booking = _Booking(data)
        _BOOKING.booking = booking
    return booking


def repair_resource(
    solution: Solution, instance: Instance, rng: random.Random
) -> Solution:
    """Picks one free slot whose resource is wrong -- forbidden by a Required
    PreferResources, unavailable, or booked twice -- and gives it the
    resource of the same type with the fewest such faults (ties at random).

    The same choice as `_repair_resource_reference`, with the cell claims
    kept between calls and redone only for the events that changed.

    Raises ValueError if no slot is wrong."""
    data = _room_data(instance)
    booking = _booking(data)
    booking.update(solution)
    wrong = booking.wrong()
    if not wrong:
        raise ValueError("every free resource slot has a suitable, free resource")

    i, k = rng.choice(wrong)
    event = solution.events[i]
    slot = event.resources[k]
    span = _span(data, event)
    allowed = data.allowed[event.event_ref, slot.role]
    booked = booking.booked
    counts = {
        r: sum(booked.get((r, t), 0) for t in span) + (0 if r in allowed else len(span))
        for r in data.candidates[event.event_ref, slot.role]
        if r != slot.resource_ref
    }
    if not counts:
        raise ValueError("the slot's resource type has no alternative")
    fewest = min(counts.values())
    best = rng.choice([r for r, n in counts.items() if n == fewest])
    events = list(solution.events)
    events[i] = _with_resource(event, k, best)
    return replace(solution, events=events)


def _repair_resource_reference(
    solution: Solution, instance: Instance, rng: random.Random
) -> Solution:
    """`repair_resource` that books every cell from scratch on each call: the
    plain statement of the rule, kept as the reference the faster version is
    tested against."""
    data = _room_data(instance)
    slots, booked = _book_slots(data, solution)

    def faults(slot: _Slot, resource: str) -> int:
        """Periods the slot would spend on `resource` in the wrong place or
        together with someone else (its own booking does not count)."""
        i, k, span = slot
        event = solution.events[i]
        own = 1 if resource == event.resources[k].resource_ref else 0
        clashes = sum(booked.get((resource, t), 0) - own for t in span)
        suits = resource in data.allowed[event.event_ref, event.resources[k].role]
        return clashes + (0 if suits else len(span))

    def current(slot: _Slot) -> str:
        return solution.events[slot[0]].resources[slot[1]].resource_ref

    wrong = [slot for slot in slots if faults(slot, current(slot))]
    if not wrong:
        raise ValueError("every free resource slot has a suitable, free resource")

    chosen = rng.choice(wrong)
    i, k, _ = chosen
    event = solution.events[i]
    counts = {
        r: faults(chosen, r)
        for r in data.candidates[event.event_ref, event.resources[k].role]
        if r != current(chosen)
    }
    if not counts:
        raise ValueError("the slot's resource type has no alternative")
    fewest = min(counts.values())
    best = rng.choice([r for r, n in counts.items() if n == fewest])
    events = list(solution.events)
    events[i] = _with_resource(event, k, best)
    return replace(solution, events=events)
