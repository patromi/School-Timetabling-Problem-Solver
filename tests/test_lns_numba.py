"""Odbudowa LNS w Numbie (src/lns_numba.py) kontra wersja wzorcowa w Pythonie.

Zgodność ma być dokładna: ten sam fragment, ten sam wynik, te same statystyki
przeszukiwania i ten sam stan `rng` po wywołaniu -- inaczej przebiegi z tym
samym seedem rozjechałyby się między trybami ewaluacji.
"""

import random
from collections import Counter
from dataclasses import replace

import pytest
from src.construct import build_greedy
from src.incremental import IncrementalEvaluator
from src.lns import (
    LNS_HEURISTIC,
    _bound_for,
    _day_of,
    busy_positions,
    movable_events,
    rebuild,
    resource_day_fragment,
    violation_fragment,
)
from src.lns_numba import PlanArrays, plan_arrays
from src.model import Instance, Solution
from src.numba_eval import NumbaIncrementalEvaluator

from tests.test_lns import _archive, _brazil, _feasible_brazil

# GR-*: LinkEvents, SpreadEvents; KS: twarde LimitIdleTimes, 809 zdarzeń;
# ZA-WD: brak ograniczeń w dolnym ograniczeniu, długie zdarzenia
INSTANCES = ["BR-SA-00", "FI-MP-06", "GR-PA-08", "GR-P3-10", "KS-PR-11", "ZA-WD-09"]


def _reference_fragment(
    solution: Solution, instance: Instance, rng: random.Random, max_events: int = 16
) -> list[int]:
    """resource_day_fragment(4, 2) w Pythonie, bez tablic."""
    from src.llm.helpers import event_resource_ids

    bound = _bound_for(instance)
    busy = busy_positions(instance, solution)
    candidates = sorted(bound.terms) or sorted(busy)
    weights = [bound.resource_cost(r, busy.get(r, set())) + 1 for r in candidates]
    chosen: set[str] = set()
    for _ in range(min(4, len(candidates)) * 4):
        chosen.add(rng.choices(candidates, weights)[0])
        if len(chosen) == min(4, len(candidates)):
            break
    day_of = _day_of(instance)
    all_days = sorted(set(day_of.values()))
    days = set(rng.sample(all_days, min(2, len(all_days))))
    fragment = [
        k
        for k in movable_events(instance, solution)
        if day_of[solution.events[k].time_ref or ""] in days
        and chosen & set(event_resource_ids(instance, solution.events[k]))
    ]
    if len(fragment) > max_events:
        fragment = sorted(rng.sample(fragment, max_events))
    return fragment


def _compare(
    instance: Instance,
    solution: Solution,
    fragment: list[int],
    seed: int,
    days: frozenset[str] | None = None,
    prune: bool = True,
    max_nodes: int = 5000,
    max_leaves: int = 50,
) -> tuple[Solution | None, Counter[str]]:
    out = []
    for evaluator in (
        IncrementalEvaluator(instance, solution),
        NumbaIncrementalEvaluator(instance, solution),
    ):
        rng = random.Random(seed)
        stats: Counter[str] = Counter()
        result = rebuild(
            solution,
            instance,
            rng,
            fragment,
            evaluator,  # type: ignore[arg-type]
            max_nodes=max_nodes,
            max_leaves=max_leaves,
            stats=stats,
            prune=prune,
            days=days,
        )
        out.append((result, +stats, rng.getstate()))
    assert out[0][1] == out[1][1]  # węzły, odcięcia, ułożenia, poprawy
    assert out[0][0] == out[1][0]
    assert out[0][2] == out[1][2]  # tyle samo losowań
    return out[1][0], out[1][1]


@pytest.mark.parametrize("instance_id", INSTANCES)
def test_matches_reference_on_archive_instances(instance_id: str) -> None:
    instance = _archive()[instance_id]
    solution = build_greedy(instance, random.Random(3))
    chooser = resource_day_fragment()
    nodes = 0
    for seed in range(6):
        rng, ref_rng = random.Random(seed), random.Random(seed)
        fragment = chooser(solution, instance, rng)
        assert fragment == _reference_fragment(solution, instance, ref_rng)
        assert rng.getstate() == ref_rng.getstate()
        result, stats = _compare(instance, solution, fragment, seed, max_nodes=1500)
        nodes += stats["nodes"]
        solution = result or solution  # następny seed na zmienionym planie
    assert nodes > 0


@pytest.mark.parametrize("prune", [True, False])
def test_matches_reference_on_feasible_plan(prune: bool) -> None:
    instance, solution = _brazil(), _feasible_brazil()
    cuts = leaves = moved = 0
    for seed in range(40):
        fragment = resource_day_fragment(4, 2, 10)(
            solution, instance, random.Random(seed)
        )
        result, stats = _compare(instance, solution, fragment, seed, prune=prune)
        cuts += stats["cuts"]
        leaves += stats["leaves"]
        if result is not None:
            solution, moved = result, moved + 1
    assert moved > 0 and leaves > 0
    assert (cuts > 0) == prune


def test_matches_reference_with_target_days() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    choose = violation_fragment()
    for seed in range(20):
        ev = IncrementalEvaluator(instance, solution)
        frag = choose(solution, instance, random.Random(seed), ev)
        if frag.events:
            _compare(instance, solution, frag.events, seed, days=frag.days)


def test_tight_budgets_stop_at_the_same_place() -> None:
    instance = _archive()["GR-PA-08"]
    solution = build_greedy(instance, random.Random(3))
    for seed in range(4):
        fragment = resource_day_fragment()(solution, instance, random.Random(seed))
        for max_nodes, max_leaves in ((1, 50), (60, 50), (5000, 1), (5000, 7)):
            _compare(
                instance,
                solution,
                fragment,
                seed,
                max_nodes=max_nodes,
                max_leaves=max_leaves,
            )


def test_plan_arrays_follow_moves() -> None:
    """Tablice aktualizowane przyrostowo == zbudowane od zera."""
    instance = _archive()["GR-PA-08"]
    solution = build_greedy(instance, random.Random(3))
    rng = random.Random(0)
    times = [t.id for t in instance.times]
    bound = _bound_for(instance)
    for step in range(60):
        events = list(solution.events)
        for k in rng.sample(movable_events(instance, solution), 3):
            last = len(times) - (events[k].duration or 1)
            events[k] = replace(events[k], time_ref=times[rng.randint(0, last)])
        if step % 20 == 19:  # zmiana struktury: inna kolejność kawałków
            events.reverse()
        solution = replace(solution, events=events)
        plan = plan_arrays(instance, solution, bound)
        fresh = PlanArrays(plan.index, solution)
        assert (plan.start == fresh.start).all()
        assert (plan.busy == fresh.busy).all()
        busy = busy_positions(instance, solution)
        for r, cost in zip(plan.index.res_ids, plan.costs.tolist(), strict=True):
            assert cost == bound.resource_cost(r, busy.get(r, set()))


def test_operator_matches_reference() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    apply = LNS_HEURISTIC.apply_with_evaluator
    assert apply is not None
    for seed in range(15):
        out: list[Solution | None] = []
        for evaluator in (
            IncrementalEvaluator(instance, solution),
            NumbaIncrementalEvaluator(instance, solution),
        ):
            try:
                out.append(
                    apply(solution, instance, random.Random(seed), evaluator)  # type: ignore[arg-type]
                )
            except ValueError:
                out.append(None)
        assert out[0] == out[1]
