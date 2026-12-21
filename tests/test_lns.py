"""Operator LNS (src/lns.py): zburzenie fragmentu i dokładna odbudowa B&B.

Sprawdza: koszt dokładny ograniczeń z dolnego ograniczenia zgadza się z
ewaluatorem referencyjnym, wynik ma poprawną strukturę i nie rusza wejścia,
koszt wyniku liczony od zera nie przekracza bieżącego, odcinanie nie gubi
najlepszego ułożenia, a ścieżka z ewaluatorem daje to samo co apply().
"""

import copy
import random
from collections import Counter
from functools import cache
from pathlib import Path

import pytest
from src.construct import build_greedy
from src.cost import evaluate_cost
from src.evaluator_ref import evaluate_constraint_costs
from src.incremental import IncrementalEvaluator
from src.lahc import run_lahc
from src.lns import (
    LNS_HEURISTIC,
    _bound_for,
    busy_positions,
    lns_move,
    movable_events,
    rebuild,
    resource_day_fragment,
)
from src.model import Instance, Solution
from src.parser import parse_archive
from src.selectors import UCBSelector

ROOT = Path(__file__).parent.parent
ARCHIVE = ROOT / "data" / "xhstt2014" / "XHSTT-2014.xml"
FIXTURE = Path(__file__).parent / "fixtures" / "BrazilInstance1.xml"
BOUNDED = ("ClusterBusyTimesConstraint", "LimitIdleTimesConstraint")


@cache
def _brazil() -> Instance:
    return parse_archive(FIXTURE.read_text(encoding="utf-8"))[0]


@cache
def _archive() -> dict[str, Instance]:
    return {i.id: i for i in parse_archive(ARCHIVE.read_text(encoding="utf-8-sig"))}


@cache
def _feasible_brazil() -> Solution:
    instance = _brazil()
    best, _ = run_lahc(
        instance,
        build_greedy(instance, random.Random(0)),
        random.Random(0),
        max_iterations=6000,
        selector=UCBSelector(),
        idle_limit=500,
        perturbations=False,
    )
    assert evaluate_cost(instance, best).infeasibility == 0
    return best


def _bounded_reference(instance: Instance, solution: Solution) -> int:
    costs = evaluate_constraint_costs(instance, solution)
    return sum(
        cost
        for cost, c in zip(costs, instance.constraints, strict=True)
        if not c.required
        and c.type in BOUNDED
        and not (
            c.type == "LimitIdleTimesConstraint" and int(c.params.get("Minimum", 0)) > 0
        )
    )


@pytest.mark.parametrize(
    "instance_id", ["BR-SA-00", "FI-MP-06", "GR-PA-08", "IT-I4-96"]
)
def test_exact_busy_time_cost_matches_reference(instance_id: str) -> None:
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()[instance_id]
    for seed in range(3):
        solution = build_greedy(instance, random.Random(seed))
        exact = _bound_for(instance).exact_total(busy_positions(instance, solution))
        assert exact == _bounded_reference(instance, solution)


def test_lns_move_returns_valid_plan_and_keeps_input() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    before = copy.deepcopy(solution)
    current = evaluate_cost(instance, solution)
    moved = 0
    for seed in range(20):
        try:
            result = lns_move(solution, instance, random.Random(seed))
        except ValueError:
            continue
        moved += 1
        assert solution == before
        assert len(result.events) == len(solution.events)
        for old, new in zip(solution.events, result.events, strict=True):
            assert (old.event_ref, old.duration, old.resources) == (
                new.event_ref,
                new.duration,
                new.resources,
            )
        cost = evaluate_cost(instance, result)
        assert (cost.infeasibility, cost.objective) <= (
            current.infeasibility,
            current.objective,
        )
        assert result != solution
    assert moved > 0


def test_only_fragment_events_move() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    chooser = resource_day_fragment(2, 1)
    for seed in range(20):
        fragment = chooser(solution, instance, random.Random(seed))
        ev = IncrementalEvaluator(instance, solution)
        result = rebuild(solution, instance, random.Random(seed), fragment, ev)
        if result is None:
            continue
        changed = {
            k
            for k, (a, b) in enumerate(zip(solution.events, result.events, strict=True))
            if a != b
        }
        assert changed <= set(fragment)
        assert set(fragment) <= set(movable_events(instance, solution))


def test_pruning_keeps_the_best_rebuild() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    chooser = resource_day_fragment(2, 2)
    compared = cut = 0
    for seed in range(15):
        fragment = chooser(solution, instance, random.Random(seed))
        if not fragment or len(fragment) > 10:
            continue
        found = []
        for prune in (True, False):
            stats: Counter[str] = Counter()
            ev = IncrementalEvaluator(instance, solution)
            result = rebuild(
                solution,
                instance,
                random.Random(seed),
                fragment,
                ev,
                max_nodes=10**7,
                stats=stats,
                prune=prune,
            )
            assert stats["complete"] == 1
            cut += stats["cuts"]
            found.append(None if result is None else evaluate_cost(instance, result))
        if found[1] is not None:
            compared += 1
            assert found[0] is not None
            assert (found[0].infeasibility, found[0].objective) == (
                found[1].infeasibility,
                found[1].objective,
            )
    assert compared > 0 and cut > 0


def test_evaluator_path_matches_plain_apply() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    assert LNS_HEURISTIC.apply_with_evaluator is not None
    for seed in range(10):
        ev = IncrementalEvaluator(instance, solution)
        cost_before = ev.cost
        try:
            plain = LNS_HEURISTIC.apply(solution, instance, random.Random(seed))
        except ValueError:
            with pytest.raises(ValueError):
                LNS_HEURISTIC.apply_with_evaluator(
                    solution, instance, random.Random(seed), ev
                )
            continue
        fast = LNS_HEURISTIC.apply_with_evaluator(
            solution, instance, random.Random(seed), ev
        )
        assert plain == fast
        assert ev.cost == cost_before  # tylko probe(), bez commit()


def test_declines_infeasible_plan() -> None:
    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    assert evaluate_cost(instance, solution).infeasibility > 0
    with pytest.raises(ValueError):
        lns_move(solution, instance, random.Random(0))


def test_reproducible_from_seed() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    runs = []
    for _ in range(2):
        out = []
        for seed in range(5):
            try:
                out.append(lns_move(solution, instance, random.Random(seed)))
            except ValueError:
                out.append(None)
        runs.append(out)
    assert runs[0] == runs[1]


def test_experiments_lns_dimension(tmp_path: Path) -> None:
    import experiments

    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    out = tmp_path / "r.csv"
    for lns in ("none", "random", "adaptive", "violation"):
        r = experiments._run_one(
            "BR-SA-00",
            "ucb",
            "sa",
            0,
            60.0,
            None,
            "greedy",
            False,
            False,
            (),
            False,
            "none",
            3,
            300,
            experiments.STAGNATION_LIMIT,
            "remaining",
            False,
            "none",
            None,
            lns=lns,
        )
        assert r.lns == lns
        experiments._append_csv(r, out)
    done = experiments._done_runs(out)
    assert ("BR-SA-00", "ucb", "sa", 0, "none", "none", "random", False) in done
    assert ("BR-SA-00", "ucb", "sa", 0, "none", "none", "none", False) in done
    with pytest.raises(ValueError):
        experiments._run_one(
            "BR-SA-00",
            "ucb",
            "sa",
            0,
            60.0,
            None,
            "greedy",
            False,
            False,
            (),
            False,
            "none",
            3,
            10,
            experiments.STAGNATION_LIMIT,
            "remaining",
            False,
            "none",
            None,
            lns="bogus",
        )


def test_grow_fragment_keeps_seeds_days_and_size() -> None:
    from src.lns import _day_of, grow_fragment

    instance, solution = _brazil(), _feasible_brazil()
    movable = movable_events(instance, solution)
    day_of = _day_of(instance)
    rng = random.Random(0)
    for trial in range(10):
        seeds = [*rng.sample(movable, 3), movable[0], -5, 10**6]  # powtórka i śmieci
        out = grow_fragment(solution, instance, random.Random(trial), seeds, 12, 2)
        assert len(out) == len(set(out)) <= 12
        assert set(out) <= set(movable)
        days = {day_of[solution.events[k].time_ref] for k in out}
        assert len(days) <= 2
        valid_seeds = [k for k in dict.fromkeys(seeds) if k in set(movable)]
        first = [k for k in valid_seeds if day_of[solution.events[k].time_ref] in days]
        assert out[: len(first)] == first
    assert grow_fragment(solution, instance, rng, [-1]) == []


def test_adaptive_size_rules() -> None:
    from src.lns import AdaptiveSize

    s = AdaptiveSize(k=16, k_min=8, k_max=20, step=2, patience=3)
    for _ in range(3):
        s.update(improved=False, exhausted=False)
    assert s.k == 18  # 3 porażki z rzędu: większy fragment
    s.update(improved=False, exhausted=False)
    s.update(improved=True, exhausted=False)  # poprawa zeruje licznik
    s.update(improved=False, exhausted=False)
    s.update(improved=False, exhausted=False)
    assert s.k == 18
    s.update(improved=False, exhausted=True)
    assert s.k == 16  # wyczerpany budżet: mniejszy fragment
    for _ in range(20):
        s.update(improved=False, exhausted=True)
    assert s.k == 8
    for _ in range(100):
        s.update(improved=False, exhausted=False)
    assert s.k == 20
    assert s.history[0] == 16 and s.history[-1] == 20


def test_adaptive_lns_runs_and_is_reproducible() -> None:
    from src.lns import AdaptiveSize, make_adaptive_lns_heuristic

    instance, start = _brazil(), _feasible_brazil()

    def run() -> tuple[list[int], int]:
        size = AdaptiveSize(patience=5)
        h = make_adaptive_lns_heuristic(size)
        ev = IncrementalEvaluator(instance, start)
        sol, rng = start, random.Random(3)
        for _ in range(40):
            try:
                sol = h.apply_with_evaluator(sol, instance, rng, ev)  # type: ignore[misc]
            except ValueError:
                continue
            ev.commit(sol)
        cost = evaluate_cost(instance, sol)
        assert cost == ev.cost  # przyrostowo == od zera
        return size.history, cost.objective

    first = run()
    assert first == run()
    assert len(first[0]) > 1  # rozmiar faktycznie się zmieniał
    assert first[1] <= evaluate_cost(instance, start).objective


# ------------------------------------------------- LNS wokół naruszeń (#107)


@pytest.mark.parametrize("instance_id", ["BR-SA-00", "GR-PA-08", "ZA-WD-09"])
def test_point_costs_sum_to_cost(instance_id: str) -> None:
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()[instance_id]
    solution = build_greedy(instance, random.Random(0))
    ev = IncrementalEvaluator(instance, solution)
    points = ev.point_costs()
    assert all(c > 0 for _, _, c in points)
    assert sum(c for cp, _, c in points if cp.constraint.required) == ev.cost.infeasibility
    assert sum(c for cp, _, c in points if not cp.constraint.required) == ev.cost.objective
    assert points == IncrementalEvaluator(instance, solution).point_costs()


def test_violation_fragment_shape() -> None:
    from src.lns import _day_of, violation_fragment

    instance, solution = _brazil(), _feasible_brazil()
    day_of = _day_of(instance)
    movable = set(movable_events(instance, solution))
    chooser = violation_fragment(max_events=12, max_days=2, target_days=1)
    ev = IncrementalEvaluator(instance, solution)
    seen = 0
    for seed in range(30):
        frag = chooser(solution, instance, random.Random(seed), ev)
        if not frag.events:
            continue
        seen += 1
        assert set(frag.events) <= movable
        assert len(frag.events) == len(set(frag.events)) <= 12
        own = {day_of[solution.events[k].time_ref] for k in frag.events}  # type: ignore[index]
        assert own <= frag.days
        assert len(frag.days) <= 3
    assert seen > 0


def test_violation_fragment_reproducible() -> None:
    from src.lns import violation_fragment

    instance, solution = _brazil(), _feasible_brazil()
    chooser = violation_fragment()
    ev = IncrementalEvaluator(instance, solution)
    a = [chooser(solution, instance, random.Random(s), ev) for s in range(5)]
    b = [chooser(solution, instance, random.Random(s), ev) for s in range(5)]
    assert a == b


def test_violation_move_valid_and_moves_across_days() -> None:
    from src.lns import _day_of, violation_lns_move

    instance, solution = _brazil(), _feasible_brazil()
    before = copy.deepcopy(solution)
    current = evaluate_cost(instance, solution)
    day_of = _day_of(instance)
    moved = crossed = 0
    for seed in range(40):
        try:
            result = violation_lns_move(solution, instance, random.Random(seed))
        except ValueError:
            continue
        moved += 1
        assert solution == before
        assert len(result.events) == len(solution.events)
        for old, new in zip(solution.events, result.events, strict=True):
            assert (old.event_ref, old.duration, old.resources) == (
                new.event_ref,
                new.duration,
                new.resources,
            )
            if old.time_ref != new.time_ref and day_of[old.time_ref] != day_of[new.time_ref]:  # type: ignore[index]
                crossed += 1
        cost = evaluate_cost(instance, result)
        assert cost.infeasibility == 0
        assert (cost.infeasibility, cost.objective) <= (
            current.infeasibility,
            current.objective,
        )
    assert moved > 0
    assert crossed > 0  # lekcja może zmienić dzień -- tego nie umiał resource_day_fragment


def test_pruning_with_target_days_keeps_the_best_rebuild() -> None:
    from src.lns import violation_fragment

    instance, solution = _brazil(), _feasible_brazil()
    chooser = violation_fragment(max_events=7, target_days=1)
    compared = 0
    for seed in range(15):
        ev0 = IncrementalEvaluator(instance, solution)
        frag = chooser(solution, instance, random.Random(seed), ev0)
        if not frag.events:
            continue
        found = []
        for prune in (True, False):
            stats: Counter[str] = Counter()
            ev = IncrementalEvaluator(instance, solution)
            result = rebuild(
                solution,
                instance,
                random.Random(seed),
                frag.events,
                ev,
                max_nodes=10**7,
                max_leaves=10**7,
                stats=stats,
                prune=prune,
                days=frag.days,
            )
            assert stats["complete"] == 1
            found.append(None if result is None else evaluate_cost(instance, result))
        if found[1] is not None:
            compared += 1
            assert found[0] is not None
            assert (found[0].infeasibility, found[0].objective) == (
                found[1].infeasibility,
                found[1].objective,
            )
    assert compared > 0


def test_linked_partners_join_the_fragment() -> None:
    from src.construct import linked_event_groups
    from src.lns import _linked_partners

    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()["ZA-WD-09"]
    solution = build_greedy(instance, random.Random(0))
    group = linked_event_groups(instance)[0]
    k = next(i for i, se in enumerate(solution.events) if se.event_ref == group[0])
    partners = _linked_partners(instance, solution, [k])
    assert partners
    se = solution.events[k]
    for j in partners:
        other = solution.events[j]
        assert other.event_ref in group and other.event_ref != se.event_ref
        assert (other.time_ref, other.duration) == (se.time_ref, se.duration)


def test_violation_lns_declines_infeasible_plan() -> None:
    from src.lns import violation_lns_move

    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    with pytest.raises(ValueError):
        violation_lns_move(solution, instance, random.Random(0))
