"""Czwarta runda tune_selector.py: konfiguracje wyścigu przechodzą przez CSV
bez zmian, więc wyścig odtworzony z pliku podejmuje te same decyzje."""

import random
from pathlib import Path

import pytest
from scripts.tune_selector import (
    RACE_SELECTORS,
    RACE_SPACES,
    Config,
    append_rows,
    config_from_point,
    point_from_config,
    race_results,
    read_rows,
)
from src.frace import point_id, sample_uniform


def _row(
    cfg: Config, instance: str, seed: int, inf: int, obj: int
) -> dict[str, object]:
    from dataclasses import asdict

    return {
        "config_id": cfg.id,
        **asdict(cfg),
        "instance": instance,
        "seed": seed,
        "iterations": 300,
        "inf_before": 9,
        "obj_before": 99,
        "inf": inf,
        "obj": obj,
        "elapsed_s": 1.0,
    }


@pytest.mark.parametrize("selector", RACE_SELECTORS)
def test_point_config_roundtrip(selector: str) -> None:
    for point in sample_uniform(RACE_SPACES[selector], 20, random.Random(5)):
        cfg = config_from_point(selector, point)
        assert cfg.selector == selector
        assert not cfg.perturb
        assert point_id(point_from_config(cfg)) == point_id(point)


def test_distinct_points_give_distinct_config_ids() -> None:
    points = sample_uniform(RACE_SPACES["ucb"], 50, random.Random(6))
    ids = {config_from_point("ucb", p).id for p in points}
    assert len(ids) == 50


def test_race_results_survive_csv(tmp_path: Path) -> None:
    path = tmp_path / "race_ucb.csv"
    points = sample_uniform(RACE_SPACES["ucb"], 5, random.Random(7))
    rows = [
        _row(config_from_point("ucb", p), "GR-PA-08", 500 + i, i % 2, 10 * i)
        for i, p in enumerate(points)
    ]
    append_rows(path, rows[:2])
    append_rows(path, rows[2:])  # dopisanie bez drugiego nagłówka
    results = race_results(read_rows(path))
    assert set(results) == {
        (point_id(p), "GR-PA-08", 500 + i) for i, p in enumerate(points)
    }
    assert results[(point_id(points[1]), "GR-PA-08", 501)] == 10**9 + 10


def test_epsilon_defaults_keep_old_config_ids() -> None:
    # rundy 1-3 zapisały id bez epsilon; domyślne wartości go nie zmieniają
    cfg = Config("epsilon-greedy", t0=0.01, idle=6000, perturb=False)
    assert "|eps=" not in cfg.id
    tuned = Config("epsilon-greedy", t0=0.01, idle=6000, epsilon=0.2, eps_alpha=0.01)
    assert "eps=0.2" in tuned.id


def test_t_end_default_keeps_old_ids_and_is_tuned() -> None:
    assert "t_end" not in Config("random", t0=0.01, idle=6000).id
    assert "|t_end=0.5" in Config("random", t0=0.01, idle=6000, t_end=0.5).id
    for selector in RACE_SELECTORS:
        assert "t_end" in {p.name for p in RACE_SPACES[selector]}
