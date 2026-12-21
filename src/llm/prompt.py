"""Diagnostic prompt builder for LLM heuristic generation.

Three variants:
  "a"   — aggregates only (constraint violation counts, heuristic ranking,
           stagnation state, existing signatures)
  "b"   — aggregates + concrete violation examples: clashes and the
           costliest hard points while infeasible, the costliest soft points
           (resource / event / event group with its placement) once feasible
  "rag" — aggregates + knowledge-base instructions retrieved from kb/

All variants share the same system prompt and function contract.  The user
message differs in how much problem-specific context is included.
"""

from dataclasses import dataclass

from src.heuristics import Heuristic
from src.llm.kb import retrieve
from src.model import Constraint, Instance, Solution
from src.selectors import UCBSelector

VARIANT_A = "a"
VARIANT_B = "b"
VARIANT_RAG = "rag"

_SYSTEM_PROMPT = """\
You are an expert in combinatorial optimisation and Python.
Your task: write ONE new heuristic operator for a school timetabling solver.

## Problem context
The solver assigns a start time (time_ref) to each scheduled event.
A solution is a list of SolutionEvent objects:
  - event_ref: str          — which instance event
  - time_ref: str | None    — assigned start time id (None = unassigned)
  - duration: int | None    — duration in time slots
  - resources: list[SolutionEventResource]

The Instance exposes:
  - instance.times          — list[Time], each with .id and .name
  - instance.events         — list[Event], each with .id, .duration, .resources
  - instance.constraints    — list[Constraint] with .type (str, e.g.
                              "AvoidClashesConstraint"), .required (bool), .weight
                              (int), .applies_to and .params; NO .event_refs
  - constraint.applies_to   — .events, .event_groups, .resources, .resource_groups,
                              .time_groups, .times: lists of ids; .event_pairs
  - constraint.params       — type-specific fields; values are strings ("2" ->
                              int(...)); "Times" / "TimeGroups" are lists of
                              {"reference": id, ...}
  - constraint_event_refs(instance, constraint) → list[str] and
    constraint_resource_ids(instance, constraint) → list[str]: the events /
    resources a constraint applies to (groups and Courses resolved). Use them;
    do not resolve applies_to.event_groups yourself — most event groups are
    Courses, which are NOT listed in Event.group_refs.
  - instance.time_groups    — list[Group] with .id, .name, .kind ("Day", "Week",
                              "TimeGroup"); Time.group_refs lists the groups of a time
  - instance.resources      — list[Resource] with .id, .name, .group_refs

## CONTRACT — you MUST follow this exactly
```python
def apply(solution: Solution, instance: Instance, rng: random.Random) -> Solution:
    ...
```
Rules:
- Never modify solution in-place. Use dataclasses.replace() to build new objects.
- Change ONLY time_ref. Keep every SolutionEvent's event_ref, duration and
  resources exactly as they are; do not add, remove or split events (the
  order of solution.events may change).
- Every new time_ref must be one of valid_start_time_ids(instance, duration).
  Events whose time_ref is None have a time fixed by the instance — leave them.
- Raise ValueError if the move cannot be applied (e.g. no eligible events).
- Allowed imports: math, random, collections, itertools, functools,
  dataclasses, typing, and `from src.model import ...`
- Forbidden: os, sys, subprocess, socket, open, eval, exec, __import__,
  attributes starting with "__", bare `except:`.
- Must run fast (well under a second); it is called thousands of times.
- You may call valid_start_time_ids(instance, duration) → list[str] to get
  the list of legal start time ids for an event of the given duration.
- You may call dataclasses.replace(obj, field=value) to copy with changes.
- Resources: SolutionEvent.resources holds ONLY solver-assigned resources;
  most resources (teachers, classes) are preassigned on the instance event.
  For clash checks use event_resource_ids(instance, solution_event) → list[str]
  (all resources of the event).
- Time: events last `duration` consecutive slots. time_slots(instance,
  solution_event) → list[int] gives the slot indices it occupies (also for
  events with a fixed time); time_index(instance, time_ref) → int gives the
  index of a start time. Two events clash when they share a resource and
  their slot lists overlap.
- Do not modify `instance` or anything reachable from it.
- Build the result as dataclasses.replace(solution, events=new_events)
  (Solution(...) needs instance_ref; do not construct it yourself).
- The helpers return LISTS: wrap them in set(...) before using &, |, -
  or .isdisjoint.
- event_ref is NOT unique: an event may be split into several SolutionEvents
  with the same event_ref and different durations. Identify a SolutionEvent
  by its index in solution.events (SolutionEvent is not hashable either);
  never key a dict by event_ref to rebuild the event list, and move one
  piece at a time, checking the start against that piece's own duration.
- No cost function is available inside apply: the solver evaluates the
  candidate and decides whether to accept it. Guide the move with your own
  counts (clashes, busy slots per day, ...), computed once per call.
- Do not create hard violations. When the plan is feasible, a change that
  makes it infeasible is always rejected. Test every change before making it:
  move_is_clash_free(instance, solution, i, time_ref) → bool for moving
  solution.events[i]; swap_is_clash_free(instance, solution, i, j) → bool for
  exchanging the start times of events i and j, and swap_times(solution, i, j)
  → Solution to make that swap. resource_busy_slots(instance, solution) →
  dict[str, list[int]] gives each resource's occupied slot indices.
- A resource busy in every slot of the week (listed under "Instance
  structure") can never take a single move without a clash: improve such
  plans by SWAPPING two lessons (of the same class/teacher), or chains of
  swaps, never by moving one lesson.

## Output format
Return ONLY the Python code — no markdown, no explanation.
Top-level imports from the allowed list are fine. math, random, collections,
itertools, dataclasses, replace (= dataclasses.replace), valid_start_time_ids,
event_resource_ids, time_slots, time_index, constraint_event_refs,
constraint_resource_ids, resource_busy_slots, move_is_clash_free,
swap_is_clash_free, swap_times and the model classes
(Solution, SolutionEvent, SolutionEventResource, Instance, Event) are already
available without importing.\
"""


@dataclass(frozen=True)
class Diagnostic:
    """All data the prompt builder needs, pre-computed by the caller."""

    instance: Instance
    solution: Solution
    infeasibility: int
    objective: int
    constraint_costs: tuple[int, ...]  # one int per instance.constraints entry
    stagnant_iterations: int
    pool: list[Heuristic]
    selector: UCBSelector | None  # None when using a non-UCB selector


def _constraint_summary(diagnostic: Diagnostic) -> str:
    lines: list[str] = []
    for constraint, cost in zip(
        diagnostic.instance.constraints,
        diagnostic.constraint_costs,
        strict=True,
    ):
        if cost == 0:
            continue
        kind = "HARD" if constraint.required else "soft"
        lines.append(f"  {kind} {constraint.type}: cost={cost}")
    if not lines:
        return "  (no constraint violations)"
    return "\n".join(lines)


def _heuristic_ranking(diagnostic: Diagnostic) -> str:
    sel = diagnostic.selector
    if sel is None or not diagnostic.pool:
        return "  (no selector statistics available)"

    ranked = sorted(
        diagnostic.pool,
        key=lambda h: sel.mean_q(h),
        reverse=True,
    )
    lines: list[str] = []
    top = ranked[:3]
    bottom = ranked[-3:] if len(ranked) > 3 else []
    for h in top:
        q = sel.mean_q(h)
        n = int(sel.total_pulls(h))
        lines.append(f"  [top]    {h.id}  Q={q:.3f}  pulls={n}")
    if bottom:
        lines.append("  ...")
        for h in bottom:
            q = sel.mean_q(h)
            n = int(sel.total_pulls(h))
            lines.append(f"  [bottom] {h.id}  Q={q:.3f}  pulls={n}")
    return "\n".join(lines)


def _existing_signatures(pool: list[Heuristic]) -> str:
    return "\n".join(f"  - {h.id}: {h.name}" for h in pool)


def _violation_examples(diagnostic: Diagnostic, max_examples: int = 5) -> str:
    """Variant B: extract concrete resource-clash examples from the solution."""
    from collections import defaultdict

    from src.evaluator_ref import resolve_occurrences

    occurrences = resolve_occurrences(diagnostic.instance, diagnostic.solution)

    # Build time_ref → list of (resource_ref, event_ref) for clash detection
    resource_at_time: dict[str, dict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    time_ids = [t.id for t in diagnostic.instance.times]
    pos = {t: i for i, t in enumerate(time_ids)}

    for o in occurrences:
        if o.time_ref is None:
            continue
        start = pos[o.time_ref]
        for slot_idx in range(start, min(start + o.duration, len(time_ids))):
            slot = time_ids[slot_idx]
            for _, resource_ref in o.resource_assignments:
                if resource_ref is not None:
                    resource_at_time[resource_ref][slot].append(o.event_ref)

    examples: list[str] = []
    for resource_ref, slots in resource_at_time.items():
        for slot, events in slots.items():
            if len(events) > 1 and len(examples) < max_examples:
                examples.append(
                    f"  resource {resource_ref!r} has {len(events)} events "
                    f"at time {slot!r}: {events}"
                )
    if not examples:
        return "  (no resource clashes detected)"
    return "\n".join(examples)


def _short(value: object, max_items: int = 3) -> str:
    """repr of a params value with long lists cut to their first items."""
    if isinstance(value, list) and len(value) > max_items:
        shown = ", ".join(repr(v) for v in value[:max_items])
        return f"[{shown}, ... ({len(value)} in all)]"
    return repr(value)


def _constraint_params(diagnostic: Diagnostic) -> str:
    """One example of `constraint.params` per constraint type of the
    instance, with its real keys and value formats. Without it R1 guessed
    keys ("MaxDays", "MaximumDays" instead of "Maximum"), the lookup came
    back empty and the heuristic never changed anything (BR-SA-00,
    15.12.2026)."""
    first: dict[str, Constraint] = {}
    count: dict[str, int] = {}
    for c in diagnostic.instance.constraints:
        first.setdefault(c.type, c)
        count[c.type] = count.get(c.type, 0) + 1
    lines = []
    for ctype, c in first.items():
        params = (
            "{" + ", ".join(f"{k!r}: {_short(v)}" for k, v in c.params.items()) + "}"
        )
        kind = "hard" if c.required else "soft"
        lines.append(
            f"  {ctype} ({count[ctype]} in instance, e.g. {kind}): params = {params}"
        )
    return "\n".join(lines)


def _structure(diagnostic: Diagnostic) -> str:
    """Resources whose lessons fill the whole week: a single move of their
    lesson always clashes (BR-SA-00: all 6 classes, 07.12.2026)."""
    from src.llm.helpers import full_resources

    full = full_resources(diagnostic.instance)
    slots = len(diagnostic.instance.times)
    if not full:
        return f"  {slots} time slots; no resource is busy in every slot."
    shown = ", ".join(full[:20]) + (" ..." if len(full) > 20 else "")
    return (
        f"  {slots} time slots. {len(full)} resources are busy in EVERY slot: "
        f"{shown}.\n  Moving one lesson of these always creates a clash; "
        "change their timetable only by swapping two of their lessons "
        "(swap_is_clash_free / swap_times)."
    )


def _point_examples(diagnostic: Diagnostic, *, required: bool) -> str:
    """Variant B: the costliest points of application (a resource, an event
    or an event group) with their current placement (src.llm.violations)."""
    from src.llm.violations import describe, point_violations

    found = point_violations(
        diagnostic.instance,
        diagnostic.solution,
        diagnostic.constraint_costs,
        required=required,
    )
    return describe(diagnostic.instance, diagnostic.solution, found)


def build(diagnostic: Diagnostic, variant: str = VARIANT_A) -> list[dict[str, str]]:
    """Build an Ollama-style messages list for the given variant.

    Returns:
        [{"role": "system", "content": ...}, {"role": "user", "content": ...}]
    """
    feasibility_label = "INFEASIBLE" if diagnostic.infeasibility > 0 else "feasible"

    user_parts: list[str] = [
        "## Current solver state",
        f"Feasibility: {feasibility_label}",
        f"Cost: infeasibility={diagnostic.infeasibility}, "
        f"objective={diagnostic.objective}",
        f"Stagnant iterations: {diagnostic.stagnant_iterations}",
        "",
        "## Constraint violation breakdown",
        _constraint_summary(diagnostic),
        "",
        "## Instance structure",
        _structure(diagnostic),
        "",
        "## Constraint parameters (exact keys; values are strings)",
        _constraint_params(diagnostic),
        "",
        "## Heuristic effectiveness ranking (UCB Q-values)",
        _heuristic_ranking(diagnostic),
        "",
        "## Already existing heuristics (do NOT duplicate these)",
        _existing_signatures(diagnostic.pool),
    ]

    if variant == VARIANT_B:
        user_parts += ["", "## Concrete violation examples"]
        if diagnostic.infeasibility > 0:
            user_parts += [
                _violation_examples(diagnostic),
                "",
                "Costliest hard-constraint violations (fix these first):",
                _point_examples(diagnostic, required=True),
            ]
        else:
            user_parts += [
                "The plan is feasible; the remaining cost is soft. Costliest "
                "soft-constraint violations (positions within a day count from 1):",
                _point_examples(diagnostic, required=False),
            ]
    elif variant == VARIANT_RAG:
        kb_text = retrieve(
            instance=diagnostic.instance,
            infeasibility=diagnostic.infeasibility,
            constraint_costs=diagnostic.constraint_costs,
            stagnant_iterations=diagnostic.stagnant_iterations,
            prompt_variant=variant,
        )
        if kb_text:
            user_parts += [
                "",
                "## Domain knowledge — suggested repair strategies",
                kb_text,
            ]

    user_parts += [
        "",
        "## Your task",
        "Write a new `apply` function that addresses the dominant issue above.",
        "Return ONLY the raw Python function code.",
    ]

    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]
