"""4-step validation pipeline for LLM-generated heuristic code.

Step 1 — static analysis   (sandbox.static_check)
Step 2 — subprocess isolation: apply() runs SUBPROCESS_RUNS times in a
         child process with a hard timeout; any crash, timeout or result
         that is not a Solution fails here
Step 3 — semantic check, in the same child process: every result has the
         input's events (same event_ref, duration and resources, in any
         order), every time is a legal start, and the input is unmodified
         (sandbox.structure_error, sandbox.run_checked)
Step 4 — effectiveness: _EFFECTIVENESS_RUNS calls through the solver-loop
         guard (guard.GuardedApply, so with its time limit). The heuristic
         must change the solution at least once — code that always raises
         ValueError or returns its input would otherwise pass every gate —
         and must not be worse than move_random on average by more than 5%.
         This is an anti-harm gate, not a quality gate: in a local optimum
         almost every useful move worsens the cost, so "must improve the
         input" would reject nearly everything; the selector judges quality
         over time.

Every candidate gets a ValidationResult, so the caller can log the
acceptance rate at each step, as required by E7-T6. A heuristic that
passes is returned already wrapped in the guard.
"""

import random
from dataclasses import dataclass
from typing import Any

from src.heuristics import Heuristic
from src.llm import sandbox
from src.llm.guard import GuardedApply, LLMHeuristicFailure, guard
from src.model import Instance, Solution

_EFFECTIVENESS_RUNS = 30
_EFFECTIVENESS_BASELINE_ID = "move_random"
_EFFECTIVENESS_TOLERANCE = 1.05


@dataclass
class ValidationResult:
    """Outcome of the 4-step pipeline for one candidate."""

    passed: bool
    step_failed: int | None  # 1-4, or None if all passed
    error: str
    code: str


def _build_heuristic(code: str, h_id: str, source: str = "llm_fresh") -> Heuristic:
    """Compile code into an (unguarded) Heuristic, in the same namespace the
    subprocess sandbox uses (sandbox.exec_namespace)."""
    apply_fn = sandbox.compile_apply(code, f"<llm:{h_id}>")
    return Heuristic(
        id=h_id,
        name=f"LLM-generated: {h_id}",
        protected=False,
        apply=apply_fn,
        incremental_safe=True,
        source=source,
    )


def _make_scorer(instance: Instance, solution: Solution, evaluator: Any) -> Any:
    eval_sol: object = getattr(evaluator, "solution", None)
    if (
        evaluator is not None
        and callable(getattr(evaluator, "probe", None))
        and eval_sol is solution
    ):
        return evaluator
    from src.numba_eval import NumbaIncrementalEvaluator

    return NumbaIncrementalEvaluator(instance, solution)


def _mean_cost(
    instance: Instance,
    solution: Solution,
    heuristic: Heuristic,
    n_runs: int,
    rng: random.Random,
    evaluator: Any = None,
) -> tuple[float, int, int]:
    """Mean cost of the heuristic's results (the input's cost when it raises
    ValueError), how many results differ from the input and how many of those
    are feasible."""
    scorer = _make_scorer(instance, solution, evaluator)
    base_cost = int(scorer.cost.as_scalar())
    base_key = sorted((se.event_ref, se.time_ref or "") for se in solution.events)
    total = 0.0
    changed = 0
    feasible = 0
    for _ in range(n_runs):
        try:
            candidate = heuristic.apply(solution, instance, rng)
        except LLMHeuristicFailure:
            raise
        except ValueError:
            total += base_cost
            continue
        cost = scorer.probe(candidate)
        total += int(cost.as_scalar())
        key = sorted((se.event_ref, se.time_ref or "") for se in candidate.events)
        if key != base_key:
            changed += 1
            feasible += cost.infeasibility == 0
    return total / n_runs, changed, feasible


def _fail(step: int, error: str, code: str) -> tuple[ValidationResult, None]:
    return ValidationResult(
        passed=False, step_failed=step, error=error, code=code
    ), None


def validate(
    code: str,
    h_id: str,
    instance: Instance,
    solution: Solution,
    pool: list[Heuristic],
    seed: int = 0,
    skip_effectiveness: bool = False,
    source: str = "llm_fresh",
    evaluator: Any = None,
) -> tuple[ValidationResult, Heuristic | None]:
    """Run the 4-step validation pipeline.

    Args:
        skip_effectiveness: When True, skip step 4 (used for replay — the code
            already passed the effectiveness gate on first run).
        source: Propagated to the Heuristic.source field ("llm_fresh" or
            "llm_replay").
        evaluator: Optional incremental/Numba evaluator positioned on `solution`
            for fast Step 4 scoring.

    Returns:
        (ValidationResult, guarded Heuristic) if all steps pass, else
        (result, None).
    """
    static = sandbox.static_check(code)
    if not static["ok"]:
        return _fail(1, static["error"], code)

    sub = sandbox.subprocess_run(code, instance, solution, seed=seed)
    if not sub["ok"]:
        return _fail(int(sub.get("step") or 2), str(sub["error"]), code)

    try:
        heuristic = guard(_build_heuristic(code, h_id, source=source))
    except Exception as exc:  # compiled fine in the child, so unexpected
        return _fail(2, f"compile error in-process: {exc}", code)

    if skip_effectiveness:
        return ValidationResult(True, None, "", code), heuristic

    baseline = next((h for h in pool if h.id == _EFFECTIVENESS_BASELINE_ID), None)
    scorer = _make_scorer(instance, solution, evaluator)
    try:
        cand_avg, changed, feasible = _mean_cost(
            instance,
            solution,
            heuristic,
            _EFFECTIVENESS_RUNS,
            random.Random(seed),
            evaluator=scorer,
        )
    except LLMHeuristicFailure as exc:
        return _fail(4, f"failed in the effectiveness runs: {exc}", code)
    if changed == 0 and not sub.get("changed"):
        return _fail(
            4,
            f"heuristic never changes the solution in "
            f"{_EFFECTIVENESS_RUNS + sandbox.SUBPROCESS_RUNS} calls",
            code,
        )
    # On a feasible input every infeasible candidate is rejected by the solver.
    # In E-OPT (07.12.2026) all 28 accepted R1 heuristics broke the plan on
    # every call (one-lesson moves on instances whose classes fill the week)
    # and the move_random baseline, just as bad there, let them through.
    if feasible == 0 and scorer.cost.infeasibility == 0:
        return _fail(
            4,
            f"no feasible result in {_EFFECTIVENESS_RUNS} calls on a feasible "
            f"input (every change breaks a hard constraint)",
            code,
        )
    if baseline is not None:
        base_avg, _, _ = _mean_cost(
            instance,
            solution,
            baseline,
            _EFFECTIVENESS_RUNS,
            random.Random(seed),
            evaluator=scorer,
        )
        if cand_avg > base_avg * _EFFECTIVENESS_TOLERANCE:
            return _fail(
                4,
                f"effectiveness gate failed: candidate avg cost {cand_avg:.0f} "
                f"> baseline {base_avg:.0f} * {_EFFECTIVENESS_TOLERANCE}",
                code,
            )

    # the effectiveness runs must not count against the live error budget
    assert isinstance(heuristic.apply, GuardedApply)
    heuristic.apply.errors = 0
    return ValidationResult(True, None, "", code), heuristic
