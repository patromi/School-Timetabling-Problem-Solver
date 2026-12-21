"""LLM nakierowany na koszt miękki (docs/cel_optimum.md, 07.12.2026).

Sprawdza: koszt per punkt zastosowania (src/llm/violations.py) sumuje się do
kosztu ograniczeń, wariant b po osiągnięciu wykonalności pokazuje naruszenia
miękkie, rag wybiera plik kb/ po dominującym typie miękkim, wyzwalacze
fazy wykonalnej odpalają LLM, a heurystyka LLM bez poprawy jest usuwana.
"""

import random
from dataclasses import replace
from functools import cache
from itertools import pairwise
from pathlib import Path
from typing import Any

import experiments
import pytest
import src.lahc as lahc_module
from src.construct import build_greedy
from src.cost import evaluate_cost
from src.evaluator_ref import evaluate_constraint_costs, valid_start_time_ids
from src.heuristics import MANUAL_HEURISTICS, Heuristic
from src.lahc import RunStats, run_lahc
from src.llm import kb
from src.llm.helpers import (
    full_resources,
    move_is_clash_free,
    resource_busy_slots,
    swap_is_clash_free,
    swap_times,
)
from src.llm.prompt import VARIANT_B, Diagnostic, build
from src.llm.validator import validate
from src.llm.violations import point_violations
from src.model import Instance, Solution
from src.parser import parse_archive
from src.selectors import UCBSelector

ROOT = Path(__file__).parent.parent
ARCHIVE = ROOT / "data" / "xhstt2014" / "XHSTT-2014.xml"
FIXTURE = Path(__file__).parent / "fixtures" / "BrazilInstance1.xml"


@cache
def _archive() -> dict[str, Instance]:
    text = ARCHIVE.read_text(encoding="utf-8-sig")
    return {i.id: i for i in parse_archive(text)}


@cache
def _brazil() -> Instance:
    return parse_archive(FIXTURE.read_text(encoding="utf-8"))[0]


def _diagnostic(instance: Instance, solution: Solution) -> Diagnostic:
    costs = evaluate_constraint_costs(instance, solution)
    pairs = list(zip(costs, instance.constraints, strict=True))
    hard = sum(c for c, k in pairs if k.required)
    soft = sum(c for c, k in pairs if not k.required)
    return Diagnostic(instance, solution, hard, soft, costs, 9000, [], None)


# ── koszt per punkt zastosowania ─────────────────────────────────────────────


@pytest.mark.parametrize("instance_id", ["BR-SA-00", "GR-PA-08", "FI-MP-06"])
def test_point_costs_sum_to_constraint_costs(instance_id: str) -> None:
    """GR-PA-08 liczy część klas dwa razy (dwie grupy w AppliesTo), więc
    suma zgadza się tylko z krotnością, tak jak w HSEval."""
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()[instance_id]
    solution = build_greedy(instance, random.Random(0))
    costs = evaluate_constraint_costs(instance, solution)
    for required in (True, False):
        pairs = zip(costs, instance.constraints, strict=True)
        expected = sum(c for c, k in pairs if k.required == required)
        found = point_violations(instance, solution, costs, required=required)
        assert sum(v.cost for v in found) == expected
        assert [v.cost for v in found] == sorted((v.cost for v in found), reverse=True)


# ── wariant b ────────────────────────────────────────────────────────────────


def test_variant_b_shows_soft_points_once_feasible() -> None:
    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    diag = replace(_diagnostic(instance, solution), infeasibility=0)
    user = build(diag, VARIANT_B)[1]["content"]
    section = user.split("## Concrete violation examples")[1]
    assert "remaining cost is soft" in section
    assert "busy slots per day" in section or "placed at" in section


def test_variant_b_shows_hard_points_while_infeasible() -> None:
    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    diag = _diagnostic(instance, solution)
    assert diag.infeasibility > 0
    user = build(diag, VARIANT_B)[1]["content"]
    assert "Costliest hard-constraint violations" in user


# ── rag ──────────────────────────────────────────────────────────────────────


def test_rag_feasible_picks_dominant_soft_type() -> None:
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()["BR-SA-00"]
    costs = tuple(
        (9 if c.type == "LimitIdleTimesConstraint" else 2) if not c.required else 0
        for c in instance.constraints
    )
    text = kb.retrieve(instance, 0, costs, 100, "rag")
    assert text == (kb.KB_DIR / "limit_idle_times.md").read_text(encoding="utf-8")


# ── wyzwalacze fazy wykonalnej i usuwanie ────────────────────────────────────


def _count_llm_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    steps: list[int] = []

    def fake(**kwargs: Any) -> tuple[list[Heuristic], int, int]:  # noqa: ANN401
        steps.append(kwargs["step"])
        return [], kwargs["step"], kwargs["trigger_idx"] + 1

    monkeypatch.setattr(lahc_module, "_run_llm_trigger", fake)
    return steps


def _run(stats: RunStats, **kwargs: Any) -> None:  # noqa: ANN401
    instance = _brazil()
    run_lahc(
        instance,
        build_greedy(instance, random.Random(0)),
        random.Random(1),
        max_iterations=4000,
        heuristics=kwargs.pop("heuristics", list(MANUAL_HEURISTICS)),
        selector=UCBSelector(),
        idle_limit=500,
        perturbations=False,
        llm_trigger_multiplier=1000,  # the stagnation trigger never fires
        stats=stats,
        **kwargs,
    )


def test_llm_fires_once_at_first_feasibility(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = _count_llm_calls(monkeypatch)
    stats = RunStats()
    _run(stats, llm_enabled=True, llm_on_feasible=True)
    assert stats.first_feasible_step is not None
    assert len(steps) == 1 and steps[0] > stats.first_feasible_step


def test_llm_fires_periodically_while_feasible(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = _count_llm_calls(monkeypatch)
    stats = RunStats()
    _run(stats, llm_enabled=True, llm_feasible_period=500)
    assert stats.first_feasible_step is not None
    assert len(steps) >= 2
    assert all(b - a >= 500 for a, b in pairwise(steps))


def test_no_feasibility_trigger_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = _count_llm_calls(monkeypatch)
    _run(RunStats(), llm_enabled=True)
    assert steps == []


def _llm(h_id: str, apply: Any) -> Heuristic:  # noqa: ANN401
    return Heuristic(
        id=h_id, name=h_id, protected=False, apply=apply, source="llm_fresh"
    )


def test_unproductive_llm_heuristic_is_removed() -> None:
    idle = _llm("llm_idle", lambda s, i, r: s)
    pool = [*MANUAL_HEURISTICS, idle]
    stats = RunStats()
    _run(stats, heuristics=pool, llm_prune_calls=30)
    assert stats.llm_unproductive_dropped == 1


def test_manual_heuristics_are_never_removed() -> None:
    stats = RunStats()
    _run(stats, heuristics=list(MANUAL_HEURISTICS), llm_prune_calls=30)
    assert stats.llm_unproductive_dropped == 0


def test_improving_llm_heuristic_outlives_its_window() -> None:
    # okno z poprawą zaczyna następne okno zamiast usuwać heurystykę; po
    # dojściu do optimum move_best też może wypaść, gdy całe okno bez poprawy
    move_best = next(h for h in MANUAL_HEURISTICS if h.id == "move_best")
    calls = [0]

    def helpful(s: Solution, i: Instance, r: random.Random) -> Solution:
        calls[0] += 1
        return move_best.apply(s, i, r)

    _run(
        RunStats(),
        heuristics=[*MANUAL_HEURISTICS, _llm("llm_helpful", helpful)],
        llm_prune_calls=30,
    )
    assert calls[0] > 30  # przeżyła pierwsze okno (60: wypadła po drugim)


def test_pruning_can_be_switched_off() -> None:
    idle = _llm("llm_idle", lambda s, i, r: s)
    stats = RunStats()
    _run(stats, heuristics=[*MANUAL_HEURISTICS, idle], llm_prune_calls=None)
    assert stats.llm_unproductive_dropped == 0


# ── luka do dolnego ograniczenia ─────────────────────────────────────────────


def test_gap_to_lower_bound() -> None:
    assert experiments.gap_to_lb("BR-SA-00", 0, 46) == 41
    assert experiments.gap_to_lb("BR-SA-00", 0, 5) == 0
    assert experiments.gap_to_lb("GR-H1-97", 0, 0) == 0
    assert experiments.gap_to_lb("ZA-WD-09", 39, 213) is None
    assert experiments.gap_to_lb("NO-SUCH", 0, 1) is None


# ── ruchy i zamiany bez kolizji, bramka kroku 4 (07.12.2026) ─────────────────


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


def _clashes(instance: Instance, solution: Solution) -> int:
    busy = resource_busy_slots(instance, solution)
    return sum(len(s) - len(set(s)) for s in busy.values())


def test_clash_free_checks_agree_with_the_plan() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    assert _clashes(instance, solution) == 0
    rng = random.Random(3)
    movable = [k for k, se in enumerate(solution.events) if se.time_ref]
    seen = {True: 0, False: 0}
    for _ in range(300):
        i, j = rng.sample(movable, 2)
        ok = swap_is_clash_free(instance, solution, i, j)
        seen[ok] += 1
        if ok:
            assert _clashes(instance, swap_times(solution, i, j)) == 0
        se = solution.events[i]
        t = rng.choice(valid_start_time_ids(instance, se.duration or 1))
        moved = replace(solution, events=[*solution.events])
        moved.events[i] = replace(se, time_ref=t)
        if move_is_clash_free(instance, solution, i, t):
            assert _clashes(instance, moved) == 0
        else:
            assert (
                t == se.time_ref
                or _clashes(instance, moved) > 0
                or (t not in valid_start_time_ids(instance, se.duration or 1))
            )
    assert seen[True] and seen[False]


def test_full_resources_of_br_sa_00() -> None:
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()["BR-SA-00"]
    assert len(full_resources(instance)) == 6  # all classes, 25 h in 25 slots
    user = build(_diagnostic(instance, build_greedy(instance, random.Random(0))))
    assert "6 resources are busy in EVERY slot" in user[1]["content"]


CLASHING_MOVE = """
def apply(solution, instance, rng):
    idx = [k for k, se in enumerate(solution.events) if se.time_ref]
    busy = resource_busy_slots(instance, solution)
    for i in idx:
        se = solution.events[i]
        for t in valid_start_time_ids(instance, se.duration):
            if t != se.time_ref and not move_is_clash_free(instance, solution, i, t):
                events = list(solution.events)
                events[i] = replace(se, time_ref=t)
                return replace(solution, events=events)
    raise ValueError("no move")
"""


def test_step4_rejects_heuristics_that_always_break_a_feasible_plan() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    pool = list(MANUAL_HEURISTICS)
    result, heuristic = validate(CLASHING_MOVE, "llm_clash", instance, solution, pool)
    assert heuristic is None and result.step_failed == 4
    assert "no feasible result" in result.error
    swapping = CLASHING_MOVE.replace("not move_is_clash_free", "move_is_clash_free")
    result, heuristic = validate(swapping, "llm_ok", instance, solution, pool)
    assert "no feasible result" not in result.error


# ── poprawki po teście discounted UCB + sa-lex (15.12.2026) ──────────────────


W = lahc_module.INFEASIBILITY_WEIGHT


def test_soft_only_best_while_infeasible_keeps_llm_stagnation() -> None:
    # BR-SA-00, seed 2: przy 1 naruszeniu twardym poprawy miękkie (127 -> 76)
    # zerowały licznik i LLM nie ruszył ani razu w 50 tys. iteracji
    reset = lahc_module._resets_llm_stagnation
    assert not reset(1 * W + 127, 1 * W + 76)
    assert reset(2 * W + 10, 1 * W + 90)  # mniej naruszeń twardych
    assert reset(1 * W + 10, 0 * W + 90)  # pierwszy plan wykonalny
    assert reset(0 * W + 60, 0 * W + 52)  # faza wykonalna: każda poprawa


def test_budget_left_fraction() -> None:
    left = lahc_module._budget_left
    assert left(0, 1000, 0.0, None) == 1.0
    assert left(900, 1000, 0.0, None) == pytest.approx(0.1)
    assert left(100, 1000, 75.0, 100.0) == pytest.approx(0.25)  # min z obu


def test_llm_not_called_near_end_of_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # seed 0 / a: drugie wywołanie na iteracji 48 103 z 50 000
    steps = _count_llm_calls(monkeypatch)
    _run(RunStats(), llm_enabled=True, llm_feasible_period=500, llm_min_remaining=0.5)
    assert steps and all(s < 2000 for s in steps)


def test_llm_heuristic_with_only_early_improvements_is_removed() -> None:
    # przed poprawką jedna „poprawa” dawała dożywotnią ochronę (llm_1105:
    # 2 poprawy, 2800 wywołań, 7,3% budżetu); teraz liczy się każde okno
    move_best = next(h for h in MANUAL_HEURISTICS if h.id == "move_best")
    calls = [0]

    def early(s: Solution, i: Instance, r: random.Random) -> Solution:
        calls[0] += 1
        return move_best.apply(s, i, r) if calls[0] <= 10 else s

    stats = RunStats()
    _run(
        stats,
        heuristics=[*MANUAL_HEURISTICS, _llm("llm_early", early)],
        llm_prune_calls=30,
    )
    assert stats.llm_unproductive_dropped == 1
