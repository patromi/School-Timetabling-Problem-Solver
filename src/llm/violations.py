"""Concrete constraint violations per point of application, for the prompt.

A constraint's cost is a sum over its points of application: one resource
(e.g. LimitIdleTimes, ClusterBusyTimes), one event (e.g. PreferTimes) or one
event group (e.g. SpreadEvents). To tell the LLM *where* the cost sits, each
violated constraint is re-evaluated with its AppliesTo narrowed to a single
point, using the reference evaluator, so the numbers follow the same rules as
the solver (and HSEval). Called only when the LLM generator fires, so the
cost of re-evaluating per point does not matter.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace

from src.evaluator_ref import (
    _build_occupancy_index,
    evaluate_constraint,
    occupancy_index,
    resolve_occurrences,
)
from src.evaluator_ref.occurrences import (
    Occurrence,
    _event_point_counts,
    _resource_point_counts,
)
from src.model import Constraint, Instance, Solution

# Point of application of each constraint type (see evaluator_ref.constraints)
RESOURCE_POINTS = frozenset(
    {
        "AvoidClashesConstraint",
        "AvoidUnavailableTimesConstraint",
        "ClusterBusyTimesConstraint",
        "LimitBusyTimesConstraint",
        "LimitIdleTimesConstraint",
        "LimitWorkloadConstraint",
    }
)
EVENT_POINTS = frozenset(
    {
        "AssignTimeConstraint",
        "AssignResourceConstraint",
        "PreferResourcesConstraint",
        "PreferTimesConstraint",
        "SplitEventsConstraint",
        "DistributeSplitEventsConstraint",
    }
)
GROUP_POINTS = frozenset(
    {
        "SpreadEventsConstraint",
        "AvoidSplitAssignmentsConstraint",
        "LinkEventsConstraint",
    }
)


@dataclass(frozen=True)
class PointViolation:
    """The cost one constraint charges at one point of application."""

    constraint_type: str
    constraint_name: str
    required: bool
    point_kind: str  # "resource" | "event" | "event group"
    point_id: str
    cost: int


def _narrowed(
    instance: Instance, constraint: Constraint
) -> Iterator[tuple[str, str, int, Constraint]]:
    """(point kind, point id, how many times AppliesTo selects the point, the
    constraint restricted to one selection of it). The multiplicity keeps the
    per-point costs summing to the constraint cost, as in HSEval (a class in
    two listed groups is charged twice, GR-PA-08)."""
    applies = constraint.applies_to
    if constraint.type in RESOURCE_POINTS:
        for r, times in sorted(_resource_point_counts(instance, applies).items()):
            yield (
                "resource",
                r,
                times,
                replace(
                    constraint,
                    applies_to=replace(applies, resource_groups=[], resources=[r]),
                ),
            )
    elif constraint.type in EVENT_POINTS:
        for e, times in sorted(_event_point_counts(instance, applies).items()):
            yield (
                "event",
                e,
                times,
                replace(
                    constraint, applies_to=replace(applies, event_groups=[], events=[e])
                ),
            )
    elif constraint.type in GROUP_POINTS:
        for g in applies.event_groups:
            yield (
                "event group",
                g,
                1,
                replace(
                    constraint, applies_to=replace(applies, event_groups=[g], events=[])
                ),
            )


def point_violations(
    instance: Instance,
    solution: Solution,
    constraint_costs: tuple[int, ...],
    *,
    required: bool,
) -> list[PointViolation]:
    """Points with a non-zero cost, of the Required (`required=True`) or the
    soft constraints, costliest first. Constraint types without a known
    point of application (OrderEvents) are skipped."""
    occurrences = resolve_occurrences(instance, solution)
    found: list[PointViolation] = []
    with occupancy_index(_build_occupancy_index(instance, occurrences)):
        for constraint, cost in zip(
            instance.constraints, constraint_costs, strict=True
        ):
            if cost == 0 or constraint.required != required:
                continue
            for kind, point, times, narrowed in _narrowed(instance, constraint):
                point_cost = times * evaluate_constraint(
                    instance, occurrences, narrowed
                )
                if point_cost > 0:
                    found.append(
                        PointViolation(
                            constraint.type,
                            constraint.name,
                            constraint.required,
                            kind,
                            point,
                            point_cost,
                        )
                    )
    found.sort(key=lambda v: (-v.cost, v.constraint_type, v.point_id))
    return found


def _day_profile(
    instance: Instance, occurrences: list[Occurrence], resource_id: str
) -> str:
    """Busy slots of a resource per day, as positions within the day, e.g.
    "Mon[1,2,5] Tue[-]" -- what idle-time and busy-day constraints count."""
    day_ids = [g.id for g in instance.time_groups if g.kind == "Day"]
    if not day_ids:
        return ""
    names = {g.id: g.name or g.id for g in instance.time_groups}
    day_of: dict[str, str] = {}
    pos_in_day: dict[str, int] = {}
    counters = dict.fromkeys(day_ids, 0)
    for t in instance.times:
        day = next((g for g in t.group_refs if g in counters), None)
        if day is not None:
            counters[day] += 1
            day_of[t.id] = day
            pos_in_day[t.id] = counters[day]
    time_ids = [t.id for t in instance.times]
    index = {t: i for i, t in enumerate(time_ids)}
    busy: dict[str, set[int]] = {d: set() for d in day_ids}
    for o in occurrences:
        if o.time_ref is None or not any(
            r == resource_id for _, r in o.resource_assignments
        ):
            continue
        start = index[o.time_ref]
        for i in range(start, min(start + o.duration, len(time_ids))):
            slot = time_ids[i]
            if slot in day_of:
                busy[day_of[slot]].add(pos_in_day[slot])
    return " ".join(
        f"{names[d]}[{','.join(map(str, sorted(busy[d]))) or '-'}]" for d in day_ids
    )


def _event_times(
    instance: Instance, occurrences: list[Occurrence], event_ids: set[str]
) -> str:
    names = {t.id: t.name or t.id for t in instance.times}
    times = [
        f"{o.event_ref}@{names.get(o.time_ref, o.time_ref)}"
        for o in occurrences
        if o.event_ref in event_ids and o.time_ref is not None
    ]
    return ", ".join(times[:12]) + (" ..." if len(times) > 12 else "")


def describe(
    instance: Instance,
    solution: Solution,
    violations: list[PointViolation],
    max_items: int = 8,
) -> str:
    """Prompt lines for the costliest `max_items` violations, each with the
    current placement at that point (busy slots per day of a resource, the
    times of an event or of an event group's events)."""
    if not violations:
        return "  (no violations)"
    from src.evaluator_ref._cache import _event_group_members

    occurrences = resolve_occurrences(instance, solution)
    lines: list[str] = []
    for v in violations[:max_items]:
        if v.point_kind == "resource":
            where = (
                f"busy slots per day: {_day_profile(instance, occurrences, v.point_id)}"
            )
        elif v.point_kind == "event":
            where = f"placed at: {_event_times(instance, occurrences, {v.point_id})}"
        else:
            members = set(_event_group_members(instance, v.point_id))
            where = f"events placed at: {_event_times(instance, occurrences, members)}"
        lines.append(
            f"  {v.constraint_type} ({v.constraint_name}) -- {v.point_kind} "
            f"{v.point_id!r}: cost {v.cost}; {where}"
        )
    if len(violations) > max_items:
        lines.append(
            f"  ... and {len(violations) - max_items} more points with cost > 0"
        )
    return "\n".join(lines)
