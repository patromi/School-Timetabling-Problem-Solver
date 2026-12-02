"""Testy src/frace.py — próbkowanie, test Friedmana-Conovera, wyścig."""

import random

import pytest
from scipy.stats import friedmanchisquare
from src.frace import (
    Param,
    Point,
    RaceSettings,
    RunKey,
    friedman_conover_eliminate,
    plan_race,
    point_id,
    sample_around,
    sample_uniform,
)

SPACE = (
    Param("t0", "real", 1e-4, 1e-1, log=True),
    Param("idle", "int", 1500, 25000, log=True),
    Param("bonus", "real", 0.0, 1.0),
    Param("reward", "cat", choices=("binary", "lex")),
)


def _in_space(point: Point) -> bool:
    for p in SPACE:
        v = point[p.name]
        if p.kind == "cat":
            if v not in p.choices:
                return False
        elif not (p.low <= float(v) <= p.high):
            return False
    return isinstance(point["idle"], int)


# ── parametry i próbkowanie ────────────────────────────────────────────────


def test_param_rejects_bad_range() -> None:
    with pytest.raises(ValueError):
        Param("x", "real", 1.0, 1.0)
    with pytest.raises(ValueError):
        Param("x", "real", 0.0, 1.0, log=True)
    with pytest.raises(ValueError):
        Param("x", "cat")


def test_sample_uniform_is_deterministic_distinct_and_in_bounds() -> None:
    a = sample_uniform(SPACE, 30, random.Random(7))
    b = sample_uniform(SPACE, 30, random.Random(7))
    assert a == b
    assert len({point_id(p) for p in a}) == 30
    assert all(_in_space(p) for p in a)


def test_sample_uniform_stops_when_space_is_exhausted() -> None:
    space = (Param("reward", "cat", choices=("binary", "lex")),)
    assert len(sample_uniform(space, 10, random.Random(0))) == 2


def test_sample_around_stays_in_bounds_and_avoids_elites() -> None:
    elites = sample_uniform(SPACE, 3, random.Random(1))
    children = sample_around(elites, SPACE, 40, 1, random.Random(2))
    assert len(children) == 40
    assert all(_in_space(p) for p in children)
    assert not {point_id(p) for p in children} & {point_id(e) for e in elites}


def test_sample_around_shrinks_with_iteration() -> None:
    elite: Point = {"t0": 1e-2, "idle": 6000, "bonus": 0.5, "reward": "lex"}

    def mean_bonus_distance(iteration: int) -> float:
        kids = sample_around([elite], SPACE, 200, iteration, random.Random(3))
        return sum(abs(float(k["bonus"]) - 0.5) for k in kids) / len(kids)

    assert mean_bonus_distance(4) < mean_bonus_distance(1)


# ── test Friedmana z post-hoc Conovera ─────────────────────────────────────


def test_friedman_statistic_matches_scipy() -> None:
    rng = random.Random(0)
    costs = {name: [rng.random() for _ in range(12)] for name in "abcd"}
    _, p_ours = friedman_conover_eliminate(costs, alpha=0.0)
    p_scipy = friedmanchisquare(*costs.values()).pvalue
    assert p_ours == pytest.approx(p_scipy)


def test_clearly_worse_configuration_is_dropped() -> None:
    rng = random.Random(1)
    good = [rng.random() for _ in range(12)]
    costs = {
        "a": good,
        "b": [g + rng.random() * 0.01 for g in good],
        "worse": [g + 10 for g in good],
    }
    survivors, p = friedman_conover_eliminate(costs)
    assert p < 0.05
    assert "worse" not in survivors
    assert "a" in survivors


def test_equivalent_configurations_all_survive() -> None:
    rng = random.Random(2)
    costs = {name: [rng.random() for _ in range(12)] for name in "abc"}
    survivors, p = friedman_conover_eliminate(costs)
    assert p >= 0.05
    assert sorted(survivors) == ["a", "b", "c"]


def test_all_ties_and_tiny_inputs_drop_nothing() -> None:
    assert friedman_conover_eliminate({"a": [1, 1], "b": [1, 1]}) == (["a", "b"], 1.0)
    assert friedman_conover_eliminate({"a": [1, 2]}) == (["a"], 1.0)
    assert friedman_conover_eliminate({"a": [1], "b": [2]}) == (["a", "b"], 1.0)


# ── wyścig ─────────────────────────────────────────────────────────────────


def _settings(**kw: object) -> RaceSettings:
    base: dict[str, object] = {
        "name": "test",
        "space": SPACE,
        "instances": ("I1", "I2", "I3"),
        "budget": 600,
        "seed_base": 500,
        "rng_seed": 11,
    }
    base.update(kw)
    return RaceSettings(**base)  # type: ignore[arg-type]


def _cost(key: RunKey) -> float:
    """Sztuczny solver: koszt rośnie z odległością t0 od 1e-2, plus szum
    wyznaczony przez instancję i seed."""
    pid, inst, seed = key
    t0 = float(pid.split("t0=")[1].split("|")[0])
    noise = random.Random(f"{inst}-{seed}-{pid}").random()
    return abs(t0 - 1e-2) * 1000 + noise


def _run(settings: RaceSettings) -> tuple[dict[RunKey, float], int]:
    results: dict[RunKey, float] = {}
    rounds = 0
    while True:
        status = plan_race(settings, results)
        if status.done:
            return results, rounds
        rounds += 1
        for point, inst, seed in status.pending:
            key = (point_id(point), inst, seed)
            results[key] = _cost(key)


def test_race_finds_good_region_and_respects_budget() -> None:
    settings = _settings()
    results, _ = _run(settings)
    final = plan_race(settings, results)
    assert final.done and final.elites
    best_t0 = float(final.elites[0]["t0"])
    assert 1e-3 < best_t0 < 5e-2
    # przekroczenie możliwe najwyżej o jeden krok min_steps na początku iteracji
    assert len(results) <= settings.budget * 1.25
    assert final.used == len(results)


def test_tiny_budget_still_races() -> None:
    # przy małym budżecie iteracja i tak ma kandydatów ponad elitę i coś liczy
    settings = _settings(budget=30, instances=("I1",))
    results, _ = _run(settings)
    final = plan_race(settings, results)
    assert final.done and final.used > 0
    assert len(final.elites) <= settings.n_elites


def test_race_is_replayable_from_results() -> None:
    settings = _settings()
    results, _ = _run(settings)
    first = plan_race(settings, results)
    # te same wyniki w innej kolejności dają tę samą elitę i ten sam log
    shuffled = dict(sorted(results.items(), key=lambda kv: kv[0][::-1]))
    second = plan_race(settings, shuffled)
    assert [point_id(p) for p in first.elites] == [point_id(p) for p in second.elites]
    assert first.log == second.log


def test_race_resumes_after_partial_results() -> None:
    settings = _settings()
    status = plan_race(settings, {})
    assert status.pending
    # pierwsza prośba obejmuje min_steps kroków dla każdej konfiguracji
    seeds = {seed for _, _, seed in status.pending}
    assert seeds == {500, 501}
    # połowa wyników: plan prosi dokładnie o resztę
    half = {
        (point_id(p), i, s): _cost((point_id(p), i, s))
        for p, i, s in status.pending[: len(status.pending) // 2]
    }
    again = plan_race(settings, half)
    assert len(again.pending) == len(status.pending) - len(half)
