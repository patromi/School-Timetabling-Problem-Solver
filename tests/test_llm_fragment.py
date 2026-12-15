"""Wariant "frag": LLM wybiera fragment operatora LNS (src/llm/fragment.py).

Sprawdza: kontrolę wyniku choose_fragment, 4 kroki walidacji (dobry wybór
przechodzi, każdy rodzaj złego kodu odpada na właściwym kroku), heurystykę
z wyborem LLM w pętli (ścieżka z ewaluatorem, usunięcie po błędach strażnika)
i pool.maybe_generate: brak wywołania LLM przy planie niewykonalnym, prompt
i walidacja wariantu "frag" przy wykonalnym.
"""

import random
from functools import cache
from pathlib import Path
from unittest.mock import patch

import pytest
from src.construct import build_greedy
from src.cost import evaluate_cost
from src.heuristics import MANUAL_HEURISTICS
from src.incremental import IncrementalEvaluator
from src.lahc import RunStats, run_lahc
from src.llm import fragment
from src.llm.client import LLMResponse
from src.llm.guard import GuardedApply
from src.llm.pool import GenerationStats, maybe_generate
from src.model import Instance, Solution
from src.parser import parse_archive
from src.selectors import UCBSelector

FIXTURE = Path(__file__).parent / "fixtures" / "BrazilInstance1.xml"

GOOD = """
def choose_fragment(solution, instance, rng):
    movable = movable_event_indices(instance, solution)
    if not movable:
        raise ValueError("nothing to move")
    days = sorted({time_day(instance, solution.events[k].time_ref) for k in movable})
    chosen_days = set(rng.sample(days, min(2, len(days))))
    owners = sorted(
        {r for k in movable for r in event_resource_ids(instance, solution.events[k])}
    )
    picked = set(rng.sample(owners, min(2, len(owners))))
    frag = [
        k for k in movable
        if time_day(instance, solution.events[k].time_ref) in chosen_days
        and picked & set(event_resource_ids(instance, solution.events[k]))
    ]
    return frag[:40]
"""

BAD = {
    "no_function": (1, "def apply(solution, instance, rng):\n    return solution\n"),
    "forbidden": (
        1,
        "import os\ndef choose_fragment(solution, instance, rng):\n    return []\n",
    ),
    "crash": (2, "def choose_fragment(solution, instance, rng):\n    return 1 / 0\n"),
    "duplicates": (
        3,
        "def choose_fragment(solution, instance, rng):\n"
        "    k = movable_event_indices(instance, solution)[0]\n    return [k, k]\n",
    ),
    "out_of_range": (
        3,
        "def choose_fragment(solution, instance, rng):\n"
        "    return [len(solution.events) + 5]\n",
    ),
    "not_a_list": (3, "def choose_fragment(solution, instance, rng):\n    return 7\n"),
    "modifies_input": (
        3,
        "def choose_fragment(solution, instance, rng):\n"
        "    solution.events.reverse()\n    return []\n",
    ),
    "empty": (4, "def choose_fragment(solution, instance, rng):\n    return []\n"),
    "always_value_error": (
        4,
        "def choose_fragment(solution, instance, rng):\n    raise ValueError('no')\n",
    ),
}


@cache
def _brazil() -> Instance:
    return parse_archive(FIXTURE.read_text(encoding="utf-8"))[0]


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


def test_fragment_error() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    movable = fragment.movable_event_indices(instance, solution)
    assert fragment.fragment_error(instance, solution, movable[:3]) is None
    assert fragment.fragment_error(instance, solution, []) is None
    assert "twice" in str(fragment.fragment_error(instance, solution, [movable[0]] * 2))
    assert "not movable" in str(fragment.fragment_error(instance, solution, [-1]))
    assert "int" in str(fragment.fragment_error(instance, solution, ["0"]))
    assert "not a list" in str(fragment.fragment_error(instance, solution, None))
    too_many = list(range(fragment.MAX_FRAGMENT + 1))
    assert fragment.fragment_error(instance, solution, too_many) is not None


def test_good_chooser_passes_and_runs_in_the_loop() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    result, heuristic = fragment.validate(GOOD, "lns_llm_test", instance, solution, [])
    assert result.passed, result.error
    assert heuristic is not None
    assert isinstance(heuristic.guard, GuardedApply)
    assert heuristic.apply_with_evaluator is not None and heuristic.incremental_safe
    current = evaluate_cost(instance, solution)
    moved = 0
    for seed in range(20):
        ev = IncrementalEvaluator(instance, solution)
        try:
            out = heuristic.apply_with_evaluator(
                solution, instance, random.Random(seed), ev
            )
        except ValueError:
            continue
        moved += 1
        cost = evaluate_cost(instance, out)
        assert (cost.infeasibility, cost.objective) <= (
            current.infeasibility,
            current.objective,
        )
    assert moved > 0
    assert heuristic.guard.errors == 0


@pytest.mark.parametrize("name", sorted(BAD))
def test_bad_chooser_fails_at_the_right_step(name: str) -> None:
    step, code = BAD[name]
    instance, solution = _brazil(), _feasible_brazil()
    result, heuristic = fragment.validate(
        code, f"lns_llm_{name}", instance, solution, []
    )
    assert not result.passed
    assert heuristic is None
    assert result.step_failed == step, result.error


def test_broken_chooser_is_dropped_from_the_pool() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    # przechodzi walidację, potem psuje się na każdym wywołaniu
    heuristic = fragment.build_heuristic(
        "def choose_fragment(solution, instance, rng):\n    return {}['x']\n",
        "lns_llm_broken",
    )
    stats = RunStats()
    run_lahc(
        instance,
        solution,
        random.Random(0),
        max_iterations=300,
        heuristics=[*MANUAL_HEURISTICS[:3], heuristic],
        selector=UCBSelector(),
        perturbations=False,
        stats=stats,
    )
    assert stats.llm_heuristics_dropped == 1
    assert heuristic.guard.disabled


def _response(code: str) -> LLMResponse:
    return LLMResponse(
        content=code,
        model="mock",
        prompt_tokens=0,
        completion_tokens=0,
        elapsed_s=0.0,
        cached=False,
    )


def _generate(
    solution: Solution, infeasibility: int
) -> tuple[list, GenerationStats, list]:
    instance = _brazil()
    stats = GenerationStats()
    sent: list = []

    def fake_call(messages: list, **_kwargs: object) -> LLMResponse:
        sent.append(messages)
        return _response(GOOD)

    with patch("src.llm.client.call", side_effect=fake_call):
        new, _, _ = maybe_generate(
            instance=instance,
            solution=solution,
            pool=list(MANUAL_HEURISTICS),
            selector=None,
            constraint_costs=(0,) * len(instance.constraints),
            infeasibility=infeasibility,
            objective=evaluate_cost(instance, solution).objective,
            stagnant_iterations=1000,
            rng=random.Random(0),
            stats=stats,
            last_llm_step=-10_000,
            current_step=0,
            prompt_variant=fragment.VARIANT_FRAGMENT,
            n_candidates=1,
            use_cache=False,
        )
    return new, stats, sent


def test_frag_variant_waits_for_a_feasible_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path))
    new, stats, sent = _generate(
        build_greedy(_brazil(), random.Random(0)), infeasibility=5
    )
    assert new == [] and sent == [] and stats.total_calls == 0


def test_frag_variant_generates_a_chooser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path))
    new, stats, sent = _generate(_feasible_brazil(), infeasibility=0)
    assert len(sent) == 1
    assert "choose_fragment" in sent[0][0]["content"]
    assert stats.accepted == 1
    assert len(new) == 1 and new[0].id.startswith("lns_llm_")
    assert isinstance(new[0].guard, GuardedApply)
    assert list((tmp_path / "heuristics").glob("*lns_llm_*.py"))


def test_resource_costs_sum_to_busy_time_cost() -> None:
    from src.evaluator_ref import evaluate_constraint_costs
    from src.llm.helpers import resource_costs

    instance, solution = _brazil(), _feasible_brazil()
    costs = evaluate_constraint_costs(instance, solution)
    bounded = sum(
        cost
        for cost, c in zip(costs, instance.constraints, strict=True)
        if not c.required
        and c.type in ("ClusterBusyTimesConstraint", "LimitIdleTimesConstraint")
    )
    per_resource = resource_costs(instance, solution)
    assert sum(per_resource.values()) == bounded
    assert all(v > 0 for v in per_resource.values())


SEEDS_GOOD = """
def choose_seeds(solution, instance, rng):
    costs = resource_costs(instance, solution)
    movable = movable_event_indices(instance, solution)
    owners = sorted(costs) or sorted(
        {r for k in movable for r in event_resource_ids(instance, solution.events[k])}
    )
    r = rng.choice(owners)
    own = [k for k in movable if r in event_resource_ids(instance, solution.events[k])]
    if not own:
        raise ValueError("no lessons")
    rng.shuffle(own)
    return own[:4]
"""


def test_seed_variant_validates_and_grows_fragments() -> None:
    instance, solution = _brazil(), _feasible_brazil()
    result, heuristic = fragment.validate(
        SEEDS_GOOD,
        "seed_llm_test",
        instance,
        solution,
        [],
        variant=fragment.VARIANT_SEED,
    )
    assert result.passed, result.error
    assert heuristic is not None and isinstance(heuristic.guard, GuardedApply)
    too_many = (
        "def choose_seeds(solution, instance, rng):\n"
        "    return movable_event_indices(instance, solution)[:9]\n"
    )
    result, heuristic = fragment.validate(
        too_many, "seed_llm_bad", instance, solution, [], variant=fragment.VARIANT_SEED
    )
    assert not result.passed and result.step_failed == 3
    wrong_entry = "def choose_fragment(solution, instance, rng):\n    return []\n"
    result, _ = fragment.validate(
        wrong_entry,
        "seed_llm_bad2",
        instance,
        solution,
        [],
        variant=fragment.VARIANT_SEED,
    )
    assert not result.passed and result.step_failed == 1


# --- pamięć wyników choosera (--llm-memory, plan_lns_2026-12-09.md, punkt b) ---


def _rec(h_id: str, calls: int, improved: int, gain: int, order: int) -> "fragment.ChooserRecord":
    return fragment.ChooserRecord(
        h_id=h_id, code=f"# kod-{h_id}", calls=calls, improved=improved, gain=gain, order=order
    )


def test_select_memory_best_worst_latest() -> None:
    records = [
        _rec("a", 500, 50, 300, 0),  # 0.6 na wywołanie
        _rec("b", 400, 4, 8, 1),  # 0.02 na wywołanie: najgorszy
        _rec("c", 300, 60, 600, 2),  # 2.0 na wywołanie: najlepszy
        _rec("d", 20, 1, 3, 3),  # za mało wywołań na ranking, ale ostatni
    ]
    chosen = fragment.select_memory(records, min_calls=100)
    assert [(label, r.h_id) for label, r in chosen] == [
        ("best", "c"),
        ("worst", "b"),
        ("latest", "d"),
    ]


def test_select_memory_dedupes_and_handles_few_records() -> None:
    assert fragment.select_memory([], min_calls=100) == []
    one = [_rec("a", 500, 5, 10, 0)]
    assert [(lbl, r.h_id) for lbl, r in fragment.select_memory(one, min_calls=100)] == [
        ("best", "a")
    ]
    # nikt nie ma 100 wywołań: zostaje tylko ostatni, o ile był wywołany
    fresh = [_rec("a", 50, 0, 0, 0), _rec("b", 0, 0, 0, 1)]
    assert [(lbl, r.h_id) for lbl, r in fragment.select_memory(fresh, min_calls=100)] == [
        ("latest", "a")
    ]


def test_build_prompt_with_and_without_memory() -> None:
    from src.llm.prompt import Diagnostic

    instance, solution = _brazil(), _feasible_brazil()
    diagnostic = Diagnostic(
        instance=instance,
        solution=solution,
        infeasibility=0,
        objective=evaluate_cost(instance, solution).objective,
        constraint_costs=(0,) * len(instance.constraints),
        stagnant_iterations=10,
        pool=list(MANUAL_HEURISTICS),
        selector=None,
    )
    plain = fragment.build(diagnostic, fragment.VARIANT_SEED)
    empty = fragment.build(diagnostic, fragment.VARIANT_SEED, memory=[])
    assert plain == empty
    assert "Previous choosers" not in plain[-1]["content"]
    mem = [("best", _rec("c", 300, 60, 600, 2)), ("worst", _rec("b", 400, 4, 8, 1))]
    with_mem = fragment.build(diagnostic, fragment.VARIANT_SEED, memory=mem)
    text = with_mem[-1]["content"]
    assert "Previous choosers" in text
    assert "# kod-c" in text and "# kod-b" in text
    assert text.index("# kod-c") < text.index("# kod-b")
    assert "20.0%" in text and "1.0%" in text


def test_memory_reaches_the_second_llm_call_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pętla solvera z --llm-memory: pierwsze wywołanie LLM bez sekcji pamięci,
    drugie z kodem choosera przyjętego w pierwszym, z jego statystykami."""
    monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path))
    instance, solution = _brazil(), _feasible_brazil()
    sent: list = []

    def fake_call(messages: list, **_kwargs: object) -> LLMResponse:
        sent.append(messages[-1]["content"])
        return _response(GOOD + f"\n# wywolanie {len(sent)}\n")

    with patch("src.llm.client.call", side_effect=fake_call):
        run_lahc(
            instance,
            solution,
            random.Random(0),
            max_iterations=1500,
            heuristics=list(MANUAL_HEURISTICS),
            selector=UCBSelector(),
            perturbations=False,
            llm_enabled=True,
            llm_prompt_variant=fragment.VARIANT_FRAGMENT,
            llm_n_candidates=1,
            llm_on_feasible=True,
            llm_feasible_period=600,
            llm_memory=True,
            llm_memory_min_calls=1,
            seed=0,
        )
    assert len(sent) >= 2
    assert "Previous choosers" not in sent[0]
    assert "Previous choosers" in sent[1]
    assert "# wywolanie 1" in sent[1]


def test_without_memory_flag_prompt_has_no_memory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path))
    instance, solution = _brazil(), _feasible_brazil()
    sent: list = []

    def fake_call(messages: list, **_kwargs: object) -> LLMResponse:
        sent.append(messages[-1]["content"])
        return _response(GOOD + f"\n# wywolanie {len(sent)}\n")

    with patch("src.llm.client.call", side_effect=fake_call):
        run_lahc(
            instance,
            solution,
            random.Random(0),
            max_iterations=1500,
            heuristics=list(MANUAL_HEURISTICS),
            selector=UCBSelector(),
            perturbations=False,
            llm_enabled=True,
            llm_prompt_variant=fragment.VARIANT_FRAGMENT,
            llm_n_candidates=1,
            llm_on_feasible=True,
            llm_feasible_period=600,
            seed=0,
        )
    assert len(sent) >= 2
    assert all("Previous choosers" not in s for s in sent)
