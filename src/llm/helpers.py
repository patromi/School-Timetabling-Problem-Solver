"""Helpers exposed to LLM-generated heuristics (see sandbox.exec_namespace).

A solution event's own `resources` hold only the resources the solver
assigned; resources preassigned by the instance (in most XHSTT instances all
teachers and classes) are on the instance event. Code that looked for clashes
in `SolutionEvent.resources` alone found none and never moved anything (the
first DeepSeek-R1 heuristics, 06.12.2026). These helpers give the full view.

Every helper returns a fresh list: cached structures of the evaluator must
never reach generated code, which could modify them.
"""

from functools import cache

from src.evaluator_ref._cache import (
    _INSTANCE_REGISTRY,
    _register_instance,
    _time_positions,
)
from src.model import Constraint, Instance, SolutionEvent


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
