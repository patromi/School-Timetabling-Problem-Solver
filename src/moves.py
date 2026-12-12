import random
from collections import deque
from dataclasses import dataclass, replace
from functools import cache

from src.evaluator_ref import (
    _INSTANCE_REGISTRY,
    _event_group_members,
    _event_point_counts,
    _events_in_applies_to,
    _preferred_time_ids,
    _referenced_ids,
    _register_instance,
    _resources_in_applies_to,
    _time_ids_ordered,
    _unavailable_time_ids,
    valid_start_time_ids,
)
from src.model import (
    Event,
    Instance,
    Solution,
    SolutionEvent,
    SolutionEventResource,
)


# Imported lazily inside split_resize_move to avoid a circular import at
# module load time (construct imports evaluator_ref; moves imports construct).
# The functions are stable and pure, so the lazy import is safe.
def _get_split_helpers() -> tuple:  # type: ignore[type-arg]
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
    other_times = [
        t for t in valid_start_time_ids(instance, event.duration) if t != event.time_ref
    ]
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
    if len(solution.events) < 2:
        raise ValueError("time_swap_move needs at least 2 solution events")
    n = len(solution.events)
    for _ in range(min(_MAX_SWAP_ATTEMPTS, n * (n - 1) // 2)):
        i, j = rng.sample(range(n), 2)
        a, b = solution.events[i], solution.events[j]
        if a.time_ref is None or b.time_ref is None:
            continue
        if b.time_ref not in valid_start_time_ids(instance, a.duration):
            continue
        if a.time_ref not in valid_start_time_ids(instance, b.duration):
            continue
        new_events = list(solution.events)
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
    resources_by_type: dict[str, list[str]] = {}
    for r in instance.resources:
        resources_by_type.setdefault(r.resource_type_ref, []).append(r.id)
    events_by_id = {e.id: e for e in instance.events}

    candidates = []  # (event index, resource index, ResourceType id)
    for se_index, se in enumerate(solution.events):
        event_def = events_by_id[se.event_ref]
        for r_index, sr in enumerate(se.resources):
            er = next((x for x in event_def.resources if x.role == sr.role), None)
            type_ref = er.resource_type_ref if er else None
            if type_ref and len(resources_by_type.get(type_ref, [])) > 1:
                candidates.append((se_index, r_index, type_ref))
    if not candidates:
        raise ValueError("no reassignable event resource with a same-type alternative")

    se_index, r_index, type_ref = rng.choice(candidates)
    target_event = solution.events[se_index]
    target_resource = target_event.resources[r_index]
    alternatives = [
        r for r in resources_by_type[type_ref] if r != target_resource.resource_ref
    ]
    new_resource = SolutionEventResource(
        role=target_resource.role, resource_ref=rng.choice(alternatives)
    )

    new_resources = list(target_event.resources)
    new_resources[r_index] = new_resource
    new_events = list(solution.events)
    new_events[se_index] = replace(target_event, resources=new_resources)
    return replace(solution, events=new_events)


_MAX_KEMPE_SEEDS = 6
_MAX_KEMPE_ATTEMPTS = 24
_DEFECT_KEMPE_PROBABILITY = 0.75


def _kempe_resource_ids(event_def: Event, se: SolutionEvent) -> frozenset[str]:
    # Union of resources fixed on the Event definition and resources chosen
    # in the Solution -- either kind makes two events clash if they ever
    # land on the same time, so both count toward the conflict graph.
    ids = {er.resource_ref for er in event_def.resources if er.resource_ref is not None}
    ids |= {sr.resource_ref for sr in se.resources}
    return frozenset(ids)


@dataclass(frozen=True)
class _KempeInstanceData:
    time_ids: tuple[str, ...]
    time_positions: dict[str, int]
    events_by_id: dict[str, Event]
    valid_starts: dict[int, frozenset[str]]
    preferred_starts: dict[tuple[str, int], frozenset[str]]
    unavailable_by_slot: tuple[frozenset[str], ...]
    watched_resources: frozenset[str]
    linked_events: dict[str, frozenset[str]]


def _build_preferred_starts(
    instance: Instance, valid_starts: dict[int, frozenset[str]]
) -> dict[tuple[str, int], frozenset[str]]:
    allowed: dict[tuple[str, int], set[str]] = {}
    for c in instance.constraints:
        if c.type != "PreferTimesConstraint" or not c.required:
            continue
        pref = _preferred_time_ids(instance, c)
        dur_param = c.params.get("Duration")
        dur_filter = int(dur_param) if dur_param is not None else None
        for ev_id in _events_in_applies_to(instance, c.applies_to):
            for dur, v_starts in valid_starts.items():
                if dur_filter is not None and dur != dur_filter:
                    continue
                key = (ev_id, dur)
                cur = allowed.get(key)
                allowed[key] = (set(v_starts) if cur is None else cur) & pref
    return {k: frozenset(v) for k, v in allowed.items() if v}


def _build_unavailable_by_slot(
    instance: Instance, time_positions: dict[str, int], n_times: int
) -> tuple[frozenset[str], ...]:
    by_slot: list[set[str]] = [set() for _ in range(n_times)]
    for c in instance.constraints:
        if c.type != "AvoidUnavailableTimesConstraint" or not c.required:
            continue
        res_ids = _resources_in_applies_to(instance, c.applies_to)
        tids = _referenced_ids(c.params.get("Times"))
        group_ids = _referenced_ids(c.params.get("TimeGroups"))
        if group_ids:
            tids.update(t.id for t in instance.times if group_ids & set(t.group_refs))
        for tid in tids:
            pos = time_positions.get(tid)
            if pos is not None:
                by_slot[pos] |= res_ids
    return tuple(frozenset(s) for s in by_slot)


def _build_linked_events(instance: Instance) -> dict[str, frozenset[str]]:
    # Required and soft LinkEvents alike (soft since 08.12.2026: on ZA-WD-09
    # the soft links were 91% of the cost and the chain kept breaking them).
    linked: dict[str, set[str]] = {}
    for c in instance.constraints:
        if c.type != "LinkEventsConstraint":
            continue
        for group_ref in c.applies_to.event_groups:
            members = _event_group_members(instance, group_ref)
            for ev_id in members:
                linked.setdefault(ev_id, set()).update(members - {ev_id})
    return {k: frozenset(v) for k, v in linked.items() if v}


@cache
def _kempe_instance_data(instance_key: int) -> _KempeInstanceData:
    instance = _INSTANCE_REGISTRY[instance_key]
    time_ids = tuple(t.id for t in instance.times)
    time_positions = {tid: k for k, tid in enumerate(time_ids)}
    n_times = len(time_ids)
    durations = {d for e in instance.events for d in range(1, e.duration + 1)} | {1}
    valid_starts = {
        d: frozenset(valid_start_time_ids(instance, d))
        for d in durations
        if d <= n_times
    }
    watched: set[str] = set()
    for c in instance.constraints:
        if c.type == "AvoidClashesConstraint" and c.required:
            watched |= _resources_in_applies_to(instance, c.applies_to)
    if not watched:
        watched = {r.id for r in instance.resources}

    return _KempeInstanceData(
        time_ids=time_ids,
        time_positions=time_positions,
        events_by_id={e.id: e for e in instance.events},
        valid_starts=valid_starts,
        preferred_starts=_build_preferred_starts(instance, valid_starts),
        unavailable_by_slot=_build_unavailable_by_slot(
            instance, time_positions, n_times
        ),
        watched_resources=frozenset(watched),
        linked_events=_build_linked_events(instance),
    )


@dataclass
class _KempeBoard:
    static: _KempeInstanceData
    solution: Solution
    movable: list[int]
    start_pos: dict[int, int]
    dur: dict[int, int]
    res: dict[int, frozenset[str]]
    movable_at_slot: list[list[int]]
    fixed_res_at_slot: list[set[str]]
    clash_partners: dict[int, set[int]]
    violating_seeds: list[int]

    def can_place(self, idx: int, new_pos: int, *, respect_preferred: bool) -> bool:
        n_times = len(self.static.time_ids)
        if not (0 <= new_pos < n_times):
            return False
        new_tid = self.static.time_ids[new_pos]
        d = self.dur[idx]
        if new_tid not in self.static.valid_starts.get(d, frozenset()):
            return False
        if respect_preferred:
            pref = self.static.preferred_starts.get(
                (self.solution.events[idx].event_ref, d)
            )
            if pref is not None and new_tid not in pref:
                return False
        return True

    def _expand_linked(
        self,
        side: int,
        u: int,
        pos1: int,
        pos2: int,
        same_set: set[int],
        queue: deque[tuple[int, int]],
        *,
        respect_preferred: bool,
    ) -> bool:
        linked = self.static.linked_events.get(self.solution.events[u].event_ref)
        if not linked:
            return False
        blocked = False
        origin = pos1 if side == 1 else pos2
        dest = pos2 if side == 1 else pos1
        for partner in self.movable_at_slot[self.start_pos[u]]:
            if partner in same_set:
                continue
            if self.solution.events[partner].event_ref not in linked:
                continue
            if self.start_pos[partner] != self.start_pos[u]:
                continue
            if self.dur[partner] != self.dur[u]:
                continue
            new_pos = dest + (self.start_pos[partner] - origin)
            if self.can_place(partner, new_pos, respect_preferred=respect_preferred):
                same_set.add(partner)
                queue.append((side, partner))
            else:
                blocked = True
        return blocked

    def _expand_opposite(
        self,
        next_side: int,
        u: int,
        origin_pos: int,
        target_pos: int,
        width: int,
        opp_set: set[int],
        queue: deque[tuple[int, int]],
        *,
        respect_preferred: bool,
    ) -> bool:
        u_res = self.res[u]
        if not u_res:
            return False
        blocked = False
        rel = self.start_pos[u] - origin_pos
        n_times = len(self.static.time_ids)
        t_start = target_pos + rel
        t_end = min(n_times, t_start + self.dur[u])
        for p in range(t_start, t_end):
            if u_res & self.fixed_res_at_slot[p]:
                blocked = True
            for v in self.movable_at_slot[p]:
                if v in opp_set or not (u_res & self.res[v]):
                    continue
                v_start = self.start_pos[v]
                v_end = v_start + self.dur[v]
                if v_start >= target_pos and v_end <= target_pos + width:
                    v_new = origin_pos + (v_start - target_pos)
                    if self.can_place(v, v_new, respect_preferred=respect_preferred):
                        opp_set.add(v)
                        queue.append((next_side, v))
                    else:
                        blocked = True
                else:
                    blocked = True
        return blocked

    def trace_chain(
        self,
        seed_i: int,
        pos1: int,
        pos2: int,
        width: int,
        *,
        respect_preferred: bool,
    ) -> tuple[set[int], set[int], bool] | None:
        n_times = len(self.static.time_ids)
        if pos1 + width > n_times or pos2 + width > n_times:
            return None
        if not (pos1 + width <= pos2 or pos2 + width <= pos1):
            return None
        seed_new = pos2 + (self.start_pos[seed_i] - pos1)
        if not self.can_place(seed_i, seed_new, respect_preferred=respect_preferred):
            return None

        side1: set[int] = {seed_i}
        side2: set[int] = set()
        queue: deque[tuple[int, int]] = deque([(1, seed_i)])
        blocked = False

        while queue:
            side, u = queue.popleft()
            same_set = side1 if side == 1 else side2
            if self._expand_linked(
                side,
                u,
                pos1,
                pos2,
                same_set,
                queue,
                respect_preferred=respect_preferred,
            ):
                blocked = True
            if side == 1:
                if self._expand_opposite(
                    2,
                    u,
                    pos1,
                    pos2,
                    width,
                    side2,
                    queue,
                    respect_preferred=respect_preferred,
                ):
                    blocked = True
            elif self._expand_opposite(
                1,
                u,
                pos2,
                pos1,
                width,
                side1,
                queue,
                respect_preferred=respect_preferred,
            ):
                blocked = True

        return side1, side2, blocked

    def apply_chain(
        self, side1: set[int], side2: set[int], pos1: int, pos2: int
    ) -> Solution:
        new_events = list(self.solution.events)
        tids = self.static.time_ids
        for u in side1:
            se = new_events[u]
            new_pos = pos2 + (self.start_pos[u] - pos1)
            new_events[u] = replace(se, time_ref=tids[new_pos])
        for v in side2:
            se = new_events[v]
            new_pos = pos1 + (self.start_pos[v] - pos2)
            new_events[v] = replace(se, time_ref=tids[new_pos])
        return replace(self.solution, events=new_events)


def _record_fixed_events(
    instance: Instance,
    solution: Solution,
    static: _KempeInstanceData,
    fixed_res_at_slot: list[set[str]],
) -> None:
    extra_res: dict[str, set[str]] = {}
    for se in solution.events:
        if se.time_ref is None and se.resources:
            extra_res.setdefault(se.event_ref, set()).update(
                sr.resource_ref for sr in se.resources
            )
    n_times = len(static.time_ids)
    for ev in instance.events:
        if ev.time_ref is None:
            continue
        start = static.time_positions[ev.time_ref]
        end = min(n_times, start + ev.duration)
        r_ids = {er.resource_ref for er in ev.resources if er.resource_ref is not None}
        r_ids |= extra_res.get(ev.id, set())
        for p in range(start, end):
            fixed_res_at_slot[p] |= r_ids


def _detect_kempe_violations(
    static: _KempeInstanceData,
    solution: Solution,
    movable: list[int],
    start_pos: dict[int, int],
    dur: dict[int, int],
    res: dict[int, frozenset[str]],
    movable_at_slot: list[list[int]],
    fixed_res_at_slot: list[set[str]],
) -> tuple[dict[int, set[int]], list[int]]:
    n_times = len(static.time_ids)
    partners: dict[int, set[int]] = {i: set() for i in movable}
    violating: list[int] = []
    for i in movable:
        se = solution.events[i]
        d = dur[i]
        end = min(n_times, start_pos[i] + d)
        watched_i = res[i] & static.watched_resources
        has_fixed_or_pref_defect = False
        pref = static.preferred_starts.get((se.event_ref, d))
        if pref is not None and se.time_ref not in pref:
            has_fixed_or_pref_defect = True
        for p in range(start_pos[i], end):
            if res[i] & fixed_res_at_slot[p]:
                has_fixed_or_pref_defect = True
            if watched_i:
                for j in movable_at_slot[p]:
                    if j != i and (watched_i & res[j]):
                        partners[i].add(j)
        if has_fixed_or_pref_defect or partners[i]:
            violating.append(i)
    return partners, violating


def _build_kempe_board(instance: Instance, solution: Solution) -> _KempeBoard:
    static = _kempe_instance_data(_register_instance(instance))
    n_times = len(static.time_ids)
    fixed_res_at_slot = [set(s) for s in static.unavailable_by_slot]
    _record_fixed_events(instance, solution, static, fixed_res_at_slot)

    movable: list[int] = []
    start_pos: dict[int, int] = {}
    dur: dict[int, int] = {}
    res: dict[int, frozenset[str]] = {}
    movable_at_slot: list[list[int]] = [[] for _ in range(n_times)]

    for i, se in enumerate(solution.events):
        if se.time_ref is None or se.duration is None or se.duration <= 0:
            continue
        movable.append(i)
        s = static.time_positions[se.time_ref]
        start_pos[i] = s
        dur[i] = se.duration
        res[i] = _kempe_resource_ids(static.events_by_id[se.event_ref], se)
        for p in range(s, min(n_times, s + se.duration)):
            movable_at_slot[p].append(i)

    partners, violating = _detect_kempe_violations(
        static,
        solution,
        movable,
        start_pos,
        dur,
        res,
        movable_at_slot,
        fixed_res_at_slot,
    )
    return _KempeBoard(
        static=static,
        solution=solution,
        movable=movable,
        start_pos=start_pos,
        dur=dur,
        res=res,
        movable_at_slot=movable_at_slot,
        fixed_res_at_slot=fixed_res_at_slot,
        clash_partners=partners,
        violating_seeds=violating,
    )


def _trace_with_width_fallback(
    board: _KempeBoard,
    seed_i: int,
    pos1: int,
    pos2: int,
    *,
    respect_preferred: bool,
) -> tuple[set[int], set[int], bool] | None:
    d0 = board.dur[seed_i]
    traced = board.trace_chain(
        seed_i, pos1, pos2, d0, respect_preferred=respect_preferred
    )
    if traced is not None and traced[2] and d0 == 1:
        wider = board.trace_chain(
            seed_i, pos1, pos2, 2, respect_preferred=respect_preferred
        )
        if wider is not None and not wider[2]:
            return wider
    return traced


def _candidate_targets(board: _KempeBoard, seed_i: int) -> list[int]:
    d = board.dur[seed_i]
    pos1 = board.start_pos[seed_i]
    valid_tids = board.static.valid_starts.get(d, frozenset())
    positions = board.static.time_positions
    return [
        positions[tid]
        for tid in board.static.time_ids
        if tid in valid_tids
        and (positions[tid] + d <= pos1 or pos1 + d <= positions[tid])
    ]


def _pick_defect_kempe_chain(board: _KempeBoard, rng: random.Random) -> Solution | None:
    seeds = list(board.violating_seeds)
    rng.shuffle(seeds)
    neutral: tuple[set[int], set[int], int, int] | None = None

    for seed_i in seeds[:_MAX_KEMPE_SEEDS]:
        pos1 = board.start_pos[seed_i]
        targets = _candidate_targets(board, seed_i)
        rng.shuffle(targets)
        partners = board.clash_partners[seed_i]
        for pos2 in targets:
            traced = _trace_with_width_fallback(
                board, seed_i, pos1, pos2, respect_preferred=True
            )
            if traced is None:
                continue
            side1, side2, blocked = traced
            if blocked or len(side1) + len(side2) < 2:
                continue
            if not partners or not (partners <= side1):
                return board.apply_chain(side1, side2, pos1, pos2)
            if neutral is None:
                neutral = (side1, side2, pos1, pos2)

    if neutral is not None:
        return board.apply_chain(*neutral)
    return None


def _scan_any_kempe_chain(
    board: _KempeBoard, candidates: list[int], rng: random.Random
) -> Solution:
    shuffled = list(candidates)
    rng.shuffle(shuffled)
    for seed_i in shuffled[:_MAX_KEMPE_ATTEMPTS]:
        pos1 = board.start_pos[seed_i]
        for pos2 in _candidate_targets(board, seed_i):
            raw = board.trace_chain(
                seed_i, pos1, pos2, board.dur[seed_i], respect_preferred=False
            )
            if raw is not None and len(raw[0]) + len(raw[1]) >= 2:
                return board.apply_chain(raw[0], raw[1], pos1, pos2)
    raise ValueError("no two events at the chosen times share a resource to chain")


def _pick_general_kempe_chain(board: _KempeBoard, rng: random.Random) -> Solution:
    candidates = [i for i in board.movable if board.res[i]]
    if len(candidates) < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")

    fallback: tuple[set[int], set[int], int, int] | None = None
    for _ in range(_MAX_KEMPE_ATTEMPTS):
        seed_i = rng.choice(candidates)
        pos1 = board.start_pos[seed_i]
        targets = _candidate_targets(board, seed_i)
        if not targets:
            continue
        pos2 = rng.choice(targets)
        traced = _trace_with_width_fallback(
            board, seed_i, pos1, pos2, respect_preferred=True
        )
        if (
            traced is not None
            and not traced[2]
            and len(traced[0]) + len(traced[1]) >= 2
        ):
            return board.apply_chain(traced[0], traced[1], pos1, pos2)
        if fallback is None:
            raw = board.trace_chain(
                seed_i, pos1, pos2, board.dur[seed_i], respect_preferred=False
            )
            if raw is not None and len(raw[0]) + len(raw[1]) >= 2:
                fallback = (raw[0], raw[1], pos1, pos2)

    if fallback is not None:
        return board.apply_chain(*fallback)
    return _scan_any_kempe_chain(board, candidates, rng)


def kempe_chain_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Bipartite window Kempe chain interchange (Burke et al. 1994; Kingston KHE).

    Builds the bipartite conflict chain between two disjoint time windows
    W1 = [pos1, pos1 + d) and W2 = [pos2, pos2 + d): edges only connect
    conflicting events on opposite sides (W1 <-> W2) across their full
    multi-period spans, so two events clashing inside W1 are never merged into
    the same side by a direct intra-slot edge. Events coupled at the same
    slot by a LinkEventsConstraint move together on the same side.

    When hard resource clashes, unavailable-time violations, or PreferTimes
    violations exist, seeds the chain on a violating event (with probability
    0.75) and prefers an unblocked target window that strictly separates the
    clashing pair without violating fixed events or unavailable slots.
    Otherwise samples an unblocked bipartite chain to reorganise the schedule
    while preserving feasibility."""
    if len(instance.times) < 2:
        raise ValueError("instance has fewer than 2 times to build a Kempe chain")
    board = _build_kempe_board(instance, solution)
    if len(board.movable) < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")

    if board.violating_seeds and rng.random() < _DEFECT_KEMPE_PROBABILITY:
        repaired = _pick_defect_kempe_chain(board, rng)
        if repaired is not None:
            return repaired

    return _pick_general_kempe_chain(board, rng)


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

    event_by_id = {e.id: e for e in instance.events}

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

    new_pieces: list[SolutionEvent] = []
    for dur in new_durations:
        cands = valid_start_time_ids(instance, dur)
        time_ref = rng.choice(cands) if cands else rng.choice(instance.times).id
        new_pieces.append(
            SolutionEvent(event_ref=event_ref, time_ref=time_ref, duration=dur)
        )

    kept = [se for se in solution.events if se.event_ref != event_ref]
    return replace(solution, events=kept + new_pieces)


def fix_distribute_split_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Soft-phase structural move targeting DistributeSplitEventsConstraint.

    Finds an event that needs more pieces of `target_dur` (count < min) and
    merges two of its consecutive dur=1 pieces into one dur=2 piece.  Because
    the resources were already scheduled at both slots, the merge introduces
    zero new resource conflicts -- infeasibility is preserved exactly.

    Strategy: for each violating event collect all adjacent pairs of dur=1
    pieces whose first slot is a valid start for duration 2 (same day, no
    overflow).  Pick one pair at random and replace it with a single dur=2
    piece at the first slot.  Returns `solution` unchanged when no mergeable
    pair exists (neutral move; SA rejects, UCB learns).

    Raises ValueError if the instance has no soft DistributeSplitEventsConstraint
    or if there are currently no violations."""
    dist_cs = [
        c
        for c in instance.constraints
        if c.type == "DistributeSplitEventsConstraint" and not c.required
    ]
    if not dist_cs:
        raise ValueError("no soft DistributeSplitEventsConstraint in instance")

    groups: dict[str, list[SolutionEvent]] = {}
    for se in solution.events:
        groups.setdefault(se.event_ref, []).append(se)

    # valid starts for dur=2 — encodes both day-boundary and overflow check.
    valid_dur2 = set(valid_start_time_ids(instance, 2))
    # position lookup: time_id -> index in instance.times
    ordered = _time_ids_ordered(instance)
    pos: dict[str, int] = {t: i for i, t in enumerate(ordered)}

    # Collect mergeable pairs: (event_id, piece_a, piece_b) where
    #   piece_a.duration == piece_b.duration == 1,
    #   piece_b starts exactly one slot after piece_a,
    #   piece_a's time is a valid start for dur=2.
    MergeCandidate = tuple[str, SolutionEvent, SolutionEvent]
    merge_pool: list[MergeCandidate] = []

    for c in dist_cs:
        target_dur = int(c.params["Duration"])
        if target_dur != 2:
            # Only handle the dur=2 merge case; other targets left for future work.
            continue
        min_count = int(c.params.get("Minimum", 0))
        points = _event_point_counts(instance, c.applies_to)
        for event in instance.events:
            if points.get(event.id, 0) == 0:
                continue
            pieces = groups.get(event.id, [])
            count = sum(1 for p in pieces if p.duration == target_dur)
            if count >= min_count:
                continue
            # Event needs more dur=2 pieces; look for mergeable consecutive pairs.
            dur1 = [p for p in pieces if p.duration == 1 and p.time_ref is not None]
            dur1_sorted = sorted(dur1, key=lambda p: pos.get(p.time_ref or "", 0))
            for i in range(len(dur1_sorted) - 1):
                pa, pb = dur1_sorted[i], dur1_sorted[i + 1]
                t_a = pa.time_ref
                t_b = pb.time_ref
                if t_a is None or t_b is None:
                    continue
                if t_a not in valid_dur2:
                    continue
                if pos.get(t_b, -1) != pos.get(t_a, -2) + 1:
                    continue
                merge_pool.append((event.id, pa, pb))

    if not merge_pool:
        # No mergeable pair found — return unchanged so the caller (SA) can skip.
        return solution

    event_ref, pa, pb = rng.choice(merge_pool)
    merged = SolutionEvent(event_ref=event_ref, time_ref=pa.time_ref, duration=2)
    new_events = [se for se in solution.events if se is not pa and se is not pb]
    new_events.append(merged)
    return replace(solution, events=new_events)


def fix_cluster_days_move(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    """Soft-phase swap targeting ClusterBusyTimesConstraint (MaxNofDays).

    Finds a teacher (resource) working on more days than allowed, picks their
    'extra' day (fewest events), and swaps one of its events E with an event F
    on a day the teacher already uses.  Swapping preserves feasibility when E
    and F share no resources -- we verify this with an occupancy check before
    committing, so the returned solution always has the same infeasibility as
    the input.

    Returns `solution` unchanged when no feasible swap partner exists.

    Raises ValueError if the instance has no soft ClusterBusyTimesConstraint."""
    cbc_cs = [
        c
        for c in instance.constraints
        if c.type == "ClusterBusyTimesConstraint" and not c.required
    ]
    if not cbc_cs:
        raise ValueError("no soft ClusterBusyTimesConstraint in instance")

    day_group_ids = frozenset(g.id for g in instance.time_groups if g.kind == "Day")
    time_to_day: dict[str, str | None] = {
        t.id: next((r for r in t.group_refs if r in day_group_ids), None)
        for t in instance.times
    }
    time_positions: dict[str, int] = {t.id: i for i, t in enumerate(instance.times)}
    n_times = len(instance.times)
    event_by_id = {e.id: e for e in instance.events}

    # resource_id -> day_ref -> {id(se): se}
    res_day_events: dict[str, dict[str, dict[int, SolutionEvent]]] = {}
    for se in solution.events:
        if se.time_ref is None:
            continue
        ev = event_by_id.get(se.event_ref)
        if ev is None:
            continue
        resources = [er.resource_ref for er in ev.resources if er.resource_ref]
        dur = se.duration or 1
        base = time_positions.get(se.time_ref, 0)
        for d in range(dur):
            idx = base + d
            if idx >= n_times:
                break
            day = time_to_day.get(instance.times[idx].id)
            if day is None:
                continue
            for r in resources:
                res_day_events.setdefault(r, {}).setdefault(day, {})[id(se)] = se

    violators: list[tuple[str, str, frozenset[str]]] = []
    for c in cbc_cs:
        target_groups = frozenset(
            ref["reference"] for ref in c.params.get("TimeGroups", [])
        )
        maximum = int(c.params.get("Maximum", 10**9))
        for resource_id in _resources_in_applies_to(instance, c.applies_to):
            active = frozenset(res_day_events.get(resource_id, {}).keys()) & target_groups
            if len(active) <= maximum:
                continue
            extra_day = min(
                active,
                key=lambda d: len(res_day_events[resource_id].get(d, {})),
            )
            violators.append((resource_id, extra_day, active))

    if not violators:
        return solution

    resource_id, extra_day, active_days = rng.choice(violators)
    events_on_extra = list(res_day_events[resource_id].get(extra_day, {}).values())
    if not events_on_extra:
        return solution

    # Pick event E to move off the extra day.
    se = rng.choice(events_on_extra)
    dur_e = se.duration or 1
    ev_e = event_by_id[se.event_ref]
    res_e = frozenset(er.resource_ref for er in ev_e.resources if er.resource_ref)
    base_e = time_positions.get(se.time_ref or "", 0)
    slots_e = frozenset(
        instance.times[base_e + d].id for d in range(dur_e) if base_e + d < n_times
    )

    # Build occupancy excluding E: resource -> set of occupied time_ids.
    occ: dict[str, set[str]] = {}
    for other in solution.events:
        if other is se or other.time_ref is None:
            continue
        other_ev = event_by_id.get(other.event_ref)
        if other_ev is None:
            continue
        base_o = time_positions.get(other.time_ref, 0)
        dur_o = other.duration or 1
        for r in (er.resource_ref for er in other_ev.resources if er.resource_ref):
            for d in range(dur_o):
                idx = base_o + d
                if idx < n_times:
                    occ.setdefault(r, set()).add(instance.times[idx].id)

    # Build resource unavailability: resource_id -> set of unavailable time_ids.
    # Required AvoidUnavailableTimesConstraint violations are hard, so the swap
    # must not place a resource at an unavailable time.
    resource_unavail: dict[str, set[str]] = {}
    for c in instance.constraints:
        if c.type != "AvoidUnavailableTimesConstraint" or not c.required:
            continue
        unavail_times = _unavailable_time_ids(instance, c)
        for r in _resources_in_applies_to(instance, c.applies_to):
            resource_unavail.setdefault(r, set()).update(unavail_times)

    # Find feasible swap partners F on days where teacher is already busy.
    # Restrict to same duration so valid-start guarantees carry over automatically.
    already_busy = active_days - {extra_day}
    candidates: list[SolutionEvent] = []
    for f_se in solution.events:
        if f_se is se or f_se.time_ref is None:
            continue
        if f_se.event_ref == se.event_ref:
            continue  # never swap two pieces of the same event — always neutral
        if time_to_day.get(f_se.time_ref) not in already_busy:
            continue
        dur_f = f_se.duration or 1
        if dur_f != dur_e:
            continue
        f_ev = event_by_id.get(f_se.event_ref)
        if f_ev is None:
            continue
        res_f = frozenset(er.resource_ref for er in f_ev.resources if er.resource_ref)
        base_f = time_positions.get(f_se.time_ref, 0)
        slots_f = frozenset(
            instance.times[base_f + d].id for d in range(dur_f) if base_f + d < n_times
        )
        # E moves to slots_f: resources of E (not shared with F) must be free and available.
        e_ok = not any(occ.get(r, set()) & slots_f for r in (res_e - res_f))
        e_avail = not any(resource_unavail.get(r, set()) & slots_f for r in res_e)
        # F moves to slots_e: resources of F must be free and available there.
        f_ok = not any(occ.get(r, set()) & slots_e for r in res_f)
        f_avail = not any(resource_unavail.get(r, set()) & slots_e for r in res_f)
        if e_ok and e_avail and f_ok and f_avail:
            candidates.append(f_se)

    if not candidates:
        return solution

    f_se = rng.choice(candidates)
    new_events = []
    for e in solution.events:
        if e is se:
            new_events.append(replace(e, time_ref=f_se.time_ref))
        elif e is f_se:
            new_events.append(replace(e, time_ref=se.time_ref))
        else:
            new_events.append(e)
    return replace(solution, events=new_events)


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
