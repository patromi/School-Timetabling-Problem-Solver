import itertools
import random
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache

from src.evaluator_ref import (
    _INSTANCE_REGISTRY,
    _register_instance,
    valid_start_time_ids,
)
from src.model import (
    Event,
    Instance,
    Solution,
    SolutionEvent,
    SolutionEventResource,
)


@dataclass(frozen=True)
class _MoveInstanceData:
    events_by_id: dict[str, Event]
    resources_by_type: dict[str, tuple[str, ...]]
    reassignable_role_types: dict[tuple[str, str | None], str]
    resource_alternatives: dict[tuple[str, str], tuple[str, ...]]
    all_time_ids: tuple[str, ...]
    valid_start_sets_by_dur: dict[int, frozenset[str]]
    other_times_by_dur_time: dict[tuple[int, str], tuple[str, ...]]
    event_fixed_res_ids: dict[str, frozenset[str]]


@cache
def _move_data_cached(instance_key: int) -> _MoveInstanceData:  # noqa: C901
    instance = _INSTANCE_REGISTRY[instance_key]
    events_by_id = {e.id: e for e in instance.events}

    res_lists: dict[str, list[str]] = {}
    for r in instance.resources:
        res_lists.setdefault(r.resource_type_ref, []).append(r.id)
    resources_by_type = {t_ref: tuple(ids) for t_ref, ids in res_lists.items()}

    resource_alternatives: dict[tuple[str, str], tuple[str, ...]] = {}
    for t_ref, ids in resources_by_type.items():
        if len(ids) > 1:
            for r_id in ids:
                resource_alternatives[(t_ref, r_id)] = tuple(
                    x for x in ids if x != r_id
                )

    reassignable_role_types: dict[tuple[str, str | None], str] = {}
    event_fixed_res_ids: dict[str, frozenset[str]] = {}
    for e in instance.events:
        event_fixed_res_ids[e.id] = frozenset(
            er.resource_ref for er in e.resources if er.resource_ref is not None
        )
        seen_roles: set[str | None] = set()
        for er in e.resources:
            if er.role in seen_roles:
                continue
            seen_roles.add(er.role)
            if (
                er.resource_type_ref is not None
                and len(resources_by_type.get(er.resource_type_ref, ())) > 1
            ):
                reassignable_role_types[(e.id, er.role)] = er.resource_type_ref

    all_time_ids = tuple(t.id for t in instance.times)
    valid_start_sets_by_dur: dict[int, frozenset[str]] = {}
    other_times_by_dur_time: dict[tuple[int, str], tuple[str, ...]] = {}
    for e in instance.events:
        d = e.duration
        if d not in valid_start_sets_by_dur:
            valid = valid_start_time_ids(instance, d)
            valid_start_sets_by_dur[d] = frozenset(valid)
            for t in valid:
                other_times_by_dur_time[(d, t)] = tuple(x for x in valid if x != t)

    return _MoveInstanceData(
        events_by_id=events_by_id,
        resources_by_type=resources_by_type,
        reassignable_role_types=reassignable_role_types,
        resource_alternatives=resource_alternatives,
        all_time_ids=all_time_ids,
        valid_start_sets_by_dur=valid_start_sets_by_dur,
        other_times_by_dur_time=other_times_by_dur_time,
        event_fixed_res_ids=event_fixed_res_ids,
    )


def _move_data(instance: Instance) -> _MoveInstanceData:
    return _move_data_cached(_register_instance(instance))


# Imported lazily inside split_resize_move to avoid a circular import at
# module load time (construct imports evaluator_ref; moves imports construct).
# The functions are stable and pure, so the lazy import is safe.
def _get_split_helpers() -> tuple[
    Callable[[Instance, Event], tuple[int, int]],
    Callable[[int, int, int], list[int]],
]:
    from src.construct import _split_duration_bounds, _split_durations

    return _split_duration_bounds, _split_durations


# time_swap_move retries up to _MAX_SWAP_ATTEMPTS random pairs looking for one where
# swapping keeps BOTH events in a valid span, rather than enumerating all O(n²) pairs.
_MAX_SWAP_ATTEMPTS = 20


def time_reassign_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Picks one solution event at random and reassigns it to a different
    (uniformly random) VALID time -- one where the event's duration still
    fits without overflowing past the last defined Time or crossing into
    a different Day group (see valid_start_time_ids; same check
    construct.py's initial builder uses). Returns a new Solution; the
    input is untouched.

    Confirmed as a real bug via a genuine HSEval rejection ("'Fr_5' not
    assignable to Event 'T10-S1'") surfaced after a longer LAHC run on a
    real multi-period instance: the old version picked *any* instance
    time with no regard for whether the event's duration would still fit
    there.

    Only considers solution events with a time to reassign -- a
    resources-only entry (time_ref=None, duration=None; see
    construct.build_initial, an event whose time is already fixed on the
    Instance but needed a resource assignment) has no duration, so
    valid_start_time_ids(instance, event.duration) would crash on
    None+int. Confirmed as a real crash on AU-BG-98, whose initial
    solution has 8 such entries among 765 -- rare enough that a
    fixed-seed smoke run can go hundreds of iterations before drawing one.

    Uses structural sharing rather than a deep copy: only the touched
    SolutionEvent is rebuilt (via dataclasses.replace), every other event
    keeps the exact same object reference. Confirmed as a real hot spot by
    profiling on a large real instance (AU-BG-98): deepcopy of the whole
    Solution -- events, their resource lists, everything -- on every
    single move accounted for ~4.6s of every 23.8s spent on 100 LAHC
    iterations."""
    candidates = [
        i
        for i, se in enumerate(solution.events)
        if se.time_ref is not None and se.duration is not None
    ]
    if not candidates:
        raise ValueError(
            "cannot apply a move: no solution event has a time to reassign"
        )
    index = rng.choice(candidates)
    event = solution.events[index]
    assert event.duration is not None and event.time_ref is not None
    data = _move_data(instance)
    other_times = data.other_times_by_dur_time.get((event.duration, event.time_ref))
    if other_times is None:
        other_times = tuple(
            t
            for t in valid_start_time_ids(instance, event.duration)
            if t != event.time_ref
        )
    if not other_times:
        raise ValueError("instance has no alternative valid time to reassign to")
    new_event = replace(event, time_ref=rng.choice(other_times))
    new_events = list(solution.events)
    new_events[index] = new_event
    return replace(solution, events=new_events)


def time_swap_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Picks two distinct solution events at random and swaps their times.
    Returns a new Solution; the input is untouched. Structural sharing as
    in time_reassign_move.

    Swapping is only valid if BOTH events' durations still fit at their
    new (the other's old) time -- with different durations, a swap that
    was fine for a same-duration pair can silently overflow one side (the
    same class of bug time_reassign_move had). Retries a bounded number of
    random pairs looking for a valid one rather than enumerating all
    pairs; raises if none is found in the budget."""
    events = solution.events
    n = len(events)
    if n < 2:
        raise ValueError("time_swap_move needs at least 2 solution events")
    valid_sets = _move_data(instance).valid_start_sets_by_dur
    n_range = range(n)
    for _ in range(min(_MAX_SWAP_ATTEMPTS, n * (n - 1) // 2)):
        i, j = rng.sample(n_range, 2)
        a, b = events[i], events[j]
        if (
            a.time_ref is None
            or b.time_ref is None
            or a.duration is None
            or b.duration is None
        ):
            continue
        set_a = valid_sets.get(a.duration)
        if set_a is None:
            set_a = frozenset(valid_start_time_ids(instance, a.duration))
        if b.time_ref not in set_a:
            continue
        set_b = valid_sets.get(b.duration)
        if set_b is None:
            set_b = frozenset(valid_start_time_ids(instance, b.duration))
        if a.time_ref not in set_b:
            continue
        new_events = list(events)
        new_events[i] = replace(a, time_ref=b.time_ref)
        new_events[j] = replace(b, time_ref=a.time_ref)
        return replace(solution, events=new_events)
    raise ValueError("no valid time swap found within the attempt budget")


def resource_reassign_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Picks one (solution event, event resource) pair at random and
    reassigns it to a different resource of the same ResourceType. Returns
    a new Solution; the input is untouched. Structural sharing as in
    time_reassign_move -- only the touched SolutionEvent's resources list,
    and the one changed SolutionEventResource in it, are rebuilt."""
    data = _move_data(instance)
    role_types = data.reassignable_role_types
    if not role_types:
        raise ValueError("no reassignable event resource with a same-type alternative")

    candidates: list[tuple[int, int, str]] = []
    for se_index, se in enumerate(solution.events):
        if not se.resources:
            continue
        ev_ref = se.event_ref
        for r_index, sr in enumerate(se.resources):
            type_ref = role_types.get((ev_ref, sr.role))
            if type_ref is not None:
                candidates.append((se_index, r_index, type_ref))
    if not candidates:
        raise ValueError("no reassignable event resource with a same-type alternative")

    se_index, r_index, type_ref = rng.choice(candidates)
    target_event = solution.events[se_index]
    target_resource = target_event.resources[r_index]
    alternatives = data.resource_alternatives.get(
        (type_ref, target_resource.resource_ref)
    )
    if alternatives is None:
        alternatives = tuple(
            r
            for r in data.resources_by_type[type_ref]
            if r != target_resource.resource_ref
        )
    new_resource = SolutionEventResource(
        role=target_resource.role, resource_ref=rng.choice(alternatives)
    )

    new_resources = list(target_event.resources)
    new_resources[r_index] = new_resource
    new_events = list(solution.events)
    new_events[se_index] = replace(target_event, resources=new_resources)
    return replace(solution, events=new_events)


def _kempe_resource_ids(fixed_res: frozenset[str], se: SolutionEvent) -> frozenset[str]:
    # Union of resources fixed on the Event definition and resources chosen
    # in the Solution -- either kind makes two events clash if they ever
    # land on the same time, so both count toward the conflict graph.
    if not se.resources:
        return fixed_res
    return fixed_res | {sr.resource_ref for sr in se.resources}


def _kempe_candidate_nodes(
    instance: Instance, solution: Solution, t1: str, t2: str
) -> dict[int, frozenset[str]]:
    data = _move_data(instance)
    valid_sets = data.valid_start_sets_by_dur
    fixed_by_ev = data.event_fixed_res_ids
    resource_ids: dict[int, frozenset[str]] = {}
    for i, se in enumerate(solution.events):
        t_ref = se.time_ref
        if (t_ref != t1 and t_ref != t2) or se.duration is None:
            continue
        valid = valid_sets.get(se.duration)
        if valid is None:
            valid = frozenset(valid_start_time_ids(instance, se.duration))
        if t1 not in valid or t2 not in valid:
            continue
        resource_ids[i] = _kempe_resource_ids(fixed_by_ev[se.event_ref], se)
    return resource_ids


def _kempe_component(
    resource_ids: dict[int, frozenset[str]], rng: random.Random
) -> set[int]:
    # Conflict graph: nodes share an edge iff they share a resource. Returns the
    # connected component (BFS) of a random node (events flipping t1<->t2 together).
    adjacency: dict[int, list[int]] = {i: [] for i in resource_ids}
    for a, b in itertools.combinations(resource_ids, 2):
        if resource_ids[a] & resource_ids[b]:
            adjacency[a].append(b)
            adjacency[b].append(a)

    connected = [i for i in resource_ids if adjacency[i]]
    if not connected:
        raise ValueError("no two events at the chosen times share a resource to chain")

    component: set[int] = set()
    stack = [rng.choice(connected)]
    while stack:
        node = stack.pop()
        if node in component:
            continue
        component.add(node)
        stack.extend(n for n in adjacency[node] if n not in component)
    return component


def kempe_chain_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Kempe chain interchange, borrowed from graph-colouring and exam/course
    timetabling literature (e.g. Burke, Elliman & Weare 1994): picks two
    times t1/t2, builds the conflict graph over solution events currently
    placed at either one -- an edge connects two events that share an
    assigned resource (fixed on the Event definition or chosen in the
    Solution), since placing both at the same time would clash -- then
    flips every event in ONE connected component from t1<->t2 in a single
    move. Unlike time_swap_move (always exactly 2 events), this can move an
    entire linked chain at once, useful for reaching states a sequence of
    single-event moves can't reach without passing through a worse
    intermediate step. Returns a new Solution; the input is untouched.

    Only considers events whose duration fits (non-overflowing, same-day)
    at BOTH t1 and t2 -- same guard as time_swap_move -- so every flip in
    the chosen component is guaranteed structurally valid.

    Raises ValueError if the instance has fewer than 2 times, fewer than 2
    solution events are both eligible at the two chosen times, or none of
    those events share a resource with another (nothing to chain)."""
    data = _move_data(instance)
    if len(data.all_time_ids) < 2:
        raise ValueError("instance has fewer than 2 times to build a Kempe chain")
    t1, t2 = rng.sample(data.all_time_ids, 2)

    resource_ids = _kempe_candidate_nodes(instance, solution, t1, t2)
    if len(resource_ids) < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")
    component = _kempe_component(resource_ids, rng)

    new_events = list(solution.events)
    for i in component:
        se = new_events[i]
        new_events[i] = replace(se, time_ref=t2 if se.time_ref == t1 else t1)
    return replace(solution, events=new_events)


_LARGE_PERTURBATION_FRACTION = 0.3
_LARGE_PERTURBATION_MIN_EVENTS = 4

_SMALL_PERTURBATION_FRACTION = 0.1
_SMALL_PERTURBATION_MIN_EVENTS = 2


def small_perturbation_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Small random perturbation meant to kick LAHC out of a local minimum gently:
    picks about _SMALL_PERTURBATION_FRACTION of the solution's movable
    events (floored at _SMALL_PERTURBATION_MIN_EVENTS) and
    reassigns each, independently, to a uniformly random valid start time.
    Returns a new Solution; the input is untouched.

    Raises ValueError if the solution has no movable event to perturb, or
    if one of the chosen movable events has no valid start time at all."""
    movable = [
        i
        for i, se in enumerate(solution.events)
        if se.time_ref is not None and se.duration is not None
    ]
    if not movable:
        raise ValueError(
            "cannot apply a move: no solution event has a time to reassign"
        )

    k = min(
        len(movable),
        max(
            _SMALL_PERTURBATION_MIN_EVENTS,
            round(len(movable) * _SMALL_PERTURBATION_FRACTION),
        ),
    )
    chosen = rng.sample(movable, k)

    new_events = list(solution.events)
    for i in chosen:
        se = new_events[i]
        assert se.duration is not None
        candidates = valid_start_time_ids(instance, se.duration)
        if not candidates:
            raise ValueError(f"event {se.event_ref!r} has no valid start time")
        new_events[i] = replace(se, time_ref=rng.choice(candidates))
    return replace(solution, events=new_events)


def split_resize_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Structural move: picks one split event and re-splits it from scratch —
    new piece sizes drawn randomly within [min_d, max_d] inferred from
    SplitEventsConstraint or PreferTimesConstraint, and new random start
    times assigned to each piece.

    Because this can change the number of SolutionEvent entries for the chosen
    event, it is NOT incremental-safe — the IncrementalEvaluator detects the
    count change and falls back to a full rebuild. This is intentional: the
    move is called infrequently (stagnation escape), so the full-eval cost is
    acceptable.

    Raises ValueError if the solution has no events with duration > 1."""
    _split_duration_bounds, _split_durations = _get_split_helpers()

    data = _move_data(instance)
    event_by_id = data.events_by_id

    groups: dict[str, list[SolutionEvent]] = {}
    for se in solution.events:
        groups.setdefault(se.event_ref, []).append(se)

    splittable = [
        ref
        for ref, pieces in groups.items()
        if ref in event_by_id
        and event_by_id[ref].duration > 1
        and (
            len(pieces) >= 2
            or (pieces[0].duration is not None and pieces[0].duration > 1)
        )
    ]
    if not splittable:
        raise ValueError("no splittable events in solution")

    event_ref = rng.choice(splittable)
    event_def = event_by_id[event_ref]
    min_d, max_d = _split_duration_bounds(instance, event_def)

    new_max_d = rng.randint(min_d, max_d)
    new_durations = _split_durations(event_def.duration, min_d, new_max_d)

    all_times = data.all_time_ids
    new_pieces: list[SolutionEvent] = []
    for dur in new_durations:
        cands = valid_start_time_ids(instance, dur)
        time_ref = rng.choice(cands) if cands else rng.choice(all_times)
        new_pieces.append(
            SolutionEvent(event_ref=event_ref, time_ref=time_ref, duration=dur)
        )

    kept = [se for se in solution.events if se.event_ref != event_ref]
    return replace(solution, events=kept + new_pieces)


def large_perturbation_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Large random perturbation meant to kick LAHC out of a local minimum,
    as opposed to ruin_and_recreate's small, greedily-rebuilt portion:
    picks about _LARGE_PERTURBATION_FRACTION of the solution's movable
    events (floored at _LARGE_PERTURBATION_MIN_EVENTS, capped at however
    many movable events actually exist -- unlike ruin_and_recreate there
    is no upper cap otherwise, which is what makes this "large") and
    reassigns each, independently, to a uniformly random valid start time.
    No cost-minimizing recreate step -- O(1) evaluator-free work per
    reassigned event, instead of ruin_and_recreate's O(valid times)
    total_cost calls -- which is what makes this operator cheap enough to
    touch a large fraction of the solution in one call. Returns a new
    Solution; the input is untouched.

    Because it operates on whatever Solution it's given, the exact same
    function can later be pointed at the solver's best-known solution
    instead of its current one, to implement a stagnation-triggered
    "restart from best" step once the solver loop grows one (Etap 5/6) --
    no separate code path needed here, just a different caller.

    Raises ValueError if the solution has no movable event (a time_ref and
    a duration set -- see time_reassign_move) to perturb, or if one of the
    chosen movable events has no valid start time at all."""
    movable = [
        i
        for i, se in enumerate(solution.events)
        if se.time_ref is not None and se.duration is not None
    ]
    if not movable:
        raise ValueError(
            "cannot apply a move: no solution event has a time to reassign"
        )

    k = min(
        len(movable),
        max(
            _LARGE_PERTURBATION_MIN_EVENTS,
            round(len(movable) * _LARGE_PERTURBATION_FRACTION),
        ),
    )
    chosen = rng.sample(movable, k)

    new_events = list(solution.events)
    for i in chosen:
        se = new_events[i]
        assert se.duration is not None
        candidates = valid_start_time_ids(instance, se.duration)
        if not candidates:
            raise ValueError(f"event {se.event_ref!r} has no valid start time")
        new_events[i] = replace(se, time_ref=rng.choice(candidates))
    return replace(solution, events=new_events)
