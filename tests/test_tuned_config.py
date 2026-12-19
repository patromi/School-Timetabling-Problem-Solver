"""Domyślna konfiguracja ze strojenia (configs/tuned.json) w experiments.py."""

from __future__ import annotations

import argparse
import json

import experiments
import pytest
from src.selectors import EpsilonGreedySelector, UCBSelector

SELECTORS = ["random", "epsilon-greedy", "ucb", "ucb-preprocessing"]


def _args(**over: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "tuned": None,
        "preset": "domyslny",
        "acceptance": ["sa"],
        "idle_limit": experiments.STAGNATION_LIMIT,
        "reheat": "remaining",
        "untuned_sa": False,
        "perturbations": False,
        "selectors": ["random", "epsilon-greedy", "ucb"],
    }
    base.update(over)
    return argparse.Namespace(**base)


def test_config_file_matches_tuning_result() -> None:
    saved = json.loads(experiments.DEFAULT_TUNED_CONFIG.read_text(encoding="utf-8"))
    root = experiments.DEFAULT_TUNED_CONFIG.parents[1]
    source_path = root / "data" / "results" / "tuning_v4" / "best_config.json"
    source = json.loads(source_path.read_text(encoding="utf-8"))
    for name in SELECTORS:
        assert saved[name] == source[name]


def test_default_is_tuned() -> None:
    assert experiments._resolve_tuned(_args()) == experiments.DEFAULT_TUNED_CONFIG
    assert experiments._resolve_tuned(_args(selectors=SELECTORS)) is not None


@pytest.mark.parametrize(
    "over",
    [
        {"tuned": "none"},
        {"preset": "przed_strojeniem"},
        {"acceptance": ["lahc"]},
        {"idle_limit": 1234},
        {"reheat": "full"},
        {"untuned_sa": True},
        {"perturbations": True},
        {"selectors": ["ucb", "ucb-c=0.1"]},
    ],
)
def test_default_skipped_when_run_overrides_it(over: dict[str, object]) -> None:
    assert experiments._resolve_tuned(_args(**over)) is None


def test_explicit_file_wins() -> None:
    assert str(experiments._resolve_tuned(_args(tuned="x.json"))) == "x.json"


def test_tuned_selectors_get_tuned_parameters() -> None:
    cfg = json.loads(experiments.DEFAULT_TUNED_CONFIG.read_text(encoding="utf-8"))
    ucb = experiments._tuned_selector("ucb", cfg["ucb"])
    assert isinstance(ucb, UCBSelector)
    assert ucb.c == cfg["ucb"]["c"] and ucb.alpha == cfg["ucb"]["alpha"]
    eps = experiments._tuned_selector("epsilon-greedy", cfg["epsilon-greedy"])
    assert isinstance(eps, EpsilonGreedySelector)
    assert eps.epsilon == cfg["epsilon-greedy"]["epsilon"]


def test_tuned_run_uses_tuned_sa_and_reward() -> None:
    cfg = json.loads(experiments.DEFAULT_TUNED_CONFIG.read_text(encoding="utf-8"))
    for name in ("ucb", "ucb-preprocessing"):
        r = experiments._run_one(
            "BR-SA-00", name, "sa", 0, 60.0, None, "greedy", False, False, (),
            False, "none", 3, 300, experiments.STAGNATION_LIMIT, "remaining",
            False, "none", cfg[name],
        )
        assert f"t0_factor={cfg[name]['t0']}" in r.acceptance_detail
        assert f"t_end={cfg[name]['t_end']}" in r.acceptance_detail
