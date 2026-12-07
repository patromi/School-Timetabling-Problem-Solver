"""Discounted UCB i dwutrybowe SA z PR #92 jako opcje, bez zmiany domyślnych."""

from __future__ import annotations

import inspect

import experiments
import run_solver
from src.acceptance import AutoSAAcceptance, LexicographicSAAcceptance
from src.lahc import run_lahc
from src.selectors import DiscountedUCBSelector, UCBSelector


def test_default_names_keep_the_old_classes() -> None:
    ucb = experiments._make_selector("ucb")
    assert type(ucb) is UCBSelector
    assert isinstance(experiments._make_acceptance("sa", 60.0, 1000), AutoSAAcceptance)


def test_new_names_select_pr92_classes() -> None:
    assert isinstance(experiments._make_selector("ucb-discounted"), DiscountedUCBSelector)
    sel = experiments._make_selector("ucb-discounted-g=0.99")
    assert isinstance(sel, DiscountedUCBSelector) and sel.gamma == 0.99
    acc = experiments._make_acceptance("sa-lex", 60.0, 1000)
    assert isinstance(acc, LexicographicSAAcceptance)


def test_run_lahc_defaults_unchanged() -> None:
    src = inspect.getsource(run_lahc)
    assert "selector = UCBSelector()" in src
    assert "else SimulatedAnnealingAcceptance()" in src


def test_run_solver_defaults_unchanged() -> None:
    args = run_solver._parse_args(["BR-SA-00"])
    assert args.selector == "ucb" and args.acceptance == "sa"


def test_pr92_selector_runs_without_tuned_config() -> None:
    r = experiments._run_one(
        "BR-SA-00", "ucb-discounted", "sa-lex", 0, 60.0, None, "greedy", False,
        False, (), False, "none", 3, 300, experiments.STAGNATION_LIMIT,
        "remaining", False, "none", None,
    )
    assert r.acceptance_detail.startswith("sa_lex")
    assert r.infeasibility_after <= r.infeasibility_before
