import random
from dataclasses import replace

from src.evaluator_ref import (
    Occurrence,
    _event_group_members,
    _events_in_applies_to,
    _preferred_time_ids,
    resolve_occurrence,
    resolve_occurrences,
    valid_start_time_ids,
)
from src.model import (
    Event,
    Instance,
    Solution,
    SolutionEvent,
    SolutionEventResource,
)
from src.rooms import match_resources


def _split_duration_bounds(instance: Instance, event: Event) -> tuple[int, int]:
    """Returns (min_duration, max_duration) for splitting this event's total
    duration into sub-event pieces.

    Priority order:
    1. SplitEventsConstraint — explicit structural split rule; takes precedence.
    2. PreferTimesConstraint with Duration filter — if a Required constraint
       says a given sub-event duration has *no* preferred times (empty set),
       treat that duration as forbidden and step down to the next valid size.
       Handles instances like AU-SA-96 where splitting is implied by
       PreferTimesConstraint rather than stated directly.
    3. SpreadEventsConstraint in an instance with no SplitEventsConstraint at
       all -- the event goes into one-period pieces (see `_spread_without_split`).
    4. Fallback: single piece covering the whole duration.

    Whatever the source, no piece may be longer than the longest span that
    has a valid start (see `_longest_placeable_duration`)."""
    min_d, max_d = _split_bounds_from_constraints(instance, event)
    max_d = min(max_d, _longest_placeable_duration(instance, max_d))
    return min(min_d, max_d), max_d


def _longest_placeable_duration(instance: Instance, upper: int) -> int:
    """Longest duration <= `upper` with at least one valid start time.

    An event longer than every day (ZA-LW-09: 45-period events in 11-period
    days; ZA-WD-09: an 8-period event in 7-period days) has no valid start
    in one piece. Placed anyway it ran past the last time -- HSEval then
    rejects the whole file -- or across days, and the time-changing moves,
    which only use valid starts, could never move it again."""
    duration = upper
    while duration > 1 and not valid_start_time_ids(instance, duration):
        duration -= 1
    return duration


def _split_bounds_from_constraints(instance: Instance, event: Event) -> tuple[int, int]:
    for c in instance.constraints:
        if c.type != "SplitEventsConstraint":
            continue
        if event.id not in _events_in_applies_to(instance, c.applies_to):
            continue
        min_d = int(c.params.get("MinimumDuration", 1))
        max_d = int(c.params.get("MaximumDuration", event.duration))
        return min_d, max_d

    forbidden = _forbidden_durations(instance, event)
    if forbidden:
        max_d = event.duration
        while max_d in forbidden and max_d > 1:
            max_d -= 1
        return 1, max_d

    if _spread_without_split(instance, event):
        return 1, 1
    return 1, event.duration


def _forbidden_durations(instance: Instance, event: Event) -> set[int]:
    """Sub-event durations that a Required PreferTimesConstraint with a
    Duration filter gives no preferred times (AU-SA-96)."""
    forbidden: set[int] = set()
    for c in instance.constraints:
        if c.type != "PreferTimesConstraint" or not c.required:
            continue
        dur_param = c.params.get("Duration")
        if dur_param is None:
            continue
        if event.id not in _events_in_applies_to(instance, c.applies_to):
            continue
        if not _preferred_time_ids(instance, c):
            forbidden.add(int(dur_param))
    return forbidden


def _spread_without_split(instance: Instance, event: Event) -> bool:
    """True if the instance has no SplitEventsConstraint and a
    SpreadEventsConstraint covers the event.

    With no SplitEventsConstraint, XHSTT lets an event be split in any way at
    no cost. A SpreadEventsConstraint limits how many sub-events fall in each
    day, which only matters for an event split into several pieces, so the
    instance expects the event to be split. Instances that define
    SplitEventsConstraint for some events (GR-P3-10) keep the other events
    whole, as before: there the author chose which events to split.
    ZA-WD-09 is the case in point:
    every class has lessons in all 42 periods (6 days x 7), and in whole
    pieces (7, 7, 7, 6, 6, 6, 2, 1 or 7, 6, 5, 5, 4, 4, 4, 4, 2, 1) no class
    fits its 6 days, so at least 42 clashes remain whatever the times.
    One-period pieces give the moves the most freedom; the evaluator still
    charges any day over the SpreadEvents maximum."""
    if any(c.type == "SplitEventsConstraint" for c in instance.constraints):
        return False
    for c in instance.constraints:
        if c.type != "SpreadEventsConstraint":
            continue
        if event.id in _events_in_applies_to(instance, c.applies_to):
            return True
    return False


def _split_durations(total: int, min_duration: int, max_duration: int) -> list[int]:
    """Breaks `total` into pieces each within [min_duration, max_duration]
    summing back to `total`, preferring fewer/larger pieces (e.g. double
    periods over singles) -- the pattern real reference solutions use
    (confirmed against BrazilInstance1's HSEval-validated solutions)."""
    if total <= max_duration:
        return [total]
    pieces = []
    remaining = total
    while remaining > max_duration:
        pieces.append(max_duration)
        remaining -= max_duration
    if remaining < min_duration and pieces:
        deficit = min_duration - remaining
        pieces[-1] -= deficit
        remaining += deficit
    pieces.append(remaining)
    return pieces


_LINKED_GROUPS_CACHE: dict[int, tuple[Instance, list[list[str]]]] = {}


def linked_event_groups(instance: Instance) -> list[list[str]]:
    """Event ids of each LinkEventsConstraint group whose events can be
    linked piece by piece: at least two events, every one needing a time,
    all split into the same piece durations.

    LinkEvents charges every time that some but not all events of a group
    occupy, so these events should move together (ZA-WD-09: 91% of the soft
    cost; GR-*: a Required constraint). On all 25 archive instances the
    groups are disjoint and their events split alike. Cached per instance
    object -- the heuristic pool asks on every call."""
    cached = _LINKED_GROUPS_CACHE.get(id(instance))
    if cached is not None and cached[0] is instance:
        return cached[1]
    event_by_id = {e.id: e for e in instance.events}
    groups: list[list[str]] = []
    for c in instance.constraints:
        if c.type != "LinkEventsConstraint":
            continue
        for group_ref in c.applies_to.event_groups:
            # In instance order: the group lookup is a set, whose order varies
            # between processes and would make runs irreproducible.
            in_group = set(_event_group_members(instance, group_ref))
            members = [
                e.id for e in instance.events if e.id in in_group and e.time_ref is None
            ]
            shapes = {
                tuple(
                    _split_durations(
                        event_by_id[m].duration,
                        *_split_duration_bounds(instance, event_by_id[m]),
                    )
                )
                for m in members
            }
            if len(members) >= 2 and len(shapes) == 1:
                groups.append(members)
    _LINKED_GROUPS_CACHE[id(instance)] = (instance, groups)
    return groups


def _linked_piece_units(
    instance: Instance, events: list[SolutionEvent], indices: list[int]
) -> list[list[int]]:
    """`indices` (timed pieces) grouped into units that share one start time:
    the k-th piece of every event in a linked group forms one unit, any
    other piece is a unit of its own. Without linked groups the result is
    `[[i] for i in indices]`, in the same order."""
    pieces: dict[str, list[int]] = {}
    for i in indices:
        pieces.setdefault(events[i].event_ref, []).append(i)
    linked: dict[int, list[int]] = {}
    for group in linked_event_groups(instance):
        lists = [pieces.get(e, []) for e in group]
        if not lists[0] or any(len(p) != len(lists[0]) for p in lists):
            continue
        for k in range(len(lists[0])):
            unit = [p[k] for p in lists]
            for i in unit:
                linked[i] = unit
    units: list[list[int]] = []
    for i in indices:
        unit = linked.get(i, [i])
        if unit[0] == i:
            units.append(unit)
    return units


def build_initial(instance: Instance, rng: random.Random) -> Solution:
    """Naive greedy constructor: every event slot (time or event resource)
    left unassigned by the Instance gets an arbitrary, structurally-valid
    (matching ResourceType, non-overflowing time span, split according to
    any applicable SplitEventsConstraint) but constraint-blind assignment.
    Produces a *complete* solution (no None left anywhere) with no regard
    for constraint cost -- the starting point for local-search improvement
    (LAHC etc.), not a solution in its own right.

    Events that are already fully preassigned (time and every resource)
    are skipped entirely, matching the real-file convention (confirmed via
    HSEval reference solutions) that such events need no explicit
    SolutionEvent entry."""
    resources_by_type: dict[str, list[str]] = {}
    for r in instance.resources:
        resources_by_type.setdefault(r.resource_type_ref, []).append(r.id)

    events = []
    for event in instance.events:
        needs_time = event.time_ref is None
        unassigned_roles = [er for er in event.resources if er.resource_ref is None]
        if not needs_time and not unassigned_roles:
            continue

        # One choice per role, reused across splits -- keeps teacher/room stable,
        # a better start for AvoidSplitAssignmentsConstraint than re-rolling per piece.
        role_choices = {
            er.role: rng.choice(resources_by_type[er.resource_type_ref])
            for er in unassigned_roles
        }

        def _fresh_resources(
            # Default arg (not closure): binds role_choices at definition time (ruff B023).
            # New list each call so split pieces don't share mutable SolutionEventResource objects.
            role_choices: dict[str, str] = role_choices,
        ) -> list[SolutionEventResource]:
            return [
                SolutionEventResource(role=role, resource_ref=ref)
                for role, ref in role_choices.items()
            ]

        if not needs_time:
            events.append(
                SolutionEvent(
                    event_ref=event.id, time_ref=None, resources=_fresh_resources()
                )
            )
            continue

        min_d, max_d = _split_duration_bounds(instance, event)
        for duration in _split_durations(event.duration, min_d, max_d):
            candidates = valid_start_time_ids(instance, duration)
            time_ref = (
                rng.choice(candidates) if candidates else rng.choice(instance.times).id
            )
            events.append(
                SolutionEvent(
                    event_ref=event.id,
                    time_ref=time_ref,
                    duration=duration,
                    resources=_fresh_resources(),
                )
            )

    # Linked events start out on the same times: every piece of a unit takes
    # the time drawn for its first piece (after all draws, so the random
    # stream -- and every instance without links -- stays as before).
    timed = [i for i, se in enumerate(events) if se.time_ref is not None]
    for unit in _linked_piece_units(instance, events, timed):
        for i in unit[1:]:
            events[i] = replace(events[i], time_ref=events[unit[0]].time_ref)

    return Solution(instance_ref=instance.id, events=events)


def build_greedy(instance: Instance, rng: random.Random) -> Solution:
    """Clash-aware constructor: the same event pieces and resources as
    `build_initial`, but each piece is re-timed to avoid clashes.

    Starts from `build_initial` (so splitting and resource choices stay
    identical), then places the pieces one by one, hardest first -- longest
    duration, then most resources, the classic largest-degree-first order of
    graph colouring -- each on the valid start time where its resources
    overlap the fewest pieces already placed (ties broken at random).
    Events with a preassigned time are in the occupancy table from the
    start, since they block their slots for everyone else.

    Free resource slots (NL-KP-*: rooms) are then matched to the chosen times
    (src.rooms.match_resources); where every resource is preassigned that
    step changes nothing.

    Only clashes guide the choice: diagnostics on the in-scope instances
    show AvoidClashesConstraint as the dominant hard violation, and every
    other constraint is left to local search."""
    base = build_initial(instance, rng)
    position = {t.id: k for k, t in enumerate(instance.times)}
    event_defs = {e.id: e for e in instance.events}

    movable = [
        i
        for i, se in enumerate(base.events)
        if se.time_ref is not None and se.duration is not None
    ]
    movable_refs = {base.events[i].event_ref for i in movable}

    busy: dict[tuple[str, int], int] = {}

    def book(resources: list[str], time_ref: str, duration: int) -> None:
        _book(busy, resources, position[time_ref], duration)

    for occurrence in resolve_occurrences(instance, base):
        if occurrence.event_ref not in movable_refs and occurrence.time_ref:
            book(_resources_of(occurrence), occurrence.time_ref, occurrence.duration)

    resources = {
        i: _resources_of(
            resolve_occurrence(event_defs[base.events[i].event_ref], base.events[i])
        )
        for i in movable
    }

    def difficulty(unit: list[int]) -> tuple[int, int]:
        duration = base.events[unit[0]].duration or 0
        return (duration, sum(len(resources[i]) for i in unit))

    # A linked unit (the k-th piece of every event in a LinkEvents group) is
    # placed as one: same start, clashes counted over all its resources.
    order = _linked_piece_units(instance, base.events, movable)
    rng.shuffle(order)  # random order among equally hard pieces
    order.sort(key=difficulty, reverse=True)

    events = list(base.events)
    for unit in order:
        duration = events[unit[0]].duration
        assert duration is not None
        per_piece = [resources[i] for i in unit]
        candidates = list(valid_start_time_ids(instance, duration))
        if candidates:
            chosen = _least_clash_start(
                busy, per_piece, candidates, position, duration, rng
            )
            for i in unit:
                events[i] = replace(events[i], time_ref=chosen)
        for i, piece_resources in zip(unit, per_piece, strict=True):
            time_ref = events[i].time_ref
            assert time_ref is not None
            book(piece_resources, time_ref, duration)

    return match_resources(instance, replace(base, events=events))


def _book(
    busy: dict[tuple[str, int], int], resources: list[str], start: int, duration: int
) -> None:
    for r in resources:
        for p in range(start, start + duration):
            busy[(r, p)] = busy.get((r, p), 0) + 1


def _resources_of(occurrence: Occurrence) -> list[str]:
    return [r for _, r in occurrence.resource_assignments if r is not None]


def _least_clash_start(
    busy: dict[tuple[str, int], int],
    per_piece: list[list[str]],
    candidates: list[str],
    position: dict[str, int],
    duration: int,
    rng: random.Random,
) -> str:
    """The candidate start where the pieces (one resource list each) overlap
    the fewest pieces already booked; ties broken at random."""
    counts = {
        t: sum(_overlaps(busy, r, position[t], duration) for r in per_piece)
        for t in candidates
    }
    fewest = min(counts.values())
    return rng.choice([t for t in candidates if counts[t] == fewest])


def _overlaps(
    busy: dict[tuple[str, int], int], resources: list[str], start: int, duration: int
) -> int:
    """Pieces already booked on any of `resources` during [start, start +
    duration) -- the clashes a new piece placed there would cause."""
    return sum(
        busy.get((r, p), 0) for r in resources for p in range(start, start + duration)
    )
