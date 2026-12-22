"""MIP rebuild: the model's cost must be the evaluator's cost."""

import random
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("highspy")

from src.evaluator_ref import evaluate_cost_components
from src.lns_mip import (
    CHOOSERS,
    UNSCHEDULED,
    MipIndex,
    Plan,
    rebuild_mip,
    unscheduled_lessons,
)
from src.model import Instance, Solution
from src.parser import parse_archive, parse_solution_groups

ARCHIVE = Path("data/xhstt2014/XHSTT-2014.xml")
PLAN = Path(__file__).parent / "fixtures" / "NL-KP-03_feasible.xml"

Case = tuple[Instance, Solution, MipIndex]


@pytest.fixture(scope="module")
def nl() -> Case:
    archive = parse_archive(ARCHIVE.read_text(encoding="utf-8-sig"))
    instance = next(i for i in archive if i.id == "NL-KP-03")
    groups = parse_solution_groups(PLAN.read_text(encoding="utf-8-sig"))
    return instance, groups[0].solutions[0], MipIndex(instance)


def test_resource_costs_sum_to_the_soft_cost(nl: Case) -> None:
    instance, solution, index = nl
    plan = Plan(index, solution)
    total = sum(plan.resource_cost(r) for r in index.points)
    assert evaluate_cost_components(instance, solution) == (0, total)


@pytest.mark.parametrize(
    ("name", "size", "seed"),
    [("whole_weeks", 40, 3), ("related_weeks", 40, 3), ("some_days", 60, 0)],
)
def test_model_gain_is_the_evaluator_gain(
    nl: Case, name: str, size: int, seed: int
) -> None:
    instance, solution, index = nl
    rng = random.Random(seed)
    improved = 0
    for _ in range(3):
        plan = Plan(index, solution)
        units = CHOOSERS[name](plan, rng, size)
        result = rebuild_mip(plan, units, time_limit=60)
        assert result.gain <= result.bound + 1e-6
        if result.solution is None:
            continue
        improved += 1
        before = evaluate_cost_components(instance, solution)
        after = evaluate_cost_components(instance, result.solution)
        assert after == (0, before[1] - result.gain)
        free = {k for u in units for k in plan.units[u]}
        pairs = zip(solution.events, result.solution.events, strict=True)
        for k, (a, b) in enumerate(pairs):
            assert (a.event_ref, a.duration) == (b.event_ref, b.duration)
            assert k in free or a.time_ref == b.time_ref
        solution = result.solution
    assert improved


def test_infeasible_plan_is_completed(nl: Case) -> None:
    """Lessons moved onto clashes are taken out, then scheduled again."""
    instance, solution, index = nl
    assert unscheduled_lessons(index, solution) == frozenset()
    rng = random.Random(1)
    events = list(solution.events)
    for k in rng.sample(range(len(events)), 5):
        events[k] = replace(events[k], time_ref=index.times[0])
    broken = replace(solution, events=events)
    assert evaluate_cost_components(instance, broken)[0] > 0
    plan = Plan(index, broken, unscheduled_lessons(index, broken))
    assert plan.unscheduled
    for _ in range(30):
        if not plan.unscheduled:
            break
        units = CHOOSERS["related_weeks"](plan, rng, 40)
        result = rebuild_mip(plan, units, time_limit=60)
        if result.solution is not None:
            new = Plan(index, result.solution, result.unscheduled)
            assert new.cost == plan.cost - result.gain
            plan = new
    assert plan.cost < UNSCHEDULED
    assert evaluate_cost_components(instance, plan.solution) == (0, plan.cost)


def test_stay_penalty_moves_the_plan_within_its_allowance(nl: Case) -> None:
    instance, solution, index = nl
    plan = Plan(index, solution)
    units = CHOOSERS["whole_weeks"](plan, random.Random(0), 40)
    result = rebuild_mip(plan, units, time_limit=60, stay=50 / len(units))
    assert result.solution is not None
    assert result.solution.events != solution.events
    assert -50 < result.gain
    cost = evaluate_cost_components(instance, result.solution)
    assert cost == (0, plan.cost - result.gain)


def test_unknown_constraint_is_refused(nl: Case) -> None:
    instance = nl[0]
    odd = replace(instance.constraints[0], type="OrderEventsConstraint")
    with pytest.raises(NotImplementedError):
        MipIndex(replace(instance, constraints=[odd]))
