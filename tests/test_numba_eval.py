import random
from pathlib import Path

import pytest
from src.construct import build_greedy, build_initial
from src.cost import evaluate_cost
from src.evaluator_ref import evaluate_constraint_costs
from src.heuristics import MANUAL_HEURISTICS, _best_common_start
from src.incremental import IncrementalEvaluator, StructuralChangeError
from src.lahc import INCREMENTAL, NUMBA, run_lahc
from src.model import Instance, Solution, SolutionEvent
from src.moves import (
    _DEFECT_KEMPE_PROBABILITY,
    _build_kempe_board,
    _pick_defect_kempe_chain,
    _pick_general_kempe_chain,
    kempe_chain_move,
)
from src.numba_eval import NumbaIncrementalEvaluator
from src.parser import parse_archive

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _instance(name: str) -> Instance:
    return parse_archive(_load(name))[0]


@pytest.mark.parametrize("fixture", ["ArtificialSudoku4x4.xml", "BrazilInstance1.xml"])
def test_numba_initial_state_matches_reference(fixture: str) -> None:
    instance = _instance(fixture)
    solution = build_initial(instance, random.Random(0))

    evaluator = NumbaIncrementalEvaluator(instance, solution)

    assert evaluator.cost == evaluate_cost(instance, solution)
    assert evaluator.constraint_costs() == evaluate_constraint_costs(instance, solution)


@pytest.mark.parametrize("fixture", ["ArtificialSudoku4x4.xml", "BrazilInstance1.xml"])
def test_numba_probe_matches_full_eval(fixture: str) -> None:
    instance = _instance(fixture)
    rng = random.Random(1)
    solution = build_initial(instance, rng)
    evaluator = NumbaIncrementalEvaluator(instance, solution)
    before = evaluator.cost
    before_vector = evaluator.constraint_costs()

    for heuristic in MANUAL_HEURISTICS:
        try:
            candidate = heuristic.apply(solution, instance, rng)
        except ValueError:
            continue
        assert evaluator.probe(candidate) == evaluate_cost(instance, candidate)
        assert evaluator.cost == before
        assert evaluator.constraint_costs() == before_vector
        assert evaluator.solution is solution


def test_numba_commit_and_rollback_chain() -> None:
    instance = _instance("BrazilInstance1.xml")
    rng = random.Random(2)
    solution = build_initial(instance, rng)
    evaluator = NumbaIncrementalEvaluator(instance, solution)

    safe = [h for h in MANUAL_HEURISTICS if h.incremental_safe]
    for step in range(200):
        heuristic = rng.choice(safe)
        try:
            candidate = heuristic.apply(evaluator.solution, instance, rng)
        except ValueError:
            continue
        tx = evaluator.evaluate(candidate)
        assert tx.cost == evaluate_cost(instance, candidate)
        if step % 2 == 0:
            evaluator.accept(tx)
        else:
            evaluator.rollback(tx)
    assert evaluator.constraint_costs() == evaluate_constraint_costs(
        instance, evaluator.solution
    )


def test_numba_structural_change_error() -> None:
    instance = _instance("ArtificialSudoku4x4.xml")
    solution = build_initial(instance, random.Random(5))
    evaluator = NumbaIncrementalEvaluator(instance, solution)
    resplit = Solution(
        instance_ref=solution.instance_ref,
        events=[
            *solution.events,
            SolutionEvent(event_ref=solution.events[0].event_ref),
        ],
    )

    with pytest.raises(StructuralChangeError):
        evaluator.evaluate(resplit)
    assert evaluator.cost == evaluate_cost(instance, solution)
    assert evaluator.commit(resplit) == evaluate_cost(instance, resplit)


@pytest.mark.parametrize("fixture", ["ArtificialSudoku4x4.xml", "BrazilInstance1.xml"])
def test_numba_lahc_matches_incremental_trajectory_exactly(fixture: str) -> None:
    instance = _instance(fixture)
    initial = build_greedy(instance, random.Random(0))

    best_inc, cost_inc = run_lahc(
        instance,
        initial,
        random.Random(42),
        max_iterations=300,
        evaluation=INCREMENTAL,
    )
    best_nb, cost_nb = run_lahc(
        instance,
        initial,
        random.Random(42),
        max_iterations=300,
        evaluation=NUMBA,
    )

    assert cost_nb == cost_inc
    assert best_nb.events == best_inc.events
    assert evaluate_cost(instance, best_nb).as_scalar() == cost_nb


def test_numba_kempe_chain_matches_python_reference() -> None:
    instance = _instance("BrazilInstance1.xml")
    solution = build_greedy(instance, random.Random(0))

    for seed in range(20):
        fast = kempe_chain_move(instance, solution, random.Random(seed))
        py_rng = random.Random(seed)
        board = _build_kempe_board(instance, solution)
        ref = (
            _pick_defect_kempe_chain(board, py_rng)
            if board.violating_seeds and py_rng.random() < _DEFECT_KEMPE_PROBABILITY
            else None
        )
        if ref is None:
            ref = _pick_general_kempe_chain(board, py_rng)
        assert fast.events == ref.events


def test_numba_best_common_start_matches_incremental() -> None:
    instance = _instance("BrazilInstance1.xml")
    solution = build_greedy(instance, random.Random(0))
    ev_inc = IncrementalEvaluator(instance, solution)
    ev_nb = NumbaIncrementalEvaluator(instance, solution)

    dur1 = [i for i, se in enumerate(solution.events) if se.duration == 1]
    assert len(dur1) >= 2
    pair = dur1[:2]
    current = solution.events[pair[0]].time_ref
    assert current is not None

    for seed in range(10):
        sol_inc = _best_common_start(
            instance, solution, pair, current, ev_inc, random.Random(seed), max_probe=20
        )
        sol_nb = _best_common_start(
            instance, solution, pair, current, ev_nb, random.Random(seed), max_probe=20
        )
        assert sol_nb.events == sol_inc.events


def test_stamp_counters_go_past_the_int32_range() -> None:
    """The evaluator's stamp counters keep growing for the whole run (tens per
    iteration on instances with LinkEvents). Started just below 2**31, they
    must count on past it, with costs still equal to the full evaluation."""
    from src.evaluator_ref import evaluate_constraint_costs
    from src.heuristics import MANUAL_HEURISTICS
    from src.numba_eval import _ST_CTR, NumbaIncrementalEvaluator

    instance = _instance("BrazilInstance1.xml")
    solution = build_greedy(instance, random.Random(0))
    evaluator = NumbaIncrementalEvaluator(instance, solution)
    near = 2**31 - 3
    evaluator._scratch_time[_ST_CTR, :4] = near
    rng = random.Random(1)
    pool = [h for h in MANUAL_HEURISTICS if h.incremental_safe and h.applicable is None]
    for _ in range(80):
        try:
            candidate = rng.choice(pool).apply(solution, instance, rng)
        except ValueError:
            continue
        evaluator.commit(candidate)
        solution = candidate
    assert int(evaluator._scratch_time[_ST_CTR, :4].max()) > 2**31
    assert tuple(evaluator.constraint_costs()) == evaluate_constraint_costs(
        instance, solution
    )
