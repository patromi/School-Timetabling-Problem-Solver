"""LLM pool orchestrator — stagnation trigger, generation, synchronisation.

Called from lahc.py at the LLM stagnation point.  Responsibilities:
  - decide whether to invoke the LLM (budget gate, cooldown)
  - call prompt builder + Ollama client N times
  - run the 4-step validator on each candidate
  - add passing heuristics to the pool via selector.add_heuristic()
  - persist validated code to generated/<timestamp>_<id>.py with JSON metadata
  - log acceptance rates per validation step (E7-T6)

Nothing here modifies the solver loop directly — it returns a list of newly
added Heuristic objects; lahc.py appends them to its pool list.

Where files go: with the LLM_DATA_DIR environment variable set (experiments.py
sets it per experiment), generated code goes to $LLM_DATA_DIR/heuristics, the
replay files to $LLM_DATA_DIR/replay and the response cache to
$LLM_DATA_DIR/llm_cache.jsonl. Keeping them per experiment matters: replay is
keyed by seed, instance, prompt variant and model, so a new experiment with
the same seeds would otherwise replay the heuristics of an old one (skipping
the effectiveness gate) instead of asking the LLM.
"""

import functools
import hashlib
import json
import os
import random
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.heuristics import Heuristic
from src.llm import client as llm_client
from src.llm import fragment as llm_fragment
from src.llm import replay as llm_replay
from src.llm import validator as llm_validator
from src.llm.prompt import VARIANT_A, Diagnostic, build
from src.model import Instance, Solution
from src.selectors import HeuristicSelector, UCBSelector

_GENERATED_DIR = Path("generated")


def data_dir() -> Path | None:
    """Per-experiment directory for LLM files (LLM_DATA_DIR), if set."""
    value = os.environ.get("LLM_DATA_DIR")
    return Path(value) if value else None


def _generated_dir() -> Path:
    base = data_dir()
    return base / "heuristics" if base is not None else _GENERATED_DIR


def _validation_seed(seed: int | None, trigger_idx: int, sample_idx: int) -> int:
    """Seed of one candidate's validation runs. Derived from the run's seed,
    not drawn from the solver's rng, so that whether the LLM answered, failed
    or was replayed does not shift the solver's random stream."""
    return ((seed or 0) * 1_000_003 + trigger_idx * 1_009 + sample_idx) % 2**31


# Default number of candidates to request per LLM invocation.
DEFAULT_N_CANDIDATES = 3

# Minimum iterations between two LLM invocations (cooldown).
# Prevents repeated calls when the solver keeps stagnating quickly.
LLM_COOLDOWN_ITERATIONS = 200


@dataclass
class GenerationStats:
    """Cumulative acceptance-rate counters (E7-T6 logging requirement)."""

    total_calls: int = 0  # number of LLM invocations
    candidates_generated: int = 0  # total raw candidates from LLM
    passed_step: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    accepted: int = 0  # passed all 4 steps
    # LLM requests that returned no answer (HTTP error, timeout, empty
    # answer); not candidates, so they do not lower the step-1 pass rate
    llm_call_failures: int = 0

    def record(self, results: "list[llm_validator.ValidationResult]") -> None:
        self.total_calls += 1
        self.candidates_generated += len(results)
        for r in results:
            if r.passed:
                for i in range(4):
                    self.passed_step[i] += 1
                self.accepted += 1
            elif r.step_failed is not None:
                for i in range(r.step_failed - 1):
                    self.passed_step[i] += 1

    def failed_at_step(self) -> list[int]:
        """Number of candidates that failed at each step (1-indexed, length 4)."""
        n = self.candidates_generated
        ps = self.passed_step
        return [
            n - ps[0],
            ps[0] - ps[1],
            ps[1] - ps[2],
            ps[2] - ps[3],
        ]

    def acceptance_rates(self) -> dict[str, float]:
        n = self.candidates_generated
        if n == 0:
            return {}
        return {
            f"step_{i + 1}_pass_rate": self.passed_step[i] / n for i in range(4)
        } | {"overall_acceptance_rate": self.accepted / n}


_Validate = Callable[..., tuple[llm_validator.ValidationResult, Heuristic | None]]


def _validator_for(prompt_variant: str) -> _Validate:
    """validate() of the variant: the fragment chooser ("frag") has its own."""
    if prompt_variant in llm_fragment.FRAGMENT_VARIANTS:
        return functools.partial(llm_fragment.validate, variant=prompt_variant)
    return llm_validator.validate


def _extract_code(content: str) -> str:
    """Strip markdown fences if the model wrapped the function in them."""
    lines = content.strip().splitlines()
    inside: list[str] = []
    outside: list[str] = []
    inside_fence = False
    has_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            inside_fence = not inside_fence
            has_fence = True
            continue
        (inside if inside_fence else outside).append(line)
    # If fences were present return the fenced block; otherwise the whole response.
    code = "\n".join(inside if has_fence else outside).strip()
    return code


def _save_generated(
    code: str,
    h_id: str,
    result: llm_validator.ValidationResult,
    diagnostic: Diagnostic,
    prompt_variant: str,
    model: str,
    elapsed_s: float,
    context: dict[str, object] | None = None,
) -> Path:
    """Persist code + JSON metadata sidecar (see _generated_dir)."""
    out_dir = _generated_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time())
    code_hash = hashlib.sha256(code.encode()).hexdigest()[:10]
    # the pid keeps parallel runs saving the same code in the same second
    # from overwriting each other's metadata
    stem = f"{timestamp}_{os.getpid()}_{h_id}_{code_hash}"

    code_path = out_dir / f"{stem}.py"
    meta_path = out_dir / f"{stem}.json"

    code_path.write_text(code, encoding="utf-8")
    meta: dict[str, object] = {
        "id": h_id,
        "timestamp": timestamp,
        "code_hash": code_hash,
        "passed": result.passed,
        "step_failed": result.step_failed,
        "error": result.error,
        "prompt_variant": prompt_variant,
        "model": model,
        "elapsed_llm_s": elapsed_s,
        "stagnant_iterations": diagnostic.stagnant_iterations,
        "infeasibility": diagnostic.infeasibility,
        "objective": diagnostic.objective,
        "source": "llm_fresh",
        "instance_id": diagnostic.instance.id,
        "constraint_costs": list(diagnostic.constraint_costs),
        **(context or {}),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return code_path


def _from_replay(
    instance: Instance,
    solution: Solution,
    pool: list[Heuristic],
    seed: int,
    trigger_idx: int,
    prompt_variant: str,
    model: str,
    stats: GenerationStats,
    evaluator: Any = None,
    replay_variant: str | None = None,
) -> list[Heuristic] | None:
    """Heuristics saved for this trigger in the replay file, re-validated by
    steps 1-3 (step 4 passed when they were generated); None when the file
    has no entry for the trigger."""
    entries = [
        e
        for e in llm_replay.load(
            seed, instance.id, variant=replay_variant or prompt_variant, model=model
        )
        if e["trigger_idx"] == trigger_idx
    ]
    if not entries:
        return None
    heuristics: list[Heuristic] = []
    results: list[llm_validator.ValidationResult] = []
    validate = _validator_for(prompt_variant)
    for entry in entries:
        # seed of the original validation (older files: candidate_idx)
        sample_idx = int(entry.get("sample_idx", entry["candidate_idx"]))
        result, heuristic = validate(
            code=str(entry["code"]),
            h_id=str(entry["h_id"]),
            instance=instance,
            solution=solution,
            pool=pool,
            seed=_validation_seed(seed, trigger_idx, sample_idx),
            skip_effectiveness=True,
            source="llm_replay",
            evaluator=evaluator,
        )
        results.append(result)
        if heuristic is not None:
            heuristics.append(heuristic)
    stats.record(results)
    return heuristics


def _validate_safely(
    code: str,
    h_id: str,
    instance: Instance,
    solution: Solution,
    pool: list[Heuristic],
    seed: int,
    evaluator: Any = None,
    prompt_variant: str = VARIANT_A,
) -> tuple[llm_validator.ValidationResult, Heuristic | None]:
    """validate(), with an unexpected exception inside it recorded as a
    step-2 failure of the candidate instead of ending the run."""
    try:
        return _validator_for(prompt_variant)(
            code=code,
            h_id=h_id,
            instance=instance,
            solution=solution,
            pool=pool,
            seed=seed,
            source="llm_fresh",
            evaluator=evaluator,
        )
    except Exception:
        error = f"validate() raised: {traceback.format_exc()[-500:]}"
        return llm_validator.ValidationResult(False, 2, error, code), None


def maybe_generate(  # noqa: C901 — replay path, fresh path, two variants
    instance: Instance,
    solution: Solution,
    pool: list[Heuristic],
    selector: HeuristicSelector | None,
    constraint_costs: tuple[int, ...],
    infeasibility: int,
    objective: int,
    stagnant_iterations: int,
    rng: random.Random,
    stats: GenerationStats,
    last_llm_step: int,
    current_step: int,
    prompt_variant: str = VARIANT_A,
    n_candidates: int = DEFAULT_N_CANDIDATES,
    model: str = llm_client.DEFAULT_MODEL,
    temperature: float = 0.8,
    use_cache: bool = True,
    seed: int | None = None,
    trigger_idx: int = 0,
    evaluator: Any = None,
    memory: "list[tuple[str, llm_fragment.ChooserRecord]] | None" = None,
) -> tuple[list[Heuristic], int, int]:
    """Try to generate and validate new heuristics via LLM.

    When `seed` is provided, the function checks for a replay file (see
    src.llm.replay; per experiment under $LLM_DATA_DIR).  If entries exist for
    the current `trigger_idx`, the saved code is re-validated (steps 1-3 only,
    skipping the effectiveness gate) and injected into the pool without calling
    the LLM.  The resulting Heuristic objects have source="llm_replay".

    On a cache miss the LLM is called normally (source="llm_fresh") and each
    accepted heuristic is appended to the replay file for future runs.

    Returns:
        (new_heuristics, updated_last_llm_step, updated_trigger_idx)

    The caller (lahc.py) appends new_heuristics to its pool and calls
    selector.add_heuristic() for each one.  trigger_idx is incremented only
    when the function actually fires (past the cooldown gate).

    `memory` (--llm-memory, fragment variants only): None when the memory is
    off; otherwise the earlier choosers of this run to show in the prompt
    (src.llm.fragment.select_memory; empty at the first call). A run with
    the memory on keeps its replay entries under "<variant>+mem", apart from
    the runs without it.
    """
    if current_step - last_llm_step < LLM_COOLDOWN_ITERATIONS:
        return [], last_llm_step, trigger_idx
    fragment_mode = prompt_variant in llm_fragment.FRAGMENT_VARIANTS
    if fragment_mode and infeasibility > 0:
        # the LNS operator declines infeasible plans: a chooser asked for now
        # would fail step 4; wait for a trigger in the feasible phase
        return [], last_llm_step, trigger_idx
    del rng  # validation seeds come from _validation_seed
    use_memory = fragment_mode and memory is not None
    replay_variant = prompt_variant + ("+mem" if use_memory else "")

    def register(heuristic: Heuristic) -> None:
        add = getattr(selector, "add_heuristic", None)
        if callable(add):
            add(heuristic)

    # --- replay path ---
    if seed is not None:
        replayed = _from_replay(
            instance,
            solution,
            pool,
            seed,
            trigger_idx,
            prompt_variant,
            model,
            stats,
            evaluator=evaluator,
            replay_variant=replay_variant,
        )
        if replayed is not None:
            for replayed_h in replayed:
                register(replayed_h)
            return replayed, current_step, trigger_idx + 1

    # --- fresh LLM path ---
    diagnostic = Diagnostic(
        instance=instance,
        solution=solution,
        infeasibility=infeasibility,
        objective=objective,
        constraint_costs=constraint_costs,
        stagnant_iterations=stagnant_iterations,
        pool=pool,
        selector=selector if isinstance(selector, UCBSelector) else None,
    )
    messages = (
        llm_fragment.build(diagnostic, prompt_variant, memory=memory)
        if fragment_mode
        else build(diagnostic, variant=prompt_variant)
    )

    results: list[llm_validator.ValidationResult] = []
    fresh_heuristics: list[Heuristic] = []
    candidate_idx = 0

    # ids already in the pool or accepted earlier in this call: the LLM may
    # return the same code twice, and a duplicate id would get two pool
    # entries but share one set of selector statistics
    known_ids = {h.id for h in pool}

    for sample_idx in range(n_candidates):
        try:
            llm_resp = llm_client.call(
                messages,
                model=model,
                temperature=temperature,
                use_cache=use_cache,
                sample_idx=sample_idx,
            )
            code = _extract_code(llm_resp.content)
            # Use a content hash so the id is stable across runs with the
            # same LLM response (e.g. cache hits) rather than wall-clock time.
            prefix = (
                {"frag": "lns_llm", "seed": "seed_llm"}[prompt_variant]
                if fragment_mode
                else "llm"
            )
            h_id = f"{prefix}_{hashlib.sha256(code.encode()).hexdigest()[:12]}"
        except Exception as exc:
            stats.llm_call_failures += 1
            print(f"[llm] wywołanie LLM nieudane: {exc}"[:300], flush=True)
            continue

        result, heuristic = _validate_safely(
            code,
            h_id,
            instance,
            solution,
            pool,
            _validation_seed(seed, trigger_idx, sample_idx),
            evaluator=evaluator,
            prompt_variant=prompt_variant,
        )
        results.append(result)

        _save_generated(
            code=code,
            h_id=h_id,
            result=result,
            diagnostic=diagnostic,
            prompt_variant=prompt_variant,
            model=model,
            elapsed_s=llm_resp.elapsed_s,
            context={
                "seed": seed,
                "trigger_idx": trigger_idx,
                "sample_idx": sample_idx,
                "cached_response": llm_resp.cached,
                "memory": [
                    {
                        "label": label,
                        "id": r.h_id,
                        "calls": r.calls,
                        "improved": r.improved,
                        "gain": r.gain,
                    }
                    for label, r in (memory or [])
                ]
                if use_memory
                else None,
                "completion_tokens": llm_resp.completion_tokens,
                "diagnostic": messages[-1]["content"],
            },
        )

        if heuristic is not None and heuristic.id in known_ids:
            heuristic = None
        if heuristic is not None:
            known_ids.add(heuristic.id)
            fresh_heuristics.append(heuristic)
            register(heuristic)
            if seed is not None:
                llm_replay.save_entry(
                    seed=seed,
                    instance_id=instance.id,
                    trigger_idx=trigger_idx,
                    candidate_idx=candidate_idx,
                    sample_idx=sample_idx,
                    h_id=h_id,
                    code=code,
                    variant=replay_variant,
                    model=model,
                )
            candidate_idx += 1

    stats.record(results)
    return fresh_heuristics, current_step, trigger_idx + 1
