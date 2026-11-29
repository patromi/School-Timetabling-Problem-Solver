import random
from dataclasses import replace

from src.evaluator_ref import (
    Occurrence,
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
    3. Fallback: single piece covering the whole duration.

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

    max_d = event.duration
    while max_d in forbidden and max_d > 1:
        max_d -= 1
    return 1, max_d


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
        start = position[time_ref]
        for r in resources:
            for p in range(start, start + duration):
                busy[(r, p)] = busy.get((r, p), 0) + 1

    def resources_of(occurrence: Occurrence) -> list[str]:
        return [r for _, r in occurrence.resource_assignments if r is not None]

    for occurrence in resolve_occurrences(instance, base):
        if occurrence.event_ref not in movable_refs and occurrence.time_ref:
            book(resources_of(occurrence), occurrence.time_ref, occurrence.duration)

    def difficulty(i: int) -> tuple[int, int]:
        se = base.events[i]
        occurrence = resolve_occurrence(event_defs[se.event_ref], se)
        return (se.duration or 0, len(resources_of(occurrence)))

    order = list(movable)
    rng.shuffle(order)  # random order among equally hard pieces
    order.sort(key=difficulty, reverse=True)

    events = list(base.events)
    for i in order:
        se = events[i]
        assert se.duration is not None and se.time_ref is not None
        resources = resources_of(resolve_occurrence(event_defs[se.event_ref], se))
        candidates = list(valid_start_time_ids(instance, se.duration))
        if candidates:
            counts = {
                t: _overlaps(busy, resources, position[t], se.duration)
                for t in candidates
            }
            fewest = min(counts.values())
            se = replace(
                se, time_ref=rng.choice([t for t in candidates if counts[t] == fewest])
            )
            events[i] = se
        assert se.time_ref is not None and se.duration is not None
        book(resources, se.time_ref, se.duration)

    return replace(base, events=events)


def _overlaps(
    busy: dict[tuple[str, int], int], resources: list[str], start: int, duration: int
) -> int:
    """Pieces already booked on any of `resources` during [start, start +
    duration) -- the clashes a new piece placed there would cause."""
    return sum(
        busy.get((r, p), 0) for r in resources for p in range(start, start + duration)
    )
