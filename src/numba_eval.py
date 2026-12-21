"""Numba JIT-accelerated incremental evaluator and batch time-probing engine.

Drop-in compatible counterpart to `src.incremental.IncrementalEvaluator` that
compiles static `Instance` data into compact `int32`/`float64` NumPy arrays once
per instance and runs occupancy updates, delta rescoring, rollback, clash
detection, and batch candidate probing in `@njit(cache=True)` machine code.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from functools import cache

import numba
import numpy as np
from numpy.typing import NDArray

from src.cost import Cost
from src.evaluation_index import (
    ConstraintPoints,
    PointId,
    EVENT,
    EVENT_GROUP,
    RESOURCE,
    InstanceIndex,
    instance_index,
)
from src.evaluator_ref import (
    Occurrence,
    _event_group_members,
    _event_resource_workload,
    _events_in_applies_to,
    _resources_in_applies_to,
    resolve_occurrence,
    resolve_occurrences,
)
from src.incremental import StructuralChangeError, record_probes
from src.model import Event, Instance, Solution

_UNBOUNDED = 10**9
_INFEASIBILITY_WEIGHT = 1_000_000

# Constraint type integer codes
_CT_ASSIGN_TIME = 0
_CT_AVOID_CLASHES = 1
_CT_ASSIGN_RESOURCE = 2
_CT_PREFER_RESOURCES = 3
_CT_CLUSTER_BUSY_TIMES = 4
_CT_AVOID_UNAVAILABLE_TIMES = 5
_CT_LIMIT_IDLE_TIMES = 6
_CT_LIMIT_BUSY_TIMES = 7
_CT_LIMIT_WORKLOAD = 8
_CT_SPLIT_EVENTS = 9
_CT_DISTRIBUTE_SPLIT_EVENTS = 10
_CT_PREFER_TIMES = 11
_CT_SPREAD_EVENTS = 12
_CT_AVOID_SPLIT_ASSIGNMENTS = 13
_CT_LINK_EVENTS = 14
_CT_ORDER_EVENTS = 15

_CT_MAP: dict[str, int] = {
    "AssignTimeConstraint": _CT_ASSIGN_TIME,
    "AvoidClashesConstraint": _CT_AVOID_CLASHES,
    "AssignResourceConstraint": _CT_ASSIGN_RESOURCE,
    "PreferResourcesConstraint": _CT_PREFER_RESOURCES,
    "ClusterBusyTimesConstraint": _CT_CLUSTER_BUSY_TIMES,
    "AvoidUnavailableTimesConstraint": _CT_AVOID_UNAVAILABLE_TIMES,
    "LimitIdleTimesConstraint": _CT_LIMIT_IDLE_TIMES,
    "LimitBusyTimesConstraint": _CT_LIMIT_BUSY_TIMES,
    "LimitWorkloadConstraint": _CT_LIMIT_WORKLOAD,
    "SplitEventsConstraint": _CT_SPLIT_EVENTS,
    "DistributeSplitEventsConstraint": _CT_DISTRIBUTE_SPLIT_EVENTS,
    "PreferTimesConstraint": _CT_PREFER_TIMES,
    "SpreadEventsConstraint": _CT_SPREAD_EVENTS,
    "AvoidSplitAssignmentsConstraint": _CT_AVOID_SPLIT_ASSIGNMENTS,
    "LinkEventsConstraint": _CT_LINK_EVENTS,
    "OrderEventsConstraint": _CT_ORDER_EVENTS,
}

# Cost function codes
_CF_LINEAR = 0
_CF_QUADRATIC = 1
_CF_STEP = 2

# Packed 2D array column/row indices (compile-time constants for Numba)
_PT_CONSTRAINT = 0
_PT_TYPE = 1
_PT_REQUIRED = 2
_PT_COST_FN = 3
_PT_TARGET = 4
_PT_COLS = 5

_C_MIN = 0
_C_MAX = 1
_C_ROLE = 2
_C_DUR = 3
_C_MIN_DUR = 4
_C_MAX_DUR = 5
_C_MIN_AMT = 6
_C_MAX_AMT = 7
_C_TIME_MASK_IDX = 8
_C_RES_MASK_IDX = 9
_C_TG_START = 10
_C_TG_END = 11
_C_SPREAD_START = 12
_C_SPREAD_END = 13
_C_COLS = 14

_SPREAD_TG = 0
_SPREAD_MIN = 1
_SPREAD_MAX = 2

_PAIR_FIRST = 0
_PAIR_SECOND = 1
_PAIR_MIN_SEP = 2
_PAIR_MAX_SEP = 3

_OCC_EVENT = 0
_OCC_TIME = 1
_OCC_DUR = 2

_OR_ID = 0
_OR_ROLE = 1

_ST_TIME_GRP = 0
_ST_TIME_EV = 1
_ST_TIME_EV_CNT = 2
_ST_USED_TIMES = 3
_ST_CTR = 4
# The _ST_CTR row holds stamp counters that only ever grow (several per
# iteration on GR-PA-08 / NL-KP-05: ~20-35), and the stamp arrays store their
# values. They are int64: as int32 they would wrap after ~65 million
# iterations, and a wrapped stamp can match an old one and silently skip work.


def _cost_fn_code(name: str) -> int:
    fn = name.strip().lower()
    if fn == "linear":
        return _CF_LINEAR
    if fn == "quadratic":
        return _CF_QUADRATIC
    if fn == "step":
        return _CF_STEP
    raise ValueError(f"unknown XHSTT cost function: {name!r}")


@dataclass(frozen=True)
class CompiledInstance:
    """Flat NumPy representation of static `Instance` data for Numba kernels."""

    index: InstanceIndex
    n_times: int
    n_resources: int
    n_events: int
    n_points: int
    n_constraints: int

    time_id_to_idx: dict[str, int]
    res_id_to_idx: dict[str, int]
    ev_id_to_idx: dict[str, int]
    role_to_idx: dict[str, int]
    events_by_id: dict[str, Event]
    valid_start_indices_by_dur: dict[int, NDArray[np.int32]]
    valid_start_ids_by_dur: dict[int, tuple[str, ...]]

    ev_duration: NDArray[np.int32]
    watched_res_mask: NDArray[np.uint8]
    has_limit_workload: bool
    wl_res_to_slot: NDArray[np.int32]
    n_wl_resources: int
    probe_tg_buf_size: int

    # Shared flat CSR pool (tg_times_flat + eg_members_flat + c_tg_flat)
    static_csr_flat: NDArray[np.int32]
    tg_times_offsets: NDArray[np.int32]
    eg_members_offsets: NDArray[np.int32]

    # Packed points of application (P, 5) + weights (P,)
    pt_i32: NDArray[np.int32]
    pt_weight_mult: NDArray[np.int64]

    # Packed constraints (C, 14), spread entries (S_p, 3), masks, pairs (N_p, 4)
    c_i32: NDArray[np.int32]
    c_spread_i32: NDArray[np.int32]
    time_masks: NDArray[np.uint8]  # (n_tg + M_t, T)
    c_res_masks: NDArray[np.uint8]  # (M_r, R)
    pair_i32: NDArray[np.int32]

    # Reverse trigger maps
    ev_points_offsets: NDArray[np.int32]
    ev_points_flat: NDArray[np.int32]
    res_points_offsets: NDArray[np.int32]
    res_points_flat: NDArray[np.int32]

    # Static AppliesTo sets per constraint (for movable_violating_indices)
    c_applies_ev_offsets: NDArray[np.int32]
    c_applies_ev_flat: NDArray[np.int32]
    c_applies_res_offsets: NDArray[np.int32]
    c_applies_res_flat: NDArray[np.int32]


def _build_csr(
    lists: Sequence[Sequence[int]], base_offset: int = 0
) -> tuple[NDArray[np.int32], NDArray[np.int32]]:
    offsets = np.full(len(lists) + 1, base_offset, dtype=np.int32)
    total = 0
    for i, lst in enumerate(lists):
        total += len(lst)
        offsets[i + 1] = base_offset + total
    flat = np.empty(total, dtype=np.int32)
    pos = 0
    for lst in lists:
        n = len(lst)
        if n:
            flat[pos : pos + n] = lst
            pos += n
    return offsets, flat


@cache
def _compile_instance_cached(instance_key: int) -> CompiledInstance:  # noqa: C901
    from src.evaluator_ref import _INSTANCE_REGISTRY, valid_start_time_ids

    instance = _INSTANCE_REGISTRY[instance_key]
    idx = instance_index(instance)

    n_times = len(idx.time_ids)
    n_resources = len(instance.resources)
    n_events = len(instance.events)
    n_constraints = len(idx.constraint_points)

    time_id_to_idx = dict(idx.time_positions)
    res_id_to_idx = {r.id: i for i, r in enumerate(instance.resources)}
    ev_id_to_idx = {e.id: i for i, e in enumerate(instance.events)}
    ev_duration = np.array([e.duration for e in instance.events], dtype=np.int32)

    role_to_idx: dict[str, int] = {}

    def intern_role(role: str | None) -> int:
        if role is None:
            return -1
        r_idx = role_to_idx.get(role)
        if r_idx is None:
            r_idx = len(role_to_idx)
            role_to_idx[role] = r_idx
        return r_idx

    for e in instance.events:
        for er in e.resources:
            intern_role(er.role)

    tg_to_idx: dict[str, int] = {}

    def intern_tg(tg: str) -> int:
        g_idx = tg_to_idx.get(tg)
        if g_idx is None:
            g_idx = len(tg_to_idx)
            tg_to_idx[tg] = g_idx
        return g_idx

    for t in instance.times:
        for g in t.group_refs:
            intern_tg(g)
    for cp in idx.constraint_points:
        for g in cp.referenced_time_groups:
            intern_tg(g)
        for entry in cp.constraint.params.get("TimeGroups", []):
            ref = entry.get("reference")
            if isinstance(ref, str):
                intern_tg(ref)

    n_tg = len(tg_to_idx)
    tg_lists: list[list[int]] = [[] for _ in range(n_tg)]
    tg_mask_rows = np.zeros((n_tg, max(1, n_times)), dtype=np.uint8)
    for t_i, t in enumerate(instance.times):
        for g in t.group_refs:
            g_i = tg_to_idx[g]
            tg_lists[g_i].append(t_i)
            tg_mask_rows[g_i, t_i] = 1
    tg_times_offsets, tg_times_flat = _build_csr(tg_lists, base_offset=0)

    eg_to_idx: dict[str, int] = {}
    eg_lists: list[list[int]] = []
    for cp in idx.constraint_points:
        if cp.kind == EVENT_GROUP:
            for pt in cp.points:
                eg_name = str(pt)
                if eg_name not in eg_to_idx:
                    eg_to_idx[eg_name] = len(eg_to_idx)
                    members = [
                        ev_id_to_idx[eid]
                        for eid in sorted(_event_group_members(instance, eg_name))
                        if eid in ev_id_to_idx
                    ]
                    eg_lists.append(members)
    eg_base = int(tg_times_flat.shape[0])
    eg_members_offsets, eg_members_flat = _build_csr(eg_lists, base_offset=eg_base)

    watched_res_mask = np.zeros(max(1, n_resources), dtype=np.uint8)
    wl_res_used = np.zeros(max(1, n_resources), dtype=np.uint8)
    for cp in idx.constraint_points:
        c = cp.constraint
        if c.required and c.type == "AvoidClashesConstraint":
            for pt in cp.points:
                r_i = res_id_to_idx.get(str(pt))
                if r_i is not None:
                    watched_res_mask[r_i] = 1
        elif c.type == "LimitWorkloadConstraint":
            for pt in cp.points:
                r_i = res_id_to_idx.get(str(pt))
                if r_i is not None:
                    wl_res_used[r_i] = 1

    wl_res_to_slot = np.full(max(1, n_resources), -1, dtype=np.int32)
    n_wl_resources = 0
    for r_i in range(n_resources):
        if wl_res_used[r_i]:
            wl_res_to_slot[r_i] = n_wl_resources
            n_wl_resources += 1
    has_limit_workload = n_wl_resources > 0

    c_i32 = np.zeros((max(1, n_constraints), _C_COLS), dtype=np.int32)
    c_i32[:, _C_MAX] = _UNBOUNDED
    c_i32[:, _C_ROLE] = -1
    c_i32[:, _C_DUR] = -1
    c_i32[:, _C_MAX_DUR] = _UNBOUNDED
    c_i32[:, _C_MAX_AMT] = _UNBOUNDED
    c_i32[:, _C_TIME_MASK_IDX] = -1
    c_i32[:, _C_RES_MASK_IDX] = -1

    c_tg_lists: list[list[int]] = []
    c_spread_lists: list[list[tuple[int, int, int]]] = []
    time_mask_rows: list[NDArray[np.uint8]] = []
    res_mask_rows: list[NDArray[np.uint8]] = []

    for c_i, cp in enumerate(idx.constraint_points):
        c = cp.constraint
        params = c.params
        c_i32[c_i, _C_MIN] = int(params.get("Minimum", 0))
        c_i32[c_i, _C_MAX] = int(params.get("Maximum", _UNBOUNDED))
        role_val = params.get("Role")
        c_i32[c_i, _C_ROLE] = intern_role(
            role_val if isinstance(role_val, str) else None
        )
        if c.type == "DistributeSplitEventsConstraint":
            c_i32[c_i, _C_DUR] = int(params["Duration"])
        elif c.type == "PreferTimesConstraint":
            dur_filter = params.get("Duration")
            c_i32[c_i, _C_DUR] = int(dur_filter) if dur_filter is not None else -1
        c_i32[c_i, _C_MIN_DUR] = int(params.get("MinimumDuration", 0))
        c_i32[c_i, _C_MAX_DUR] = int(params.get("MaximumDuration", _UNBOUNDED))
        c_i32[c_i, _C_MIN_AMT] = int(params.get("MinimumAmount", 0))
        c_i32[c_i, _C_MAX_AMT] = int(params.get("MaximumAmount", _UNBOUNDED))

        c_tg_lists.append([tg_to_idx[g] for g in cp.referenced_time_groups])

        spread_entries: list[tuple[int, int, int]] = []
        if c.type == "SpreadEventsConstraint":
            for entry in params.get("TimeGroups", []):
                g_i = tg_to_idx[entry["reference"]]
                s_min = int(entry.get("Minimum", 0))
                s_max = int(entry.get("Maximum", _UNBOUNDED))
                spread_entries.append((g_i, s_min, s_max))
        c_spread_lists.append(spread_entries)

        if c.type == "AvoidUnavailableTimesConstraint":
            row = np.zeros(max(1, n_times), dtype=np.uint8)
            for t_id in cp.unavailable_times:
                t_idx = time_id_to_idx.get(t_id)
                if t_idx is not None:
                    row[t_idx] = 1
            c_i32[c_i, _C_TIME_MASK_IDX] = n_tg + len(time_mask_rows)
            time_mask_rows.append(row)
        elif c.type == "PreferTimesConstraint":
            row = np.zeros(max(1, n_times), dtype=np.uint8)
            for t_id in cp.preferred_times:
                t_idx = time_id_to_idx.get(t_id)
                if t_idx is not None:
                    row[t_idx] = 1
            c_i32[c_i, _C_TIME_MASK_IDX] = n_tg + len(time_mask_rows)
            time_mask_rows.append(row)

        if c.type == "PreferResourcesConstraint":
            row_r = np.zeros(max(1, n_resources), dtype=np.uint8)
            for r_id in cp.preferred_resources:
                r_i = res_id_to_idx.get(r_id)
                if r_i is not None:
                    row_r[r_i] = 1
            c_i32[c_i, _C_RES_MASK_IDX] = len(res_mask_rows)
            res_mask_rows.append(row_r)

    c_tg_base = eg_base + int(eg_members_flat.shape[0])
    c_tg_offsets, c_tg_flat = _build_csr(c_tg_lists, base_offset=c_tg_base)
    for c_i in range(n_constraints):
        c_i32[c_i, _C_TG_START] = c_tg_offsets[c_i]
        c_i32[c_i, _C_TG_END] = c_tg_offsets[c_i + 1]

    static_csr_parts = [tg_times_flat, eg_members_flat, c_tg_flat]
    static_csr_flat = (
        np.concatenate(static_csr_parts)
        if sum(x.size for x in static_csr_parts) > 0
        else np.empty(1, dtype=np.int32)
    )

    total_spread = sum(len(lst) for lst in c_spread_lists)
    c_spread_i32 = np.empty((max(1, total_spread), 3), dtype=np.int32)
    s_pos = 0
    for c_i, lst in enumerate(c_spread_lists):
        c_i32[c_i, _C_SPREAD_START] = s_pos
        for g_i, s_min, s_max in lst:
            c_spread_i32[s_pos, _SPREAD_TG] = g_i
            c_spread_i32[s_pos, _SPREAD_MIN] = s_min
            c_spread_i32[s_pos, _SPREAD_MAX] = s_max
            s_pos += 1
        c_i32[c_i, _C_SPREAD_END] = s_pos

    if n_tg + len(time_mask_rows) > 0:
        rows_all = ([tg_mask_rows] if n_tg > 0 else []) + (
            [np.vstack(time_mask_rows)] if time_mask_rows else []
        )
        time_masks = np.vstack(rows_all)
    else:
        time_masks = np.zeros((1, max(1, n_times)), dtype=np.uint8)

    c_res_masks = (
        np.vstack(res_mask_rows)
        if res_mask_rows
        else np.zeros((1, max(1, n_resources)), dtype=np.uint8)
    )

    pt_key_to_idx: dict[tuple[int, str | int], int] = {}
    pt_rows: list[tuple[int, int, int, int, int]] = []
    pt_weight_mult_list: list[int] = []
    pair_rows: list[tuple[int, int, int, int]] = []
    total_probe_tg = 0

    for cp in idx.constraint_points:
        c = cp.constraint
        ct = _CT_MAP[c.type]
        cf = _cost_fn_code(c.cost_function)
        req = 1 if c.required else 0
        tg_span = 0
        if ct == _CT_SPREAD_EVENTS:
            tg_span = int(
                c_i32[cp.index, _C_SPREAD_END] - c_i32[cp.index, _C_SPREAD_START]
            )
        elif ct in (_CT_CLUSTER_BUSY_TIMES, _CT_LIMIT_BUSY_TIMES, _CT_LIMIT_IDLE_TIMES):
            tg_span = int(c_i32[cp.index, _C_TG_END] - c_i32[cp.index, _C_TG_START])
        for pt in cp.points:
            p_idx = len(pt_rows)
            pt_key_to_idx[(cp.index, pt)] = p_idx
            mult = cp.multiplicity.get(pt, 1)
            pt_weight_mult_list.append(mult * c.weight)
            total_probe_tg += tg_span
            if cp.kind == EVENT:
                tgt = ev_id_to_idx[str(pt)]
            elif cp.kind == RESOURCE:
                tgt = res_id_to_idx[str(pt)]
            elif cp.kind == EVENT_GROUP:
                tgt = eg_to_idx[str(pt)]
            else:
                pair = c.applies_to.event_pairs[int(pt)]
                tgt = len(pair_rows)
                pair_rows.append(
                    (
                        ev_id_to_idx[pair.first_event],
                        ev_id_to_idx[pair.second_event],
                        pair.min_separation,
                        pair.max_separation
                        if pair.max_separation is not None
                        else _UNBOUNDED,
                    )
                )
            pt_rows.append((cp.index, ct, req, cf, tgt))

    n_points = len(pt_rows)
    pt_i32 = (
        np.array(pt_rows, dtype=np.int32)
        if n_points > 0
        else np.zeros((1, _PT_COLS), dtype=np.int32)
    )
    pt_weight_mult = np.array(pt_weight_mult_list, dtype=np.int64)
    pair_i32 = (
        np.array(pair_rows, dtype=np.int32)
        if pair_rows
        else np.zeros((1, 4), dtype=np.int32)
    )

    ev_pts_lists: list[list[int]] = [[] for _ in range(n_events)]
    for eid, keys in idx.points_for_event.items():
        e_i = ev_id_to_idx.get(eid)
        if e_i is not None:
            ev_pts_lists[e_i] = [pt_key_to_idx[k] for k in keys]
    ev_points_offsets, ev_points_flat = _build_csr(ev_pts_lists)

    res_pts_lists: list[list[int]] = [[] for _ in range(n_resources)]
    for rid, keys in idx.points_for_resource.items():
        r_i = res_id_to_idx.get(rid)
        if r_i is not None:
            res_pts_lists[r_i] = [pt_key_to_idx[k] for k in keys]
    res_points_offsets, res_points_flat = _build_csr(res_pts_lists)

    c_applies_ev_lists: list[list[int]] = []
    c_applies_res_lists: list[list[int]] = []
    for cp in idx.constraint_points:
        c = cp.constraint
        if c.required:
            c_applies_ev_lists.append(
                [
                    ev_id_to_idx[eid]
                    for eid in _events_in_applies_to(instance, c.applies_to)
                    if eid in ev_id_to_idx
                ]
            )
            c_applies_res_lists.append(
                [
                    res_id_to_idx[rid]
                    for rid in _resources_in_applies_to(instance, c.applies_to)
                    if rid in res_id_to_idx
                ]
            )
        else:
            c_applies_ev_lists.append([])
            c_applies_res_lists.append([])
    c_applies_ev_offsets, c_applies_ev_flat = _build_csr(c_applies_ev_lists)
    c_applies_res_offsets, c_applies_res_flat = _build_csr(c_applies_res_lists)

    max_ev_dur = max((e.duration for e in instance.events), default=1)
    valid_start_indices_by_dur: dict[int, NDArray[np.int32]] = {}
    valid_start_ids_by_dur: dict[int, tuple[str, ...]] = {}
    for d in range(1, max_ev_dur + 1):
        t_ids = valid_start_time_ids(instance, d)
        valid_start_ids_by_dur[d] = t_ids
        valid_start_indices_by_dur[d] = np.array(
            [time_id_to_idx[t] for t in t_ids], dtype=np.int32
        )

    return CompiledInstance(
        index=idx,
        n_times=n_times,
        n_resources=n_resources,
        n_events=n_events,
        n_points=n_points,
        n_constraints=n_constraints,
        time_id_to_idx=time_id_to_idx,
        res_id_to_idx=res_id_to_idx,
        ev_id_to_idx=ev_id_to_idx,
        role_to_idx=role_to_idx,
        events_by_id=dict(idx.events_by_id),
        valid_start_indices_by_dur=valid_start_indices_by_dur,
        valid_start_ids_by_dur=valid_start_ids_by_dur,
        ev_duration=ev_duration,
        watched_res_mask=watched_res_mask,
        has_limit_workload=has_limit_workload,
        wl_res_to_slot=wl_res_to_slot,
        n_wl_resources=n_wl_resources,
        probe_tg_buf_size=max(1, total_probe_tg),
        static_csr_flat=static_csr_flat,
        tg_times_offsets=tg_times_offsets,
        eg_members_offsets=eg_members_offsets,
        pt_i32=pt_i32,
        pt_weight_mult=pt_weight_mult,
        c_i32=c_i32,
        c_spread_i32=c_spread_i32,
        time_masks=time_masks,
        c_res_masks=c_res_masks,
        pair_i32=pair_i32,
        ev_points_offsets=ev_points_offsets,
        ev_points_flat=ev_points_flat,
        res_points_offsets=res_points_offsets,
        res_points_flat=res_points_flat,
        c_applies_ev_offsets=c_applies_ev_offsets,
        c_applies_ev_flat=c_applies_ev_flat,
        c_applies_res_offsets=c_applies_res_offsets,
        c_applies_res_flat=c_applies_res_flat,
    )


def compile_instance(instance: Instance) -> CompiledInstance:
    from src.evaluator_ref import _register_instance

    return _compile_instance_cached(_register_instance(instance))


# ----------------------------------------------------------------- Numba kernels


@numba.njit(cache=True, inline="always")
def _shortfall_or_excess_njit(value: int, minimum: int, maximum: int) -> int:
    if value < minimum:
        return minimum - value
    if value > maximum:
        return value - maximum
    return 0


@numba.njit(cache=True, inline="always")
def _apply_cost_fn_njit(cf: int, deviation: int) -> int:
    if cf == 0:
        return deviation
    if cf == 1:
        return deviation * deviation
    return 1 if deviation != 0 else 0


@numba.njit(cache=True, inline="always")
def _assigned_resource_njit(
    k: int,
    role_idx: int,
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
) -> int:
    if role_idx < 0:
        return -1
    start = occ_res_offsets[k]
    end = occ_res_offsets[k + 1]
    for s in range(start, end):
        if occ_res_i32[_OR_ROLE, s] == role_idx:
            return int(occ_res_i32[_OR_ID, s])
    return -1


@numba.njit(cache=True, inline="always")
def _apply_occupancy_njit(
    k: int,
    sign: int,
    n_times: int,
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    busy: NDArray[np.int32],
) -> None:
    t0 = occ_i32[_OCC_TIME, k]
    if t0 < 0:
        return
    t1 = t0 + occ_i32[_OCC_DUR, k]
    if t1 > n_times:
        t1 = n_times
    s_start = occ_res_offsets[k]
    s_end = occ_res_offsets[k + 1]
    for s in range(s_start, s_end):
        r = occ_res_i32[_OR_ID, s]
        if r >= 0:
            for t in range(t0, t1):
                busy[r, t] += sign


@numba.njit(cache=True, inline="always")
def _first_and_last_njit(
    ev: int,
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    occ_i32: NDArray[np.int32],
) -> tuple[int, int]:
    start = ev_occs_offsets[ev]
    end = ev_occs_offsets[ev + 1]
    if start == end:
        return -1, -1
    min_s = 2_000_000_000
    max_e = -1
    for i in range(start, end):
        k = ev_occs_flat[i]
        t = occ_i32[_OCC_TIME, k]
        if t < 0:
            return -1, -1
        if t < min_s:
            min_s = t
        e_t = t + occ_i32[_OCC_DUR, k] - 1
        if e_t > max_e:
            max_e = e_t
    return min_s, max_e


@numba.njit(cache=True, inline="always")
def _point_cost_njit(  # noqa: C901
    p: int,
    n_times: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_res_workloads: NDArray[np.float64],
    ev_duration: NDArray[np.int32],
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    busy: NDArray[np.int32],
    wl_res_to_slot: NDArray[np.int32],
    wl_res_occ_counts: NDArray[np.int32],
    wl_res_occs: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    eg_members_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
    c_res_masks: NDArray[np.uint8],
    pair_i32: NDArray[np.int32],
    res_seen_stamp: NDArray[np.int64],
    scratch_time: NDArray[np.int64],
) -> int:
    ct = pt_i32[p, _PT_TYPE]
    c = pt_i32[p, _PT_CONSTRAINT]
    tgt = pt_i32[p, _PT_TARGET]
    dev = 0

    if ct == _CT_ASSIGN_TIME:
        for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
            k = ev_occs_flat[i]
            if occ_i32[_OCC_TIME, k] < 0:
                dev += occ_i32[_OCC_DUR, k]

    elif ct == _CT_AVOID_CLASHES:
        for t in range(n_times):
            cnt = busy[tgt, t]
            if cnt > 1:
                dev += cnt - 1

    elif ct == _CT_ASSIGN_RESOURCE:
        role = c_i32[c, _C_ROLE]
        for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
            k = ev_occs_flat[i]
            if _assigned_resource_njit(k, role, occ_res_offsets, occ_res_i32) < 0:
                dev += occ_i32[_OCC_DUR, k]

    elif ct == _CT_PREFER_RESOURCES:
        role = c_i32[c, _C_ROLE]
        mask_row = c_i32[c, _C_RES_MASK_IDX]
        for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
            k = ev_occs_flat[i]
            r = _assigned_resource_njit(k, role, occ_res_offsets, occ_res_i32)
            if r >= 0 and c_res_masks[mask_row, r] == 0:
                dev += occ_i32[_OCC_DUR, k]

    elif ct == _CT_CLUSTER_BUSY_TIMES:
        active = 0
        for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
            g = static_csr_flat[g_pos]
            for t_pos in range(tg_times_offsets[g], tg_times_offsets[g + 1]):
                if busy[tgt, static_csr_flat[t_pos]] > 0:
                    active += 1
                    break
        dev = _shortfall_or_excess_njit(active, c_i32[c, _C_MIN], c_i32[c, _C_MAX])

    elif ct == _CT_AVOID_UNAVAILABLE_TIMES:
        mask_row = c_i32[c, _C_TIME_MASK_IDX]
        for t in range(n_times):
            if busy[tgt, t] > 0 and time_masks[mask_row, t] != 0:
                dev += 1

    elif ct == _CT_LIMIT_IDLE_TIMES:
        idle_total = 0
        for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
            g = static_csr_flat[g_pos]
            g_start = tg_times_offsets[g]
            g_end = tg_times_offsets[g + 1]
            first = -1
            for idx in range(g_start, g_end):
                if busy[tgt, static_csr_flat[idx]] > 0:
                    first = idx
                    break
            if first < 0:
                continue
            last = first
            for idx in range(g_end - 1, first, -1):
                if busy[tgt, static_csr_flat[idx]] > 0:
                    last = idx
                    break
            if last > first + 1:
                for idx in range(first + 1, last):
                    if busy[tgt, static_csr_flat[idx]] == 0:
                        idle_total += 1
        dev = _shortfall_or_excess_njit(idle_total, c_i32[c, _C_MIN], c_i32[c, _C_MAX])

    elif ct == _CT_LIMIT_BUSY_TIMES:
        mn = c_i32[c, _C_MIN]
        mx = c_i32[c, _C_MAX]
        for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
            g = static_csr_flat[g_pos]
            cnt = 0
            for t_pos in range(tg_times_offsets[g], tg_times_offsets[g + 1]):
                if busy[tgt, static_csr_flat[t_pos]] > 0:
                    cnt += 1
            if cnt != 0:
                dev += _shortfall_or_excess_njit(cnt, mn, mx)

    elif ct == _CT_LIMIT_WORKLOAD:
        slot = wl_res_to_slot[tgt]
        if slot < 0:
            dev = _shortfall_or_excess_njit(0, c_i32[c, _C_MIN], c_i32[c, _C_MAX])
        else:
            workload_sum = 0.0
            n_occs = wl_res_occ_counts[slot]
            for i in range(n_occs):
                k = wl_res_occs[slot, i]
                if occ_i32[_OCC_TIME, k] < 0:
                    continue
                ev_dur_val = ev_duration[occ_i32[_OCC_EVENT, k]]
                o_dur = occ_i32[_OCC_DUR, k]
                for s in range(occ_res_offsets[k], occ_res_offsets[k + 1]):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        workload_sum += occ_res_workloads[s] * o_dur / ev_dur_val
            mn_f = float(c_i32[c, _C_MIN])
            mx_f = float(c_i32[c, _C_MAX])
            if workload_sum < mn_f - 0.001:
                dev = math.ceil(mn_f - 0.001 - workload_sum)
            elif workload_sum > mx_f + 0.001:
                dev = math.ceil(workload_sum - mx_f - 0.001)

    elif ct == _CT_SPLIT_EVENTS:
        o_start = ev_occs_offsets[tgt]
        o_end = ev_occs_offsets[tgt + 1]
        amt_dev = _shortfall_or_excess_njit(
            o_end - o_start, c_i32[c, _C_MIN_AMT], c_i32[c, _C_MAX_AMT]
        )
        mn_d = c_i32[c, _C_MIN_DUR]
        mx_d = c_i32[c, _C_MAX_DUR]
        dur_dev = 0
        for i in range(o_start, o_end):
            d = occ_i32[_OCC_DUR, ev_occs_flat[i]]
            if d < mn_d or d > mx_d:
                dur_dev += 1
        dev = amt_dev + dur_dev

    elif ct == _CT_DISTRIBUTE_SPLIT_EVENTS:
        target_d = c_i32[c, _C_DUR]
        cnt = 0
        for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
            if occ_i32[_OCC_DUR, ev_occs_flat[i]] == target_d:
                cnt += 1
        dev = _shortfall_or_excess_njit(cnt, c_i32[c, _C_MIN], c_i32[c, _C_MAX])

    elif ct == _CT_PREFER_TIMES:
        dur_filter = c_i32[c, _C_DUR]
        mask_row = c_i32[c, _C_TIME_MASK_IDX]
        for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
            k = ev_occs_flat[i]
            if dur_filter >= 0 and occ_i32[_OCC_DUR, k] != dur_filter:
                continue
            t = occ_i32[_OCC_TIME, k]
            if t >= 0 and time_masks[mask_row, t] == 0:
                dev += occ_i32[_OCC_DUR, k]

    elif ct == _CT_SPREAD_EVENTS:
        m_start = eg_members_offsets[tgt]
        m_end = eg_members_offsets[tgt + 1]
        for s_pos in range(c_i32[c, _C_SPREAD_START], c_i32[c, _C_SPREAD_END]):
            g = c_spread_i32[s_pos, _SPREAD_TG]
            cnt = 0
            for m_i in range(m_start, m_end):
                ev = static_csr_flat[m_i]
                for i in range(ev_occs_offsets[ev], ev_occs_offsets[ev + 1]):
                    t = occ_i32[_OCC_TIME, ev_occs_flat[i]]
                    if t >= 0 and time_masks[g, t] != 0:
                        cnt += 1
            dev += _shortfall_or_excess_njit(
                cnt, c_spread_i32[s_pos, _SPREAD_MIN], c_spread_i32[s_pos, _SPREAD_MAX]
            )

    elif ct == _CT_AVOID_SPLIT_ASSIGNMENTS:
        role = c_i32[c, _C_ROLE]
        scratch_time[_ST_CTR, 0] += 1
        st = scratch_time[_ST_CTR, 0]
        distinct = 0
        for m_i in range(eg_members_offsets[tgt], eg_members_offsets[tgt + 1]):
            ev = static_csr_flat[m_i]
            for i in range(ev_occs_offsets[ev], ev_occs_offsets[ev + 1]):
                k = ev_occs_flat[i]
                r = _assigned_resource_njit(k, role, occ_res_offsets, occ_res_i32)
                if r >= 0 and res_seen_stamp[r] != st:
                    res_seen_stamp[r] = st
                    distinct += 1
        dev = distinct - 1 if distinct > 1 else 0

    elif ct == _CT_LINK_EVENTS:
        m_start = eg_members_offsets[tgt]
        m_end = eg_members_offsets[tgt + 1]
        n_members = m_end - m_start
        if n_members > 0:
            scratch_time[_ST_CTR, 1] += 1
            g_st = scratch_time[_ST_CTR, 1]
            n_used = 0
            for m_i in range(m_start, m_end):
                ev = static_csr_flat[m_i]
                scratch_time[_ST_CTR, 2] += 1
                e_st = scratch_time[_ST_CTR, 2]
                for i in range(ev_occs_offsets[ev], ev_occs_offsets[ev + 1]):
                    k = ev_occs_flat[i]
                    t0 = occ_i32[_OCC_TIME, k]
                    if t0 < 0:
                        continue
                    t1 = t0 + occ_i32[_OCC_DUR, k]
                    if t1 > n_times:
                        t1 = n_times
                    for t in range(t0, t1):
                        if scratch_time[_ST_TIME_EV, t] != e_st:
                            scratch_time[_ST_TIME_EV, t] = e_st
                            if scratch_time[_ST_TIME_GRP, t] != g_st:
                                scratch_time[_ST_TIME_GRP, t] = g_st
                                scratch_time[_ST_TIME_EV_CNT, t] = 1
                                scratch_time[_ST_USED_TIMES, n_used] = t
                                n_used += 1
                            else:
                                scratch_time[_ST_TIME_EV_CNT, t] += 1
            for u in range(n_used):
                if (
                    scratch_time[_ST_TIME_EV_CNT, scratch_time[_ST_USED_TIMES, u]]
                    < n_members
                ):
                    dev += 1

    elif ct == _CT_ORDER_EVENTS:
        _, first_last = _first_and_last_njit(
            pair_i32[tgt, _PAIR_FIRST], ev_occs_offsets, ev_occs_flat, occ_i32
        )
        second_first, _ = _first_and_last_njit(
            pair_i32[tgt, _PAIR_SECOND], ev_occs_offsets, ev_occs_flat, occ_i32
        )
        if first_last >= 0 and second_first >= 0:
            sep = second_first - first_last - 1
            dev = _shortfall_or_excess_njit(
                sep, pair_i32[tgt, _PAIR_MIN_SEP], pair_i32[tgt, _PAIR_MAX_SEP]
            )

    if dev == 0:
        return 0
    return int(pt_weight_mult[p]) * _apply_cost_fn_njit(
        int(pt_i32[p, _PT_COST_FN]), dev
    )


@numba.njit(cache=True, inline="always")
def _fast_probe_point_cost_njit(  # noqa: C901
    di: int,
    p: int,
    t0: int,
    t1: int,
    dur: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    pt_base_dev: NDArray[np.int64],
    pt_base_aux: NDArray[np.int32],
    pt_tg_off: NDArray[np.int32],
    probe_tg_vals: NDArray[np.int32],
    busy: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
) -> int:
    """O(1)/O(dur) delta evaluation for the 7 fast time-dependent constraint types."""
    ct = pt_i32[p, _PT_TYPE]
    c = pt_i32[p, _PT_CONSTRAINT]
    tgt = pt_i32[p, _PT_TARGET]
    dev = 0

    if ct == _CT_AVOID_CLASHES:
        dev = pt_base_dev[di]
        m_r = pt_base_aux[di]
        if m_r > 0:
            for t in range(t0, t1):
                b1 = busy[tgt, t]
                b0 = b1 - m_r
                if b1 > 1:
                    dev += b1 - 1
                if b0 > 1:
                    dev -= b0 - 1

    elif ct == _CT_AVOID_UNAVAILABLE_TIMES:
        dev = pt_base_dev[di]
        m_r = pt_base_aux[di]
        if m_r > 0:
            mask_row = c_i32[c, _C_TIME_MASK_IDX]
            for t in range(t0, t1):
                if time_masks[mask_row, t] != 0 and busy[tgt, t] == m_r:
                    dev += 1

    elif ct == _CT_PREFER_TIMES:
        dev = pt_base_dev[di]
        if pt_base_aux[di] != 0 and time_masks[c_i32[c, _C_TIME_MASK_IDX], t0] == 0:
            dev += dur

    elif ct == _CT_SPREAD_EVENTS:
        dev = pt_base_dev[di]
        m_ev = pt_base_aux[di]
        if m_ev > 0:
            off = pt_tg_off[di]
            s_start = c_i32[c, _C_SPREAD_START]
            s_end = c_i32[c, _C_SPREAD_END]
            for j in range(s_end - s_start):
                s_pos = s_start + j
                g = c_spread_i32[s_pos, _SPREAD_TG]
                if time_masks[g, t0] != 0:
                    b_cnt = probe_tg_vals[off + j]
                    s_min = c_spread_i32[s_pos, _SPREAD_MIN]
                    s_max = c_spread_i32[s_pos, _SPREAD_MAX]
                    dev += _shortfall_or_excess_njit(
                        b_cnt + m_ev, s_min, s_max
                    ) - _shortfall_or_excess_njit(b_cnt, s_min, s_max)

    elif ct == _CT_CLUSTER_BUSY_TIMES:
        active = pt_base_dev[di]
        m_r = pt_base_aux[di]
        if m_r > 0:
            off = pt_tg_off[di]
            tg_s = c_i32[c, _C_TG_START]
            tg_e = c_i32[c, _C_TG_END]
            for j in range(tg_e - tg_s):
                if probe_tg_vals[off + j] == 0:
                    g = static_csr_flat[tg_s + j]
                    for t in range(t0, t1):
                        if time_masks[g, t] != 0:
                            active += 1
                            break
        dev = _shortfall_or_excess_njit(active, c_i32[c, _C_MIN], c_i32[c, _C_MAX])

    elif ct == _CT_LIMIT_BUSY_TIMES:
        dev = pt_base_dev[di]
        m_r = pt_base_aux[di]
        if m_r > 0:
            off = pt_tg_off[di]
            tg_s = c_i32[c, _C_TG_START]
            tg_e = c_i32[c, _C_TG_END]
            mn = c_i32[c, _C_MIN]
            mx = c_i32[c, _C_MAX]
            for j in range(tg_e - tg_s):
                g = static_csr_flat[tg_s + j]
                d_cnt = 0
                for t in range(t0, t1):
                    if time_masks[g, t] != 0 and busy[tgt, t] == m_r:
                        d_cnt += 1
                if d_cnt > 0:
                    b_cnt = probe_tg_vals[off + j]
                    if b_cnt != 0:
                        dev -= _shortfall_or_excess_njit(b_cnt, mn, mx)
                    dev += _shortfall_or_excess_njit(b_cnt + d_cnt, mn, mx)

    elif ct == _CT_LIMIT_IDLE_TIMES:
        idle_total = pt_base_dev[di]
        m_r = pt_base_aux[di]
        if m_r > 0:
            off = pt_tg_off[di]
            tg_s = c_i32[c, _C_TG_START]
            tg_e = c_i32[c, _C_TG_END]
            for j in range(tg_e - tg_s):
                g = static_csr_flat[tg_s + j]
                touched = False
                for t in range(t0, t1):
                    if time_masks[g, t] != 0:
                        touched = True
                        break
                if touched:
                    g_start = tg_times_offsets[g]
                    g_end = tg_times_offsets[g + 1]
                    first = -1
                    for idx in range(g_start, g_end):
                        if busy[tgt, static_csr_flat[idx]] > 0:
                            first = idx
                            break
                    g_idle = 0
                    if first >= 0:
                        last = first
                        for idx in range(g_end - 1, first, -1):
                            if busy[tgt, static_csr_flat[idx]] > 0:
                                last = idx
                                break
                        if last > first + 1:
                            for idx in range(first + 1, last):
                                if busy[tgt, static_csr_flat[idx]] == 0:
                                    g_idle += 1
                    idle_total += g_idle - probe_tg_vals[off + j]
        dev = _shortfall_or_excess_njit(idle_total, c_i32[c, _C_MIN], c_i32[c, _C_MAX])

    if dev == 0:
        return 0
    return int(pt_weight_mult[p]) * _apply_cost_fn_njit(
        int(pt_i32[p, _PT_COST_FN]), dev
    )


@numba.njit(cache=True)
def _rebuild_all_njit(
    n_occs: int,
    n_times: int,
    n_points: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_res_workloads: NDArray[np.float64],
    ev_duration: NDArray[np.int32],
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    busy: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    wl_res_to_slot: NDArray[np.int32],
    wl_res_occ_counts: NDArray[np.int32],
    wl_res_occs: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    eg_members_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
    c_res_masks: NDArray[np.uint8],
    pair_i32: NDArray[np.int32],
    res_seen_stamp: NDArray[np.int64],
    scratch_time: NDArray[np.int64],
) -> tuple[int, int]:
    busy[:, :] = 0
    for k in range(n_occs):
        _apply_occupancy_njit(
            k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )

    infeas = 0
    obj = 0
    for p in range(n_points):
        c_val = _point_cost_njit(
            p,
            n_times,
            pt_i32,
            pt_weight_mult,
            occ_i32,
            occ_res_offsets,
            occ_res_i32,
            occ_res_workloads,
            ev_duration,
            ev_occs_offsets,
            ev_occs_flat,
            busy,
            wl_res_to_slot,
            wl_res_occ_counts,
            wl_res_occs,
            static_csr_flat,
            tg_times_offsets,
            eg_members_offsets,
            time_masks,
            c_i32,
            c_spread_i32,
            c_res_masks,
            pair_i32,
            res_seen_stamp,
            scratch_time,
        )
        point_cost[p] = c_val
        if c_val != 0:
            if pt_i32[p, _PT_REQUIRED] != 0:
                infeas += c_val
            else:
                obj += c_val
    return infeas, obj


@numba.njit(cache=True, inline="always")
def _collect_dirty_for_occ_njit(
    k: int,
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    ev_points_offsets: NDArray[np.int32],
    ev_points_flat: NDArray[np.int32],
    res_points_offsets: NDArray[np.int32],
    res_points_flat: NDArray[np.int32],
    dirty_stamp: NDArray[np.int64],
    dirty_list: NDArray[np.int32],
    d_st: int,
    n_dirty: int,
) -> int:
    ev = occ_i32[_OCC_EVENT, k]
    for i in range(ev_points_offsets[ev], ev_points_offsets[ev + 1]):
        p = ev_points_flat[i]
        if dirty_stamp[p] != d_st:
            dirty_stamp[p] = d_st
            dirty_list[n_dirty] = p
            n_dirty += 1
    for s in range(occ_res_offsets[k], occ_res_offsets[k + 1]):
        r = occ_res_i32[_OR_ID, s]
        if r >= 0:
            for i in range(res_points_offsets[r], res_points_offsets[r + 1]):
                p = res_points_flat[i]
                if dirty_stamp[p] != d_st:
                    dirty_stamp[p] = d_st
                    dirty_list[n_dirty] = p
                    n_dirty += 1
    return n_dirty


@numba.njit(cache=True, inline="always")
def _filter_time_dependent_dirty_njit(
    dirty_list: NDArray[np.int32],
    pt_i32: NDArray[np.int32],
    n_dirty: int,
) -> int:
    w = 0
    for di in range(n_dirty):
        dp = dirty_list[di]
        ct = pt_i32[dp, _PT_TYPE]
        if (
            ct == _CT_AVOID_CLASHES
            or ct == _CT_CLUSTER_BUSY_TIMES
            or ct == _CT_AVOID_UNAVAILABLE_TIMES
            or ct == _CT_LIMIT_IDLE_TIMES
            or ct == _CT_LIMIT_BUSY_TIMES
            or ct == _CT_PREFER_TIMES
            or ct == _CT_SPREAD_EVENTS
            or ct == _CT_LINK_EVENTS
            or ct == _CT_ORDER_EVENTS
        ):
            dirty_list[w] = dp
            w += 1
    return w


@numba.njit(cache=True)
def _batch_probe_times_njit(  # noqa: C901
    k: int,
    cand_times: NDArray[np.int32],
    n_cands: int,
    base_inf: int,
    base_obj: int,
    n_times: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_res_workloads: NDArray[np.float64],
    ev_duration: NDArray[np.int32],
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    ev_points_offsets: NDArray[np.int32],
    ev_points_flat: NDArray[np.int32],
    res_points_offsets: NDArray[np.int32],
    res_points_flat: NDArray[np.int32],
    busy: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    wl_res_to_slot: NDArray[np.int32],
    wl_res_occ_counts: NDArray[np.int32],
    wl_res_occs: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    eg_members_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
    c_res_masks: NDArray[np.uint8],
    pair_i32: NDArray[np.int32],
    dirty_stamp: NDArray[np.int64],
    dirty_list: NDArray[np.int32],
    res_seen_stamp: NDArray[np.int64],
    scratch_time: NDArray[np.int64],
    pt_base_dev: NDArray[np.int64],
    pt_base_aux: NDArray[np.int32],
    pt_tg_off: NDArray[np.int32],
    probe_tg_vals: NDArray[np.int32],
    commit_best: bool,
    outer_dirty_stamp: NDArray[np.int64],
    outer_d_st: int,
    outer_tx_pt_idx: NDArray[np.int32],
    outer_tx_pt_old_cost: NDArray[np.int64],
    n_outer_pts: int,
) -> tuple[int, int, int, int, int]:
    scratch_time[_ST_CTR, 3] += 1
    d_st = scratch_time[_ST_CTR, 3]
    n_dirty = _collect_dirty_for_occ_njit(
        k,
        occ_i32,
        occ_res_offsets,
        occ_res_i32,
        ev_points_offsets,
        ev_points_flat,
        res_points_offsets,
        res_points_flat,
        dirty_stamp,
        dirty_list,
        d_st,
        0,
    )

    old_t = occ_i32[_OCC_TIME, k]
    _apply_occupancy_njit(k, -1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy)

    all_cand_nonneg = True
    for ci in range(n_cands):
        if cand_times[ci] < 0:
            all_cand_nonneg = False
            break
    fast_ok = old_t >= 0 and all_cand_nonneg

    dur = occ_i32[_OCC_DUR, k]
    if fast_ok:
        n_dirty = _filter_time_dependent_dirty_njit(dirty_list, pt_i32, n_dirty)
        occ_i32[_OCC_TIME, k] = -1
        s_start = occ_res_offsets[k]
        s_end = occ_res_offsets[k + 1]
        tg_cursor = 0
        for di in range(n_dirty):
            p = dirty_list[di]
            ct = pt_i32[p, _PT_TYPE]
            c = pt_i32[p, _PT_CONSTRAINT]
            tgt = pt_i32[p, _PT_TARGET]
            if ct == _CT_AVOID_CLASHES:
                b_dev = 0
                for t in range(n_times):
                    cnt = busy[tgt, t]
                    if cnt > 1:
                        b_dev += cnt - 1
                pt_base_dev[di] = b_dev
                m_r = 0
                for s in range(s_start, s_end):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        m_r += 1
                pt_base_aux[di] = m_r
            elif ct == _CT_AVOID_UNAVAILABLE_TIMES:
                mask_row = c_i32[c, _C_TIME_MASK_IDX]
                b_dev = 0
                for t in range(n_times):
                    if busy[tgt, t] > 0 and time_masks[mask_row, t] != 0:
                        b_dev += 1
                pt_base_dev[di] = b_dev
                m_r = 0
                for s in range(s_start, s_end):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        m_r += 1
                pt_base_aux[di] = m_r
            elif ct == _CT_PREFER_TIMES:
                dur_filter = c_i32[c, _C_DUR]
                mask_row = c_i32[c, _C_TIME_MASK_IDX]
                b_dev = 0
                for i in range(ev_occs_offsets[tgt], ev_occs_offsets[tgt + 1]):
                    ko = ev_occs_flat[i]
                    if dur_filter >= 0 and occ_i32[_OCC_DUR, ko] != dur_filter:
                        continue
                    t = occ_i32[_OCC_TIME, ko]
                    if t >= 0 and time_masks[mask_row, t] == 0:
                        b_dev += occ_i32[_OCC_DUR, ko]
                pt_base_dev[di] = b_dev
                pt_base_aux[di] = 1 if (dur_filter < 0 or dur == dur_filter) else 0
            elif ct == _CT_SPREAD_EVENTS:
                m_start = eg_members_offsets[tgt]
                m_end = eg_members_offsets[tgt + 1]
                pt_tg_off[di] = tg_cursor
                b_dev = 0
                for s_pos in range(c_i32[c, _C_SPREAD_START], c_i32[c, _C_SPREAD_END]):
                    g = c_spread_i32[s_pos, _SPREAD_TG]
                    cnt = 0
                    for m_i in range(m_start, m_end):
                        ev = static_csr_flat[m_i]
                        for i in range(ev_occs_offsets[ev], ev_occs_offsets[ev + 1]):
                            t = occ_i32[_OCC_TIME, ev_occs_flat[i]]
                            if t >= 0 and time_masks[g, t] != 0:
                                cnt += 1
                    probe_tg_vals[tg_cursor] = cnt
                    tg_cursor += 1
                    b_dev += _shortfall_or_excess_njit(
                        cnt,
                        c_spread_i32[s_pos, _SPREAD_MIN],
                        c_spread_i32[s_pos, _SPREAD_MAX],
                    )
                pt_base_dev[di] = b_dev
                ev_k = occ_i32[_OCC_EVENT, k]
                m_ev = 0
                for m_i in range(m_start, m_end):
                    if static_csr_flat[m_i] == ev_k:
                        m_ev += 1
                pt_base_aux[di] = m_ev
            elif ct == _CT_CLUSTER_BUSY_TIMES:
                pt_tg_off[di] = tg_cursor
                b_act = 0
                for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
                    g = static_csr_flat[g_pos]
                    is_act = 0
                    for t_pos in range(tg_times_offsets[g], tg_times_offsets[g + 1]):
                        if busy[tgt, static_csr_flat[t_pos]] > 0:
                            is_act = 1
                            break
                    probe_tg_vals[tg_cursor] = is_act
                    tg_cursor += 1
                    b_act += is_act
                pt_base_dev[di] = b_act
                m_r = 0
                for s in range(s_start, s_end):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        m_r += 1
                pt_base_aux[di] = m_r
            elif ct == _CT_LIMIT_BUSY_TIMES:
                pt_tg_off[di] = tg_cursor
                mn = c_i32[c, _C_MIN]
                mx = c_i32[c, _C_MAX]
                b_dev = 0
                for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
                    g = static_csr_flat[g_pos]
                    cnt = 0
                    for t_pos in range(tg_times_offsets[g], tg_times_offsets[g + 1]):
                        if busy[tgt, static_csr_flat[t_pos]] > 0:
                            cnt += 1
                    probe_tg_vals[tg_cursor] = cnt
                    tg_cursor += 1
                    if cnt != 0:
                        b_dev += _shortfall_or_excess_njit(cnt, mn, mx)
                pt_base_dev[di] = b_dev
                m_r = 0
                for s in range(s_start, s_end):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        m_r += 1
                pt_base_aux[di] = m_r
            elif ct == _CT_LIMIT_IDLE_TIMES:
                pt_tg_off[di] = tg_cursor
                b_idle = 0
                for g_pos in range(c_i32[c, _C_TG_START], c_i32[c, _C_TG_END]):
                    g = static_csr_flat[g_pos]
                    g_start = tg_times_offsets[g]
                    g_end = tg_times_offsets[g + 1]
                    first = -1
                    for idx in range(g_start, g_end):
                        if busy[tgt, static_csr_flat[idx]] > 0:
                            first = idx
                            break
                    g_idle = 0
                    if first >= 0:
                        last = first
                        for idx in range(g_end - 1, first, -1):
                            if busy[tgt, static_csr_flat[idx]] > 0:
                                last = idx
                                break
                        if last > first + 1:
                            for idx in range(first + 1, last):
                                if busy[tgt, static_csr_flat[idx]] == 0:
                                    g_idle += 1
                    probe_tg_vals[tg_cursor] = g_idle
                    tg_cursor += 1
                    b_idle += g_idle
                pt_base_dev[di] = b_idle
                m_r = 0
                for s in range(s_start, s_end):
                    if occ_res_i32[_OR_ID, s] == tgt:
                        m_r += 1
                pt_base_aux[di] = m_r

    best_ci = 0
    best_scalar = 0
    for ci in range(n_cands):
        t0 = cand_times[ci]
        occ_i32[_OCC_TIME, k] = t0
        _apply_occupancy_njit(
            k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )

        delta_inf = 0
        delta_obj = 0
        if fast_ok:
            t1 = t0 + dur
            if t1 > n_times:
                t1 = n_times
            for di in range(n_dirty):
                p = dirty_list[di]
                ct = pt_i32[p, _PT_TYPE]
                if ct == _CT_LINK_EVENTS or ct == _CT_ORDER_EVENTS:
                    new_c = _point_cost_njit(
                        p,
                        n_times,
                        pt_i32,
                        pt_weight_mult,
                        occ_i32,
                        occ_res_offsets,
                        occ_res_i32,
                        occ_res_workloads,
                        ev_duration,
                        ev_occs_offsets,
                        ev_occs_flat,
                        busy,
                        wl_res_to_slot,
                        wl_res_occ_counts,
                        wl_res_occs,
                        static_csr_flat,
                        tg_times_offsets,
                        eg_members_offsets,
                        time_masks,
                        c_i32,
                        c_spread_i32,
                        c_res_masks,
                        pair_i32,
                        res_seen_stamp,
                        scratch_time,
                    )
                else:
                    new_c = _fast_probe_point_cost_njit(
                        di,
                        p,
                        t0,
                        t1,
                        dur,
                        pt_i32,
                        pt_weight_mult,
                        pt_base_dev,
                        pt_base_aux,
                        pt_tg_off,
                        probe_tg_vals,
                        busy,
                        static_csr_flat,
                        tg_times_offsets,
                        time_masks,
                        c_i32,
                        c_spread_i32,
                    )
                diff = new_c - int(point_cost[p])
                if diff != 0:
                    if pt_i32[p, _PT_REQUIRED] != 0:
                        delta_inf += diff
                    else:
                        delta_obj += diff
        else:
            for di in range(n_dirty):
                p = dirty_list[di]
                new_c = _point_cost_njit(
                    p,
                    n_times,
                    pt_i32,
                    pt_weight_mult,
                    occ_i32,
                    occ_res_offsets,
                    occ_res_i32,
                    occ_res_workloads,
                    ev_duration,
                    ev_occs_offsets,
                    ev_occs_flat,
                    busy,
                    wl_res_to_slot,
                    wl_res_occ_counts,
                    wl_res_occs,
                    static_csr_flat,
                    tg_times_offsets,
                    eg_members_offsets,
                    time_masks,
                    c_i32,
                    c_spread_i32,
                    c_res_masks,
                    pair_i32,
                    res_seen_stamp,
                    scratch_time,
                )
                diff = new_c - int(point_cost[p])
                if diff != 0:
                    if pt_i32[p, _PT_REQUIRED] != 0:
                        delta_inf += diff
                    else:
                        delta_obj += diff

        scalar = (base_inf + delta_inf) * _INFEASIBILITY_WEIGHT + (base_obj + delta_obj)
        if ci == 0 or scalar < best_scalar:
            best_scalar = scalar
            best_ci = ci

        _apply_occupancy_njit(
            k, -1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )

    if commit_best:
        best_t = cand_times[best_ci]
        occ_i32[_OCC_TIME, k] = best_t
        _apply_occupancy_njit(
            k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )
        t1 = best_t + dur
        if t1 > n_times:
            t1 = n_times
        for di in range(n_dirty):
            p = dirty_list[di]
            old_c = int(point_cost[p])
            ct = pt_i32[p, _PT_TYPE]
            if fast_ok and ct != _CT_LINK_EVENTS and ct != _CT_ORDER_EVENTS:
                new_c = _fast_probe_point_cost_njit(
                    di,
                    p,
                    best_t,
                    t1,
                    dur,
                    pt_i32,
                    pt_weight_mult,
                    pt_base_dev,
                    pt_base_aux,
                    pt_tg_off,
                    probe_tg_vals,
                    busy,
                    static_csr_flat,
                    tg_times_offsets,
                    time_masks,
                    c_i32,
                    c_spread_i32,
                )
            else:
                new_c = _point_cost_njit(
                    p,
                    n_times,
                    pt_i32,
                    pt_weight_mult,
                    occ_i32,
                    occ_res_offsets,
                    occ_res_i32,
                    occ_res_workloads,
                    ev_duration,
                    ev_occs_offsets,
                    ev_occs_flat,
                    busy,
                    wl_res_to_slot,
                    wl_res_occ_counts,
                    wl_res_occs,
                    static_csr_flat,
                    tg_times_offsets,
                    eg_members_offsets,
                    time_masks,
                    c_i32,
                    c_spread_i32,
                    c_res_masks,
                    pair_i32,
                    res_seen_stamp,
                    scratch_time,
                )
            if new_c != old_c:
                if outer_dirty_stamp[p] != outer_d_st:
                    outer_dirty_stamp[p] = outer_d_st
                    outer_tx_pt_idx[n_outer_pts] = p
                    outer_tx_pt_old_cost[n_outer_pts] = old_c
                    n_outer_pts += 1
                point_cost[p] = new_c
                diff = new_c - old_c
                if pt_i32[p, _PT_REQUIRED] != 0:
                    base_inf += diff
                else:
                    base_obj += diff
        return best_t, best_scalar, base_inf, base_obj, n_outer_pts

    occ_i32[_OCC_TIME, k] = old_t
    _apply_occupancy_njit(k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy)
    return best_ci, best_scalar, base_inf, base_obj, n_outer_pts


@numba.njit(cache=True)
def _apply_time_changes_and_rescore_njit(
    chg_k: NDArray[np.int32],
    chg_new_time: NDArray[np.int32],
    n_chg: int,
    infeas: int,
    obj: int,
    n_times: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_res_workloads: NDArray[np.float64],
    ev_duration: NDArray[np.int32],
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    ev_points_offsets: NDArray[np.int32],
    ev_points_flat: NDArray[np.int32],
    res_points_offsets: NDArray[np.int32],
    res_points_flat: NDArray[np.int32],
    busy: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    wl_res_to_slot: NDArray[np.int32],
    wl_res_occ_counts: NDArray[np.int32],
    wl_res_occs: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    eg_members_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
    c_res_masks: NDArray[np.uint8],
    pair_i32: NDArray[np.int32],
    dirty_stamp: NDArray[np.int64],
    dirty_list: NDArray[np.int32],
    tx_pt_idx: NDArray[np.int32],
    tx_pt_old_cost: NDArray[np.int64],
    res_seen_stamp: NDArray[np.int64],
    scratch_time: NDArray[np.int64],
) -> tuple[int, int, int]:
    scratch_time[_ST_CTR, 3] += 1
    d_st = scratch_time[_ST_CTR, 3]
    n_dirty = 0
    all_pos = True
    for i in range(n_chg):
        k = chg_k[i]
        if occ_i32[_OCC_TIME, k] < 0 or chg_new_time[i] < 0:
            all_pos = False
        n_dirty = _collect_dirty_for_occ_njit(
            k,
            occ_i32,
            occ_res_offsets,
            occ_res_i32,
            ev_points_offsets,
            ev_points_flat,
            res_points_offsets,
            res_points_flat,
            dirty_stamp,
            dirty_list,
            d_st,
            n_dirty,
        )
        _apply_occupancy_njit(
            k, -1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )
        occ_i32[_OCC_TIME, k] = chg_new_time[i]
        _apply_occupancy_njit(
            k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )

    if all_pos:
        n_dirty = _filter_time_dependent_dirty_njit(dirty_list, pt_i32, n_dirty)

    n_tx_pts = 0
    for di in range(n_dirty):
        p = dirty_list[di]
        old_c = int(point_cost[p])
        new_c = _point_cost_njit(
            p,
            n_times,
            pt_i32,
            pt_weight_mult,
            occ_i32,
            occ_res_offsets,
            occ_res_i32,
            occ_res_workloads,
            ev_duration,
            ev_occs_offsets,
            ev_occs_flat,
            busy,
            wl_res_to_slot,
            wl_res_occ_counts,
            wl_res_occs,
            static_csr_flat,
            tg_times_offsets,
            eg_members_offsets,
            time_masks,
            c_i32,
            c_spread_i32,
            c_res_masks,
            pair_i32,
            res_seen_stamp,
            scratch_time,
        )
        if new_c != old_c:
            tx_pt_idx[n_tx_pts] = p
            tx_pt_old_cost[n_tx_pts] = old_c
            n_tx_pts += 1
            point_cost[p] = new_c
            diff = new_c - old_c
            if pt_i32[p, _PT_REQUIRED] != 0:
                infeas += diff
            else:
                obj += diff
    return infeas, obj, n_tx_pts


@numba.njit(cache=True)
def _rollback_time_changes_njit(
    chg_k: NDArray[np.int32],
    chg_old_time: NDArray[np.int32],
    n_chg: int,
    n_times: int,
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    busy: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    tx_pt_idx: NDArray[np.int32],
    tx_pt_old_cost: NDArray[np.int64],
    n_tx_pts: int,
) -> None:
    for i in range(n_chg - 1, -1, -1):
        k = chg_k[i]
        _apply_occupancy_njit(
            k, -1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )
        occ_i32[_OCC_TIME, k] = chg_old_time[i]
        _apply_occupancy_njit(
            k, +1, n_times, occ_i32, occ_res_offsets, occ_res_i32, busy
        )
    for i in range(n_tx_pts):
        point_cost[tx_pt_idx[i]] = tx_pt_old_cost[i]


@numba.njit(cache=True)
def _batch_probe_common_start_njit(  # noqa: C901
    chg_k: NDArray[np.int32],
    chg_new_t: NDArray[np.int32],
    chg_old_t: NDArray[np.int32],
    n_chg: int,
    cand_times: NDArray[np.int32],
    n_cands: int,
    base_inf: int,
    base_obj: int,
    n_times: int,
    pt_i32: NDArray[np.int32],
    pt_weight_mult: NDArray[np.int64],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_res_workloads: NDArray[np.float64],
    ev_duration: NDArray[np.int32],
    ev_occs_offsets: NDArray[np.int32],
    ev_occs_flat: NDArray[np.int32],
    ev_points_offsets: NDArray[np.int32],
    ev_points_flat: NDArray[np.int32],
    res_points_offsets: NDArray[np.int32],
    res_points_flat: NDArray[np.int32],
    busy: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    wl_res_to_slot: NDArray[np.int32],
    wl_res_occ_counts: NDArray[np.int32],
    wl_res_occs: NDArray[np.int32],
    static_csr_flat: NDArray[np.int32],
    tg_times_offsets: NDArray[np.int32],
    eg_members_offsets: NDArray[np.int32],
    time_masks: NDArray[np.uint8],
    c_i32: NDArray[np.int32],
    c_spread_i32: NDArray[np.int32],
    c_res_masks: NDArray[np.uint8],
    pair_i32: NDArray[np.int32],
    dirty_stamp: NDArray[np.int64],
    dirty_list: NDArray[np.int32],
    tx_pt_idx: NDArray[np.int32],
    tx_pt_old_cost: NDArray[np.int64],
    res_seen_stamp: NDArray[np.int64],
    scratch_time: NDArray[np.int64],
) -> int:
    for j in range(n_chg):
        chg_old_t[j] = occ_i32[_OCC_TIME, chg_k[j]]

    best_ci = 0
    best_inf = 0
    best_obj = 0
    best_set = False

    for ci in range(n_cands):
        cand_t = cand_times[ci]
        for j in range(n_chg):
            chg_new_t[j] = cand_t
        new_inf, new_obj, n_tx_pts = _apply_time_changes_and_rescore_njit(
            chg_k,
            chg_new_t,
            n_chg,
            base_inf,
            base_obj,
            n_times,
            pt_i32,
            pt_weight_mult,
            occ_i32,
            occ_res_offsets,
            occ_res_i32,
            occ_res_workloads,
            ev_duration,
            ev_occs_offsets,
            ev_occs_flat,
            ev_points_offsets,
            ev_points_flat,
            res_points_offsets,
            res_points_flat,
            busy,
            point_cost,
            wl_res_to_slot,
            wl_res_occ_counts,
            wl_res_occs,
            static_csr_flat,
            tg_times_offsets,
            eg_members_offsets,
            time_masks,
            c_i32,
            c_spread_i32,
            c_res_masks,
            pair_i32,
            dirty_stamp,
            dirty_list,
            tx_pt_idx,
            tx_pt_old_cost,
            res_seen_stamp,
            scratch_time,
        )
        _rollback_time_changes_njit(
            chg_k,
            chg_old_t,
            n_chg,
            n_times,
            occ_i32,
            occ_res_offsets,
            occ_res_i32,
            busy,
            point_cost,
            tx_pt_idx,
            tx_pt_old_cost,
            n_tx_pts,
        )
        if (
            not best_set
            or new_inf < best_inf
            or (new_inf == best_inf and new_obj < best_obj)
        ):
            best_set = True
            best_ci = ci
            best_inf = new_inf
            best_obj = new_obj
    return best_ci


@numba.njit(cache=True)
def _clashing_solution_indices_njit(  # noqa: C901
    occ_of_se: NDArray[np.int32],
    se_movable: NDArray[np.uint8],
    n_times: int,
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    watched_res_mask: NDArray[np.uint8],
    busy: NDArray[np.int32],
    out_indices: NDArray[np.int32],
) -> int:
    n_out = 0
    for se_i in range(occ_of_se.shape[0]):
        if se_movable[se_i] == 0:
            continue
        k = occ_of_se[se_i]
        t0 = occ_i32[_OCC_TIME, k]
        dur = occ_i32[_OCC_DUR, k]
        if t0 < 0 or dur <= 0:
            continue
        t1 = t0 + dur
        if t1 > n_times:
            t1 = n_times
        clashes = False
        for s in range(occ_res_offsets[k], occ_res_offsets[k + 1]):
            r = occ_res_i32[_OR_ID, s]
            if r >= 0 and watched_res_mask[r] != 0:
                for t in range(t0, t1):
                    if busy[r, t] > 1:
                        clashes = True
                        break
            if clashes:
                break
        if clashes:
            out_indices[n_out] = se_i
            n_out += 1
    return n_out


@numba.njit(cache=True)
def _min_clash_candidates_njit(
    k: int,
    cand_times: NDArray[np.int32],
    n_times: int,
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    watched_res_mask: NDArray[np.uint8],
    busy: NDArray[np.int32],
    out_best_times: NDArray[np.int32],
) -> int:
    dur = occ_i32[_OCC_DUR, k]
    own_t0 = occ_i32[_OCC_TIME, k]
    own_t1 = own_t0 + dur if own_t0 >= 0 else -1
    if own_t1 > n_times:
        own_t1 = n_times

    s_start = occ_res_offsets[k]
    s_end = occ_res_offsets[k + 1]
    n_cands = cand_times.shape[0]
    fewest = 2_000_000_000
    n_best = 0
    for ci in range(n_cands):
        t0 = cand_times[ci]
        t1 = t0 + dur
        if t1 > n_times:
            t1 = n_times
        ov = 0
        for s in range(s_start, s_end):
            r = occ_res_i32[_OR_ID, s]
            if r >= 0 and watched_res_mask[r] != 0:
                for p in range(t0, t1):
                    cnt = busy[r, p]
                    if own_t0 >= 0 and own_t0 <= p < own_t1:
                        cnt -= 1
                    ov += cnt
        if ov < fewest:
            fewest = ov
            out_best_times[0] = t0
            n_best = 1
        elif ov == fewest:
            out_best_times[n_best] = t0
            n_best += 1
    return n_best


@numba.njit(cache=True)
def _movable_violating_indices_njit(  # noqa: C901
    n_points: int,
    n_occs: int,
    pt_i32: NDArray[np.int32],
    point_cost: NDArray[np.int64],
    c_applies_ev_offsets: NDArray[np.int32],
    c_applies_ev_flat: NDArray[np.int32],
    c_applies_res_offsets: NDArray[np.int32],
    c_applies_res_flat: NDArray[np.int32],
    occ_i32: NDArray[np.int32],
    occ_res_offsets: NDArray[np.int32],
    occ_res_i32: NDArray[np.int32],
    occ_of_se: NDArray[np.int32],
    se_movable_valid: NDArray[np.uint8],
    viol_c: NDArray[np.uint8],
    viol_ev: NDArray[np.uint8],
    viol_res: NDArray[np.uint8],
    out_indices: NDArray[np.int32],
) -> int:
    viol_c[:] = 0
    for p in range(n_points):
        if pt_i32[p, _PT_REQUIRED] != 0 and point_cost[p] > 0:
            viol_c[pt_i32[p, _PT_CONSTRAINT]] = 1

    viol_ev[:] = 0
    viol_res[:] = 0
    has_viol_res = False
    for ci in range(viol_c.shape[0]):
        if viol_c[ci] == 0:
            continue
        for i in range(c_applies_ev_offsets[ci], c_applies_ev_offsets[ci + 1]):
            viol_ev[c_applies_ev_flat[i]] = 1
        for i in range(c_applies_res_offsets[ci], c_applies_res_offsets[ci + 1]):
            viol_res[c_applies_res_flat[i]] = 1
            has_viol_res = True

    if has_viol_res:
        for k in range(n_occs):
            ev = occ_i32[_OCC_EVENT, k]
            if viol_ev[ev] != 0:
                continue
            for s in range(occ_res_offsets[k], occ_res_offsets[k + 1]):
                r = occ_res_i32[_OR_ID, s]
                if r >= 0 and viol_res[r] != 0:
                    viol_ev[ev] = 1
                    break

    n_out = 0
    for se_i in range(occ_of_se.shape[0]):
        if se_movable_valid[se_i] != 0:
            ev = occ_i32[_OCC_EVENT, occ_of_se[se_i]]
            if viol_ev[ev] != 0:
                out_indices[n_out] = se_i
                n_out += 1
    return n_out


# ----------------------------------------------------------------- Evaluator


@dataclass
class NumbaTransaction:
    cost: Cost
    previous_solution: Solution
    previous_infeasibility: int
    previous_objective: int
    n_time_chg: int = 0
    time_chg_k: NDArray[np.int32] | None = None
    time_chg_old: NDArray[np.int32] | None = None
    n_tx_pts: int = 0
    tx_pt_idx: NDArray[np.int32] | None = None
    tx_pt_old_cost: NDArray[np.int64] | None = None
    res_journal: list[tuple[int, int, int, float]] = field(default_factory=list)
    occurrence_journal: list[tuple[int, Occurrence]] = field(default_factory=list)
    structural_target: NumbaIncrementalEvaluator | None = None
    open: bool = True


class NumbaIncrementalEvaluator:
    """Numba-accelerated drop-in replacement for `IncrementalEvaluator`."""

    def __init__(self, instance: Instance, solution: Solution) -> None:
        self._instance = instance
        self._compiled = compile_instance(instance)
        self._index = self._compiled.index
        self._active_tx: NumbaTransaction | None = None
        self._scratch_eval: NumbaIncrementalEvaluator | None = None
        self.rebuild(solution)

    def rebuild(self, solution: Solution) -> None:
        c = self._compiled
        self._active_tx = None
        self._solution = solution
        self._occurrences = resolve_occurrences(self._instance, solution)
        n_occs = len(self._occurrences)
        self._n_occs = n_occs

        ev_occs_lists: list[list[int]] = [[] for _ in range(c.n_events)]
        for k, occ in enumerate(self._occurrences):
            ev_occs_lists[c.ev_id_to_idx[occ.event_ref]].append(k)
        self._ev_occs_offsets, self._ev_occs_flat = _build_csr(ev_occs_lists)
        self._occ_of_solution_event = self._map_solution_events(solution)
        self._occ_of_se_arr = np.array(self._occ_of_solution_event, dtype=np.int32)
        self._se_movable = np.array(
            [
                1 if (se.time_ref is not None and se.duration is not None) else 0
                for se in solution.events
            ],
            dtype=np.uint8,
        )
        self._movable_indices: tuple[int, ...] = tuple(
            int(i) for i in np.flatnonzero(self._se_movable)
        )
        valid_durs = {
            d for d, arr in c.valid_start_indices_by_dur.items() if arr.shape[0] > 0
        }
        self._se_movable_valid = np.array(
            [
                1
                if (
                    se.time_ref is not None
                    and se.duration is not None
                    and se.duration in valid_durs
                )
                else 0
                for se in solution.events
            ],
            dtype=np.uint8,
        )
        self._viol_c_buf = np.zeros(max(1, c.n_constraints), dtype=np.uint8)
        self._viol_ev_buf = np.zeros(max(1, c.n_events), dtype=np.uint8)
        self._viol_res_buf = np.zeros(max(1, c.n_resources), dtype=np.uint8)

        self._occ_i32 = np.empty((3, max(1, n_occs)), dtype=np.int32)
        res_offsets = np.zeros(n_occs + 1, dtype=np.int32)
        total_slots = 0
        for k, occ in enumerate(self._occurrences):
            self._occ_i32[_OCC_EVENT, k] = c.ev_id_to_idx[occ.event_ref]
            self._occ_i32[_OCC_TIME, k] = (
                c.time_id_to_idx[occ.time_ref] if occ.time_ref is not None else -1
            )
            self._occ_i32[_OCC_DUR, k] = occ.duration
            total_slots += len(occ.resource_assignments)
            res_offsets[k + 1] = total_slots

        self._occ_res_offsets = res_offsets
        self._occ_res_i32 = np.empty((2, max(1, total_slots)), dtype=np.int32)
        self._occ_res_workloads = np.empty(max(1, total_slots), dtype=np.float64)

        wl_lists: list[list[int]] = [[] for _ in range(c.n_wl_resources)]
        s_pos = 0
        for k, occ in enumerate(self._occurrences):
            ev_def = c.events_by_id[occ.event_ref]
            seen_wl: set[int] = set()
            for role, r_ref in occ.resource_assignments:
                r_i = c.res_id_to_idx[r_ref] if r_ref is not None else -1
                self._occ_res_i32[_OR_ID, s_pos] = r_i
                self._occ_res_i32[_OR_ROLE, s_pos] = c.role_to_idx.get(role, -1)
                if c.has_limit_workload and r_i >= 0:
                    self._occ_res_workloads[s_pos] = _event_resource_workload(
                        ev_def, role, r_ref
                    )
                    slot = int(c.wl_res_to_slot[r_i])
                    if slot >= 0 and slot not in seen_wl:
                        seen_wl.add(slot)
                        wl_lists[slot].append(k)
                else:
                    self._occ_res_workloads[s_pos] = 0.0
                s_pos += 1

        if c.has_limit_workload:
            self._wl_res_occ_counts = np.array(
                [len(lst) for lst in wl_lists], dtype=np.int32
            )
            self._wl_res_occs = np.full(
                (c.n_wl_resources, max(1, n_occs)), -1, dtype=np.int32
            )
            for slot, lst in enumerate(wl_lists):
                if lst:
                    self._wl_res_occs[slot, : len(lst)] = lst
        else:
            self._wl_res_occ_counts = np.zeros(1, dtype=np.int32)
            self._wl_res_occs = np.zeros((1, 1), dtype=np.int32)

        self._busy = np.zeros(
            (max(1, c.n_resources), max(1, c.n_times)), dtype=np.int32
        )
        self._point_cost = np.zeros(max(1, c.n_points), dtype=np.int64)
        self._dirty_stamp = np.zeros(max(1, c.n_points), dtype=np.int64)
        self._dirty_list = np.empty(max(1, c.n_points), dtype=np.int32)
        self._res_seen_stamp = np.zeros(max(1, c.n_resources), dtype=np.int64)
        self._scratch_time = np.zeros((5, max(4, c.n_times)), dtype=np.int64)

        self._chg_k = np.empty(max(1, n_occs), dtype=np.int32)
        self._chg_new_t = np.empty(max(1, n_occs), dtype=np.int32)
        self._chg_old_t = np.empty(max(1, n_occs), dtype=np.int32)
        self._tx_pt_idx = np.empty(max(1, c.n_points), dtype=np.int32)
        self._tx_pt_old_cost = np.empty(max(1, c.n_points), dtype=np.int64)
        self._clash_se_buf = np.empty(max(1, len(solution.events)), dtype=np.int32)
        self._clash_time_buf = np.empty(max(1, c.n_times), dtype=np.int32)

        self._pt_base_dev = np.zeros(max(1, c.n_points), dtype=np.int64)
        self._pt_base_aux = np.zeros(max(1, c.n_points), dtype=np.int32)
        self._pt_tg_off = np.zeros(max(1, c.n_points), dtype=np.int32)
        self._probe_tg_vals = np.zeros(c.probe_tg_buf_size, dtype=np.int32)
        self._probe_cand_buf = np.empty(max(1, c.n_times), dtype=np.int32)

        self._outer_dirty_stamp = np.zeros(max(1, c.n_points), dtype=np.int64)
        self._outer_d_st = 0
        self._outer_tx_pt_idx = np.empty(max(1, c.n_points), dtype=np.int32)
        self._outer_tx_pt_old_cost = np.empty(max(1, c.n_points), dtype=np.int64)
        self._ruin_orig_k = np.empty(max(1, n_occs), dtype=np.int32)
        self._ruin_orig_t = np.empty(max(1, n_occs), dtype=np.int32)

        self._infeasibility, self._objective = _rebuild_all_njit(
            n_occs,
            c.n_times,
            c.n_points,
            c.pt_i32,
            c.pt_weight_mult,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._occ_res_workloads,
            c.ev_duration,
            self._ev_occs_offsets,
            self._ev_occs_flat,
            self._busy,
            self._point_cost,
            c.wl_res_to_slot,
            self._wl_res_occ_counts,
            self._wl_res_occs,
            c.static_csr_flat,
            c.tg_times_offsets,
            c.eg_members_offsets,
            c.time_masks,
            c.c_i32,
            c.c_spread_i32,
            c.c_res_masks,
            c.pair_i32,
            self._res_seen_stamp,
            self._scratch_time,
        )

    def _map_solution_events(self, solution: Solution) -> tuple[int, ...]:
        positions_by_ref: dict[str, list[int]] = {}
        for position, se in enumerate(solution.events):
            positions_by_ref.setdefault(se.event_ref, []).append(position)

        mapping = [0] * len(solution.events)
        occurrence = 0
        for event_def in self._instance.events:
            matching = positions_by_ref.get(event_def.id)
            if not matching:
                occurrence += 1
                continue
            for position in matching:
                mapping[position] = occurrence
                occurrence += 1
        return tuple(mapping)

    @property
    def solution(self) -> Solution:
        return self._solution

    @property
    def occurrences(self) -> list[Occurrence]:
        return self._occurrences

    @property
    def cost(self) -> Cost:
        return Cost(self._infeasibility, self._objective)

    def constraint_costs(self) -> tuple[int, ...]:
        n_pts = self._compiled.n_points
        totals = np.bincount(
            self._compiled.pt_i32[:n_pts, _PT_CONSTRAINT],
            weights=self._point_cost[:n_pts],
            minlength=self._compiled.n_constraints,
        )
        return tuple(int(x) for x in totals)

    def point_costs(self) -> list[tuple[ConstraintPoints, PointId, int]]:
        """Same as IncrementalEvaluator.point_costs (used by --lns violation).
        Computed by a throwaway Python evaluator: correct, but not fast."""
        from src.incremental import IncrementalEvaluator

        return IncrementalEvaluator(self._instance, self.solution).point_costs()

    def busy_times(self, resource_ref: str) -> set[str]:
        r_i = self._compiled.res_id_to_idx.get(resource_ref)
        if r_i is None:
            return set()
        time_ids = self._compiled.index.time_ids
        row = self._busy[r_i]
        return {time_ids[t] for t in range(self._compiled.n_times) if row[t] > 0}

    def _freeze_active_tx(self) -> None:
        prev = self._active_tx
        if prev is not None and prev.open:
            if prev.time_chg_k is not None:
                prev.time_chg_k = prev.time_chg_k.copy()
            if prev.time_chg_old is not None:
                prev.time_chg_old = prev.time_chg_old.copy()
            if prev.tx_pt_idx is not None:
                prev.tx_pt_idx = prev.tx_pt_idx.copy()
            if prev.tx_pt_old_cost is not None:
                prev.tx_pt_old_cost = prev.tx_pt_old_cost.copy()
            self._active_tx = None

    def _changed_occurrences(self, candidate: Solution) -> list[tuple[int, Occurrence]]:
        current = self._solution.events
        cand_events = candidate.events
        if len(cand_events) != len(current):
            raise StructuralChangeError(
                "candidate has a different number of solution events"
            )

        changed: list[tuple[int, Occurrence]] = []
        occ_map = self._occ_of_solution_event
        occs = self._occurrences
        events_by_id = self._compiled.events_by_id
        for position, new_event in enumerate(cand_events):
            old_event = current[position]
            if old_event is new_event:
                continue
            if old_event.event_ref != new_event.event_ref:
                raise StructuralChangeError(
                    f"candidate changes the event at position {position}"
                )
            if old_event == new_event:
                continue
            k = occ_map[position]
            old_occ = occs[k]
            if (
                old_event.duration == new_event.duration
                and old_event.resources is new_event.resources
                and new_event.time_ref is not None
            ):
                if new_event.time_ref != old_occ.time_ref:
                    changed.append(
                        (
                            k,
                            Occurrence(
                                event_ref=old_occ.event_ref,
                                duration=old_occ.duration,
                                time_ref=new_event.time_ref,
                                resource_assignments=old_occ.resource_assignments,
                            ),
                        )
                    )
            else:
                event_def = events_by_id[new_event.event_ref]
                occurrence = resolve_occurrence(event_def, new_event)
                if occurrence != old_occ:
                    changed.append((k, occurrence))
        return changed

    def evaluate(self, candidate: Solution) -> NumbaTransaction:  # noqa: C901
        self._freeze_active_tx()
        c = self._compiled
        changed = self._changed_occurrences(candidate)
        tx = NumbaTransaction(
            cost=self.cost,
            previous_solution=self._solution,
            previous_infeasibility=self._infeasibility,
            previous_objective=self._objective,
        )
        if not changed:
            self._solution = candidate
            return tx

        # Check if any occurrence changed resources or duration (resource_reassign)
        res_or_dur_changed = False
        for k, new_occ in changed:
            old_occ = self._occurrences[k]
            if new_occ.duration != old_occ.duration:
                raise StructuralChangeError("occurrence duration changed")
            if new_occ.resource_assignments != old_occ.resource_assignments:
                if len(new_occ.resource_assignments) != len(
                    old_occ.resource_assignments
                ):
                    raise StructuralChangeError("resource slot count changed")
                res_or_dur_changed = True

        n_chg = len(changed)
        if not res_or_dur_changed:
            t_map = c.time_id_to_idx
            occs = self._occurrences
            occ_i32 = self._occ_i32
            chg_k = self._chg_k
            chg_old_t = self._chg_old_t
            chg_new_t = self._chg_new_t
            journal = tx.occurrence_journal
            for i, (k, new_occ) in enumerate(changed):
                old_occ = occs[k]
                journal.append((k, old_occ))
                occs[k] = new_occ
                chg_k[i] = k
                chg_old_t[i] = occ_i32[_OCC_TIME, k]
                chg_new_t[i] = (
                    t_map[new_occ.time_ref] if new_occ.time_ref is not None else -1
                )
            new_inf, new_obj, n_tx_pts = _apply_time_changes_and_rescore_njit(
                chg_k,
                chg_new_t,
                n_chg,
                self._infeasibility,
                self._objective,
                c.n_times,
                c.pt_i32,
                c.pt_weight_mult,
                occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                self._occ_res_workloads,
                c.ev_duration,
                self._ev_occs_offsets,
                self._ev_occs_flat,
                c.ev_points_offsets,
                c.ev_points_flat,
                c.res_points_offsets,
                c.res_points_flat,
                self._busy,
                self._point_cost,
                c.wl_res_to_slot,
                self._wl_res_occ_counts,
                self._wl_res_occs,
                c.static_csr_flat,
                c.tg_times_offsets,
                c.eg_members_offsets,
                c.time_masks,
                c.c_i32,
                c.c_spread_i32,
                c.c_res_masks,
                c.pair_i32,
                self._dirty_stamp,
                self._dirty_list,
                self._tx_pt_idx,
                self._tx_pt_old_cost,
                self._res_seen_stamp,
                self._scratch_time,
            )
            tx.n_time_chg = n_chg
            tx.time_chg_k = chg_k[:n_chg]
            tx.time_chg_old = chg_old_t[:n_chg]
            tx.n_tx_pts = n_tx_pts
            tx.tx_pt_idx = self._tx_pt_idx[:n_tx_pts]
            tx.tx_pt_old_cost = self._tx_pt_old_cost[:n_tx_pts]
            self._active_tx = tx
            self._infeasibility = new_inf
            self._objective = new_obj
            self._solution = candidate
            tx.cost = self.cost
            return tx

        # General path when resources changed (e.g. resource_reassign_move)
        self._scratch_time[_ST_CTR, 3] += 1
        d_st = int(self._scratch_time[_ST_CTR, 3])
        n_dirty = 0
        for i, (k, new_occ) in enumerate(changed):
            old_occ = self._occurrences[k]
            n_dirty = _collect_dirty_for_occ_njit(
                k,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                c.ev_points_offsets,
                c.ev_points_flat,
                c.res_points_offsets,
                c.res_points_flat,
                self._dirty_stamp,
                self._dirty_list,
                d_st,
                n_dirty,
            )
            _apply_occupancy_njit(
                k,
                -1,
                c.n_times,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                self._busy,
            )
            tx.occurrence_journal.append((k, old_occ))
            self._occurrences[k] = new_occ
            self._chg_k[i] = k
            self._chg_old_t[i] = self._occ_i32[_OCC_TIME, k]
            self._occ_i32[_OCC_TIME, k] = (
                c.time_id_to_idx[new_occ.time_ref]
                if new_occ.time_ref is not None
                else -1
            )
            s_base = int(self._occ_res_offsets[k])
            ev_def = c.events_by_id[new_occ.event_ref]
            for j, (role, r_ref) in enumerate(new_occ.resource_assignments):
                s = s_base + j
                old_r = int(self._occ_res_i32[_OR_ID, s])
                old_role = int(self._occ_res_i32[_OR_ROLE, s])
                old_wl = float(self._occ_res_workloads[s])
                new_r = c.res_id_to_idx[r_ref] if r_ref is not None else -1
                new_role = c.role_to_idx.get(role, -1)
                new_wl = (
                    _event_resource_workload(ev_def, role, r_ref)
                    if (c.has_limit_workload and new_r >= 0)
                    else 0.0
                )
                if old_r != new_r or old_role != new_role or old_wl != new_wl:
                    tx.res_journal.append((s, old_r, old_role, old_wl))
                    self._occ_res_i32[_OR_ID, s] = new_r
                    self._occ_res_i32[_OR_ROLE, s] = new_role
                    self._occ_res_workloads[s] = new_wl
                    if c.has_limit_workload:
                        if old_r >= 0:
                            old_slot = int(c.wl_res_to_slot[old_r])
                            if old_slot >= 0:
                                self._remove_wl_occ(old_slot, k, old_r)
                        if new_r >= 0:
                            new_slot = int(c.wl_res_to_slot[new_r])
                            if new_slot >= 0:
                                self._add_wl_occ(new_slot, k)
            _apply_occupancy_njit(
                k,
                +1,
                c.n_times,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                self._busy,
            )
            n_dirty = _collect_dirty_for_occ_njit(
                k,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                c.ev_points_offsets,
                c.ev_points_flat,
                c.res_points_offsets,
                c.res_points_flat,
                self._dirty_stamp,
                self._dirty_list,
                d_st,
                n_dirty,
            )

        tx.n_time_chg = n_chg
        tx.time_chg_k = self._chg_k[:n_chg]
        tx.time_chg_old = self._chg_old_t[:n_chg]

        n_tx_pts = 0
        for di in range(n_dirty):
            p = int(self._dirty_list[di])
            old_c = int(self._point_cost[p])
            new_c = int(
                _point_cost_njit(
                    p,
                    c.n_times,
                    c.pt_i32,
                    c.pt_weight_mult,
                    self._occ_i32,
                    self._occ_res_offsets,
                    self._occ_res_i32,
                    self._occ_res_workloads,
                    c.ev_duration,
                    self._ev_occs_offsets,
                    self._ev_occs_flat,
                    self._busy,
                    c.wl_res_to_slot,
                    self._wl_res_occ_counts,
                    self._wl_res_occs,
                    c.static_csr_flat,
                    c.tg_times_offsets,
                    c.eg_members_offsets,
                    c.time_masks,
                    c.c_i32,
                    c.c_spread_i32,
                    c.c_res_masks,
                    c.pair_i32,
                    self._res_seen_stamp,
                    self._scratch_time,
                )
            )
            if new_c != old_c:
                self._tx_pt_idx[n_tx_pts] = p
                self._tx_pt_old_cost[n_tx_pts] = old_c
                n_tx_pts += 1
                self._point_cost[p] = new_c
                diff = new_c - old_c
                if c.pt_i32[p, _PT_REQUIRED] != 0:
                    self._infeasibility += diff
                else:
                    self._objective += diff

        tx.n_tx_pts = n_tx_pts
        tx.tx_pt_idx = self._tx_pt_idx[:n_tx_pts]
        tx.tx_pt_old_cost = self._tx_pt_old_cost[:n_tx_pts]
        self._active_tx = tx
        self._solution = candidate
        tx.cost = self.cost
        return tx

    def evaluate_structural(self, candidate: Solution) -> NumbaTransaction:
        """Score a candidate that changed structure (e.g. split_resize) without
        mutating `self`, staging the rebuilt state for O(1) swap on accept."""
        scratch = self._scratch_eval
        if scratch is None:
            scratch = NumbaIncrementalEvaluator(self._instance, candidate)
            self._scratch_eval = scratch
        else:
            scratch.rebuild(candidate)
        return NumbaTransaction(
            cost=scratch.cost,
            previous_solution=self._solution,
            previous_infeasibility=self._infeasibility,
            previous_objective=self._objective,
            structural_target=scratch,
        )

    def _swap_state(self, other: NumbaIncrementalEvaluator) -> None:
        attrs = (
            "_solution",
            "_occurrences",
            "_n_occs",
            "_ev_occs_offsets",
            "_ev_occs_flat",
            "_occ_of_solution_event",
            "_occ_of_se_arr",
            "_se_movable",
            "_movable_indices",
            "_se_movable_valid",
            "_occ_i32",
            "_occ_res_offsets",
            "_occ_res_i32",
            "_occ_res_workloads",
            "_wl_res_occ_counts",
            "_wl_res_occs",
            "_busy",
            "_point_cost",
            "_dirty_stamp",
            "_dirty_list",
            "_chg_k",
            "_chg_new_t",
            "_chg_old_t",
            "_clash_se_buf",
            "_outer_dirty_stamp",
            "_outer_d_st",
            "_ruin_orig_k",
            "_ruin_orig_t",
            "_infeasibility",
            "_objective",
        )
        for name in attrs:
            a_val = getattr(self, name)
            b_val = getattr(other, name)
            setattr(self, name, b_val)
            setattr(other, name, a_val)
        self._active_tx = None
        other._active_tx = None

    def _add_wl_occ(self, slot: int, k: int) -> None:
        cnt = int(self._wl_res_occ_counts[slot])
        row = self._wl_res_occs[slot]
        for i in range(cnt):
            if row[i] == k:
                return
        row[cnt] = k
        self._wl_res_occ_counts[slot] = cnt + 1

    def _remove_wl_occ(self, slot: int, k: int, res_idx: int) -> None:
        s0 = int(self._occ_res_offsets[k])
        s1 = int(self._occ_res_offsets[k + 1])
        for s in range(s0, s1):
            if self._occ_res_i32[_OR_ID, s] == res_idx:
                return
        cnt = int(self._wl_res_occ_counts[slot])
        row = self._wl_res_occs[slot]
        for i in range(cnt):
            if row[i] == k:
                row[i] = row[cnt - 1]
                self._wl_res_occ_counts[slot] = cnt - 1
                return

    def accept(self, transaction: NumbaTransaction) -> None:
        if not transaction.open:
            raise ValueError("transaction is already finished")
        if transaction.structural_target is not None:
            self._swap_state(transaction.structural_target)
        elif transaction is self._active_tx:
            self._active_tx = None
        transaction.open = False

    def _rollback_resource_changes(  # noqa: C901
        self, transaction: NumbaTransaction
    ) -> None:
        c = self._compiled
        assert transaction.time_chg_k is not None
        assert transaction.time_chg_old is not None
        for i in range(transaction.n_time_chg - 1, -1, -1):
            k = int(transaction.time_chg_k[i])
            _apply_occupancy_njit(
                k,
                -1,
                c.n_times,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                self._busy,
            )
            self._occ_i32[_OCC_TIME, k] = int(transaction.time_chg_old[i])
        for s, old_r, old_role, old_wl in reversed(transaction.res_journal):
            cur_r = int(self._occ_res_i32[_OR_ID, s])
            self._occ_res_i32[_OR_ID, s] = old_r
            self._occ_res_i32[_OR_ROLE, s] = old_role
            self._occ_res_workloads[s] = old_wl
            if c.has_limit_workload:
                k_owner = (
                    int(np.searchsorted(self._occ_res_offsets, s, side="right")) - 1
                )
                if cur_r >= 0:
                    cur_slot = int(c.wl_res_to_slot[cur_r])
                    if cur_slot >= 0:
                        self._remove_wl_occ(cur_slot, k_owner, cur_r)
                if old_r >= 0:
                    old_slot = int(c.wl_res_to_slot[old_r])
                    if old_slot >= 0:
                        self._add_wl_occ(old_slot, k_owner)
        for i in range(transaction.n_time_chg - 1, -1, -1):
            k = int(transaction.time_chg_k[i])
            _apply_occupancy_njit(
                k,
                +1,
                c.n_times,
                self._occ_i32,
                self._occ_res_offsets,
                self._occ_res_i32,
                self._busy,
            )
        if transaction.n_tx_pts > 0:
            assert transaction.tx_pt_idx is not None
            assert transaction.tx_pt_old_cost is not None
            for i in range(transaction.n_tx_pts):
                self._point_cost[transaction.tx_pt_idx[i]] = transaction.tx_pt_old_cost[
                    i
                ]

    def rollback(self, transaction: NumbaTransaction) -> None:
        if not transaction.open:
            raise ValueError("transaction is already finished")
        if transaction.structural_target is not None:
            transaction.open = False
            return
        c = self._compiled
        for k, occ in reversed(transaction.occurrence_journal):
            self._occurrences[k] = occ

        if not transaction.res_journal:
            if transaction.n_time_chg > 0:
                assert transaction.time_chg_k is not None
                assert transaction.time_chg_old is not None
                _rollback_time_changes_njit(
                    transaction.time_chg_k,
                    transaction.time_chg_old,
                    transaction.n_time_chg,
                    c.n_times,
                    self._occ_i32,
                    self._occ_res_offsets,
                    self._occ_res_i32,
                    self._busy,
                    self._point_cost,
                    transaction.tx_pt_idx
                    if transaction.tx_pt_idx is not None
                    else self._tx_pt_idx,
                    transaction.tx_pt_old_cost
                    if transaction.tx_pt_old_cost is not None
                    else self._tx_pt_old_cost,
                    transaction.n_tx_pts,
                )
        else:
            self._rollback_resource_changes(transaction)

        self._solution = transaction.previous_solution
        self._infeasibility = transaction.previous_infeasibility
        self._objective = transaction.previous_objective
        if transaction is self._active_tx:
            self._active_tx = None
        transaction.open = False

    def probe(self, candidate: Solution) -> Cost:
        record_probes(1)
        try:
            tx = self.evaluate(candidate)
        except StructuralChangeError:
            return NumbaIncrementalEvaluator(self._instance, candidate).cost
        cost = tx.cost
        self.rollback(tx)
        return cost

    def commit(self, candidate: Solution) -> Cost:
        try:
            tx = self.evaluate(candidate)
        except StructuralChangeError:
            self.rebuild(candidate)
            return self.cost
        self.accept(tx)
        return tx.cost

    # ------------------------------------------------- Batch Numba operations

    def _run_batch_probe(
        self,
        k: int,
        cand_arr: NDArray[np.int32],
        n_cands: int,
        base_inf: int,
        base_obj: int,
        commit_best: bool,
        outer_d_st: int,
        n_outer_pts: int,
    ) -> tuple[int, int, int, int, int]:
        record_probes(n_cands)
        c = self._compiled
        return _batch_probe_times_njit(
            k,
            cand_arr,
            n_cands,
            base_inf,
            base_obj,
            c.n_times,
            c.pt_i32,
            c.pt_weight_mult,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._occ_res_workloads,
            c.ev_duration,
            self._ev_occs_offsets,
            self._ev_occs_flat,
            c.ev_points_offsets,
            c.ev_points_flat,
            c.res_points_offsets,
            c.res_points_flat,
            self._busy,
            self._point_cost,
            c.wl_res_to_slot,
            self._wl_res_occ_counts,
            self._wl_res_occs,
            c.static_csr_flat,
            c.tg_times_offsets,
            c.eg_members_offsets,
            c.time_masks,
            c.c_i32,
            c.c_spread_i32,
            c.c_res_masks,
            c.pair_i32,
            self._dirty_stamp,
            self._dirty_list,
            self._res_seen_stamp,
            self._scratch_time,
            self._pt_base_dev,
            self._pt_base_aux,
            self._pt_tg_off,
            self._probe_tg_vals,
            commit_best,
            self._outer_dirty_stamp,
            outer_d_st,
            self._outer_tx_pt_idx,
            self._outer_tx_pt_old_cost,
            n_outer_pts,
        )

    def probe_best_time(
        self, solution_event_index: int, candidate_time_ids: Sequence[str]
    ) -> str:
        """Returns the time_ref from `candidate_time_ids` minimizing total_cost
        when `solution.events[solution_event_index]` is moved there (ties broken
        by earliest entry, matching `_best_time_for_event`)."""
        c = self._compiled
        k = self._occ_of_solution_event[solution_event_index]
        t_map = c.time_id_to_idx
        n_cands = len(candidate_time_ids)
        cand_buf = self._probe_cand_buf
        for ci, t_id in enumerate(candidate_time_ids):
            cand_buf[ci] = t_map[t_id]
        best_ci, _, _, _, _ = self._run_batch_probe(
            k,
            cand_buf,
            n_cands,
            self._infeasibility,
            self._objective,
            False,
            0,
            0,
        )
        return candidate_time_ids[best_ci]

    def probe_best_time_from_valid(
        self,
        solution_event_index: int,
        rng: random.Random | None,
        max_probe: int | None,
    ) -> str:
        """Fast path for `_best_time_for_event`: avoids building string lists."""
        c = self._compiled
        k = self._occ_of_solution_event[solution_event_index]
        dur = int(self._occ_i32[_OCC_DUR, k])
        valid_arr = c.valid_start_indices_by_dur[dur]
        n_valid = int(valid_arr.shape[0])
        if n_valid == 0:
            ev_ref = self._solution.events[solution_event_index].event_ref
            raise ValueError(f"event {ev_ref!r} has no valid start time")
        if max_probe is not None and rng is not None and n_valid > max_probe:
            sample_pos = rng.sample(range(n_valid), max_probe)
            cand_buf = self._probe_cand_buf
            for ci, pos in enumerate(sample_pos):
                cand_buf[ci] = valid_arr[pos]
            best_ci, _, _, _, _ = self._run_batch_probe(
                k,
                cand_buf,
                max_probe,
                self._infeasibility,
                self._objective,
                False,
                0,
                0,
            )
            return c.index.time_ids[int(cand_buf[best_ci])]
        best_ci, _, _, _, _ = self._run_batch_probe(
            k,
            valid_arr,
            n_valid,
            self._infeasibility,
            self._objective,
            False,
            0,
            0,
        )
        return c.index.time_ids[int(valid_arr[best_ci])]

    def probe_best_common_start(
        self,
        indices: Sequence[int],
        candidate_time_ids: Sequence[str],
    ) -> str:
        """Return the time_ref from `candidate_time_ids` minimizing total_cost
        when every piece in `indices` moves to that common start."""
        c = self._compiled
        n_chg = len(indices)
        n_cands = len(candidate_time_ids)
        record_probes(n_cands)

        occ_map = self._occ_of_solution_event
        chg_k = self._chg_k
        for j, se_i in enumerate(indices):
            chg_k[j] = occ_map[se_i]

        t_map = c.time_id_to_idx
        cand_buf = (
            self._probe_cand_buf
            if n_cands <= self._probe_cand_buf.shape[0]
            else np.empty(n_cands, dtype=np.int32)
        )
        for ci, t_id in enumerate(candidate_time_ids):
            cand_buf[ci] = t_map[t_id]

        best_ci = _batch_probe_common_start_njit(
            chg_k,
            self._chg_new_t,
            self._chg_old_t,
            n_chg,
            cand_buf,
            n_cands,
            self._infeasibility,
            self._objective,
            c.n_times,
            c.pt_i32,
            c.pt_weight_mult,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._occ_res_workloads,
            c.ev_duration,
            self._ev_occs_offsets,
            self._ev_occs_flat,
            c.ev_points_offsets,
            c.ev_points_flat,
            c.res_points_offsets,
            c.res_points_flat,
            self._busy,
            self._point_cost,
            c.wl_res_to_slot,
            self._wl_res_occ_counts,
            self._wl_res_occs,
            c.static_csr_flat,
            c.tg_times_offsets,
            c.eg_members_offsets,
            c.time_masks,
            c.c_i32,
            c.c_spread_i32,
            c.c_res_masks,
            c.pair_i32,
            self._dirty_stamp,
            self._dirty_list,
            self._tx_pt_idx,
            self._tx_pt_old_cost,
            self._res_seen_stamp,
            self._scratch_time,
        )
        return candidate_time_ids[best_ci]

    def ruin_and_recreate_solution(
        self,
        solution: Solution,
        rng: random.Random,
        max_probe: int | None,
        ruin_fraction: float,
        ruin_min: int,
        ruin_max: int,
    ) -> Solution:
        """Execute `ruin_and_recreate` directly on internal Numba buffers with
        O(k) journaled rollback, eliminating clone(), intermediate Solution
        objects, and redundant commit() scans."""
        if solution is not self._solution:
            raise ValueError("solution mismatch")
        movable = self._movable_indices
        if not movable:
            raise ValueError(
                "cannot apply ruin-and-recreate: no solution event has a time to "
                "reassign"
            )

        c = self._compiled
        n_movable = len(movable)
        ruin_target = max(ruin_min, round(n_movable * ruin_fraction))
        k_ruin = min(n_movable, ruin_max, ruin_target)
        ruined_indices = rng.sample(movable, k_ruin)

        occ_map = self._occ_of_solution_event
        occ_i32 = self._occ_i32
        t_map = c.time_id_to_idx
        valid_ids_by_dur = c.valid_start_ids_by_dur
        valid_idx_by_dur = c.valid_start_indices_by_dur
        events = solution.events

        chg_k = self._chg_k
        chg_new_t = self._chg_new_t
        orig_k = self._ruin_orig_k
        orig_t = self._ruin_orig_t

        for m, se_i in enumerate(ruined_indices):
            se = events[se_i]
            assert se.duration is not None
            cands = valid_ids_by_dur.get(se.duration)
            if not cands:
                raise ValueError(f"event {se.event_ref!r} has no valid start time")
            t_ref = rng.choice(cands)
            k_occ = occ_map[se_i]
            chg_k[m] = k_occ
            chg_new_t[m] = t_map[t_ref]
            orig_k[m] = k_occ
            orig_t[m] = occ_i32[_OCC_TIME, k_occ]

        recreate_order = list(ruined_indices)
        rng.shuffle(recreate_order)

        saved_inf = self._infeasibility
        saved_obj = self._objective

        cur_inf, cur_obj, n_step_pts = _apply_time_changes_and_rescore_njit(
            chg_k,
            chg_new_t,
            k_ruin,
            saved_inf,
            saved_obj,
            c.n_times,
            c.pt_i32,
            c.pt_weight_mult,
            occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._occ_res_workloads,
            c.ev_duration,
            self._ev_occs_offsets,
            self._ev_occs_flat,
            c.ev_points_offsets,
            c.ev_points_flat,
            c.res_points_offsets,
            c.res_points_flat,
            self._busy,
            self._point_cost,
            c.wl_res_to_slot,
            self._wl_res_occ_counts,
            self._wl_res_occs,
            c.static_csr_flat,
            c.tg_times_offsets,
            c.eg_members_offsets,
            c.time_masks,
            c.c_i32,
            c.c_spread_i32,
            c.c_res_masks,
            c.pair_i32,
            self._dirty_stamp,
            self._dirty_list,
            self._tx_pt_idx,
            self._tx_pt_old_cost,
            self._res_seen_stamp,
            self._scratch_time,
        )

        self._outer_d_st += 1
        outer_d_st = self._outer_d_st
        outer_stamp = self._outer_dirty_stamp
        outer_idx = self._outer_tx_pt_idx
        outer_old = self._outer_tx_pt_old_cost
        if n_step_pts > 0:
            pts_slice = self._tx_pt_idx[:n_step_pts]
            outer_stamp[pts_slice] = outer_d_st
            outer_idx[:n_step_pts] = pts_slice
            outer_old[:n_step_pts] = self._tx_pt_old_cost[:n_step_pts]
        n_outer_pts = n_step_pts

        cand_buf = self._probe_cand_buf
        for se_i in recreate_order:
            k_occ = occ_map[se_i]
            dur = int(occ_i32[_OCC_DUR, k_occ])
            valid_arr = valid_idx_by_dur[dur]
            n_valid = int(valid_arr.shape[0])
            if max_probe is not None and n_valid > max_probe:
                sample_pos = rng.sample(range(n_valid), max_probe)
                for ci, pos in enumerate(sample_pos):
                    cand_buf[ci] = valid_arr[pos]
                _, _, cur_inf, cur_obj, n_outer_pts = self._run_batch_probe(
                    k_occ,
                    cand_buf,
                    max_probe,
                    cur_inf,
                    cur_obj,
                    True,
                    outer_d_st,
                    n_outer_pts,
                )
            else:
                _, _, cur_inf, cur_obj, n_outer_pts = self._run_batch_probe(
                    k_occ,
                    valid_arr,
                    n_valid,
                    cur_inf,
                    cur_obj,
                    True,
                    outer_d_st,
                    n_outer_pts,
                )

        time_ids = c.index.time_ids
        new_events = list(events)
        for m, se_i in enumerate(ruined_indices):
            final_t_idx = int(occ_i32[_OCC_TIME, orig_k[m]])
            new_events[se_i] = replace(new_events[se_i], time_ref=time_ids[final_t_idx])

        _rollback_time_changes_njit(
            orig_k,
            orig_t,
            k_ruin,
            c.n_times,
            occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._busy,
            self._point_cost,
            outer_idx,
            outer_old,
            n_outer_pts,
        )
        self._infeasibility = saved_inf
        self._objective = saved_obj
        return replace(solution, events=new_events)

    def repair_clash_best_time(
        self,
        solution_event_index: int,
        rng: random.Random,
        max_probe: int | None,
    ) -> str:
        """Combined min-clash filtering + total-cost tie-breaking in int32."""
        c = self._compiled
        k = self._occ_of_solution_event[solution_event_index]
        dur = int(self._occ_i32[_OCC_DUR, k])
        valid_arr = c.valid_start_indices_by_dur[dur]
        if valid_arr.shape[0] == 0:
            ev_ref = self._solution.events[solution_event_index].event_ref
            raise ValueError(f"event {ev_ref!r} has no valid start time")
        n_best = _min_clash_candidates_njit(
            k,
            valid_arr,
            c.n_times,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            c.watched_res_mask,
            self._busy,
            self._clash_time_buf,
        )
        best_buf = self._clash_time_buf
        if n_best == 1:
            record_probes(1)
            return c.index.time_ids[int(best_buf[0])]
        if max_probe is not None and n_best > max_probe:
            sample_pos = rng.sample(range(n_best), max_probe)
            cand_buf = self._probe_cand_buf
            for ci, pos in enumerate(sample_pos):
                cand_buf[ci] = best_buf[pos]
            best_ci, _, _, _, _ = self._run_batch_probe(
                k,
                cand_buf,
                max_probe,
                self._infeasibility,
                self._objective,
                False,
                0,
                0,
            )
            return c.index.time_ids[int(cand_buf[best_ci])]
        best_ci, _, _, _, _ = self._run_batch_probe(
            k,
            best_buf,
            n_best,
            self._infeasibility,
            self._objective,
            False,
            0,
            0,
        )
        return c.index.time_ids[int(best_buf[best_ci])]

    def has_watched_resources(self) -> bool:
        return bool(np.any(self._compiled.watched_res_mask))

    def clone(self) -> NumbaIncrementalEvaluator:
        c = self._compiled
        other = object.__new__(NumbaIncrementalEvaluator)
        other._instance = self._instance
        other._compiled = c
        other._index = self._index
        other._active_tx = None
        other._scratch_eval = None
        other._solution = self._solution
        other._occurrences = list(self._occurrences)
        other._n_occs = self._n_occs
        other._ev_occs_offsets = self._ev_occs_offsets
        other._ev_occs_flat = self._ev_occs_flat
        other._occ_of_solution_event = self._occ_of_solution_event
        other._occ_of_se_arr = self._occ_of_se_arr
        other._se_movable = self._se_movable
        other._movable_indices = self._movable_indices
        other._se_movable_valid = self._se_movable_valid
        other._viol_c_buf = np.zeros(max(1, c.n_constraints), dtype=np.uint8)
        other._viol_ev_buf = np.zeros(max(1, c.n_events), dtype=np.uint8)
        other._viol_res_buf = np.zeros(max(1, c.n_resources), dtype=np.uint8)
        other._occ_i32 = self._occ_i32.copy()
        other._occ_res_offsets = self._occ_res_offsets
        other._occ_res_i32 = self._occ_res_i32.copy()
        other._occ_res_workloads = self._occ_res_workloads.copy()
        if c.has_limit_workload:
            other._wl_res_occ_counts = self._wl_res_occ_counts.copy()
            other._wl_res_occs = self._wl_res_occs.copy()
        else:
            other._wl_res_occ_counts = self._wl_res_occ_counts
            other._wl_res_occs = self._wl_res_occs
        other._busy = self._busy.copy()
        other._point_cost = self._point_cost.copy()
        other._infeasibility = self._infeasibility
        other._objective = self._objective
        other._dirty_stamp = np.zeros(max(1, c.n_points), dtype=np.int64)
        other._dirty_list = np.empty(max(1, c.n_points), dtype=np.int32)
        other._res_seen_stamp = np.zeros(max(1, c.n_resources), dtype=np.int64)
        other._scratch_time = np.zeros((5, max(4, c.n_times)), dtype=np.int64)
        other._chg_k = np.empty(max(1, self._n_occs), dtype=np.int32)
        other._chg_new_t = np.empty(max(1, self._n_occs), dtype=np.int32)
        other._chg_old_t = np.empty(max(1, self._n_occs), dtype=np.int32)
        other._tx_pt_idx = np.empty(max(1, c.n_points), dtype=np.int32)
        other._tx_pt_old_cost = np.empty(max(1, c.n_points), dtype=np.int64)
        other._clash_se_buf = np.empty(
            max(1, len(self._solution.events)), dtype=np.int32
        )
        other._clash_time_buf = np.empty(max(1, c.n_times), dtype=np.int32)
        other._pt_base_dev = np.zeros(max(1, c.n_points), dtype=np.int64)
        other._pt_base_aux = np.zeros(max(1, c.n_points), dtype=np.int32)
        other._pt_tg_off = np.zeros(max(1, c.n_points), dtype=np.int32)
        other._probe_tg_vals = np.zeros(c.probe_tg_buf_size, dtype=np.int32)
        other._probe_cand_buf = np.empty(max(1, c.n_times), dtype=np.int32)
        other._outer_dirty_stamp = np.zeros(max(1, c.n_points), dtype=np.int64)
        other._outer_d_st = 0
        other._outer_tx_pt_idx = np.empty(max(1, c.n_points), dtype=np.int32)
        other._outer_tx_pt_old_cost = np.empty(max(1, c.n_points), dtype=np.int64)
        other._ruin_orig_k = np.empty(max(1, self._n_occs), dtype=np.int32)
        other._ruin_orig_t = np.empty(max(1, self._n_occs), dtype=np.int32)
        return other

    def clashing_solution_indices(self) -> list[int]:
        c = self._compiled
        if not np.any(c.watched_res_mask):
            return []
        n_out = _clashing_solution_indices_njit(
            self._occ_of_se_arr,
            self._se_movable,
            c.n_times,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            c.watched_res_mask,
            self._busy,
            self._clash_se_buf,
        )
        result: list[int] = self._clash_se_buf[:n_out].tolist()
        return result

    def min_clash_time_ids(
        self, solution_event_index: int, candidate_time_ids: Sequence[str]
    ) -> list[str]:
        c = self._compiled
        k = self._occ_of_solution_event[solution_event_index]
        t_map = c.time_id_to_idx
        n_cands = len(candidate_time_ids)
        cand_buf = self._probe_cand_buf
        for ci, t_id in enumerate(candidate_time_ids):
            cand_buf[ci] = t_map[t_id]
        n_best = _min_clash_candidates_njit(
            k,
            cand_buf[:n_cands],
            c.n_times,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            c.watched_res_mask,
            self._busy,
            self._clash_time_buf,
        )
        time_ids = c.index.time_ids
        return [time_ids[int(t_i)] for t_i in self._clash_time_buf[:n_best]]

    def movable_violating_indices(self) -> list[int]:
        c = self._compiled
        if c.n_constraints == 0 or c.n_points == 0:
            return []
        n_out = _movable_violating_indices_njit(
            c.n_points,
            self._n_occs,
            c.pt_i32,
            self._point_cost,
            c.c_applies_ev_offsets,
            c.c_applies_ev_flat,
            c.c_applies_res_offsets,
            c.c_applies_res_flat,
            self._occ_i32,
            self._occ_res_offsets,
            self._occ_res_i32,
            self._occ_of_se_arr,
            self._se_movable_valid,
            self._viol_c_buf,
            self._viol_ev_buf,
            self._viol_res_buf,
            self._clash_se_buf,
        )
        result: list[int] = self._clash_se_buf[:n_out].tolist()
        return result


@numba.njit(cache=True)
def _kempe_build_board_njit(  # noqa: C901
    n_se: int,
    n_times: int,
    n_words: int,
    max_dur: int,
    se_ev_idx: NDArray[np.int32],
    se_start_pos: NDArray[np.int32],
    se_dur: NDArray[np.int32],
    se_has_extra_res: NDArray[np.uint8],
    ev_fixed_res_masks: NDArray[np.uint64],
    se_res_masks: NDArray[np.uint64],
    fixed_res_masks: NDArray[np.uint64],
    watched_res_mask: NDArray[np.uint64],
    pref_row_of_ev_dur: NDArray[np.int32],
    pref_row_of_se: NDArray[np.int32],
    pref_table: NDArray[np.uint8],
    out_movable: NDArray[np.int32],
    slot_counts: NDArray[np.int32],
    slot_offsets: NDArray[np.int32],
    slot_cursor: NDArray[np.int32],
    out_slot_flat: NDArray[np.int32],
    out_violating: NDArray[np.int32],
    out_has_res: NDArray[np.uint8],
) -> tuple[int, int]:
    slot_counts[:] = 0
    n_movable = 0
    for i in range(n_se):
        s = se_start_pos[i]
        d = se_dur[i]
        if s < 0 or d <= 0:
            out_has_res[i] = 0
            pref_row_of_se[i] = -1
            continue
        ev_i = se_ev_idx[i]
        pref_row_of_se[i] = pref_row_of_ev_dur[ev_i, d] if d <= max_dur else -1
        out_movable[n_movable] = i
        n_movable += 1
        has_r = 0
        if se_has_extra_res[i] != 0:
            for w in range(n_words):
                m = se_res_masks[i, w] | ev_fixed_res_masks[ev_i, w]
                se_res_masks[i, w] = m
                if m != 0:
                    has_r = 1
        else:
            for w in range(n_words):
                m = ev_fixed_res_masks[ev_i, w]
                se_res_masks[i, w] = m
                if m != 0:
                    has_r = 1
        out_has_res[i] = has_r
        end = s + d
        if end > n_times:
            end = n_times
        for p in range(s, end):
            slot_counts[p] += 1

    slot_offsets[0] = 0
    for p in range(n_times):
        slot_offsets[p + 1] = slot_offsets[p] + slot_counts[p]
        slot_cursor[p] = slot_offsets[p]

    for m_idx in range(n_movable):
        i = out_movable[m_idx]
        s = se_start_pos[i]
        end = s + se_dur[i]
        if end > n_times:
            end = n_times
        for p in range(s, end):
            pos = slot_cursor[p]
            out_slot_flat[pos] = i
            slot_cursor[p] = pos + 1

    n_violating = 0
    for m_idx in range(n_movable):
        i = out_movable[m_idx]
        s = se_start_pos[i]
        end = s + se_dur[i]
        if end > n_times:
            end = n_times
        violated = False
        pr = pref_row_of_se[i]
        if pr >= 0 and pref_table[pr, s] == 0:
            violated = True

        if not violated and out_has_res[i] != 0:
            for p in range(s, end):
                for w in range(n_words):
                    if (se_res_masks[i, w] & fixed_res_masks[p, w]) != 0:
                        violated = True
                        break
                if violated:
                    break

        if not violated and out_has_res[i] != 0:
            has_watched = False
            for w in range(n_words):
                if (se_res_masks[i, w] & watched_res_mask[w]) != 0:
                    has_watched = True
                    break
            if has_watched:
                for p in range(s, end):
                    lo = slot_offsets[p]
                    hi = slot_offsets[p + 1]
                    for idx_s in range(lo, hi):
                        j = out_slot_flat[idx_s]
                        if j == i:
                            continue
                        for w in range(n_words):
                            if (
                                se_res_masks[i, w]
                                & watched_res_mask[w]
                                & se_res_masks[j, w]
                            ) != 0:
                                violated = True
                                break
                        if violated:
                            break
                    if violated:
                        break

        if violated:
            out_violating[n_violating] = i
            n_violating += 1

    return n_movable, n_violating


@numba.njit(cache=True)
def _kempe_seed_partners_njit(
    seed_i: int,
    n_times: int,
    n_words: int,
    se_start_pos: NDArray[np.int32],
    se_dur: NDArray[np.int32],
    se_res_masks: NDArray[np.uint64],
    watched_res_mask: NDArray[np.uint64],
    slot_offsets: NDArray[np.int32],
    slot_flat: NDArray[np.int32],
    seen_stamp: NDArray[np.int32],
    stamp_val: int,
    out_partners: NDArray[np.int32],
) -> int:
    has_watched = False
    for w in range(n_words):
        if (se_res_masks[seed_i, w] & watched_res_mask[w]) != 0:
            has_watched = True
            break
    if not has_watched:
        return 0
    s = se_start_pos[seed_i]
    end = s + se_dur[seed_i]
    if end > n_times:
        end = n_times
    n_out = 0
    for p in range(s, end):
        for idx_s in range(slot_offsets[p], slot_offsets[p + 1]):
            j = slot_flat[idx_s]
            if j == seed_i or seen_stamp[j] == stamp_val:
                continue
            for w in range(n_words):
                if (
                    se_res_masks[seed_i, w]
                    & watched_res_mask[w]
                    & se_res_masks[j, w]
                ) != 0:
                    seen_stamp[j] = stamp_val
                    out_partners[n_out] = j
                    n_out += 1
                    break
    return n_out


@numba.njit(cache=True)
def _kempe_can_place_njit(
    idx: int,
    new_pos: int,
    n_times: int,
    max_dur: int,
    se_dur: NDArray[np.int32],
    valid_start_mask: NDArray[np.uint8],
    pref_row_of_se: NDArray[np.int32],
    pref_table: NDArray[np.uint8],
    respect_preferred: bool,
) -> bool:
    if new_pos < 0 or new_pos >= n_times:
        return False
    d = se_dur[idx]
    if d <= 0 or d > max_dur or valid_start_mask[d, new_pos] == 0:
        return False
    if respect_preferred:
        pr = pref_row_of_se[idx]
        if pr >= 0 and pref_table[pr, new_pos] == 0:
            return False
    return True


@numba.njit(cache=True)
def _kempe_trace_chain_njit(  # noqa: C901
    seed_i: int,
    pos1: int,
    pos2: int,
    width: int,
    respect_preferred: bool,
    n_times: int,
    n_words: int,
    max_dur: int,
    se_ev_idx: NDArray[np.int32],
    se_start_pos: NDArray[np.int32],
    se_dur: NDArray[np.int32],
    se_has_res: NDArray[np.uint8],
    se_res_masks: NDArray[np.uint64],
    fixed_res_masks: NDArray[np.uint64],
    slot_offsets: NDArray[np.int32],
    slot_flat: NDArray[np.int32],
    valid_start_mask: NDArray[np.uint8],
    pref_row_of_se: NDArray[np.int32],
    pref_table: NDArray[np.uint8],
    linked_offsets: NDArray[np.int32],
    linked_flat: NDArray[np.int32],
    side_stamp: NDArray[np.int32],
    stamp_val: int,
    q_idx: NDArray[np.int32],
    q_side: NDArray[np.int8],
    out_side1: NDArray[np.int32],
    out_side2: NDArray[np.int32],
    stop_if_blocked: bool,
) -> tuple[bool, int, int, bool]:
    # With `stop_if_blocked` the trace ends at the first obstacle: for a
    # caller that throws blocked chains away the rest is wasted work, and on
    # NL-KP-05 (~14 resources per lesson) nearly every chain is blocked. The
    # partial sides of such a chain must not be used.
    if pos1 + width > n_times or pos2 + width > n_times:
        return False, 0, 0, False
    if not (pos1 + width <= pos2 or pos2 + width <= pos1):
        return False, 0, 0, False
    seed_new = pos2 + (se_start_pos[seed_i] - pos1)
    if not _kempe_can_place_njit(
        seed_i,
        seed_new,
        n_times,
        max_dur,
        se_dur,
        valid_start_mask,
        pref_row_of_se,
        pref_table,
        respect_preferred,
    ):
        return False, 0, 0, False

    side_stamp[seed_i] = stamp_val
    out_side1[0] = seed_i
    n1 = 1
    n2 = 0
    q_idx[0] = seed_i
    q_side[0] = 1
    q_head = 0
    q_tail = 1
    blocked = False

    while q_head < q_tail:
        if blocked and stop_if_blocked:
            return True, n1, n2, True
        u = q_idx[q_head]
        side = q_side[q_head]
        q_head += 1

        # Expand linked events on the same side
        u_ev = se_ev_idx[u]
        l_lo = linked_offsets[u_ev]
        l_hi = linked_offsets[u_ev + 1]
        if l_lo < l_hi:
            origin = pos1 if side == 1 else pos2
            dest = pos2 if side == 1 else pos1
            same_tag = stamp_val if side == 1 else -stamp_val
            u_start = se_start_pos[u]
            u_dur = se_dur[u]
            for idx_s in range(slot_offsets[u_start], slot_offsets[u_start + 1]):
                partner = slot_flat[idx_s]
                if side_stamp[partner] == same_tag:
                    continue
                if se_start_pos[partner] != u_start or se_dur[partner] != u_dur:
                    continue
                p_ev = se_ev_idx[partner]
                is_linked = False
                for lk in range(l_lo, l_hi):
                    if linked_flat[lk] == p_ev:
                        is_linked = True
                        break
                if not is_linked:
                    continue
                new_pos = dest + (u_start - origin)
                if _kempe_can_place_njit(
                    partner,
                    new_pos,
                    n_times,
                    max_dur,
                    se_dur,
                    valid_start_mask,
                    pref_row_of_se,
                    pref_table,
                    respect_preferred,
                ):
                    side_stamp[partner] = same_tag
                    if side == 1:
                        out_side1[n1] = partner
                        n1 += 1
                    else:
                        out_side2[n2] = partner
                        n2 += 1
                    q_idx[q_tail] = partner
                    q_side[q_tail] = side
                    q_tail += 1
                else:
                    blocked = True

        # Expand opposite side conflicts
        if se_has_res[u] != 0:
            origin_pos = pos1 if side == 1 else pos2
            target_pos = pos2 if side == 1 else pos1
            next_side = np.int8(2 if side == 1 else 1)
            opp_tag = -stamp_val if side == 1 else stamp_val
            rel = se_start_pos[u] - origin_pos
            t_start = target_pos + rel
            t_end = t_start + se_dur[u]
            if t_end > n_times:
                t_end = n_times
            if t_start < 0:
                t_start = 0
            for p in range(t_start, t_end):
                for w in range(n_words):
                    if (se_res_masks[u, w] & fixed_res_masks[p, w]) != 0:
                        blocked = True
                        break
                if blocked and stop_if_blocked:
                    return True, n1, n2, True
                for idx_s in range(slot_offsets[p], slot_offsets[p + 1]):
                    v = slot_flat[idx_s]
                    if side_stamp[v] == opp_tag or se_has_res[v] == 0:
                        continue
                    shares = False
                    for w in range(n_words):
                        if (se_res_masks[u, w] & se_res_masks[v, w]) != 0:
                            shares = True
                            break
                    if not shares:
                        continue
                    v_start = se_start_pos[v]
                    v_end = v_start + se_dur[v]
                    if v_start >= target_pos and v_end <= target_pos + width:
                        v_new = origin_pos + (v_start - target_pos)
                        if _kempe_can_place_njit(
                            v,
                            v_new,
                            n_times,
                            max_dur,
                            se_dur,
                            valid_start_mask,
                            pref_row_of_se,
                            pref_table,
                            respect_preferred,
                        ):
                            side_stamp[v] = opp_tag
                            if next_side == 2:
                                out_side2[n2] = v
                                n2 += 1
                            else:
                                out_side1[n1] = v
                                n1 += 1
                            q_idx[q_tail] = v
                            q_side[q_tail] = next_side
                            q_tail += 1
                        else:
                            blocked = True
                    else:
                        blocked = True

    return True, n1, n2, blocked


def warmup_numba() -> None:
    """Trigger JIT compilation once on a minimal dummy state if needed."""
    _shortfall_or_excess_njit(1, 0, 2)
    _apply_cost_fn_njit(0, 1)
