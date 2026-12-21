"""Experiment runner: compares selectors, acceptance criteria, and LLM variants.

Usage:
    uv run python experiments.py
    uv run python experiments.py --time-limit 120 --workers 4
    uv run python experiments.py --instances BR-SA-00 ZA-WD-09 --seeds 0 1 2 3
    uv run python experiments.py --acceptance lahc sa

EXP-L1 — static pool vs LLM pool mode:
    uv run python experiments.py \\
        --selectors ucb \\
        --llm-variants none a \\
        --time-limit 300 --workers 96

    The time limit is search time: time spent in the LLM generator does not
    count against it and is reported separately (column llm_s). With a local
    Ollama (LLM_BACKEND=ollama) use --workers 1 so the runs do not compete
    for one GPU; with a vLLM server on another node (LLM_BACKEND=openai) the
    runs can be parallelised freely.
"""

import argparse
import csv
import json
import os
import random
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.acceptance import AcceptanceCriterion
    from src.model import Instance
    from src.selectors import HeuristicSelector

from src.lfs_sync import pull_generated as _lfs_pull

DEFAULT_ARCHIVE = Path(__file__).parent / "data" / "xhstt2014" / "XHSTT-2014.xml"
# Best parameters of the selector tuning (round 4, data/results/tuning_v4), the
# default configuration of every experiment; --tuned none switches it off.
DEFAULT_TUNED_CONFIG = Path(__file__).parent / "configs" / "tuned.json"
# Best known solutions and lower bounds of the XHSTT site (docs/cel_optimum.md)
BEST_KNOWN = Path(__file__).parent / "data" / "xhstt2014" / "best_known.csv"


def _lower_bounds() -> dict[str, tuple[int, int]]:
    """Instance id -> (hard, soft) lower bound from BEST_KNOWN ({} if absent)."""
    if not BEST_KNOWN.exists():
        return {}
    with BEST_KNOWN.open(newline="", encoding="utf-8") as f:
        return {
            row["instance"]: (int(row["lb_hard"]), int(row["lb_soft"]))
            for row in csv.DictReader(f)
        }


def gap_to_lb(instance_id: str, infeasibility: int, objective: int) -> int | None:
    """Soft cost above the lower bound for a plan that reaches the hard lower
    bound, None otherwise (no plan of that hardness, or no bound known)."""
    bound = _lower_bounds().get(instance_id)
    if bound is None or infeasibility != bound[0]:
        return None
    return objective - bound[1]


DEFAULT_INSTANCES = ["BR-SA-00", "ZA-WD-09", "AU-SA-96"]
DEFAULT_SELECTORS = ["random", "epsilon-greedy", "ucb"]
DEFAULT_ACCEPTANCE = ["sa"]
DEFAULT_SEEDS = list(range(10))
DEFAULT_TIME_LIMIT = 120  # seconds per run
# LLM prompt variants; "none" means LLM disabled (static pool).
DEFAULT_LLM_VARIANTS = ["none"]
DEFAULT_LLM_TRIGGER = 3  # idle_limit multiplier before LLM fires
HISTORY_LENGTH = 30
LOG_WINDOW_SIZE = 2000  # iterations per selector_window log record
# Iterations without a new best before perturbation; thirds of it are the
# low/medium/high stagnation buckets of the UCB state. Perturbations are off
# by default (see below), so it now only sets those buckets (and when the LLM
# generator fires). 6000 won the tuning (scripts/tune_selector.py, rounds 1
# and 2, docs/wnioski_strojenie_2026-11-24.md); it was 3000 before, chosen
# from the gaps between new_best records (BR-SA-00: p90 ~800, p99 ~7300).
STAGNATION_LIMIT = 6000
STAGNATION_LIMIT_BEFORE_TUNING = 3000
# SA starting temperature as a fraction of the starting cost, per selector,
# from the second tuning round (sa2final). Values in 0.01-0.05 ranked almost
# the same, so the split matters little; selectors not listed use the
# default 0.01.
TUNED_SA_T0 = {
    "random": 0.01,
    "epsilon-greedy": 0.01,
    "ucb": 0.02,
    "ucb-preprocessing": 0.02,
    "ucb-lex": 0.02,
}
DEFAULT_SA_T0 = 0.01
# A new best resets stagnation only if it improves the best cost at the last
# reset by at least this fraction (0 = every new best resets it). 0.05 was
# tried (experiment v3b vs v2, LAHC): perturbations then fired on ZA-WD-09,
# but UCB ended worse (mean hard 103.5 -> 112.3, 2:8 seeds, p = 0.020), so it
# is off.
MIN_RELATIVE_IMPROVEMENT = 0.0
# Iteration cap of one run. Runs are bounded by --time-limit; the cap only
# has to be out of reach. It used to be 10 million, which a fast instance
# (GR-PA-08 does ~3000 it/s) hits after ~1 h and then stops early.
MAX_ITERATIONS = 1_000_000_000

# Per-process cache of parsed XHSTT archives so workers parse XML at most once
# (or inherit the already-parsed dict via fork on Linux).
_ARCHIVE_INSTANCES: dict[Path, dict[str, "Instance"]] = {}


def _load_archive_instances(
    archive_path: Path = DEFAULT_ARCHIVE,
) -> dict[str, "Instance"]:
    resolved = archive_path.resolve()
    cached = _ARCHIVE_INSTANCES.get(resolved)
    if cached is None:
        from src.parser import parse_archive

        archive_text = archive_path.read_text(encoding="utf-8-sig")
        cached = {i.id: i for i in parse_archive(archive_text)}
        _ARCHIVE_INSTANCES[resolved] = cached
    return cached


def _init_worker(
    archive_path_str: str,
    evaluation: str,
    warmup_instance_id: str | None,
) -> None:
    instances = _load_archive_instances(Path(archive_path_str))
    if evaluation != "numba" or not instances:
        return
    from src.construct import build_initial
    from src.lahc import run_lahc

    inst = (
        instances[warmup_instance_id]
        if warmup_instance_id is not None and warmup_instance_id in instances
        else next(iter(instances.values()))
    )
    rng = random.Random(0)
    run_lahc(
        inst,
        build_initial(inst, rng),
        rng,
        max_iterations=15,
        evaluation="numba",
    )
    # compile (or load from cache) the LNS kernels too, outside the timed run
    from src.lns import rebuild, resource_day_fragment
    from src.numba_eval import NumbaIncrementalEvaluator

    plan = build_initial(inst, rng)
    rebuild(
        plan,
        inst,
        rng,
        resource_day_fragment()(plan, inst, rng),
        NumbaIncrementalEvaluator(inst, plan),  # type: ignore[arg-type]
        max_nodes=50,
    )


def _cost_by_type_from_costs(
    instance: "Instance", costs: Sequence[int]
) -> dict[str, dict[str, int]]:
    breakdown: dict[str, dict[str, int]] = {"hard": {}, "soft": {}}
    for constraint, value in zip(instance.constraints, costs, strict=True):
        if value:
            part = breakdown["hard" if constraint.required else "soft"]
            part[constraint.type] = part.get(constraint.type, 0) + value
    return breakdown


@dataclass
class RunResult:
    instance_id: str
    selector: str
    acceptance: str
    seed: int
    infeasibility_before: int
    objective_before: int
    infeasibility_after: int
    objective_after: int
    # wall-clock time of the whole run, search plus LLM (llm_s)
    elapsed_s: float
    iterations_done: int
    # full description of the acceptance criterion, e.g.
    # "sa_auto(t0_factor=0.01,t_end=1.0,budget=120s)": the short name "sa"
    # meant T0 = 1e-3 before 18.10.2026 and 1e-2 after, this does not drift
    acceptance_detail: str = ""
    # LLM fields — "none" / "a" / "b" / "rag"; rest are 0 when LLM disabled.
    llm_variant: str = "none"
    llm_trigger: int = DEFAULT_LLM_TRIGGER
    llm_calls: int = 0
    llm_candidates: int = 0
    llm_accepted: int = 0
    # wall-clock time in the LLM generator, outside the search time limit
    llm_s: float = 0.0
    # direct LLM operator variant: none / 1 / 2 / 3 / all
    llm_op: str = "none"
    # LLM requests without an answer; failed calls of LLM heuristics in the
    # solver loop and heuristics removed for them (src.llm.guard)
    llm_call_failures: int = 0
    llm_runtime_errors: int = 0
    llm_dropped: int = 0
    # LLM move operators (--llm-operator): calls, improving calls, failures
    llm_op_calls: int = 0
    llm_op_improved: int = 0
    llm_op_failures: int = 0
    # LLM heuristics removed for no improving candidate (src.lahc.LLM_PRUNE_CALLS)
    llm_unproductive_dropped: int = 0
    # soft cost above the known lower bound (data/xhstt2014/best_known.csv),
    # empty when the plan is not at the hard lower bound; at_optimum: gap 0
    gap_to_lb: int | None = None
    at_optimum: bool = False
    # LNS operator in the pool (--lns): "none", "random" (src.lns with the
    # default fragment chooser), "adaptive" (same, fragment size adapts) or
    # "violation" (fragment around a point of the soft cost).
    # Last column, so --resume on an older CSV only adds a trailing value.
    lns: str = "none"
    # --llm-memory: the fragment chooser prompt shows the earlier choosers
    # of the run with their results (src.llm.fragment.select_memory)
    llm_memory: bool = False


def _apply_preset(args: argparse.Namespace) -> None:
    """Older configurations with one flag instead of several.

    przed_strojeniem: the defaults from issue #82 until the tuning of
    24.11.2026 (experiment 1163195, data/results/static_v2): SA T0 = 0.01 for
    every selector, re-heated over the full budget after each perturbation,
    perturbations after 3000 idle iterations.
    bazowy: additionally everything from before issue #82."""
    if args.preset not in ("przed_strojeniem", "bazowy"):
        return
    args.untuned_sa = True
    args.reheat = "full"
    args.perturbations = True
    args.idle_limit = STAGNATION_LIMIT_BEFORE_TUNING
    if args.preset != "bazowy":
        return
    args.acceptance = ["sa-t0=1e-3" if a == "sa" else a for a in args.acceptance]
    args.selectors = ["ucb-a=0.08" if s == "ucb" else s for s in args.selectors]
    args.construct = "naive"
    args.select_perturbations = True
    if "repair_clash" not in args.exclude_heuristic:
        args.exclude_heuristic.append("repair_clash")


def _make_selector(selector_name: str) -> "HeuristicSelector":
    from src.selectors import EpsilonGreedySelector, RandomSelector, UCBSelector

    if selector_name == "epsilon-greedy":
        return EpsilonGreedySelector()
    if selector_name == "ucb-discounted":
        # PR #92: Discounted UCB (gamma 0.997) with the lexicographic reward
        # and work scaling chosen by run_lahc (reward_mode=None)
        from src.selectors import DiscountedUCBSelector

        return DiscountedUCBSelector()
    if selector_name.startswith("ucb-discounted-g="):
        from src.selectors import DiscountedUCBSelector

        gamma = float(selector_name.removeprefix("ucb-discounted-g="))
        return DiscountedUCBSelector(gamma=gamma)
    if selector_name == "epsilon-greedy-e02":
        return EpsilonGreedySelector(epsilon=0.2)
    if selector_name in ("ucb", "ucb-lex"):
        return UCBSelector()
    if selector_name == "ucb-2state":
        return UCBSelector(collapse_stagnation=True)
    if selector_name == "ucb-c03":
        return UCBSelector(c=0.3)
    if selector_name == "ucb-c2":
        return UCBSelector(c=2.0)
    if selector_name == "ucb-alpha005":
        return UCBSelector(alpha=0.05)
    if selector_name == "ucb-alpha015":
        return UCBSelector(alpha=0.15)
    if selector_name == "ucb-2state-c03":
        return UCBSelector(c=0.3, collapse_stagnation=True)
    if selector_name.startswith("ucb-a="):
        return UCBSelector(alpha=float(selector_name.removeprefix("ucb-a=")))
    if selector_name.startswith("ucb-alpha="):
        return UCBSelector(alpha=float(selector_name.removeprefix("ucb-alpha=")))
    if selector_name.startswith("ucb-c="):
        return UCBSelector(c=float(selector_name.removeprefix("ucb-c=")))
    if selector_name == "llm-policy":
        # 3-phase pipeline: placeholder; _run_one replaces it with LLMPolicySelector
        return UCBSelector()
    # ucb-preprocessing is handled in _run_one (needs instance access)
    return RandomSelector()


def _tuned_selector(name: str, cfg: dict[str, Any]) -> "HeuristicSelector":
    """Selector with the parameters of a tuning result (best_config.json of
    scripts/tune_selector.py, see --tuned), built as in that script."""
    from src.selectors import EpsilonGreedySelector, RandomSelector, UCBSelector

    if name == "random":
        return RandomSelector()
    if name == "epsilon-greedy":
        return EpsilonGreedySelector(epsilon=cfg["epsilon"], alpha=cfg["eps_alpha"])
    if name in ("ucb", "ucb-lex"):
        return UCBSelector(
            c=cfg["c"], alpha=cfg["alpha"], collapse_stagnation=cfg["states"] == 2
        )
    raise ValueError(f"--tuned nie obsługuje selektora {name!r}")


def _preprocessing_selector(
    instance: Any, pool: list[Any], tuned: dict[str, Any] | None
) -> tuple["HeuristicSelector", list[Any]]:
    """UCB with the initial Q map and pool filter of src.preprocessing; with a
    tuning result also its c, alpha and states, as in scripts/tune_selector.py."""
    from src.preprocessing import (
        analyze_instance,
        filter_heuristic_pool,
        get_initial_q_map,
    )
    from src.selectors import UCBSelector

    profile = analyze_instance(instance)
    q_map = get_initial_q_map(profile)
    if tuned is None:
        selector = UCBSelector(initial_q_map=q_map)
    else:
        selector = UCBSelector(
            initial_q_map=q_map,
            c=tuned["c"],
            alpha=tuned["alpha"],
            collapse_stagnation=tuned["states"] == 2,
        )
    return selector, filter_heuristic_pool(profile, pool)


def _sa_t0(selector_name: str, untuned: bool = False) -> float:
    """T0 factor of plain "sa": tuned per selector, or 0.01 for all."""
    if untuned:
        return DEFAULT_SA_T0
    return TUNED_SA_T0.get(selector_name, DEFAULT_SA_T0)


def _make_acceptance(
    acceptance_name: str,
    time_limit: float,
    iteration_budget: int | None = None,
    selector_name: str = "",
    reheat: str = "remaining",
    untuned_sa: bool = False,
    salex_p0_hard: float | None = None,
    salex_p0_soft: float | None = None,
) -> "AcceptanceCriterion":
    from src.acceptance import (
        AutoSAAcceptance,
        LAHCAcceptance,
        LexicographicSAAcceptance,
    )

    if acceptance_name == "sa-lex":
        # PR #92: two-mode SA on the (hard, soft) pair, temperatures
        # calibrated from the neighbourhood (run_lahc calls calibrate)
        kwargs: dict[str, object] = {
            "time_budget": time_limit,
            "iteration_budget": iteration_budget,
            "reheat": reheat,
        }
        if salex_p0_hard is not None:
            kwargs["p0_hard"] = salex_p0_hard
        if salex_p0_soft is not None:
            kwargs["p0_soft"] = salex_p0_soft
        return LexicographicSAAcceptance(**kwargs)  # type: ignore[arg-type]
    if acceptance_name == "lahc-L10":
        return LAHCAcceptance(10)
    if acceptance_name == "lahc-L100":
        return LAHCAcceptance(100)
    if acceptance_name == "lahc-L300":
        return LAHCAcceptance(300)
    t0_factor = {
        "sa": _sa_t0(selector_name, untuned_sa),
        "sa-t0005": 0.0005,
        "sa-t005": 0.005,
    }.get(acceptance_name)
    if t0_factor is None and acceptance_name.startswith("sa-t0="):
        t0_factor = float(acceptance_name.removeprefix("sa-t0="))
    if t0_factor is not None:
        return AutoSAAcceptance(
            t0_factor=t0_factor,
            time_budget=time_limit,
            iteration_budget=iteration_budget,
            reheat=reheat,
        )
    return LAHCAcceptance(HISTORY_LENGTH)


def _run_one(
    instance_id: str,
    selector_name: str,
    acceptance_name: str,
    seed: int,
    time_limit: float,
    log_path: "Path | None",
    construct: str = "greedy",
    select_perturbations: bool = False,
    time_aware_reward: bool = False,
    exclude_heuristics: tuple[str, ...] = (),
    perturbations: bool = False,
    llm_variant: str = "none",
    llm_trigger: int = DEFAULT_LLM_TRIGGER,
    iteration_budget: int | None = None,
    idle_limit: int = STAGNATION_LIMIT,
    reheat: str = "remaining",
    untuned_sa: bool = False,
    llm_op: str = "none",
    tuned: dict[str, Any] | None = None,
    salex_p0_hard: float | None = None,
    salex_p0_soft: float | None = None,
    save_xml_dir: "str | None" = None,
    initial_xml: "str | None" = None,
    evaluation: str = "numba",
    llm_on_feasible: bool = False,
    llm_feasible_period: int | None = None,
    # None: src.lahc.LLM_PRUNE_CALLS; 0: never remove an LLM heuristic
    llm_prune_calls: int | None = None,
    lns: str = "none",
    llm_memory: bool = False,
) -> RunResult:
    """Run one solver configuration. Imports inside so ProcessPoolExecutor
    can spawn cleanly without pickling the module-level state.

    `tuned` (the selector's entry of a tuning result, --tuned) overrides the
    selector parameters, SA T0 and final temperature, idle limit, reward,
    best bonus and perturbations with the tuned values."""
    import json
    from pathlib import Path as _Path

    import src.lahc as lahc_module
    from src.construct import build_greedy, build_initial
    from src.cost import cost_by_constraint_type
    from src.evaluator_ref import INFEASIBILITY_WEIGHT, evaluate_cost_components
    from src.heuristics import MANUAL_HEURISTICS
    from src.lahc import RunStats, run_lahc
    from src.llm.pool import GenerationStats
    from src.solve_log import SolveLogger

    instance = _load_archive_instances(DEFAULT_ARCHIVE)[instance_id]

    rng = random.Random(seed)
    if initial_xml is not None:
        from src.parser import parse_solution_groups

        soln_groups = parse_solution_groups(
            _Path(initial_xml).read_text(encoding="utf-8")
        )
        initial = soln_groups[0].solutions[0]
    else:
        build = build_greedy if construct == "greedy" else build_initial
        initial = build(instance, rng)
    init_costs: tuple[int, ...] | None = None
    if evaluation == "numba":
        from src.numba_eval import NumbaIncrementalEvaluator

        init_ev = NumbaIncrementalEvaluator(instance, initial)
        inf0, obj0 = init_ev.cost.infeasibility, init_ev.cost.objective
        if log_path is not None:
            init_costs = init_ev.constraint_costs()
    else:
        inf0, obj0 = evaluate_cost_components(instance, initial)

    base_pool = [h for h in MANUAL_HEURISTICS if h.id not in exclude_heuristics]
    if lns == "random":
        # LNS with the default chooser: the baseline for the LLM-chosen
        # fragment (--llm-variants frag), docs/plan_lns_2026-12-09.md
        from src.lns import LNS_HEURISTIC

        base_pool.append(LNS_HEURISTIC)
    elif lns == "adaptive":
        # fragment size adapts to search outcomes (Ye et al. 2025); the
        # heuristic holds that state, so a fresh one per run
        from src.lns import make_adaptive_lns_heuristic

        base_pool.append(make_adaptive_lns_heuristic())
    elif lns == "violation":
        # fragment around a point of the soft cost, may move to other days
        # (src.lns.violation_fragment, issue #107)
        from src.lns import VIOLATION_LNS_HEURISTIC

        base_pool.append(VIOLATION_LNS_HEURISTIC)
    elif lns != "none":
        raise ValueError(f"unknown --lns value {lns!r}")

    if selector_name == "ucb-preprocessing":
        selector, base_pool = _preprocessing_selector(instance, base_pool, tuned)
    elif tuned is not None:
        selector = _tuned_selector(selector_name, tuned)
    else:
        selector = _make_selector(selector_name)

    # None: run_lahc picks lex + work scaling for DiscountedUCBSelector
    reward_mode: str | None = "binary"
    if selector_name == "ucb-lex":
        reward_mode = "lex"
    elif selector_name.startswith("ucb-discounted"):
        reward_mode = None
    if tuned is not None:
        from src.acceptance import AutoSAAcceptance

        acceptance: AcceptanceCriterion = AutoSAAcceptance(
            t0_factor=tuned["t0"],
            t_end=tuned["t_end"],
            time_budget=time_limit,
            iteration_budget=iteration_budget,
            reheat="remaining",
        )
        idle_limit = int(tuned["idle"])
        reward_mode = tuned["reward"]
        perturbations = bool(tuned["perturb"])
        # a module constant; one worker process runs one run at a time
        lahc_module._BEST_BONUS = float(tuned["bonus"])
    else:
        acceptance = _make_acceptance(
            acceptance_name,
            time_limit,
            iteration_budget,
            selector_name,
            reheat,
            untuned_sa,
            salex_p0_hard,
            salex_p0_soft,
        )

    llm_enabled = llm_variant != "none"
    llm_stats = GenerationStats() if llm_enabled else None

    llm_operators = None
    if llm_op != "none":
        from src.llm.operator import LLM_OPERATOR_HEURISTICS

        op_map = {"1": [0], "2": [1], "3": [2], "all": [0, 1, 2]}
        llm_operators = [LLM_OPERATOR_HEURISTICS[i] for i in op_map[llm_op]]

    iters_done = [0]
    run_stats = RunStats()

    def _on_progress(it: int, _cost: int) -> None:
        iters_done[0] = it

    log_file = None
    logger = None
    if log_path is not None:
        log_file = _Path(log_path).open("w", encoding="utf-8")
        logger = SolveLogger(log_file, window_size=LOG_WINDOW_SIZE)

    t0 = time.monotonic()
    try:
        if selector_name == "llm-policy":
            from src.llm.policy_induction import induce_policy
            from src.selectors import LLMPolicySelector, UCBSelector
            from src.trace_collector import TraceCollector

            _WARM_FRAC = 0.15
            if iteration_budget is not None:
                _warm_iters = max(500, int(iteration_budget * _WARM_FRAC))
                _main_iters = iteration_budget - _warm_iters
                _warm_secs: float | None = None
                _main_secs: float | None = None
            else:
                _warm_iters = MAX_ITERATIONS
                _main_iters = MAX_ITERATIONS
                _warm_secs = time_limit * _WARM_FRAC
                _main_secs = time_limit * (1.0 - _WARM_FRAC)

            _trace = TraceCollector()
            _warm_acc = _make_acceptance(
                acceptance_name,
                _warm_secs or time_limit,
                _warm_iters if iteration_budget is not None else None,
                "ucb",
                reheat,
                untuned_sa,
                salex_p0_hard,
                salex_p0_soft,
            )
            _warm_best, _ = run_lahc(
                instance,
                initial,
                rng,
                max_iterations=_warm_iters,
                max_seconds=_warm_secs,
                selector=UCBSelector(),
                acceptance=_warm_acc,
                evaluation=evaluation,
                idle_limit=idle_limit,
                heuristics=base_pool,
                perturbations=perturbations,
                select_perturbations=select_perturbations,
                time_aware_reward=time_aware_reward,
                reward_mode="binary",
                trace_collector=_trace,
                on_progress=_on_progress,
                progress_every=LOG_WINDOW_SIZE,
                min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
                seed=seed,
            )
            _positive = _trace.positive_examples()
            _rules = induce_policy(_positive, [h.id for h in base_pool], rng)
            _policy_sel = LLMPolicySelector(rules=_rules, fallback=UCBSelector())
            acceptance = _make_acceptance(
                acceptance_name,
                _main_secs or time_limit,
                _main_iters if iteration_budget is not None else None,
                "ucb",
                reheat,
                untuned_sa,
                salex_p0_hard,
                salex_p0_soft,
            )
            best, best_cost = run_lahc(
                instance,
                _warm_best,
                rng,
                max_iterations=_main_iters,
                max_seconds=_main_secs,
                selector=_policy_sel,
                acceptance=acceptance,
                evaluation=evaluation,
                idle_limit=idle_limit,
                heuristics=base_pool,
                perturbations=perturbations,
                select_perturbations=select_perturbations,
                time_aware_reward=time_aware_reward,
                reward_mode="binary",
                logger=logger,
                on_progress=_on_progress,
                progress_every=LOG_WINDOW_SIZE,
                min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
                seed=seed,
                stats=run_stats,
            )
        else:
            best, best_cost = run_lahc(
                instance,
                initial,
                rng,
                max_iterations=iteration_budget
                if iteration_budget is not None
                else MAX_ITERATIONS,
                max_seconds=None if iteration_budget is not None else time_limit,
                selector=selector,
                acceptance=acceptance,
                evaluation=evaluation,
                on_progress=_on_progress,
                progress_every=LOG_WINDOW_SIZE,
                logger=logger,
                idle_limit=idle_limit,
                min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
                select_perturbations=select_perturbations,
                time_aware_reward=time_aware_reward,
                # ucb-lex: UCB with the lexicographic reward (src.lahc.selector_reward)
                reward_mode=reward_mode,
                heuristics=base_pool,
                perturbations=perturbations,
                llm_enabled=llm_enabled,
                llm_prompt_variant=llm_variant if llm_enabled else "a",
                llm_trigger_multiplier=llm_trigger,
                llm_stats=llm_stats,
                llm_operators=llm_operators,
                llm_on_feasible=llm_on_feasible,
                llm_feasible_period=llm_feasible_period,
                llm_prune_calls=(
                    lahc_module.LLM_PRUNE_CALLS
                    if llm_prune_calls is None
                    else (llm_prune_calls or None)
                ),
                llm_memory=llm_memory,
                seed=seed,
                stats=run_stats,
            )
    finally:
        if logger is not None:
            logger.flush()
        if log_file is not None:
            log_file.close()

    elapsed = time.monotonic() - t0
    if evaluation == "numba":
        inf1 = best_cost // INFEASIBILITY_WEIGHT
        obj1 = best_cost % INFEASIBILITY_WEIGHT
    else:
        inf1, obj1 = evaluate_cost_components(instance, best)

    if save_xml_dir is not None and inf1 == 0:
        from src.model import SolutionGroup
        from src.xml_writer import (
            extract_instance_archive,
            render_archive_with_solution_groups,
        )

        xml_dir = _Path(save_xml_dir)
        xml_dir.mkdir(parents=True, exist_ok=True)
        xml_name = f"{instance_id}_{selector_name}_{acceptance_name}_seed{seed:02d}_obj{obj1}.xml"
        archive_text = DEFAULT_ARCHIVE.read_text(encoding="utf-8-sig")
        single_xml = extract_instance_archive(archive_text, instance_id)
        group = SolutionGroup(id=f"{selector_name}_{instance_id}_seed{seed}", solutions=[best])
        (xml_dir / xml_name).write_text(
            render_archive_with_solution_groups(single_xml, [group]),
            encoding="utf-8",
        )
    gap = gap_to_lb(instance_id, inf1, obj1)

    llm_calls = llm_stats.total_calls if llm_stats else 0
    llm_candidates_gen = llm_stats.candidates_generated if llm_stats else 0
    llm_accepted = llm_stats.accepted if llm_stats else 0
    llm_failed_at_step = llm_stats.failed_at_step() if llm_stats else [0, 0, 0, 0]
    llm_call_failures = llm_stats.llm_call_failures if llm_stats else 0

    if logger is not None and log_path is not None:
        if evaluation == "numba":
            from src.numba_eval import NumbaIncrementalEvaluator

            assert init_costs is not None
            by_type_before = _cost_by_type_from_costs(instance, init_costs)
            by_type_after = _cost_by_type_from_costs(
                instance, NumbaIncrementalEvaluator(instance, best).constraint_costs()
            )
        else:
            by_type_before = cost_by_constraint_type(instance, initial)
            by_type_after = cost_by_constraint_type(instance, best)

        with _Path(log_path).open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "event": "run_summary",
                        "instance_id": instance_id,
                        "selector": selector_name,
                        "acceptance": acceptance_name,
                        "acceptance_detail": acceptance.name,
                        "evaluation": evaluation,
                        "seed": seed,
                        "construct": construct,
                        "select_perturbations": select_perturbations,
                        "perturbations": perturbations,
                        "time_aware_reward": time_aware_reward,
                        "exclude_heuristics": list(exclude_heuristics),
                        "llm_variant": llm_variant,
                        "llm_trigger": llm_trigger,
                        "llm_calls": llm_calls,
                        "llm_candidates": llm_candidates_gen,
                        "llm_accepted": llm_accepted,
                        "llm_failed_step1": llm_failed_at_step[0],
                        "llm_failed_step2": llm_failed_at_step[1],
                        "llm_failed_step3": llm_failed_at_step[2],
                        "llm_failed_step4": llm_failed_at_step[3],
                        "llm_call_failures": llm_call_failures,
                        "llm_runtime_errors": run_stats.llm_runtime_errors,
                        "llm_dropped": run_stats.llm_heuristics_dropped,
                        "llm_op_calls": run_stats.llm_op_calls,
                        "llm_op_improved": run_stats.llm_op_improved,
                        "llm_op_failures": run_stats.llm_op_failures,
                        "llm_unproductive_dropped": run_stats.llm_unproductive_dropped,
                        "gap_to_lb": gap,
                        "lns": lns,
                        "llm_memory": llm_memory,
                        "tuned": tuned,
                        "infeasibility_before": inf0,
                        "objective_before": obj0,
                        "infeasibility_after": inf1,
                        "objective_after": obj1,
                        "by_type_before": by_type_before,
                        "by_type_after": by_type_after,
                        "iterations_done": iters_done[0],
                        "elapsed_s": round(elapsed, 1),
                        "llm_s": round(run_stats.llm_s, 1),
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )

    return RunResult(
        instance_id=instance_id,
        selector=selector_name,
        acceptance=acceptance_name,
        seed=seed,
        infeasibility_before=inf0,
        objective_before=obj0,
        infeasibility_after=inf1,
        objective_after=obj1,
        elapsed_s=round(elapsed, 1),
        iterations_done=iters_done[0],
        acceptance_detail=acceptance.name,
        llm_variant=llm_variant,
        llm_trigger=llm_trigger,
        llm_calls=llm_calls,
        llm_candidates=llm_candidates_gen,
        llm_accepted=llm_accepted,
        llm_s=round(run_stats.llm_s, 1),
        llm_op=llm_op,
        llm_call_failures=llm_call_failures,
        llm_runtime_errors=run_stats.llm_runtime_errors,
        llm_dropped=run_stats.llm_heuristics_dropped,
        llm_op_calls=run_stats.llm_op_calls,
        llm_op_improved=run_stats.llm_op_improved,
        llm_op_failures=run_stats.llm_op_failures,
        llm_unproductive_dropped=run_stats.llm_unproductive_dropped,
        gap_to_lb=gap,
        at_optimum=gap == 0,
        lns=lns,
        llm_memory=llm_memory,
    )


def _print_table(results: list[RunResult]) -> None:
    from collections import defaultdict

    groups: dict[tuple[str, str, str, str], list[RunResult]] = defaultdict(list)
    for r in results:
        llm = r.llm_variant + (f"+lns-{r.lns}" if r.lns != "none" else "")
        groups[(r.instance_id, r.selector, r.acceptance, llm)].append(r)

    header = (
        f"{'Instancja':12} {'Selektor':15} {'Acc':4} {'LLM':9} {'N':>3} "
        f"{'inf_avg':>9} {'inf_min':>7} "
        f"{'obj_avg':>9} {'obj_min':>7} "
        f"{'t_avg':>7} {'llm_acc':>7}"
    )
    print("\n" + "=" * len(header))
    print(header)
    print("-" * len(header))

    for (inst, sel, acc, llm), runs in sorted(groups.items()):
        infs = [r.infeasibility_after for r in runs]
        objs = [r.objective_after for r in runs]
        ts = [r.elapsed_s for r in runs]
        llm_acc_total = sum(r.llm_accepted for r in runs)
        llm_cand_total = sum(r.llm_candidates for r in runs)
        llm_rate = f"{llm_acc_total}/{llm_cand_total}" if llm_cand_total > 0 else "-"
        print(
            f"{inst:12} {sel:15} {acc:4} {llm:9} {len(runs):>3} "
            f"{sum(infs) / len(infs):>9.1f} {min(infs):>7} "
            f"{sum(objs) / len(objs):>9.1f} {min(objs):>7} "
            f"{sum(ts) / len(ts):>7.1f}s {llm_rate:>7}"
        )
    print("=" * len(header))


def _append_csv(result: RunResult, path: Path) -> None:
    """Append one finished run to the results CSV (header on first write),
    so a long experiment killed half-way keeps every run it finished."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    col_names = [field.name for field in fields(RunResult)]
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=col_names)
        if new_file:
            writer.writeheader()
        writer.writerow(result.__dict__)


_JobKey = tuple[str, str, str, int, str, str, str, bool]


def _done_runs(path: Path) -> set[_JobKey]:
    """Keys (instance, selector, acceptance, seed, llm_variant, llm_op, lns,
    llm_memory) of the runs already in a results CSV, for --resume."""
    if not path.exists():
        return set()
    with path.open(newline="", encoding="utf-8") as f:
        return {
            (
                row["instance_id"],
                row["selector"],
                row["acceptance"],
                int(row["seed"]),
                row.get("llm_variant") or "none",
                row.get("llm_op") or "none",
                row.get("lns") or "none",
                row.get("llm_memory") == "True",
            )
            for row in csv.DictReader(f)
        }


def _pending_jobs(jobs: list[_JobKey], output: Path, resume: bool) -> list[_JobKey]:
    """With `resume`, the jobs not yet in `output`; without it all of them,
    and an existing `output` is removed so the new run starts it afresh."""
    if not resume:
        output.unlink(missing_ok=True)
        return jobs
    done_runs = _done_runs(output)
    print(f"--resume: {len(done_runs)} przebiegow juz w {output}, pomijam je")
    return [job for job in jobs if job not in done_runs]


def _resolve_tuned(args: argparse.Namespace) -> Path | None:
    """The tuning result to use: an explicit --tuned file, nothing for
    --tuned none, else DEFAULT_TUNED_CONFIG when it fits the run.

    The default is skipped (with a note) when the run asks for something the
    tuned configuration would override: an older preset, an acceptance other
    than plain SA, a selector the file does not cover (ablation variants such
    as ucb-c=0.1) or a hand-set idle limit, reheat, SA T0 or perturbations."""
    if args.tuned is not None:
        return None if args.tuned.lower() == "none" else Path(args.tuned)
    reasons = []
    if args.preset != "domyslny":
        reasons.append(f"--preset {args.preset}")
    if args.acceptance != ["sa"]:
        reasons.append(f"--acceptance {' '.join(args.acceptance)}")
    if args.idle_limit != STAGNATION_LIMIT and args.preset == "domyslny":
        reasons.append("--idle-limit")
    if args.reheat != "remaining" or args.untuned_sa or args.perturbations:
        reasons.append("--reheat/--untuned-sa/--perturbations")
    if not reasons:
        covered = json.loads(DEFAULT_TUNED_CONFIG.read_text(encoding="utf-8"))
        missing = [s for s in args.selectors if s not in covered]
        if missing:
            reasons.append(f"selektory spoza pliku: {' '.join(missing)}")
    if reasons:
        print(
            "Bez konfiguracji ze strojenia (" + "; ".join(reasons) + "): "
            "parametry z flag experiments.py"
        )
        return None
    return DEFAULT_TUNED_CONFIG


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Experiment: selector + acceptance comparison on XHSTT."
    )
    parser.add_argument("--instances", nargs="+", default=DEFAULT_INSTANCES)
    parser.add_argument("--selectors", nargs="+", default=DEFAULT_SELECTORS)
    parser.add_argument(
        "--acceptance",
        nargs="+",
        default=DEFAULT_ACCEPTANCE,
        help=(
            "Acceptance criteria: sa lahc sa-lex (default: sa; sa-lex = two-mode "
            "lexicographic SA of PR #92; lahc is historical)"
        ),
    )
    parser.add_argument(
        "--sa-lex-p0-hard",
        type=float,
        default=None,
        dest="salex_p0_hard",
        help=(
            "Nadpisuje p0_hard w LexicographicSAAcceptance (sa-lex). "
            "Domyślnie None = wartość z klasy (0.25). "
            "Użyj np. 0.40 dla instancji z bardzo wysoką gęstością kolizji."
        ),
    )
    parser.add_argument(
        "--sa-lex-p0-soft",
        type=float,
        default=None,
        dest="salex_p0_soft",
        help=(
            "Nadpisuje p0_soft w LexicographicSAAcceptance (sa-lex). "
            "Domyślnie None = wartość z klasy (0.30). "
            "Użyj np. 0.50 dla instancji zdominowanych przez koszt miękki."
        ),
    )
    parser.add_argument(
        "--save-xml",
        type=str,
        default=None,
        dest="save_xml",
        metavar="DIR",
        help=(
            "Katalog do zapisu rozwiązań XML. Zapisuje tylko wykonalne (inf=0). "
            "Nazwa pliku: <instance>_<selector>_<acceptance>_seed<N>_obj<M>.xml"
        ),
    )
    parser.add_argument(
        "--initial-xml",
        type=str,
        default=None,
        dest="initial_xml",
        metavar="FILE",
        help=(
            "Załaduj rozwiązanie startowe z pliku XML (XHSTT) zamiast budować od zera. "
            "Wszystkie seedy zaczynają od tego samego rozwiązania. "
            "Użyj np. z najlepszym wykonalnym wynikiem żeby budżet szedł wyłącznie na soft."
        ),
    )
    parser.add_argument("--seeds", nargs="+", type=int, default=DEFAULT_SEEDS)
    parser.add_argument(
        "--time-limit",
        type=float,
        default=DEFAULT_TIME_LIMIT,
        help=f"Max seconds per run (default {DEFAULT_TIME_LIMIT})",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=None,
        help=(
            "Max iterations per run; overrides --time-limit when set. "
            "SA cooling switches to iteration-budget mode."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(os.cpu_count() or 4, 8),
        help="Parallel workers (default: min(cpu_count, 8))",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/results/experiment_selectors.csv"),
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Keep the runs already in --output and run only the missing ones "
            "(without it an existing --output is overwritten)"
        ),
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("data/logs"),
        help="Directory for per-run JSONL logs (default: data/logs)",
    )
    parser.add_argument(
        "--construct",
        choices=["naive", "greedy"],
        default="greedy",
        help="Initial solution: greedy (clash-aware, default) or naive",
    )
    parser.add_argument(
        "--select-perturbations",
        action="store_true",
        help="Offer small/large_perturbation to the selector (pre-step-6)",
    )
    parser.add_argument(
        "--perturbations",
        action="store_true",
        help=(
            "Perturb after --idle-limit iterations without a new best "
            "(off by default since the tuning of 24.11.2026)"
        ),
    )
    parser.add_argument(
        "--no-perturbations",
        action="store_true",
        help="Never perturb on stagnation (the default now; kept for old scripts)",
    )
    parser.add_argument(
        "--idle-limit",
        type=int,
        default=STAGNATION_LIMIT,
        help=(
            "Iterations without a new best before a perturbation; thirds of it "
            f"are the UCB stagnation states (default {STAGNATION_LIMIT})"
        ),
    )
    parser.add_argument(
        "--reheat",
        choices=["remaining", "full"],
        default="remaining",
        help=(
            "SA after a perturbation cools over the rest of the budget "
            "(remaining, default) or over the full budget again (full, before "
            "24.11.2026)"
        ),
    )
    parser.add_argument(
        "--untuned-sa",
        action="store_true",
        help=f"SA T0 = {DEFAULT_SA_T0} for every selector instead of TUNED_SA_T0",
    )
    parser.add_argument(
        "--time-aware-reward",
        action="store_true",
        help="Scale the selector reward by mean move time / move time",
    )
    parser.add_argument(
        "--exclude-heuristic",
        action="append",
        default=[],
        help="Heuristic id to leave out of the pool (repeatable)",
    )
    parser.add_argument(
        "--no-logs",
        action="store_true",
        help="Disable per-run JSONL logging",
    )
    parser.add_argument(
        "--evaluation",
        choices=["numba", "incremental", "full"],
        default="numba",
        help="Candidate cost evaluator: numba (default), incremental, or full",
    )
    parser.add_argument(
        "--preset",
        choices=["domyslny", "przed_strojeniem", "bazowy"],
        default="domyslny",
        help=(
            "przed_strojeniem: the defaults before 24.11.2026 (SA T0 0.01 "
            "for all, reheat full, perturbations after 3000 idle iterations); "
            "bazowy: that plus every setting from before issue #82 -- SA with "
            "T0 1e-3, naive start, perturbations offered to the selector, "
            "UCB alpha 0.08, no repair_clash"
        ),
    )
    parser.add_argument(
        "--llm-variants",
        nargs="+",
        default=DEFAULT_LLM_VARIANTS,
        metavar="VARIANT",
        help=(
            "LLM prompt variants to include: none a b rag frag (frag: the LLM "
            "chooses the LNS fragment, feasible phase only) "
            "(default: none — static pool only). "
            "With a local Ollama use --workers 1 when any variant != none."
        ),
    )
    parser.add_argument(
        "--llm-trigger",
        type=int,
        default=DEFAULT_LLM_TRIGGER,
        help=f"idle_limit multiplier before LLM fires (default {DEFAULT_LLM_TRIGGER})",
    )
    parser.add_argument(
        "--lns",
        nargs="+",
        choices=["none", "random", "adaptive", "violation"],
        default=["none"],
        help=(
            "LNS operator in the pool (src/lns.py), a dimension of the matrix: "
            "none (default) or random (fragment of 4 resources x 2 days chosen "
            "at random, the baseline for --llm-variants frag) or adaptive (the same, "
            "with the lesson cap adapting between 8 and 24 to search outcomes) or "
            "violation (fragment around a point of the soft cost, of any "
            "constraint type, with one more day the lessons may move to)"
        ),
    )
    parser.add_argument(
        "--llm-operator",
        choices=["none", "1", "2", "3", "all"],
        default="none",
        help=(
            "Direct LLM operator called at stagnation (independent of --llm-variants): "
            "1=JSON moves, 2=event filter+best-slot, 3=chain-of-thought, "
            "all=all three in sequence (default: none)"
        ),
    )
    parser.add_argument(
        "--llm-on-feasible",
        action="store_true",
        help="wywołaj LLM raz, gdy najlepszy plan pierwszy raz jest wykonalny",
    )
    parser.add_argument(
        "--llm-feasible-period",
        type=int,
        default=None,
        metavar="N",
        help="w fazie wykonalnej wywołuj LLM co N iteracji (domyślnie wyłączone)",
    )
    parser.add_argument(
        "--llm-memory",
        action="store_true",
        help=(
            "warianty frag/seed: od drugiego wywołania LLM prompt pokazuje "
            "najlepszy, najgorszy i ostatni wybór fragmentu z tego przebiegu "
            "z ich skutecznością (docs/plan_lns_2026-12-09.md, punkt b)"
        ),
    )
    parser.add_argument(
        "--llm-prune-calls",
        type=int,
        default=None,
        metavar="N",
        help=(
            "usuń heurystykę LLM bez poprawiającego kandydata po N wywołaniach "
            "(domyślnie src.lahc.LLM_PRUNE_CALLS; 0 wyłącza)"
        ),
    )
    parser.add_argument(
        "--tuned",
        default=None,
        metavar="JSON|none",
        help=(
            "parametry selektorów, SA (T0, t_end), idle, nagrody i premii z wyniku "
            f"strojenia; domyślnie {DEFAULT_TUNED_CONFIG.relative_to(Path(__file__).parent)} "
            "(najlepsze ze strojenia), o ile selektory są w pliku, akceptacja to sa "
            "i nie podano --preset, --idle-limit, --reheat, --untuned-sa ani "
            "--perturbations; 'none' wyłącza"
        ),
    )
    parser.add_argument(
        "--llm-dir",
        type=Path,
        default=None,
        help=(
            "katalog na kod heurystyk LLM, pliki replay i cache odpowiedzi tego "
            "eksperymentu (domyślnie <output bez .csv>_llm); dzięki niemu nowy "
            "eksperyment nie odtwarza heurystyk ze starego"
        ),
    )
    args = parser.parse_args()
    _apply_preset(args)

    from src.llm.fragment import FRAGMENT_VARIANTS

    if args.llm_memory and not set(args.llm_variants) & set(FRAGMENT_VARIANTS):
        print(
            "--llm-memory działa tylko z wariantami frag/seed; "
            "tutaj nie zmienia niczego"
        )

    tuned_path = _resolve_tuned(args)
    tuned_configs: dict[str, dict[str, Any]] = {}
    if tuned_path is not None:
        args.tuned = tuned_path
        tuned_configs = json.loads(tuned_path.read_text(encoding="utf-8"))
        missing = [s for s in args.selectors if s not in tuned_configs]
        if missing:
            sys.exit(
                f"--tuned: brak konfiguracji dla selektorów {missing} w {args.tuned}"
            )
        if args.acceptance != ["sa"]:
            sys.exit(
                "--tuned ustala kryterium akceptacji (SA); nie podawaj --acceptance"
            )
        print(f"Konfiguracja ze strojenia: {args.tuned}")
        for s in args.selectors:
            print(f"  {s}: {tuned_configs[s]}")

    llm_variants: list[str] = args.llm_variants
    has_llm = any(v != "none" for v in llm_variants)

    if has_llm:
        _lfs_pull(verbose=True)
        llm_dir = args.llm_dir or args.output.with_name(args.output.stem + "_llm")
        llm_dir.mkdir(parents=True, exist_ok=True)
        # inherited by the worker processes; read by src.llm.pool/replay/client
        os.environ["LLM_DATA_DIR"] = str(llm_dir.resolve())
        print(f"Pliki LLM (kod, replay, cache): {llm_dir}")
    if (
        has_llm
        and args.workers > 1
        and os.environ.get("LLM_BACKEND", "ollama") == "ollama"
    ):
        print(
            "UWAGA: --llm-variants zawiera warianty LLM, --workers > 1 i lokalna "
            "Ollama. Wiele procesow moze rywalizowac o GPU. Zalecane --workers 1.",
            file=sys.stderr,
        )

    log_dir: Path | None = None
    if not args.no_logs:
        log_dir = args.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)

    jobs = [
        (inst, sel, acc, seed, llm, args.llm_operator, lns, args.llm_memory)
        for inst in args.instances
        for sel in args.selectors
        for acc in args.acceptance
        for seed in args.seeds
        for llm in llm_variants
        for lns in args.lns
    ]
    jobs = _pending_jobs(jobs, args.output, args.resume)
    total = len(jobs)
    print(
        f"Eksperyment: {len(args.instances)} instancji x "
        f"{len(args.selectors)} selektorow x "
        f"{len(args.acceptance)} kryteriow x "
        f"{len(args.seeds)} seedow x "
        f"{len(llm_variants)} LLM-wariantow x {len(args.lns)} LNS = {total} uruchomien"
    )
    if args.iterations is not None:
        print(
            f"  Limit iteracji: {args.iterations}/run  "
            f"Workers: {args.workers}  Ewaluator: {args.evaluation}"
        )
        print("  Szacowany czas całkowity: nieznany (tryb iteracyjny)")
    else:
        print(
            f"  Limit czasu: {args.time_limit:.0f}s/run  "
            f"Workers: {args.workers}  Ewaluator: {args.evaluation}"
        )
        est_wall = args.time_limit * total / args.workers
        print(f"  Szacowany czas całkowity: ~{est_wall / 60:.0f} min")
    if log_dir:
        print(f"  Logi JSONL: {log_dir}/\n")
    else:
        print()

    def _log_name(
        inst: str, sel: str, acc: str, seed: int, llm: str, lns: str
    ) -> "Path | None":
        if log_dir is None:
            return None
        llm_tag = f"_llm-{llm}" if llm != "none" else ""
        llm_tag += f"_lns-{lns}" if lns != "none" else ""
        llm_tag += "_mem" if args.llm_memory and llm in FRAGMENT_VARIANTS else ""
        return log_dir / f"{inst}_{sel}{llm_tag}_{acc}_seed{seed:02d}.jsonl"

    results: list[RunResult] = []
    done = 0
    t_wall = time.monotonic()

    if jobs:
        # Parse the XHSTT archive once before spawning/forking workers.
        _load_archive_instances(DEFAULT_ARCHIVE)
        with ProcessPoolExecutor(
            max_workers=args.workers,
            initializer=_init_worker,
            initargs=(str(DEFAULT_ARCHIVE), args.evaluation, jobs[0][0]),
        ) as pool:
            futures = {
                pool.submit(
                    _run_one,
                    inst,
                    sel,
                    acc,
                    seed,
                    args.time_limit,
                    _log_name(inst, sel, acc, seed, llm, lns),
                    args.construct,
                    args.select_perturbations,
                    args.time_aware_reward,
                    tuple(args.exclude_heuristic),
                    args.perturbations and not args.no_perturbations,
                    llm,
                    args.llm_trigger,
                    args.iterations,
                    args.idle_limit,
                    args.reheat,
                    args.untuned_sa,
                    llm_op,
                    tuned_configs.get(sel),
                    args.salex_p0_hard,
                    args.salex_p0_soft,
                    args.save_xml,
                    args.initial_xml,
                    args.evaluation,
                    args.llm_on_feasible,
                    args.llm_feasible_period,
                    args.llm_prune_calls,
                    lns,
                    mem and llm in FRAGMENT_VARIANTS,
                ): (inst, sel, acc, seed, llm, llm_op, lns)
                for inst, sel, acc, seed, llm, llm_op, lns, mem in jobs
            }
            for fut in as_completed(futures):
                inst, sel, acc, seed, llm, llm_op, lns = futures[fut]
                try:
                    r = fut.result()
                    results.append(r)
                    _append_csv(r, args.output)
                    done += 1
                    llm_info = (
                        f"  llm={llm} acc={r.llm_accepted}/{r.llm_candidates}"
                        if llm != "none"
                        else ""
                    )
                    op_info = f"  op={llm_op}" if llm_op != "none" else ""
                    op_info += f"  lns={lns}" if lns != "none" else ""
                    print(
                        f"  [{done:>3}/{total}] {inst:12} {sel:15} {acc:4} seed={seed}  "
                        f"inf={r.infeasibility_after:>5}  obj={r.objective_after:>6}  "
                        f"iter={r.iterations_done:>7}  {r.elapsed_s:.0f}s{llm_info}{op_info}"
                    )
                except Exception as e:
                    done += 1
                    print(
                        f"  [{done:>3}/{total}] {inst} {sel} {acc} seed={seed} "
                        f"llm={llm} op={llm_op} lns={lns}  BLAD: {e}",
                        file=sys.stderr,
                    )

    elapsed_min = (time.monotonic() - t_wall) / 60
    print(f"\nWszystkie uruchomienia zakonczone w {elapsed_min:.1f} min")
    _print_table(results)
    print(f"\nWyniki zapisane do: {args.output}")


if __name__ == "__main__":
    main()
