import math
import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.acceptance import (
    AcceptanceCriterion,
    LexicographicSAAcceptance,
    SimulatedAnnealingAcceptance,
)
from src.cost import evaluate_cost
from src.evaluator_ref import INFEASIBILITY_WEIGHT, evaluate_constraint_costs
from src.heuristics import MANUAL_HEURISTICS, Heuristic
from src.incremental import (
    IncrementalEvaluator,
    StructuralChangeError,
    Transaction,
    total_probes_done,
)
from src.llm.fragment import MEMORY_MIN_CALLS, ChooserRecord, select_memory
from src.llm.guard import GuardedApply, LLMHeuristicFailure
from src.llm.pool import (
    DEFAULT_N_CANDIDATES,
    LLM_COOLDOWN_ITERATIONS,
    GenerationStats,
    maybe_generate,
)
from src.llm.prompt import VARIANT_A
from src.model import Instance, Solution
from src.selectors import (
    DiscountedUCBSelector,
    HeuristicSelector,
    SolverState,
    UCBSelector,
)
from src.solve_log import SolveLogger
from src.trace_collector import TraceCollector, TraceEntry, compute_features

FULL = "full"
INCREMENTAL = "incremental"
VERIFY = "verify"
NUMBA = "numba"

_BEST_BONUS = 0.1

# Selector reward modes (see selector_reward).
REWARD_BINARY = "binary"
REWARD_LEX = "lex"
REWARD_MODES = (REWARD_BINARY, REWARD_LEX)
# REWARD_LEX: reward for a soft-only improvement while the plan is infeasible.
# Small but not zero: hard reductions are rare, so with 0 here every Q would
# decay to ~0 and UCB would fall back to round-robin.
_SOFT_ONLY_REWARD = 0.1


def selector_reward(
    candidate_cost: int,
    current_cost: int,
    best_cost: int,
    mode: str = REWARD_BINARY,
    best_bonus: float = _BEST_BONUS,
) -> float:
    """Selector reward for one candidate (regardless of its acceptance).

    REWARD_BINARY: 1 if the candidate improves on the current solution,
    else 0 -- a hard and a soft improvement count the same. Binary rather
    than relative to the flattened cost: with INFEASIBILITY_WEIGHT in the
    denominator a soft improvement was worth ~1e-6 while any hard violation
    remained, which left every selector Q at ~0 and UCB choosing round-robin.

    REWARD_LEX: the same once the current solution is feasible; while it is
    infeasible, 1 only for fewer hard violations and _SOFT_ONLY_REWARD for
    a soft-only improvement, so the selector learns which heuristics reduce
    the hard cost first (24.11.2026: with REWARD_BINARY UCB starved
    repair_clash, the heuristic behind most hard reductions).

    Either way `best_bonus` is added when the candidate beats the global
    best."""
    if mode not in REWARD_MODES:
        raise ValueError(f"reward mode must be one of {REWARD_MODES}, got {mode!r}")
    bonus = best_bonus if candidate_cost < best_cost else 0.0
    if candidate_cost >= current_cost:
        return bonus
    current_inf = current_cost // INFEASIBILITY_WEIGHT
    if mode == REWARD_BINARY or current_inf == 0:
        return 1.0 + bonus
    if candidate_cost // INFEASIBILITY_WEIGHT < current_inf:
        return 1.0 + bonus
    return _SOFT_ONLY_REWARD + bonus


# LLM fires after this many idle_limit multiples without a new best.
_LLM_TRIGGER_MULTIPLIER = 3
# An LLM heuristic with no improving candidate (candidate cost < current
# cost) in this many calls is removed from the pool: the tuned UCB spreads
# calls almost evenly (all Q close), so a useless heuristic would otherwise
# keep about 1/|pool| of the budget until the end (07.12.2026).
LLM_PRUNE_CALLS = 300
# The LLM is not called when less than this fraction of the budget
# (iterations or seconds) is left: generating takes minutes and a heuristic
# that joins at the very end is barely used (BR-SA-00, a call at iteration
# 48 103 of 50 000, 15.12.2026).
LLM_MIN_REMAINING = 0.1


def _resets_llm_stagnation(old_best_cost: int, new_best_cost: int) -> bool:
    """Whether a new best restarts the LLM stagnation count.

    While the best plan is infeasible only fewer hard violations count: a
    soft-only gain at the same hard cost used to reset it, so a run stuck
    at 1 hard violation never called the LLM (BR-SA-00 seed 2: soft 127 ->
    76 at 1 violation, no call in 50 000 iterations, 15.12.2026). Once
    feasible, every new best counts, as before."""
    new_hard = new_best_cost // INFEASIBILITY_WEIGHT
    return new_hard == 0 or new_hard < old_best_cost // INFEASIBILITY_WEIGHT


def _budget_left(
    step: int, max_iterations: int, elapsed_s: float, max_seconds: float | None
) -> float:
    """Fraction of the run's budget still left: the smaller of the iteration
    and the time budget."""
    left = 1.0 - step / max_iterations
    if max_seconds is not None:
        left = min(left, 1.0 - elapsed_s / max_seconds)
    return max(0.0, left)


# Operators the solver itself fires on stagnation (see the idle_limit
# branch). By default the selector is not offered them as ordinary moves:
# on their own they almost never improve the current solution, so as
# arms they only take calls from the useful operators.
PERTURBATION_IDS = frozenset({"small_perturbation", "large_perturbation"})


@dataclass
class RunStats:
    """What a run did, as opposed to what it was configured to do: filled in
    by run_lahc when passed as `stats`, for the caller's run summary.

    Every field is updated only on rare events (a new best, a perturbation)
    or once at the end, so collecting them costs nothing per step."""

    steps_done: int = 0
    # search time: wall-clock time without the LLM generator (llm_s)
    elapsed_s: float = 0.0
    # wall-clock time spent in the LLM generator (LLM calls and validation
    # of their code); it does not count against max_seconds
    llm_s: float = 0.0
    # first new best with no hard violation; None if the run never got there
    first_feasible_step: int | None = None
    first_feasible_elapsed_s: float | None = None
    last_improvement_step: int | None = None
    last_improvement_elapsed_s: float | None = None
    small_perturbations: int = 0
    large_perturbations: int = 0
    # failed calls of guarded LLM heuristics (crash, timeout, broken
    # result; see src.llm.guard) and heuristics removed after too many
    llm_runtime_errors: int = 0
    llm_heuristics_dropped: int = 0
    # LLM heuristics removed for having no improving candidate in
    # LLM_PRUNE_CALLS calls
    llm_unproductive_dropped: int = 0
    # LLM move operators (src.llm.operator): calls, calls whose candidate
    # improved the current solution, calls that failed (no valid move, LLM
    # error, broken result)
    llm_op_calls: int = 0
    llm_op_improved: int = 0
    llm_op_failures: int = 0


@dataclass
class _OpenPerturbation:
    """A perturbation whose outcome is still being watched -- until the
    next perturbation or the end of the run, when it is logged."""

    step: int
    heuristic_id: str
    best_before: int
    cost_after: int
    # first step at which the current cost was back at best_before
    recovered_step: int | None = None
    # best cost reached since the perturbation, if it beat best_before
    new_best: int | None = None


def _score_candidate(
    instance: Instance,
    evaluator: IncrementalEvaluator | None,
    heuristic: Heuristic,
    candidate: Solution,
    evaluation: str,
    check: bool,
) -> tuple[int, Transaction | None]:
    """Cost of `candidate` plus the transaction that has to be finished for
    it, or None when it was costed by full evaluation instead."""
    transaction: Transaction | None = None
    if evaluator is not None and heuristic.incremental_safe:
        try:
            transaction = evaluator.evaluate(candidate)
        except StructuralChangeError:
            transaction = None
    if transaction is None:
        if evaluation == NUMBA:
            if evaluator is not None:
                st_tx = evaluator.evaluate_structural(candidate)  # type: ignore[attr-defined]
                return st_tx.cost.as_scalar(), st_tx
            from src.numba_eval import NumbaIncrementalEvaluator

            return (
                NumbaIncrementalEvaluator(instance, candidate).cost.as_scalar(),
                None,
            )
        return evaluate_cost(instance, candidate).as_scalar(), None

    cost = transaction.cost.as_scalar()
    if evaluation == VERIFY and check:
        expected = evaluate_cost(instance, candidate).as_scalar()
        if cost != expected:
            raise AssertionError(
                f"incremental cost {cost} != full cost {expected} "
                f"after heuristic {heuristic.id!r}"
            )
    return cost, transaction


def _run_llm_trigger(
    instance: Instance,
    current: Solution,
    current_cost: int,
    pool: list[Heuristic],
    selector: HeuristicSelector,
    evaluator: IncrementalEvaluator | None,
    rng: random.Random,
    step: int,
    llm_last_step: int,
    llm_stagnant: int,
    llm_prompt_variant: str,
    llm_n_candidates: int,
    llm_stats: GenerationStats,
    seed: int | None,
    trigger_idx: int,
    memory: list[tuple[str, ChooserRecord]] | None = None,
) -> tuple[list[Heuristic], int, int]:
    """Fire the LLM generator; return (new_heuristics, updated_last_step,
    updated_trigger_idx). `memory`: see maybe_generate (None = off)."""
    c_costs = (
        evaluator.constraint_costs()
        if evaluator is not None
        else evaluate_constraint_costs(instance, current)
    )
    infeas = current_cost // INFEASIBILITY_WEIGHT
    obj = current_cost % INFEASIBILITY_WEIGHT
    return maybe_generate(
        instance=instance,
        solution=current,
        pool=pool,
        selector=selector,
        constraint_costs=c_costs,
        infeasibility=infeas,
        objective=obj,
        stagnant_iterations=llm_stagnant,
        rng=rng,
        stats=llm_stats,
        last_llm_step=llm_last_step,
        current_step=step,
        prompt_variant=llm_prompt_variant,
        n_candidates=llm_n_candidates,
        seed=seed,
        trigger_idx=trigger_idx,
        evaluator=evaluator,
        memory=memory,
    )


def _run_llm_operators(
    operators: list[Heuristic],
    instance: Instance,
    current: Solution,
    current_cost: int,
    best: Solution,
    best_cost: int,
    evaluator: IncrementalEvaluator | None,
    rng: random.Random,
    stats: RunStats,
    logger: SolveLogger | None,
    step: int,
    evaluation: str = NUMBA,
) -> tuple[Solution, int, Solution, int]:
    """Try each LLM move operator in turn; keep a candidate only if it
    improves the current solution (each operator sees the previous one's
    result). Returns (current, current_cost, best, best_cost).

    An operator calls the LLM at solve time, so anything can go wrong: no
    valid move (ValueError), a failed HTTP call or an empty answer
    (RuntimeError, httpx errors), a result with a broken structure. Each is
    one failed call, counted and logged; none may end the run."""
    from src.llm.operator import NothingToRepair
    from src.llm.sandbox import structure_error

    for op in operators:
        started = time.monotonic()
        error = ""
        c_cost: int | None = None
        tx: Transaction | None = None
        try:
            if evaluator is not None and op.apply_with_evaluator is not None:
                candidate = op.apply_with_evaluator(current, instance, rng, evaluator)
            else:
                candidate = op.apply(current, instance, rng)
            error = structure_error(instance, current, candidate) or ""
            if not error:
                if evaluator is not None:
                    try:
                        tx = evaluator.evaluate(candidate)
                        c_cost = tx.cost.as_scalar()
                    except StructuralChangeError:
                        tx = None
                        if evaluation == NUMBA:
                            tx = evaluator.evaluate_structural(candidate)  # type: ignore[attr-defined]
                            assert tx is not None
                            c_cost = tx.cost.as_scalar()
                        else:
                            c_cost = evaluate_cost(instance, candidate).as_scalar()
                elif evaluation == NUMBA:
                    from src.numba_eval import NumbaIncrementalEvaluator

                    c_cost = NumbaIncrementalEvaluator(
                        instance, candidate
                    ).cost.as_scalar()
                else:
                    c_cost = evaluate_cost(instance, candidate).as_scalar()
        except NothingToRepair:
            continue  # feasible: the operator made no LLM call
        except Exception as exc:  # LLM call or parsing failed
            error = f"{type(exc).__name__}: {exc}"[:300]
        stats.llm_op_calls += 1
        improved = c_cost is not None and c_cost < current_cost
        if tx is not None or improved:
            _finish(evaluator, tx, improved, candidate)
        if error:
            stats.llm_op_failures += 1
        if logger is not None:
            logger.log_llm_operator(
                step=step,
                h_id=op.id,
                cost_before=current_cost,
                cost_after=c_cost,
                improved=improved,
                seconds=round(time.monotonic() - started, 3),
                error=error,
            )
        if improved and c_cost is not None:
            stats.llm_op_improved += 1
            current, current_cost = candidate, c_cost
            if c_cost < best_cost:
                best, best_cost = current, c_cost
    return current, current_cost, best, best_cost


def _finish(
    evaluator: IncrementalEvaluator | None,
    transaction: Transaction | None,
    accepted: bool,
    current: Solution,
) -> None:
    if evaluator is None:
        return
    if transaction is not None:
        if accepted:
            evaluator.accept(transaction)
        else:
            evaluator.rollback(transaction)
    elif accepted:
        # A heuristic that isn't incrementally safe (or that changed the
        # solution's shape) invalidates every cached aggregate.
        evaluator.rebuild(current)


def run_lahc(  # noqa: C901 — solver loop; complexity is inherent to the algorithm
    instance: Instance,
    initial: Solution,
    rng: random.Random,
    history_length: int = 30,
    max_iterations: int = 1000,
    max_seconds: float | None = None,
    heuristics: list[Heuristic] | None = None,
    selector: HeuristicSelector | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    progress_every: int = 1000,
    progress_seconds: float = 2.0,
    evaluation: str = NUMBA,
    verify_every: int = 1,
    logger: SolveLogger | None = None,
    acceptance: AcceptanceCriterion | None = None,
    idle_limit: int | None = None,
    min_relative_improvement: float = 0.0,
    select_perturbations: bool = False,
    time_aware_reward: bool = False,
    reward_mode: str | None = None,
    work_scale: float | None = None,
    snapshot_every: int = 5000,
    stats: RunStats | None = None,
    perturbations: bool = True,
    llm_enabled: bool = False,
    llm_trigger_multiplier: int = _LLM_TRIGGER_MULTIPLIER,
    llm_prompt_variant: str = VARIANT_A,
    llm_n_candidates: int = DEFAULT_N_CANDIDATES,
    llm_stats: GenerationStats | None = None,
    llm_operators: list[Heuristic] | None = None,
    llm_on_feasible: bool = False,
    llm_feasible_period: int | None = None,
    llm_prune_calls: int | None = LLM_PRUNE_CALLS,
    llm_min_remaining: float = LLM_MIN_REMAINING,
    llm_memory: bool = False,
    llm_memory_min_calls: int = MEMORY_MIN_CALLS,
    seed: int | None = None,
    trace_collector: TraceCollector | None = None,
) -> tuple[Solution, int]:
    """Local search loop with a pluggable acceptance criterion.

    Defaults follow the project's choice (CLAUDE.md, 18.10.2026): when
    `acceptance` is None, simulated annealing (SimulatedAnnealingAcceptance,
    cooled per iteration so a run stays reproducible from its seed); when
    `selector` is None, the contextual UCBSelector. LAHC is still available
    by passing LAHCAcceptance explicitly. `history_length` is unused and kept
    only so older callers do not break.

    If `on_progress` is given, it's called as `on_progress(iteration,
    best_cost)` whenever `progress_every` completed iterations have passed
    OR at least `progress_seconds` have elapsed since the last call.

    `evaluation` selects how candidates are costed: NUMBA (default) keeps a
    NumbaIncrementalEvaluator backed by JIT-compiled kernels, INCREMENTAL keeps
    a pure-Python IncrementalEvaluator, FULL re-evaluates every candidate from
    scratch, and VERIFY does both and fails loudly if they ever disagree
    (diagnostic; slower than FULL by construction). All modes explore the same
    trajectory for a given seed -- the search draws from `rng` identically
    regardless of how costs are obtained.

    `idle_limit` is the number of iterations without a new best solution
    after which the solver perturbs the best solution; it also sets the
    stagnation buckets of the selector state (thirds of `idle_limit`). When
    None it is derived from `max_iterations`, which only makes sense for
    iteration-bounded runs -- time-bounded runs should pass it explicitly.

    `min_relative_improvement` is how much a new best has to improve on the
    best cost at the last stagnation reset to reset it again: a new best
    counts as progress only if cost <= reference * (1 - min_relative_
    improvement). With the default 0 every new best is progress; a positive
    value makes a trickle of tiny improvements count as stagnation, so the
    solver also perturbs when its progress has merely slowed down.

    The perturbation operators (PERTURBATION_IDS) are fired by the solver
    on stagnation -- unless `perturbations` is False, which turns the
    restarts off altogether (on the large instances plain SA did best,
    18.10.2026); `idle_limit` then only sets the stagnation buckets. The
    selector chooses among the rest of `heuristics`
    unless `select_perturbations` is True (the behaviour before
    18.10.2026, kept for reproducing older runs).

    With `time_aware_reward` the selector's reward is scaled by
    min(1, mean move time / this move's time): a move slower than the
    average move earns proportionally less, so an expensive heuristic has to
    improve more often per second, not just per call, to be preferred. It
    reads the wall clock, so a run is no longer reproducible step by step
    from its seed -- meant for time-bounded experiments, which already
    depend on machine speed; off by default.

    `reward_mode` picks the selector reward (REWARD_BINARY by default or
    REWARD_LEX; see selector_reward).

    With a `logger`, the run's parameters are logged once at the start
    (run_config) and the selector's learned statistics every
    `snapshot_every` steps, at each perturbation and at the end
    (selector_state). Each perturbation's outcome -- whether and when the
    current cost got back to the best cost it started from, and whether it
    led to a new best -- is logged when the next perturbation fires or the
    run ends (perturbation_outcome).

    A `stats` object, if given, is filled in with what the run actually did
    (steps done, first feasible step, perturbation counts...; see RunStats).

    LLM integration (Etap 7):
    When `llm_enabled=True` the solver calls `llm.pool.maybe_generate` at a
    separate stagnation counter that resets only on a new best solution
    (not on perturbation).  The trigger fires after `llm_trigger_multiplier *
    idle_limit` iterations without improvement.  Newly validated heuristics
    are appended to the pool and registered with the UCB selector.
    `llm_stats` is updated in-place so the caller can inspect acceptance
    rates after the run.

    Two more synchronisation points aim the LLM at the soft cost, where the
    tuned solver stalls near the end while still finding rare tiny bests
    (so the stagnation trigger may never fire): `llm_on_feasible` fires the
    LLM once when the best solution first has no hard violation, and
    `llm_feasible_period` fires it every that many iterations while the best
    solution is feasible. An LLM heuristic is removed when a window of
    `llm_prune_calls` of its calls has no improving candidate (None keeps
    every heuristic); the windows follow one another, so early improvements
    do not protect it for the rest of the run. No trigger fires once less
    than `llm_min_remaining` of the budget is left. While the best plan is
    infeasible, only fewer hard violations restart the stagnation trigger.

    With `llm_memory` (fragment variants "frag"/"seed") the loop counts, for
    every LLM fragment chooser, its calls (failed ones too), improving
    candidates and summed cost decrease, and from the second LLM call on the
    prompt shows the best, the worst (each with at least
    `llm_memory_min_calls` calls) and the latest chooser of this run.

    Time spent in the LLM generator (the LLM calls and the validation of
    the code they return) is left out of the search clock: `max_seconds`,
    every logged `elapsed_s` and the cooling schedule of a time-keyed
    acceptance criterion (its `pause()` method) count search time only, so
    a run with the LLM gets the same search budget as one without it.  The
    LLM time is reported separately in `stats.llm_s`, as the project spec
    requires.
    """
    if evaluation not in (FULL, INCREMENTAL, VERIFY, NUMBA):
        raise ValueError(f"unknown evaluation mode: {evaluation!r}")

    # Copy so LLM-generated heuristics can be appended without mutating
    # MANUAL_HEURISTICS or the caller's list.
    pool: list[Heuristic] = [
        h
        for h in (heuristics if heuristics is not None else MANUAL_HEURISTICS)
        if h.applicable is None or h.applicable(instance)
    ]

    if selector is None:
        selector = UCBSelector()
    selectable: list[Heuristic] = (
        pool
        if select_perturbations
        else [h for h in pool if h.id not in PERTURBATION_IDS]
    )

    is_discounted_ucb = isinstance(selector, DiscountedUCBSelector)
    eff_reward_mode = (
        reward_mode
        if reward_mode is not None
        else (REWARD_LEX if is_discounted_ucb else REWARD_BINARY)
    )
    eff_work_scale = (
        work_scale if work_scale is not None else (0.20 if is_discounted_ucb else 0.0)
    )
    if eff_reward_mode not in REWARD_MODES:
        raise ValueError(
            f"reward_mode must be one of {REWARD_MODES}, got {eff_reward_mode!r}"
        )
    criterion: AcceptanceCriterion = (
        acceptance if acceptance is not None else SimulatedAnnealingAcceptance()
    )

    evaluator: Any
    if evaluation == FULL:
        evaluator = None
    elif evaluation == NUMBA:
        from src.numba_eval import NumbaIncrementalEvaluator

        evaluator = NumbaIncrementalEvaluator(instance, initial)
    else:
        evaluator = IncrementalEvaluator(instance, initial)
    current = initial
    current_cost = (
        evaluator.cost if evaluator is not None else evaluate_cost(instance, current)
    ).as_scalar()
    best, best_cost = current, current_cost
    criterion.reset(current_cost)
    if isinstance(criterion, LexicographicSAAcceptance):
        criterion.calibrate(instance, current, rng, evaluator)
    last_progress_time = time.monotonic()
    t_start = time.monotonic()

    stagnant_iterations = 0
    # running mean of one move's wall time (apply + scoring), for time_aware_reward
    mean_move_time: float | None = None
    # best cost when stagnant_iterations was last reset
    progress_reference = best_cost
    perturbation_tier = 0
    run_stats = stats if stats is not None else RunStats()
    if best_cost // INFEASIBILITY_WEIGHT == 0:
        run_stats.first_feasible_step = 0
        run_stats.first_feasible_elapsed_s = 0.0
    open_perturbation: _OpenPerturbation | None = None
    _trace_last_best_step: int = 0
    _trace_success_window: deque[bool] = deque(maxlen=20)

    def close_perturbation() -> None:
        if logger is None or open_perturbation is None:
            return
        p = open_perturbation
        logger.log_perturbation_outcome(
            step=p.step,
            heuristic_id=p.heuristic_id,
            best_before=p.best_before,
            cost_after=p.cost_after,
            recovered=p.recovered_step is not None,
            steps_to_recover=None
            if p.recovered_step is None
            else p.recovered_step - p.step,
            new_best=p.new_best is not None,
            best_after=p.new_best if p.new_best is not None else p.best_before,
        )

    if idle_limit is None:
        idle_limit = max(500, max_iterations // 20)
    # Stagnation thresholds for the contextual UCB state:
    # bucket 0 = low  [0, idle_limit/3)
    # bucket 1 = medium  [idle_limit/3, 2*idle_limit/3)
    # bucket 2 = high  [2*idle_limit/3, ∞)
    _stag_low = idle_limit // 3
    _stag_med = (2 * idle_limit) // 3

    # LLM state — independent of perturbation resets
    _llm_stats: GenerationStats = (
        llm_stats if llm_stats is not None else GenerationStats()
    )
    _llm_stagnant = 0
    _llm_trigger = llm_trigger_multiplier * idle_limit
    # initialise far enough back that the first trigger is not blocked by cooldown
    _llm_last_step = -LLM_COOLDOWN_ITERATIONS
    # counts actual LLM invocations (past cooldown); used as replay key
    _llm_trigger_idx = 0
    # a feasibility synchronisation point is pending (llm_on_feasible,
    # llm_feasible_period); step of the last LLM firing
    _llm_due = False
    _llm_fired_step = 0
    # per LLM heuristic: calls and improving candidates in the current window
    # of llm_prune_calls calls
    _llm_calls: dict[str, int] = {}
    _llm_improving: dict[str, int] = {}
    # llm_memory: per LLM heuristic with code (fragment choosers), in the
    # order they joined: [calls incl. failed, improving, sum of decreases]
    _mem_stats: dict[str, list[int]] = {}
    _mem_code: dict[str, str] = {}

    def memory_now() -> list[tuple[str, ChooserRecord]] | None:
        if not llm_memory:
            return None
        records = [
            ChooserRecord(
                h_id=h_id,
                code=_mem_code[h_id],
                calls=st[0],
                improved=st[1],
                gain=st[2],
                order=order,
            )
            for order, (h_id, st) in enumerate(_mem_stats.items())
        ]
        return select_memory(records, min_calls=llm_memory_min_calls)

    def solver_state_now() -> SolverState:
        hard_bucket = 1 if current_cost // INFEASIBILITY_WEIGHT == 0 else 0
        stagnation_bucket = (
            0
            if stagnant_iterations < _stag_low
            else 1
            if stagnant_iterations < _stag_med
            else 2
        )
        return (hard_bucket, stagnation_bucket)

    def log_selector_state(step: int, reason: str) -> None:
        if logger is None:
            return
        logger.log_selector_state(
            step=step,
            reason=reason,
            final=reason == "end",
            elapsed_s=round(time.monotonic() - t_start, 3),
            state=list(solver_state_now()),
            stagnant_iterations=stagnant_iterations,
            temperature=_temperature(criterion, step),
            current_cost=current_cost,
            best_cost=best_cost,
            selector=_snapshot(selector),
        )

    if logger is not None:
        logger.log_run_config(
            acceptance=getattr(criterion, "name", type(criterion).__name__),
            selector=_snapshot(selector),
            pool=[h.id for h in selectable],
            fired_on_stagnation=sorted(h.id for h in pool if h.id in PERTURBATION_IDS)
            if perturbations
            else [],
            idle_limit=idle_limit,
            stagnation_thresholds=[_stag_low, _stag_med],
            min_relative_improvement=min_relative_improvement,
            best_bonus=_BEST_BONUS,
            time_aware_reward=time_aware_reward,
            reward_mode=eff_reward_mode,
            work_scale=eff_work_scale,
            evaluation=evaluation,
            max_iterations=max_iterations,
            max_seconds=max_seconds,
            snapshot_every=snapshot_every,
            initial_cost=current_cost,
        )

    steps_done = 0
    for step in range(max_iterations):
        if max_seconds is not None and time.monotonic() - t_start >= max_seconds:
            break

        # --- perturbation (resets stagnant_iterations, NOT _llm_stagnant) ---
        if perturbations and stagnant_iterations > idle_limit:
            p_name = (
                "small_perturbation" if perturbation_tier == 0 else "large_perturbation"
            )
            p_heuristic = next((h for h in pool if h.id == p_name), None)

            if p_heuristic is not None:
                try:
                    current = p_heuristic.apply(best, instance, rng)
                    if evaluator is not None:
                        evaluator.rebuild(current)
                        current_cost = evaluator.cost.as_scalar()
                    else:
                        current_cost = evaluate_cost(instance, current).as_scalar()
                    criterion.reset(current_cost)

                    stagnant_iterations = 0
                    progress_reference = best_cost
                    perturbation_tier = 1 if perturbation_tier == 0 else 0
                    if p_name == "small_perturbation":
                        run_stats.small_perturbations += 1
                    else:
                        run_stats.large_perturbations += 1
                    close_perturbation()
                    open_perturbation = _OpenPerturbation(
                        step=step,
                        heuristic_id=p_heuristic.id,
                        best_before=best_cost,
                        cost_after=current_cost,
                    )
                    if logger is not None:
                        logger.log_perturbation(
                            step=step,
                            tier=0 if p_name == "small_perturbation" else 1,
                            heuristic_id=p_heuristic.id,
                            cost_before=best_cost,
                            cost_after=current_cost,
                            temperature=_temperature(criterion, step),
                        )
                    log_selector_state(step, "perturbation")
                    steps_done = step + 1
                    continue
                except ValueError:
                    stagnant_iterations = 0
                    perturbation_tier = 1 if perturbation_tier == 0 else 0

        # --- LLM trigger (fires independently of perturbation) ---
        if (
            llm_feasible_period
            and best_cost // INFEASIBILITY_WEIGHT == 0
            and step - _llm_fired_step >= llm_feasible_period
        ):
            _llm_due = True
        if (
            (llm_enabled or llm_operators)
            and (_llm_stagnant >= _llm_trigger or _llm_due)
            and _budget_left(
                step, max_iterations, time.monotonic() - t_start, max_seconds
            )
            >= llm_min_remaining
        ):
            _llm_due = False
            _llm_fired_step = step
            llm_started = time.monotonic()
            new_heuristics: list[Heuristic] = []
            if llm_enabled:
                new_heuristics, _llm_last_step, _llm_trigger_idx = _run_llm_trigger(
                    instance=instance,
                    current=current,
                    current_cost=current_cost,
                    pool=pool,
                    selector=selector,
                    evaluator=evaluator,
                    rng=rng,
                    step=step,
                    llm_last_step=_llm_last_step,
                    llm_stagnant=_llm_stagnant,
                    llm_prompt_variant=llm_prompt_variant,
                    llm_n_candidates=llm_n_candidates,
                    llm_stats=_llm_stats,
                    seed=seed,
                    trigger_idx=_llm_trigger_idx,
                    memory=memory_now(),
                )
            if llm_operators:
                prev_best = best_cost
                current, current_cost, best, best_cost = _run_llm_operators(
                    llm_operators,
                    instance,
                    current,
                    current_cost,
                    best,
                    best_cost,
                    evaluator,
                    rng,
                    run_stats,
                    logger,
                    step,
                    evaluation=evaluation,
                )
                if best_cost < prev_best:
                    stagnant_iterations = 0
                    run_stats.last_improvement_step = step
                    run_stats.last_improvement_elapsed_s = round(
                        llm_started - t_start, 3
                    )
                    if (
                        run_stats.first_feasible_step is None
                        and best_cost // INFEASIBILITY_WEIGHT == 0
                    ):
                        run_stats.first_feasible_step = step
                        run_stats.first_feasible_elapsed_s = (
                            run_stats.last_improvement_elapsed_s
                        )
                    if logger is not None:
                        logger.log_new_best(
                            step=step,
                            heuristic_id="llm_operators",
                            old_cost=prev_best,
                            new_cost=best_cost,
                            infeasibility=best_cost // INFEASIBILITY_WEIGHT,
                            objective=best_cost % INFEASIBILITY_WEIGHT,
                            elapsed=llm_started - t_start,
                        )
            # stop the search clock for the time the generator and the
            # move operators took (LLM calls): reported as llm_s
            llm_spent = time.monotonic() - llm_started
            t_start += llm_spent
            run_stats.llm_s = round(run_stats.llm_s + llm_spent, 3)
            pause = getattr(criterion, "pause", None)
            if callable(pause):
                pause(llm_spent)
            pool.extend(new_heuristics)
            if llm_memory:
                for h in new_heuristics:
                    if h.code is not None and h.id not in _mem_stats:
                        _mem_stats[h.id] = [0, 0, 0]
                        _mem_code[h.id] = h.code
            # LLM heuristics are non-perturbation; add them to selectable
            if not select_perturbations:
                selectable.extend(new_heuristics)
            if logger is not None:
                for h in new_heuristics:
                    logger.log_llm_pool_add(
                        step=step,
                        h_id=h.id,
                        source=h.source,
                        trigger_idx=_llm_trigger_idx - 1,
                    )

            _llm_stagnant = 0

        # --- main step ---
        if trace_collector is not None:
            _cc_tuple = (
                evaluator.constraint_costs()
                if evaluator is not None
                else evaluate_constraint_costs(instance, current)
            )
            _trace_success_rate = (
                sum(_trace_success_window) / len(_trace_success_window)
                if _trace_success_window
                else 0.0
            )
            _trace_features = compute_features(
                iteration=step,
                last_improvement_iter=_trace_last_best_step,
                current_cost=current_cost,
                best_cost=best_cost,
                hard_violations=current_cost // INFEASIBILITY_WEIGHT,
                constraint_costs={str(i): c for i, c in enumerate(_cc_tuple)},
                recent_success_rate=_trace_success_rate,
            )
        else:
            _trace_features = None
        solver_state = solver_state_now()
        if hasattr(selector, "set_features"):
            selector.set_features(_trace_features)
        heuristic = selector.select(selectable, rng, state=solver_state)
        move_failed = False
        move_start = time.perf_counter()
        probes_before = total_probes_done()
        try:
            if evaluator is not None and heuristic.apply_with_evaluator is not None:
                # the evaluator is positioned on `current` here
                candidate = heuristic.apply_with_evaluator(
                    current, instance, rng, evaluator
                )
            else:
                candidate = heuristic.apply(current, instance, rng)
        except ValueError as exc:
            selector.update(heuristic, 0.0, state=solver_state)
            stagnant_iterations += 1
            _llm_stagnant += 1
            move_failed = True
            if heuristic.id in _mem_stats:
                _mem_stats[heuristic.id][0] += 1
            if isinstance(exc, LLMHeuristicFailure):
                run_stats.llm_runtime_errors += 1
                guarded = (
                    heuristic.guard if heuristic.guard is not None else heuristic.apply
                )
                if isinstance(guarded, GuardedApply) and guarded.disabled:
                    run_stats.llm_heuristics_dropped += 1
                    if heuristic in pool:
                        pool.remove(heuristic)
                    if heuristic in selectable:
                        selectable.remove(heuristic)
                    if logger is not None:
                        logger.log_llm_pool_drop(
                            step=step, h_id=heuristic.id, error=guarded.last_error
                        )

        if not move_failed:
            probes_used = total_probes_done() - probes_before
            candidate_cost, transaction = _score_candidate(
                instance,
                evaluator,
                heuristic,
                candidate,
                evaluation,
                check=step % verify_every == 0,
            )
            move_time = time.perf_counter() - move_start

            stagnant_iterations += 1
            _llm_stagnant += 1

            accepted = criterion.accepts(current_cost, candidate_cost, rng, step)
            cost_change = candidate_cost - current_cost
            if heuristic.id in _mem_stats:
                mem = _mem_stats[heuristic.id]
                mem[0] += 1
                if cost_change < 0:
                    mem[1] += 1
                    mem[2] -= cost_change
            if llm_prune_calls and heuristic.source != "manual":
                _llm_calls[heuristic.id] = _llm_calls.get(heuristic.id, 0) + 1
                if cost_change < 0:
                    _llm_improving[heuristic.id] = (
                        _llm_improving.get(heuristic.id, 0) + 1
                    )

            reward = selector_reward(
                candidate_cost, current_cost, best_cost, eff_reward_mode, _BEST_BONUS
            )
            if eff_work_scale > 0.0 and probes_used > 0:
                reward /= 1.0 + eff_work_scale * math.log1p(probes_used)
            if time_aware_reward:
                if mean_move_time is not None and move_time > 0:
                    reward *= min(1.0, mean_move_time / move_time)
                mean_move_time = (
                    move_time
                    if mean_move_time is None
                    else 0.99 * mean_move_time + 0.01 * move_time
                )

            if accepted:
                current, current_cost = candidate, candidate_cost
                if current_cost < best_cost:
                    old_best_cost = best_cost
                    best, best_cost = current, current_cost
                    _trace_last_best_step = step
                    run_stats.last_improvement_step = step
                    run_stats.last_improvement_elapsed_s = round(
                        time.monotonic() - t_start, 3
                    )
                    if (
                        run_stats.first_feasible_step is None
                        and best_cost // INFEASIBILITY_WEIGHT == 0
                    ):
                        run_stats.first_feasible_step = step
                        run_stats.first_feasible_elapsed_s = (
                            run_stats.last_improvement_elapsed_s
                        )
                        _llm_due = _llm_due or llm_on_feasible
                    if logger is not None:
                        logger.log_new_best(
                            step=step,
                            heuristic_id=heuristic.id,
                            old_cost=old_best_cost,
                            new_cost=best_cost,
                            infeasibility=best_cost // INFEASIBILITY_WEIGHT,
                            objective=best_cost % INFEASIBILITY_WEIGHT,
                            elapsed=time.monotonic() - t_start,
                        )
                    if best_cost <= progress_reference * (1 - min_relative_improvement):
                        stagnant_iterations = 0
                        if _resets_llm_stagnation(old_best_cost, best_cost):
                            _llm_stagnant = 0
                        progress_reference = best_cost
                        perturbation_tier = 0
                    if open_perturbation is not None:
                        open_perturbation.new_best = best_cost
                # the only per-step addition for the logs: one comparison,
                # and only while a perturbation's recovery is still unseen
                if (
                    open_perturbation is not None
                    and open_perturbation.recovered_step is None
                    and current_cost <= open_perturbation.best_before
                ):
                    open_perturbation.recovered_step = step

            criterion.after_step(current_cost, step)
            _finish(evaluator, transaction, accepted, current)
            if (
                accepted
                and isinstance(criterion, LexicographicSAAcceptance)
                and not criterion.soft_calibrated_on_feasible
                and current_cost // INFEASIBILITY_WEIGHT == 0
            ):
                criterion.on_first_feasible(instance, current, rng, step, evaluator)
            selector.update(heuristic, reward, state=solver_state)
            if trace_collector is not None and _trace_features is not None:
                _trace_success_window.append(cost_change < 0)
                trace_collector.record(
                    TraceEntry(
                        iteration=step,
                        features=_trace_features,
                        heuristic_id=heuristic.id,
                        delta_cost=cost_change,
                        accepted=accepted,
                        current_cost=current_cost,
                        best_cost=best_cost,
                    )
                )
            if (
                llm_prune_calls
                and heuristic.source != "manual"
                and _llm_calls.get(heuristic.id, 0) >= llm_prune_calls
                and _llm_improving.get(heuristic.id, 0) > 0
            ):
                # the window had an improving candidate: start the next one
                # (llm_1105 kept 7% of the budget on 2 early gains, 15.12.2026)
                _llm_calls[heuristic.id] = 0
                _llm_improving[heuristic.id] = 0
            if (
                llm_prune_calls
                and heuristic.source != "manual"
                and _llm_calls.get(heuristic.id, 0) >= llm_prune_calls
                and _llm_improving.get(heuristic.id, 0) == 0
                and heuristic in pool
            ):
                pool.remove(heuristic)
                if heuristic in selectable:
                    selectable.remove(heuristic)
                run_stats.llm_unproductive_dropped += 1
                if logger is not None:
                    logger.log_llm_pool_drop(
                        step=step,
                        h_id=heuristic.id,
                        error=f"no improving candidate in {llm_prune_calls} calls",
                    )
            if isinstance(selector, UCBSelector) and len(pool) > selector.pool_limit:
                to_remove = selector.try_remove_weakest(pool)
                if to_remove is not None:
                    pool.remove(to_remove)
                    if to_remove in selectable:
                        selectable.remove(to_remove)
            if logger is not None:
                logger.record_step(
                    step=step,
                    heuristic_id=heuristic.id,
                    reward=reward,
                    accepted=accepted,
                    cost_change=cost_change,
                    current_inf=current_cost // INFEASIBILITY_WEIGHT,
                    current_obj=current_cost % INFEASIBILITY_WEIGHT,
                    best_inf=best_cost // INFEASIBILITY_WEIGHT,
                    best_obj=best_cost % INFEASIBILITY_WEIGHT,
                    temperature=_temperature(criterion, step),
                    stagnation=stagnant_iterations,
                    elapsed_s=time.monotonic() - t_start,
                )

        if on_progress is not None:
            now = time.monotonic()
            if (
                step + 1
            ) % progress_every == 0 or now - last_progress_time >= progress_seconds:
                on_progress(step + 1, best_cost)
                last_progress_time = now

        steps_done = step + 1
        if snapshot_every > 0 and steps_done % snapshot_every == 0:
            log_selector_state(step, "periodic")

    close_perturbation()
    run_stats.steps_done = steps_done
    run_stats.elapsed_s = round(time.monotonic() - t_start, 3)
    log_selector_state(steps_done, "end")
    return best, best_cost


def _snapshot(selector: HeuristicSelector) -> dict[str, Any]:
    """The selector's own snapshot() when it has one, else just its name."""
    snapshot = getattr(selector, "snapshot", None)
    if callable(snapshot):
        result: dict[str, Any] = snapshot()
        return result
    return {"type": type(selector).__name__}


def _temperature(criterion: AcceptanceCriterion, step: int) -> float | None:
    """The acceptance temperature at `step`, or None for LAHC."""
    temperature_for = getattr(criterion, "temperature_for", None)
    if callable(temperature_for):
        return round(float(temperature_for(step)), 3)
    temperature = getattr(criterion, "temperature", None)
    return round(float(temperature), 3) if temperature is not None else None
