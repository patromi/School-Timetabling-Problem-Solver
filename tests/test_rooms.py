"""Free resource slots: matching in the constructor and `repair_resource`."""

import copy
import random
from functools import cache
from pathlib import Path

import pytest
from src import moves, rooms
from src.construct import build_greedy, build_initial
from src.evaluator_ref import evaluate_constraint_costs, evaluate_cost_components
from src.heuristics import MANUAL_HEURISTICS
from src.incremental import IncrementalEvaluator
from src.model import (
    AppliesTo,
    Constraint,
    Event,
    EventResource,
    Instance,
    Resource,
    Solution,
    SolutionEvent,
    SolutionEventResource,
    Time,
)
from src.moves import kempe_chain_move, split_resize_move
from src.numba_eval import NumbaIncrementalEvaluator
from src.parser import parse_archive
from src.rooms import has_free_resources, match_resources, repair_resource

ARCHIVE = Path(__file__).parents[1] / "data/xhstt2014/XHSTT-2014.xml"
NL = ["NL-KP-03", "NL-KP-05", "NL-KP-09"]


@cache
def _archive() -> dict[str, Instance]:
    if not ARCHIVE.exists():
        pytest.skip("XHSTT archive not available")
    text = ARCHIVE.read_text(encoding="utf-8-sig")
    return {i.id: i for i in parse_archive(text)}


def _constraint(type_: str, applies_to: AppliesTo, **params: object) -> Constraint:
    return Constraint(
        type=type_,
        id=type_,
        name=type_,
        required=True,
        weight=1,
        cost_function="Linear",
        applies_to=applies_to,
        params=dict(params),
    )


def _toy() -> Instance:
    """Three one-period lessons at the same time; L1 may use only R1, L2 R1
    or R2, L3 any room. Exactly one assignment is free of faults."""
    lessons = ["L1", "L2", "L3"]
    return Instance(
        id="toy",
        name="toy",
        times=[Time(id="T1", name="T1"), Time(id="T2", name="T2")],
        resources=[Resource(r, r, "Room") for r in ("R1", "R2", "R3")],
        events=[
            Event(
                id=e,
                name=e,
                duration=1,
                resources=[EventResource(role="Room", resource_type_ref="Room")],
            )
            for e in lessons
        ],
        constraints=[
            _constraint(
                "PreferResourcesConstraint",
                AppliesTo(events=[e]),
                Role="Room",
                Resources=[{"reference": r} for r in rooms],
            )
            for e, rooms in (("L1", ["R1"]), ("L2", ["R1", "R2"]))
        ]
        + [_constraint("AvoidClashesConstraint", AppliesTo(resources=["R1", "R2"]))],
    )


def _toy_solution(*rooms: str) -> Solution:
    return Solution(
        instance_ref="toy",
        events=[
            SolutionEvent(e, "T1", 1, [SolutionEventResource("Room", r)])
            for e, r in zip(("L1", "L2", "L3"), rooms, strict=True)
        ],
    )


def _rooms(solution: Solution) -> list[str | None]:
    return [r.resource_ref for e in solution.events for r in e.resources]


def _prefer_cost(instance: Instance, solution: Solution) -> int:
    costs = evaluate_constraint_costs(instance, solution)
    return sum(
        cost
        for c, cost in zip(instance.constraints, costs, strict=True)
        if c.type == "PreferResourcesConstraint"
    )


def test_matching_moves_earlier_choices_out_of_the_way() -> None:
    matched = match_resources(_toy(), _toy_solution("R3", "R3", "R3"))
    assert _rooms(matched) == ["R1", "R2", "R3"]


def test_repair_resource_reaches_a_fault_free_plan_and_then_raises() -> None:
    instance = _toy()
    solution = _toy_solution("R3", "R1", "R1")
    rng = random.Random(0)
    for _ in range(200):
        try:
            solution = repair_resource(solution, instance, rng)
        except ValueError:
            break
    assert _rooms(solution) == ["R1", "R2", "R3"]
    with pytest.raises(ValueError, match="every free resource slot"):
        repair_resource(solution, instance, rng)


def test_nothing_changes_where_resources_are_preassigned() -> None:
    """All 13 in-scope instances: no free slot, same object back."""
    ids = "BR-SA-00 BR-SM-00 BR-SN-00 FI-PB-98 FI-WP-06 FI-MP-06 GR-H1-97 "
    ids += "GR-P3-10 GR-PA-08 IT-I4-96 KS-PR-11 ZA-LW-09 ZA-WD-09"
    for instance_id in ids.split():
        instance = _archive()[instance_id]
        assert not has_free_resources(instance), instance_id
        solution = build_initial(instance, random.Random(0))
        assert match_resources(instance, solution) is solution


def test_split_assignment_instances_are_left_alone() -> None:
    assert not has_free_resources(_archive()["AU-BG-98"])


@pytest.mark.parametrize("instance_id", NL)
def test_greedy_plan_uses_only_suitable_rooms(instance_id: str) -> None:
    instance = _archive()[instance_id]
    solution = build_greedy(instance, random.Random(0))
    assert _prefer_cost(instance, solution) == 0


@pytest.mark.parametrize("instance_id", NL)
def test_matching_changes_only_resources_and_lowers_the_hard_cost(
    instance_id: str,
) -> None:
    instance = _archive()[instance_id]
    solution = build_initial(instance, random.Random(0))
    before = copy.deepcopy(solution)
    matched = match_resources(instance, solution)
    assert solution == before
    assert [(e.event_ref, e.time_ref, e.duration) for e in matched.events] == [
        (e.event_ref, e.time_ref, e.duration) for e in solution.events
    ]
    hard, _ = evaluate_cost_components(instance, matched)
    assert hard < evaluate_cost_components(instance, solution)[0]


@pytest.mark.parametrize("instance_id", NL)
def test_repair_resource_keeps_the_contract_and_the_delta_cost(
    instance_id: str,
) -> None:
    """Input untouched, times untouched, and both incremental evaluators
    agree with the full evaluation after every move."""
    instance = _archive()[instance_id]
    solution = build_initial(instance, random.Random(1))
    evaluators = [
        IncrementalEvaluator(instance, solution),
        NumbaIncrementalEvaluator(instance, solution),
    ]
    rng = random.Random(2)
    first = _prefer_cost(instance, solution)
    for step in range(60):
        before = copy.deepcopy(solution) if step < 3 else None
        candidate = repair_resource(solution, instance, rng)
        assert before is None or solution == before
        changed = [
            (a, b)
            for a, b in zip(solution.events, candidate.events, strict=True)
            if a != b
        ]
        assert len(changed) == 1
        assert changed[0][0].time_ref == changed[0][1].time_ref
        for evaluator in evaluators:
            evaluator.commit(candidate)
        solution = candidate
        if step % 20 == 19:
            costs = evaluate_constraint_costs(instance, solution)
            for evaluator in evaluators:
                assert tuple(evaluator.constraint_costs()) == costs
    assert _prefer_cost(instance, solution) < first


def test_resplitting_an_event_keeps_its_room() -> None:
    instance = _archive()["NL-KP-09"]
    solution = build_greedy(instance, random.Random(0))
    rng = random.Random(3)
    with_room = {e.event_ref for e in solution.events if e.resources}
    for _ in range(100):
        solution = split_resize_move(instance, solution, rng)
    assert all(e.resources for e in solution.events if e.event_ref in with_room)


@pytest.mark.parametrize("instance_id", ["NL-KP-05", "GR-P3-10"])
def test_kempe_chain_does_not_depend_on_what_it_remembers(instance_id: str) -> None:
    """kempe_chain keeps its encoded plan between calls. Along a walk mixed
    with moves that change rooms and split events, it must give the plan that
    a fresh scratch gives, and the one of the pure Python reference."""
    instance = _archive()[instance_id]
    other = _archive()["BR-SA-00"]
    other_plan = build_greedy(other, random.Random(0))
    solution = build_greedy(instance, random.Random(0))
    rng = random.Random(4)
    for step in range(60):
        seed = rng.randrange(10**9)
        warm = kempe_chain_move(instance, solution, random.Random(seed))
        if step % 6 == 0:
            remembered = moves._KEMPE_TLS.scratch
            moves._KEMPE_TLS.scratch = moves._KempeScratch()
            fresh = kempe_chain_move(instance, solution, random.Random(seed))
            moves._KEMPE_TLS.scratch = remembered
            assert warm == fresh
        if step % 20 == 0:
            assert warm == _python_kempe(instance, solution, random.Random(seed))
            kempe_chain_move(other, other_plan, random.Random(seed))
        solution = warm
        if step % 3 == 0:
            solution = split_resize_move(instance, solution, rng)
        if step % 3 == 1 and has_free_resources(instance):
            solution = moves.resource_reassign_move(instance, solution, rng)


def _python_kempe(
    instance: Instance, solution: Solution, rng: random.Random
) -> Solution:
    board = moves._build_kempe_board(instance, solution)
    if board.violating_seeds and rng.random() < moves._DEFECT_KEMPE_PROBABILITY:
        repaired = moves._pick_defect_kempe_chain(board, rng)
        if repaired is not None:
            return repaired
    return moves._pick_general_kempe_chain(board, rng)


@pytest.mark.parametrize("instance_id", [*NL, "DK-VG-09", "UK-SP-06"])
def test_repair_resource_matches_the_reference_along_a_walk(instance_id: str) -> None:
    """The kept booking must give the reference's move on every call: along a
    walk of its own moves mixed with time, split and room moves, and when the
    caller switches to another plan or another instance and back."""
    instance = _archive()[instance_id]
    other = _archive()["NL-KP-03" if instance_id != "NL-KP-03" else "NL-KP-05"]
    other_plan = build_greedy(other, random.Random(0))
    solution = build_initial(instance, random.Random(0))
    side = solution
    rng = random.Random(5)
    pool = [kempe_chain_move, split_resize_move, moves.time_reassign_move]
    pool += [moves.resource_reassign_move]
    for step in range(150):
        seed = rng.randrange(10**9)
        try:
            ref = rooms._repair_resource_reference(
                solution, instance, random.Random(seed)
            )
        except ValueError:
            ref = None
        try:
            got = repair_resource(solution, instance, random.Random(seed))
        except ValueError:
            got = None
        assert got == ref, step
        if step % 25 == 7:
            for plan in (side, solution):  # another plan, then back
                assert repair_resource(plan, instance, random.Random(1)) == (
                    rooms._repair_resource_reference(plan, instance, random.Random(1))
                )
        if step % 40 == 11:
            repair_resource(other_plan, other, random.Random(2))
        if got is not None and step % 2 == 0:
            solution = got
        else:
            try:
                solution = rng.choice(pool)(instance, solution, rng)
            except ValueError:
                pass


def test_repair_resource_joins_the_pool_only_where_rooms_are_free() -> None:
    heuristic = next(h for h in MANUAL_HEURISTICS if h.id == "repair_resource")
    assert heuristic.applicable is not None
    assert heuristic.applicable(_archive()["NL-KP-03"])
    assert not heuristic.applicable(_archive()["BR-SA-00"])
