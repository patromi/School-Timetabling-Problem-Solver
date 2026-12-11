"""Helpers exposed to LLM-generated heuristics (see sandbox.exec_namespace).

A solution event's own `resources` hold only the resources the solver
assigned; resources preassigned by the instance (in most XHSTT instances all
teachers and classes) are on the instance event. Code that looked for clashes
in `SolutionEvent.resources` alone found none and never moved anything (the
first DeepSeek-R1 heuristics, 06.12.2026). These helpers give the full view.

Every helper returns a fresh list: cached structures of the evaluator must
never reach generated code, which could modify them.
"""

from dataclasses import replace
from functools import cache

from src.evaluator_ref._cache import (
    _INSTANCE_REGISTRY,
    _register_instance,
    _time_positions,
)
from src.model import Constraint, Instance, Solution, SolutionEvent


@cache
def _event_info(
    instance_key: int,
) -> dict[str, tuple[tuple[str, ...], str | None, int]]:
    """event id -> (preassigned resource ids, fixed time, duration)."""
    instance = _INSTANCE_REGISTRY[instance_key]
    return {
        ev.id: (
            tuple(er.resource_ref for er in ev.resources if er.resource_ref),
            ev.time_ref,
            ev.duration,
        )
        for ev in instance.events
    }


def _info(instance: Instance) -> dict[str, tuple[tuple[str, ...], str | None, int]]:
    return _event_info(_register_instance(instance))


def event_resource_ids(instance: Instance, se: SolutionEvent) -> list[str]:
    """All resources of a solution event: preassigned plus solver-assigned."""
    fixed = _info(instance).get(se.event_ref, ((), None, 0))[0]
    return [*fixed, *(r.resource_ref for r in se.resources if r.resource_ref)]


def time_index(instance: Instance, time_ref: str) -> int:
    """Position of a time in instance.times (consecutive slots differ by 1)."""
    return _time_positions(instance)[time_ref]


def time_slots(
    instance: Instance,
    se_or_time: SolutionEvent | str,
    duration: int | None = None,
) -> list[int]:
    """Indices of the time slots an event occupies, [start, start + duration).

    Called as time_slots(instance, solution_event) — an event whose time the
    instance fixes (time_ref None in the solution) occupies its fixed time —
    or as time_slots(instance, time_ref, duration), the form LLM code also
    writes."""
    if isinstance(se_or_time, str):
        start_ref: str | None = se_or_time
        length = duration if duration is not None else 1
    else:
        _, fixed_time, event_duration = _info(instance).get(
            se_or_time.event_ref, ((), None, 0)
        )
        start_ref = (
            se_or_time.time_ref if se_or_time.time_ref is not None else fixed_time
        )
        length = (
            se_or_time.duration if se_or_time.duration is not None else event_duration
        )
    if start_ref is None:
        return []
    start = _time_positions(instance)[start_ref]
    return list(range(start, start + max(1, length)))


def time_day(instance: Instance, time_ref: str) -> str:
    """Id of the Day time group of a time ("" in an instance without days).
    The LNS rebuild keeps every piece in the day it occupies, so a fragment
    chooser (src.llm.fragment) reasons in days."""
    return _days(_register_instance(instance)).get(time_ref, "")


@cache
def _days(instance_key: int) -> dict[str, str]:
    instance = _INSTANCE_REGISTRY[instance_key]
    days = {g.id for g in instance.time_groups if g.kind == "Day"}
    return {
        t.id: next((g for g in t.group_refs if g in days), "") for t in instance.times
    }


def movable_event_indices(instance: Instance, solution: Solution) -> list[int]:
    """Indices of the solution events that have a time the instance does not
    fix: the only ones an operator may re-time."""
    info = _info(instance)
    return [
        k
        for k, se in enumerate(solution.events)
        if se.time_ref is not None and info.get(se.event_ref, ((), None, 0))[1] is None
    ]


def resource_costs(instance: Instance, solution: Solution) -> dict[str, int]:
    """Current cost of each resource under the soft busy-time constraints
    (idle times, number of busy days): the part of the cost the LNS rebuild
    can lower. Only resources with a cost above 0. A chooser written at one
    trigger meets thousands of later plans; this lets it aim at the costliest
    resources of the plan it is given (first R1 chooser, 08.12.2026, took all
    lessons of one resource over the whole week, whatever their cost)."""
    from src.lns import _bound_for, busy_positions

    bound = _bound_for(instance)
    busy = busy_positions(instance, solution)
    costs = {r: bound.resource_cost(r, busy.get(r, set())) for r in bound.terms}
    return {r: c for r, c in sorted(costs.items()) if c > 0}


def valid_start_times(instance: Instance, duration: int) -> list[str]:
    """valid_start_time_ids as a fresh list: LLM code treats the result as a
    list (remove, item assignment, copy), which the cached tuple refused."""
    from src.evaluator_ref import valid_start_time_ids

    return list(valid_start_time_ids(instance, duration))


def constraint_event_refs(instance: Instance, constraint: Constraint) -> list[str]:
    """Ids of the events a constraint applies to, as the evaluator resolves
    AppliesTo: listed events plus members of its event groups, where an
    event's Course counts as a group. In BR-SA-00 117 of 120 group references
    of the constraints are Courses, absent from Event.group_refs; code that
    matched only group_refs found no events (DeepSeek-R1, 06.12.2026)."""
    from src.evaluator_ref.occurrences import _events_in_applies_to

    return sorted(_events_in_applies_to(instance, constraint.applies_to))


def constraint_resource_ids(instance: Instance, constraint: Constraint) -> list[str]:
    """Ids of the resources a constraint applies to: listed resources plus
    members of its resource groups."""
    from src.evaluator_ref.occurrences import _resources_in_applies_to

    return sorted(_resources_in_applies_to(instance, constraint.applies_to))


# ── clash-free moves and swaps (07.12.2026) ─────────────────────────────────
# In the feasible phase the DeepSeek-R1 heuristics moved one lesson and almost
# always created a clash: in BR-SA-00 every class is busy in all 25 slots, so a
# single move can never be clash-free and only swaps help. These helpers let
# generated code test a change before making it instead of reimplementing the
# clash check (which it got wrong).


def _busy_counts(
    instance: Instance, solution: Solution, skip: tuple[int, ...] = ()
) -> dict[tuple[str, int], int]:
    """(resource id, slot index) -> number of events there, without `skip`."""
    counts: dict[tuple[str, int], int] = {}
    for idx, se in enumerate(solution.events):
        if idx in skip:
            continue
        slots = time_slots(instance, se)
        for resource in event_resource_ids(instance, se):
            for slot in slots:
                counts[resource, slot] = counts.get((resource, slot), 0) + 1
    return counts


def resource_busy_slots(instance: Instance, solution: Solution) -> dict[str, list[int]]:
    """Resource id -> sorted slot indices in which it has a lesson (a slot is
    listed twice when the resource has a clash there)."""
    busy: dict[str, list[int]] = {}
    for (resource, slot), count in _busy_counts(instance, solution).items():
        busy.setdefault(resource, []).extend([slot] * count)
    return {resource: sorted(slots) for resource, slots in busy.items()}


def _fits(
    instance: Instance,
    counts: dict[tuple[str, int], int],
    se: SolutionEvent,
    time_ref: str,
) -> bool:
    """Whether `se` started at `time_ref` is legal and meets no busy resource;
    on success its slots are added to `counts`."""
    duration = se.duration or 1
    if time_ref not in valid_start_times(instance, duration):
        return False
    slots = time_slots(instance, time_ref, duration)
    resources = event_resource_ids(instance, se)
    if any(counts.get((r, s), 0) for r in resources for s in slots):
        return False
    for r in resources:
        for s in slots:
            counts[r, s] = counts.get((r, s), 0) + 1
    return True


def move_is_clash_free(
    instance: Instance, solution: Solution, index: int, time_ref: str
) -> bool:
    """Whether moving solution.events[index] to start at `time_ref` leaves
    every one of its resources without a clash (other hard constraints are
    checked by the solver). False for events whose time the instance fixes."""
    se = solution.events[index]
    if se.time_ref is None:
        return False
    return _fits(instance, _busy_counts(instance, solution, (index,)), se, time_ref)


def swap_is_clash_free(instance: Instance, solution: Solution, i: int, j: int) -> bool:
    """Whether exchanging the start times of solution.events[i] and [j]
    creates no clash for the resources of either (both starts must also be
    legal for the other piece's duration)."""
    a, b = solution.events[i], solution.events[j]
    if i == j or a.time_ref is None or b.time_ref is None:
        return False
    counts = _busy_counts(instance, solution, (i, j))
    return _fits(instance, counts, a, b.time_ref) and _fits(
        instance, counts, b, a.time_ref
    )


def swap_times(solution: Solution, i: int, j: int) -> Solution:
    """A new solution with the start times of events i and j exchanged."""
    events = list(solution.events)
    a, b = events[i], events[j]
    events[i] = replace(a, time_ref=b.time_ref)
    events[j] = replace(b, time_ref=a.time_ref)
    return replace(solution, events=events)


def full_resources(instance: Instance) -> list[str]:
    """Resources whose lessons fill every time slot of the week: a single
    move of any of their lessons always creates a clash, only swaps work."""
    load: dict[str, int] = {}
    for ev in instance.events:
        for er in ev.resources:
            if er.resource_ref:
                load[er.resource_ref] = load.get(er.resource_ref, 0) + ev.duration
    return sorted(r for r, n in load.items() if n >= len(instance.times))
