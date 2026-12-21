import random
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache

import numpy as np
from numpy.typing import NDArray

from src.evaluator_ref import (
    _INSTANCE_REGISTRY,
    _event_group_members,
    _events_in_applies_to,
    _preferred_time_ids,
    _referenced_ids,
    _register_instance,
    _resources_in_applies_to,
    valid_start_time_ids,
)
from src.model import (
    Event,
    Instance,
    Solution,
    SolutionEvent,
    SolutionEventResource,
)
from src.numba_eval import (
    _kempe_build_board_njit,
    _kempe_seed_partners_njit,
    _kempe_trace_chain_njit,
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
    n_times: int
    n_words: int
    max_dur: int
    ev_id_to_idx: dict[str, int]
    res_id_to_idx: dict[str, int]
    ev_fixed_res_masks: NDArray[np.uint64]
    watched_res_mask: NDArray[np.uint64]
    base_fixed_res_masks: NDArray[np.uint64]
    valid_start_mask: NDArray[np.uint8]
    valid_start_positions: dict[int, tuple[int, ...]]
    pref_row_of_ev_dur: NDArray[np.int32]
    pref_table: NDArray[np.uint8]
    linked_offsets: NDArray[np.int32]
    linked_flat: NDArray[np.int32]
    fixed_events_span: tuple[tuple[int, int, tuple[int, ...]], ...]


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
def _kempe_instance_data(instance_key: int) -> _KempeInstanceData:  # noqa: C901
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

    preferred_starts = _build_preferred_starts(instance, valid_starts)
    unavailable_by_slot = _build_unavailable_by_slot(instance, time_positions, n_times)
    linked_events = _build_linked_events(instance)

    ev_id_to_idx = {e.id: idx for idx, e in enumerate(instance.events)}
    res_id_to_idx: dict[str, int] = {
        r.id: idx for idx, r in enumerate(instance.resources)
    }
    for e in instance.events:
        for er in e.resources:
            if er.resource_ref is not None and er.resource_ref not in res_id_to_idx:
                res_id_to_idx[er.resource_ref] = len(res_id_to_idx)
    for r_set in unavailable_by_slot:
        for r_id in r_set:
            if r_id not in res_id_to_idx:
                res_id_to_idx[r_id] = len(res_id_to_idx)
    for r_id in watched:
        if r_id not in res_id_to_idx:
            res_id_to_idx[r_id] = len(res_id_to_idx)

    n_words = max(1, (len(res_id_to_idx) + 63) // 64)
    n_events = len(instance.events)

    ev_fixed_res_masks = np.zeros((max(1, n_events), n_words), dtype=np.uint64)
    for idx, e in enumerate(instance.events):
        for er in e.resources:
            if er.resource_ref is not None:
                r_i = res_id_to_idx[er.resource_ref]
                ev_fixed_res_masks[idx, r_i >> 6] |= np.uint64(1) << np.uint64(r_i & 63)

    watched_res_mask = np.zeros(n_words, dtype=np.uint64)
    for r_id in watched:
        r_i = res_id_to_idx[r_id]
        watched_res_mask[r_i >> 6] |= np.uint64(1) << np.uint64(r_i & 63)

    base_fixed_res_masks = np.zeros((max(1, n_times), n_words), dtype=np.uint64)
    for p, r_set in enumerate(unavailable_by_slot):
        for r_id in r_set:
            r_i = res_id_to_idx[r_id]
            base_fixed_res_masks[p, r_i >> 6] |= np.uint64(1) << np.uint64(r_i & 63)

    fixed_events_span_list: list[tuple[int, int, tuple[int, ...]]] = []
    fixed_ev_map: dict[str, int] = {}
    for ev in instance.events:
        if ev.time_ref is None:
            continue
        start = time_positions[ev.time_ref]
        end = min(n_times, start + ev.duration)
        ev_idx = ev_id_to_idx[ev.id]
        base_fixed_res_masks[start:end] |= ev_fixed_res_masks[ev_idx]
        idx_span = len(fixed_events_span_list)
        fixed_events_span_list.append((start, end, (ev_idx,)))
        fixed_ev_map[ev.id] = idx_span

    max_dur = max(valid_starts.keys(), default=1)
    valid_start_mask = np.zeros((max_dur + 1, max(1, n_times)), dtype=np.uint8)
    valid_start_positions: dict[int, tuple[int, ...]] = {}
    for d, tids in valid_starts.items():
        pos_list = [p for p, tid in enumerate(time_ids) if tid in tids]
        valid_start_positions[d] = tuple(pos_list)
        for p in pos_list:
            valid_start_mask[d, p] = 1

    pref_row_of_ev_dur = np.full((max(1, n_events), max_dur + 1), -1, dtype=np.int32)
    pref_rows: list[NDArray[np.uint8]] = []
    for (ev_id, d), tids in preferred_starts.items():
        if ev_id not in ev_id_to_idx or d > max_dur:
            continue
        row = np.zeros(max(1, n_times), dtype=np.uint8)
        for tid in tids:
            tp = time_positions.get(tid)
            if tp is not None:
                row[tp] = 1
        pref_row_of_ev_dur[ev_id_to_idx[ev_id], d] = len(pref_rows)
        pref_rows.append(row)
    pref_table = (
        np.stack(pref_rows) if pref_rows else np.zeros((1, max(1, n_times)), dtype=np.uint8)
    )

    linked_offsets = np.zeros(max(1, n_events) + 1, dtype=np.int32)
    linked_flat_list: list[int] = []
    for idx, e in enumerate(instance.events):
        partners = linked_events.get(e.id)
        if partners:
            for p_id in partners:
                p_idx = ev_id_to_idx.get(p_id)
                if p_idx is not None:
                    linked_flat_list.append(p_idx)
        linked_offsets[idx + 1] = len(linked_flat_list)
    linked_flat = (
        np.array(linked_flat_list, dtype=np.int32)
        if linked_flat_list
        else np.empty(0, dtype=np.int32)
    )

    return _KempeInstanceData(
        time_ids=time_ids,
        time_positions=time_positions,
        events_by_id={e.id: e for e in instance.events},
        valid_starts=valid_starts,
        preferred_starts=preferred_starts,
        unavailable_by_slot=unavailable_by_slot,
        watched_resources=frozenset(watched),
        linked_events=linked_events,
        n_times=n_times,
        n_words=n_words,
        max_dur=max_dur,
        ev_id_to_idx=ev_id_to_idx,
        res_id_to_idx=res_id_to_idx,
        ev_fixed_res_masks=ev_fixed_res_masks,
        watched_res_mask=watched_res_mask,
        base_fixed_res_masks=base_fixed_res_masks,
        valid_start_mask=valid_start_mask,
        valid_start_positions=valid_start_positions,
        pref_row_of_ev_dur=pref_row_of_ev_dur,
        pref_table=pref_table,
        linked_offsets=linked_offsets,
        linked_flat=linked_flat,
        fixed_events_span=tuple(fixed_events_span_list),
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


class _KempeScratch:
    def __init__(self) -> None:
        self.cap_se: int = 0
        self.cap_times: int = 0
        self.cap_words: int = 0
        self.cap_slot_occ: int = 0
        self.se_ev_idx: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.se_start_pos: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.se_dur: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.se_has_res: NDArray[np.uint8] = np.empty(0, dtype=np.uint8)
        self.se_has_extra_res: NDArray[np.uint8] = np.empty(0, dtype=np.uint8)
        self.pref_row_of_se: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.se_res_masks: NDArray[np.uint64] = np.empty((0, 1), dtype=np.uint64)
        self.movable: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.violating: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.slot_counts: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.slot_offsets: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.slot_cursor: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.slot_flat: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.side_stamp: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.stamp_val: int = 0
        self.partner_stamp: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.partner_stamp_val: int = 0
        self.partners_buf: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.q_idx: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.q_side: NDArray[np.int8] = np.empty(0, dtype=np.int8)
        self.out_side1: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        self.out_side2: NDArray[np.int32] = np.empty(0, dtype=np.int32)
        # What the se_* rows describe: row i encodes exactly the object
        # encoded[i], for the instance of encoded_for. A move shares every
        # solution event it does not change, so on the next call an identity
        # check is enough to keep the row; holding the object also keeps its
        # id from being reused. None = the row has to be written again.
        self.encoded: list[SolutionEvent | None] = []
        self.encoded_for: _KempeInstanceData | None = None

    def encoded_rows(
        self, static: _KempeInstanceData, n_se: int
    ) -> list[SolutionEvent | None]:
        """`encoded`, emptied if it belongs to another instance and at least
        `n_se` long. Call after `ensure`, which drops it with the arrays."""
        if self.encoded_for is not static:
            self.encoded = []
            self.encoded_for = static
        if len(self.encoded) < n_se:
            self.encoded += [None] * (n_se - len(self.encoded))
        return self.encoded

    def ensure(self, n_se: int, n_times: int, n_words: int, total_occ: int) -> None:
        if n_se > self.cap_se or n_words > self.cap_words:
            cap_se = max(n_se, self.cap_se, 1)
            cap_w = max(n_words, self.cap_words, 1)
            self.se_ev_idx = np.empty(cap_se, dtype=np.int32)
            self.se_start_pos = np.empty(cap_se, dtype=np.int32)
            self.se_dur = np.empty(cap_se, dtype=np.int32)
            self.se_has_res = np.empty(cap_se, dtype=np.uint8)
            self.se_has_extra_res = np.empty(cap_se, dtype=np.uint8)
            self.pref_row_of_se = np.empty(cap_se, dtype=np.int32)
            self.se_res_masks = np.empty((cap_se, cap_w), dtype=np.uint64)
            self.movable = np.empty(cap_se, dtype=np.int32)
            self.violating = np.empty(cap_se, dtype=np.int32)
            self.side_stamp = np.zeros(cap_se, dtype=np.int32)
            self.stamp_val = 0
            self.partner_stamp = np.zeros(cap_se, dtype=np.int32)
            self.partner_stamp_val = 0
            self.partners_buf = np.empty(cap_se, dtype=np.int32)
            self.q_idx = np.empty(cap_se, dtype=np.int32)
            self.q_side = np.empty(cap_se, dtype=np.int8)
            self.out_side1 = np.empty(cap_se, dtype=np.int32)
            self.out_side2 = np.empty(cap_se, dtype=np.int32)
            self.cap_se = cap_se
            self.cap_words = cap_w
            self.encoded = []
        if n_times > self.cap_times:
            cap_t = max(n_times, self.cap_times, 1)
            self.slot_counts = np.empty(cap_t, dtype=np.int32)
            self.slot_offsets = np.empty(cap_t + 1, dtype=np.int32)
            self.slot_cursor = np.empty(cap_t, dtype=np.int32)
            self.cap_times = cap_t
        if total_occ > self.cap_slot_occ:
            cap_occ = max(total_occ, self.cap_slot_occ, 1)
            self.slot_flat = np.empty(cap_occ, dtype=np.int32)
            self.cap_slot_occ = cap_occ


_KEMPE_TLS = threading.local()


def _get_kempe_scratch() -> _KempeScratch:
    scratch: _KempeScratch | None = getattr(_KEMPE_TLS, "scratch", None)
    if scratch is None:
        scratch = _KempeScratch()
        _KEMPE_TLS.scratch = scratch
    return scratch


def _next_stamp(scratch: _KempeScratch) -> int:
    scratch.stamp_val += 1
    if scratch.stamp_val >= 2_000_000_000:
        scratch.side_stamp.fill(0)
        scratch.stamp_val = 1
    return scratch.stamp_val


def _apply_kempe_arrays(
    solution: Solution,
    static: _KempeInstanceData,
    se_start_pos: NDArray[np.int32],
    side1: NDArray[np.int32] | list[int],
    n1: int,
    side2: NDArray[np.int32] | list[int],
    n2: int,
    pos1: int,
    pos2: int,
) -> Solution:
    new_events = list(solution.events)
    tids = static.time_ids
    for idx in range(n1):
        u = int(side1[idx])
        se = new_events[u]
        new_pos = pos2 + (int(se_start_pos[u]) - pos1)
        new_events[u] = replace(se, time_ref=tids[new_pos])
    for idx in range(n2):
        v = int(side2[idx])
        se = new_events[v]
        new_pos = pos1 + (int(se_start_pos[v]) - pos2)
        new_events[v] = replace(se, time_ref=tids[new_pos])
    return replace(solution, events=new_events)


def _trace_with_width_fallback_fast(
    seed_i: int,
    pos1: int,
    pos2: int,
    static: _KempeInstanceData,
    fixed_res_masks: NDArray[np.uint64],
    scratch: _KempeScratch,
    *,
    respect_preferred: bool,
) -> tuple[bool, int, int, bool, int]:
    """(ok, n1, n2, blocked, stamp) of the chain. Both callers discard a
    blocked chain, so tracing stops at the first obstacle: when `blocked` is
    true, the sides are incomplete."""
    d0 = int(scratch.se_dur[seed_i])
    st = _next_stamp(scratch)
    ok, n1, n2, blocked = _kempe_trace_chain_njit(
        seed_i,
        pos1,
        pos2,
        d0,
        respect_preferred,
        static.n_times,
        static.n_words,
        static.max_dur,
        scratch.se_ev_idx,
        scratch.se_start_pos,
        scratch.se_dur,
        scratch.se_has_res,
        scratch.se_res_masks,
        fixed_res_masks,
        scratch.slot_offsets,
        scratch.slot_flat,
        static.valid_start_mask,
        scratch.pref_row_of_se,
        static.pref_table,
        static.linked_offsets,
        static.linked_flat,
        scratch.side_stamp,
        st,
        scratch.q_idx,
        scratch.q_side,
        scratch.out_side1,
        scratch.out_side2,
        True,
    )
    if ok and blocked and d0 == 1:
        st2 = _next_stamp(scratch)
        ok2, w_n1, w_n2, w_blocked = _kempe_trace_chain_njit(
            seed_i,
            pos1,
            pos2,
            2,
            respect_preferred,
            static.n_times,
            static.n_words,
            static.max_dur,
            scratch.se_ev_idx,
            scratch.se_start_pos,
            scratch.se_dur,
            scratch.se_has_res,
            scratch.se_res_masks,
            fixed_res_masks,
            scratch.slot_offsets,
            scratch.slot_flat,
            static.valid_start_mask,
            scratch.pref_row_of_se,
            static.pref_table,
            static.linked_offsets,
            static.linked_flat,
            scratch.side_stamp,
            st2,
            scratch.q_idx,
            scratch.q_side,
            scratch.out_side1,
            scratch.out_side2,
            True,
        )
        if ok2 and not w_blocked:
            return True, w_n1, w_n2, False, st2
    return ok, n1, n2, blocked, st


def _candidate_targets_fast(
    static: _KempeInstanceData, pos1: int, d: int
) -> list[int]:
    return [
        p
        for p in static.valid_start_positions.get(d, ())
        if p + d <= pos1 or pos1 + d <= p
    ]


def _pick_defect_kempe_fast(
    solution: Solution,
    static: _KempeInstanceData,
    fixed_res_masks: NDArray[np.uint64],
    scratch: _KempeScratch,
    n_violating: int,
    rng: random.Random,
) -> Solution | None:
    seeds = scratch.violating[:n_violating].tolist()
    rng.shuffle(seeds)
    neutral: tuple[NDArray[np.int32], int, NDArray[np.int32], int, int, int] | None = (
        None
    )

    for seed_i in seeds[:_MAX_KEMPE_SEEDS]:
        pos1 = int(scratch.se_start_pos[seed_i])
        d0 = int(scratch.se_dur[seed_i])
        targets = _candidate_targets_fast(static, pos1, d0)
        rng.shuffle(targets)

        scratch.partner_stamp_val += 1
        if scratch.partner_stamp_val >= 2_000_000_000:
            scratch.partner_stamp.fill(0)
            scratch.partner_stamp_val = 1
        n_partners = _kempe_seed_partners_njit(
            seed_i,
            static.n_times,
            static.n_words,
            scratch.se_start_pos,
            scratch.se_dur,
            scratch.se_res_masks,
            static.watched_res_mask,
            scratch.slot_offsets,
            scratch.slot_flat,
            scratch.partner_stamp,
            scratch.partner_stamp_val,
            scratch.partners_buf,
        )

        for pos2 in targets:
            ok, n1, n2, blocked, used_st = _trace_with_width_fallback_fast(
                seed_i,
                pos1,
                pos2,
                static,
                fixed_res_masks,
                scratch,
                respect_preferred=True,
            )
            if not ok or blocked or n1 + n2 < 2:
                continue
            is_neutral = n_partners > 0
            if is_neutral:
                side_stamp = scratch.side_stamp
                partners_buf = scratch.partners_buf
                for pk in range(n_partners):
                    if side_stamp[partners_buf[pk]] != used_st:
                        is_neutral = False
                        break
            if not is_neutral:
                return _apply_kempe_arrays(
                    solution,
                    static,
                    scratch.se_start_pos,
                    scratch.out_side1,
                    n1,
                    scratch.out_side2,
                    n2,
                    pos1,
                    pos2,
                )
            if neutral is None:
                neutral = (
                    scratch.out_side1[:n1].copy(),
                    n1,
                    scratch.out_side2[:n2].copy(),
                    n2,
                    pos1,
                    pos2,
                )

    if neutral is not None:
        s1, n1, s2, n2, p1, p2 = neutral
        return _apply_kempe_arrays(
            solution, static, scratch.se_start_pos, s1, n1, s2, n2, p1, p2
        )
    return None


def _pick_general_kempe_fast(
    solution: Solution,
    static: _KempeInstanceData,
    fixed_res_masks: NDArray[np.uint64],
    scratch: _KempeScratch,
    n_movable: int,
    rng: random.Random,
) -> Solution:
    se_has_res = scratch.se_has_res
    movable = scratch.movable
    candidates = [
        int(movable[m]) for m in range(n_movable) if se_has_res[movable[m]] != 0
    ]
    if len(candidates) < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")

    fallback: tuple[NDArray[np.int32], int, NDArray[np.int32], int, int, int] | None = (
        None
    )
    for _ in range(_MAX_KEMPE_ATTEMPTS):
        seed_i = rng.choice(candidates)
        pos1 = int(scratch.se_start_pos[seed_i])
        d0 = int(scratch.se_dur[seed_i])
        targets = _candidate_targets_fast(static, pos1, d0)
        if not targets:
            continue
        pos2 = rng.choice(targets)
        ok, n1, n2, blocked, _ = _trace_with_width_fallback_fast(
            seed_i,
            pos1,
            pos2,
            static,
            fixed_res_masks,
            scratch,
            respect_preferred=True,
        )
        if ok and not blocked and n1 + n2 >= 2:
            return _apply_kempe_arrays(
                solution,
                static,
                scratch.se_start_pos,
                scratch.out_side1,
                n1,
                scratch.out_side2,
                n2,
                pos1,
                pos2,
            )
        if fallback is None:
            st = _next_stamp(scratch)
            ok_r, r_n1, r_n2, _ = _kempe_trace_chain_njit(
                seed_i,
                pos1,
                pos2,
                d0,
                False,
                static.n_times,
                static.n_words,
                static.max_dur,
                scratch.se_ev_idx,
                scratch.se_start_pos,
                scratch.se_dur,
                scratch.se_has_res,
                scratch.se_res_masks,
                fixed_res_masks,
                scratch.slot_offsets,
                scratch.slot_flat,
                static.valid_start_mask,
                scratch.pref_row_of_se,
                static.pref_table,
                static.linked_offsets,
                static.linked_flat,
                scratch.side_stamp,
                st,
                scratch.q_idx,
                scratch.q_side,
                scratch.out_side1,
                scratch.out_side2,
                False,
            )
            if ok_r and r_n1 + r_n2 >= 2:
                fallback = (
                    scratch.out_side1[:r_n1].copy(),
                    r_n1,
                    scratch.out_side2[:r_n2].copy(),
                    r_n2,
                    pos1,
                    pos2,
                )

    if fallback is not None:
        s1, n1, s2, n2, p1, p2 = fallback
        return _apply_kempe_arrays(
            solution, static, scratch.se_start_pos, s1, n1, s2, n2, p1, p2
        )

    shuffled = list(candidates)
    rng.shuffle(shuffled)
    for seed_i in shuffled[:_MAX_KEMPE_ATTEMPTS]:
        pos1 = int(scratch.se_start_pos[seed_i])
        d0 = int(scratch.se_dur[seed_i])
        for pos2 in _candidate_targets_fast(static, pos1, d0):
            st = _next_stamp(scratch)
            ok_s, s_n1, s_n2, _ = _kempe_trace_chain_njit(
                seed_i,
                pos1,
                pos2,
                d0,
                False,
                static.n_times,
                static.n_words,
                static.max_dur,
                scratch.se_ev_idx,
                scratch.se_start_pos,
                scratch.se_dur,
                scratch.se_has_res,
                scratch.se_res_masks,
                fixed_res_masks,
                scratch.slot_offsets,
                scratch.slot_flat,
                static.valid_start_mask,
                scratch.pref_row_of_se,
                static.pref_table,
                static.linked_offsets,
                static.linked_flat,
                scratch.side_stamp,
                st,
                scratch.q_idx,
                scratch.q_side,
                scratch.out_side1,
                scratch.out_side2,
                False,
            )
            if ok_s and s_n1 + s_n2 >= 2:
                return _apply_kempe_arrays(
                    solution,
                    static,
                    scratch.se_start_pos,
                    scratch.out_side1,
                    s_n1,
                    scratch.out_side2,
                    s_n2,
                    pos1,
                    pos2,
                )
    raise ValueError("no two events at the chosen times share a resource to chain")


def _kempe_chain_fast(
    instance: Instance,
    solution: Solution,
    static: _KempeInstanceData,
    rng: random.Random,
) -> Solution | None:
    """Numba-accelerated bipartite window Kempe chain. Returns None only if
    the solution references a resource ID absent from `static.res_id_to_idx`."""
    n_se = len(solution.events)
    if n_se < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")

    t_pos = static.time_positions
    ev_map = static.ev_id_to_idx
    res_map = static.res_id_to_idx
    max_dur = static.max_dur
    n_words = static.n_words

    scratch = _get_kempe_scratch()
    scratch.ensure(n_se, static.n_times, n_words, max(1, n_se * max_dur))

    se_ev_idx = scratch.se_ev_idx
    se_start_pos = scratch.se_start_pos
    se_dur = scratch.se_dur
    se_has_extra = scratch.se_has_extra_res
    se_res_masks = scratch.se_res_masks
    fixed_res_masks: NDArray[np.uint64] | None = None
    encoded = scratch.encoded_rows(static, n_se)

    for i, se in enumerate(solution.events):
        if encoded[i] is se:
            continue
        # Marked as written only at the end: an event at a preassigned time
        # adds to fixed_res_masks, so it has to be read on every call.
        encoded[i] = None
        ev_i = ev_map[se.event_ref]
        se_ev_idx[i] = ev_i
        t_ref = se.time_ref
        d = se.duration
        if t_ref is None or d is None or d <= 0:
            se_start_pos[i] = -1
            se_dur[i] = 0
            se_has_extra[i] = 0
            if t_ref is None and se.resources:
                ev_def = static.events_by_id[se.event_ref]
                if ev_def.time_ref is not None:
                    if fixed_res_masks is None:
                        fixed_res_masks = static.base_fixed_res_masks.copy()
                    f_start = t_pos[ev_def.time_ref]
                    f_end = min(static.n_times, f_start + ev_def.duration)
                    for sr in se.resources:
                        r_i = res_map.get(sr.resource_ref)
                        if r_i is None:
                            return None
                        fixed_res_masks[f_start:f_end, r_i >> 6] |= np.uint64(
                            1
                        ) << np.uint64(r_i & 63)
            continue

        se_start_pos[i] = t_pos[t_ref]
        se_dur[i] = d
        if se.resources:
            se_has_extra[i] = 1
            se_res_masks[i, :n_words] = 0
            for sr in se.resources:
                r_i = res_map.get(sr.resource_ref)
                if r_i is None:
                    return None
                se_res_masks[i, r_i >> 6] |= np.uint64(1) << np.uint64(r_i & 63)
        else:
            se_has_extra[i] = 0
        encoded[i] = se

    if fixed_res_masks is None:
        fixed_res_masks = static.base_fixed_res_masks

    n_movable, n_violating = _kempe_build_board_njit(
        n_se,
        static.n_times,
        n_words,
        max_dur,
        se_ev_idx,
        se_start_pos,
        se_dur,
        se_has_extra,
        static.ev_fixed_res_masks,
        se_res_masks,
        fixed_res_masks,
        static.watched_res_mask,
        static.pref_row_of_ev_dur,
        scratch.pref_row_of_se,
        static.pref_table,
        scratch.movable,
        scratch.slot_counts,
        scratch.slot_offsets,
        scratch.slot_cursor,
        scratch.slot_flat,
        scratch.violating,
        scratch.se_has_res,
    )
    if n_movable < 2:
        raise ValueError("fewer than 2 events at the chosen times are eligible to swap")

    if n_violating > 0 and rng.random() < _DEFECT_KEMPE_PROBABILITY:
        repaired = _pick_defect_kempe_fast(
            solution, static, fixed_res_masks, scratch, n_violating, rng
        )
        if repaired is not None:
            return repaired

    return _pick_general_kempe_fast(
        solution, static, fixed_res_masks, scratch, n_movable, rng
    )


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
    static = _kempe_instance_data(_register_instance(instance))
    fast_result = _kempe_chain_fast(instance, solution, static, rng)
    if fast_result is not None:
        return fast_result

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
    # Every new piece keeps the event's assigned resources (NL-KP-*: its
    # room). Without them the slot stays empty for good: no other move fills
    # a missing resource, only replaces one.
    resources = groups[event_ref][0].resources
    new_pieces: list[SolutionEvent] = []
    for dur in new_durations:
        cands = valid_start_time_ids(instance, dur)
        time_ref = rng.choice(cands) if cands else rng.choice(all_times)
        new_pieces.append(
            SolutionEvent(
                event_ref=event_ref,
                time_ref=time_ref,
                duration=dur,
                resources=[replace(r) for r in resources],
            )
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
