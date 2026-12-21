"""LLM chooses the LNS fragment; the rebuild stays fixed and exact.

Prompt variant "frag" (decision of 08.12.2026, docs/plan_lns_2026-12-09.md).
The LLM does not write a whole heuristic: it writes

    def choose_fragment(solution, instance, rng) -> list[int]

which returns the indices of the solution events to destroy. The trusted
operator of src.lns re-times all of them by exact branch and bound and
scores the result with the solver's incremental evaluator. The thesis
claim this tests: the LLM points at the place worth rebuilding, an exact
algorithm rebuilds it optimally. The baseline is the same operator with the
default chooser (src.lns.resource_day_fragment).

Validation keeps the four steps of src.llm.validator:
  1. static analysis (sandbox.static_check, same rules);
  2.+3. choose_fragment runs SUBPROCESS_RUNS times in a child process with a
     hard timeout; every result must be a list of distinct indices of
     movable events, at most MAX_FRAGMENT long, and the input and the
     instance must come back unmodified (`fragment_error`);
  4. the LNS operator with this chooser must rebuild the plan at least once
     in EFFECTIVENESS_RUNS calls. The rebuild never returns a worse plan, so
     there is no harm to gate against, only uselessness: a chooser whose
     fragments never admit another arrangement would take budget for
     nothing.

The chooser is wrapped in guard.GuardedApply (copy of the input, time
limit, error budget) with `fragment_error` as its check; the heuristic
carries that guard in `Heuristic.guard`, so the solver drops it after
max_errors failures like any guarded LLM heuristic.

The LNS operator works only on feasible plans (src.lns.lns_move), so
src.llm.pool asks for fragment choosers only once the plan is feasible.

Memory of earlier choosers (--llm-memory, docs/plan_lns_2026-12-09.md,
point b; after Ye et al., ICML 2025): from the second LLM call of a run on,
the prompt shows the code of up to three choosers of that same run -- the
best and the worst tried one (by mean cost decrease per call) and the latest
-- with what they achieved, and asks for an improved version.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.heuristics import Heuristic
from src.llm import sandbox
from src.llm.guard import GuardedApply, LLMHeuristicFailure
from src.llm.helpers import movable_event_indices
from src.llm.prompt import Diagnostic, _constraint_summary, _point_examples
from src.llm.validator import ValidationResult
from src.lns import grow_fragment, lns_move, make_lns_heuristic
from src.model import Instance, Solution

VARIANT_FRAGMENT = "frag"
ENTRY = "choose_fragment"
MAX_FRAGMENT = 40
# Variant "seed" (08.12.2026): the LLM returns only a few seed lessons and
# the trusted src.lns.grow_fragment builds the fragment around them. In three
# trials with R1 the "frag" choosers built fragments too large or too loose
# for the rebuild (a whole week of one resource, every class lesson of two
# days) and lost to the default chooser; seeds leave size and coherence to
# the algorithm.
VARIANT_SEED = "seed"
ENTRY_SEED = "choose_seeds"
MAX_SEEDS = 8
FRAGMENT_VARIANTS = (VARIANT_FRAGMENT, VARIANT_SEED)
EFFECTIVENESS_RUNS = 30
CHOOSER_TIME_LIMIT_S = 1.0

_SYSTEM_PROMPT = """\
You are an expert in combinatorial optimisation and Python.
Your task: write ONE function that chooses which lessons a Large Neighbourhood
Search (LNS) operator of a school timetabling solver should rebuild.

## How the LNS operator works
The solver assigns a start time (time_ref) to each scheduled event (lesson).
The LNS operator takes a FRAGMENT: a list of indices into solution.events. It
removes those lessons and re-places ALL of them at once, optimally, by exact
branch and bound:
  - the fragment covers the DAYS its lessons occupy now; each lesson may move
    to any time in any of those days, but never to a day outside them;
  - it never creates a resource clash (teacher or class busy twice);
  - it returns the best re-placement if its total cost is at most the current
    cost, otherwise nothing.
So the rebuild is perfect; what decides success is the CHOICE of the fragment.
A good fragment contains lessons that can trade places in a way that lowers the
cost: lessons of the same teachers and classes, in the same few days. To take
a teacher off a day, the fragment must contain that teacher's lessons on that
day AND lessons, on the days that will receive them, of the classes involved
(a class busy in every slot can only exchange lessons, so its lessons in those
days must be in the fragment too). Lessons
that share no resource and no day with each other can only move into slots
that are already free, which rarely helps.
What was measured with this rebuild (BR-SA-00, 08.12.2026): all lessons of 2-4
of the costliest teachers in 2 days (10-16 lessons) are searched to the end in
a few milliseconds and improve plans that no swap can improve; the same with
6 teachers is slower but still good; a whole week of one class or teacher
(20-25 lessons) is too large to search and almost never helps. The rebuild
stops after a fixed budget (about 50 complete arrangements scored), so a
fragment above ~16 lessons usually ends before it finds anything and just
wastes its call; a random subset of a large set of lessons rarely leaves room
to move either. Add only the class lessons that the chosen teachers' lessons
can trade places with (same classes, same days), not every class lesson.
Aim for 8-16 lessons; more than 40 is rejected.

## Data model
A solution is a list of SolutionEvent objects (solution.events):
  - event_ref: str          — which instance event (NOT unique: an event may be
                              split into several pieces)
  - time_ref: str | None    — start time id (None = fixed by the instance)
  - duration: int | None    — length in consecutive time slots
  - resources: list         — ONLY solver-assigned resources; use
                              event_resource_ids(instance, solution_event) for
                              all resources (teachers, classes) of a lesson
The Instance exposes instance.times, instance.events, instance.resources,
instance.time_groups (each with .id, .kind: "Day", ...) and
instance.constraints (with .type, .required, .weight, .params).

## CONTRACT — you MUST follow this exactly
```python
def choose_fragment(
    solution: Solution, instance: Instance, rng: random.Random
) -> list[int]:
    ...
```
Rules:
- Return a list of DISTINCT indices into solution.events, only of lessons the
  solver may move: movable_event_indices(instance, solution) → list[int].
- Do not modify solution or instance (you only read them).
- Use rng for every random choice and vary the fragment between calls: the
  operator is called thousands of times, and the same fragment every time is
  rebuilt once and then wastes every later call. Draw the resources to work
  on at random among the costly ones (e.g. weighted by their cost), not
  always the costliest one.
- Raise ValueError if no sensible fragment exists.
- Must run fast (well under 0.1 s).
- Allowed imports: math, random, collections, itertools, functools,
  dataclasses, typing, and `from src.model import ...`.
- Forbidden: os, sys, subprocess, socket, open, eval, exec, __import__,
  attributes starting with "__", bare `except:`.

## Helpers (available without importing)
- resource_costs(instance, solution) → dict[str, int]: current cost of each
  resource (teacher, class) under the idle-time and busy-days constraints,
  only those above 0. Use it on the plan you are given: the plan changes
  between calls, so do not hard-code resource ids from the report below.
- full_resource_ids(instance) → list[str]: resources busy in every slot of the
  week (usually the classes). Never guess resource kinds from their ids.
- movable_event_indices(instance, solution) → list[int]
- event_resource_ids(instance, solution_event) → list[str]
- time_day(instance, time_ref) → str: the Day group id of a time
- time_slots(instance, solution_event) → list[int]: slot indices it occupies
- time_index(instance, time_ref) → int
- resource_busy_slots(instance, solution) → dict[str, list[int]]
- constraint_resource_ids(instance, constraint) → list[str] and
  constraint_event_refs(instance, constraint) → list[str]: what a constraint
  applies to (groups resolved)
- math, random, collections, itertools, Counter, defaultdict and the model
  classes (Solution, SolutionEvent, Instance, Event).
The helpers return LISTS: wrap them in set(...) before set operations.

## Output format
Return ONLY the Python code — no markdown, no explanation.\
"""


_DATA_MODEL = _SYSTEM_PROMPT[
    _SYSTEM_PROMPT.index("## Data model") : _SYSTEM_PROMPT.index("## CONTRACT")
]
_HELPERS = _SYSTEM_PROMPT[_SYSTEM_PROMPT.index("## Helpers") :]

_SEED_SYSTEM_PROMPT = (
    """\
You are an expert in combinatorial optimisation and Python.
Your task: write ONE function that points a Large Neighbourhood Search (LNS)
operator of a school timetabling solver at the place worth rebuilding.

## How the LNS operator works
The solver assigns a start time (time_ref) to each scheduled event (lesson).
Your function returns SEEDS: 1-8 lessons (indices into solution.events), most
important first, where you see a problem. The operator then:
  1. keeps the days of the seeds (the first 2 distinct days, in your order);
  2. grows a fragment around the seeds: it adds lessons of those days one by
     one, always the lesson sharing most teachers and classes with the
     fragment so far, up to 16 lessons;
  3. removes the fragment and re-places ALL of its lessons at once, optimally
     (exact branch and bound): any time in those days, never a clash, and only
     if the total cost does not grow.
Size and coherence of the fragment are handled for you; what decides success
is WHERE you point. Examples: a teacher with lessons on too many days -> seeds
= that teacher's lessons on a day that could be emptied, then one of their
lessons on the day that should take them (so both days are in the fragment);
idle times of a teacher -> the lessons of that teacher around the gap.

"""
    + _DATA_MODEL
    + """## CONTRACT — you MUST follow this exactly
```python
def choose_seeds(
    solution: Solution, instance: Instance, rng: random.Random
) -> list[int]:
    ...
```
Rules:
- Return 1-8 DISTINCT indices into solution.events, most important first,
  only of lessons the solver may move: movable_event_indices(instance, solution).
- Do not modify solution or instance (you only read them).
- Use rng and vary the seeds between calls: the operator is called thousands of
  times; draw the problem to work on at random among the costly ones (e.g.
  weighted by cost), not always the costliest one.
- Raise ValueError if nothing is worth rebuilding.
- Must run fast (well under 0.1 s).
- Allowed imports: math, random, collections, itertools, functools,
  dataclasses, typing, and `from src.model import ...`.
- Forbidden: os, sys, subprocess, socket, open, eval, exec, __import__,
  attributes starting with "__", bare `except:`.

"""
    + _HELPERS
)


# a chooser enters the best/worst ranking of the memory only after this many
# LNS calls; fewer give a success rate that is mostly noise
MEMORY_MIN_CALLS = 100


@dataclass(frozen=True)
class ChooserRecord:
    """What one LLM chooser of this run achieved in the solver loop.

    `calls` counts every call of its LNS operator, failed ones included (no
    better arrangement found is the common outcome); `improved` the calls
    whose candidate lowered the current cost; `gain` the sum of those cost
    decreases. `order` is when it joined the pool (0 = first)."""

    h_id: str
    code: str
    calls: int
    improved: int
    gain: int
    order: int

    @property
    def success_rate(self) -> float:
        return self.improved / self.calls if self.calls else 0.0

    @property
    def mean_gain(self) -> float:
        return self.gain / self.calls if self.calls else 0.0


def select_memory(
    records: list[ChooserRecord], min_calls: int = MEMORY_MIN_CALLS
) -> list[tuple[str, ChooserRecord]]:
    """Choosers to show the LLM, labelled: the best and the worst of those
    with at least `min_calls` calls (by mean gain per call, then success
    rate, then order), and the latest one that has run at all. A chooser
    appears once, under its first label; the order is deterministic."""
    tried = [r for r in records if r.calls >= min_calls]
    picks: list[tuple[str, ChooserRecord]] = []
    if tried:

        def key(r: ChooserRecord) -> tuple[float, float, int]:
            return (r.mean_gain, r.success_rate, -r.order)

        picks.append(("best", max(tried, key=key)))
        picks.append(("worst", min(tried, key=key)))
    ran = [r for r in records if r.calls > 0]
    if ran:
        picks.append(("latest", max(ran, key=lambda r: r.order)))
    seen: set[str] = set()
    unique: list[tuple[str, ChooserRecord]] = []
    for label, record in picks:
        if record.h_id not in seen:
            seen.add(record.h_id)
            unique.append((label, record))
    return unique


def _memory_section(memory: list[tuple[str, ChooserRecord]], entry: str) -> str:
    """Prompt section with the earlier choosers of this run and their results."""
    lines = [
        "## Previous choosers and their results (this run)",
        f"Earlier `{entry}` functions used in this run, with what the LNS operator "
        "achieved with them in the solver loop. A call improves when the rebuilt "
        "plan has a lower cost than the current one.",
        "",
    ]
    for label, r in memory:
        lines += [
            f"### {label}: {r.calls} calls, {r.improved} improving "
            f"({100 * r.success_rate:.1f}%), mean cost decrease per call "
            f"{r.mean_gain:.3f}",
            "```python",
            r.code.strip(),
            "```",
            "",
        ]
    lines.append(
        "Infer what makes the better ones better (fragment size, which "
        "lessons, which days, how much randomness) and write an improved "
        "version. Do not copy one of them unchanged; do not hard-code "
        "resource or event ids."
    )
    return "\n".join(lines)


def _fragment_structure(instance: Instance) -> str:
    """Instance structure as the chooser needs it: days and full resources
    (prompt._structure advises swaps, which the rebuild does by itself)."""
    from src.llm.helpers import full_resources

    days = [g.id for g in instance.time_groups if g.kind == "Day"]
    full = full_resources(instance)
    n_days = len(days) or 1
    lines = [f"  {len(instance.times)} time slots in {n_days} days: {', '.join(days)}."]
    if full:
        shown = ", ".join(full[:20]) + (" ..." if len(full) > 20 else "")
        lines.append(
            f"  {len(full)} resources are busy in EVERY slot: {shown}. The rebuild "
            "can only exchange their lessons, so include enough of their lessons "
            "in the fragment's days."
        )
    return "\n".join(lines)


def build(
    diagnostic: Diagnostic,
    variant: str = VARIANT_FRAGMENT,
    memory: list[tuple[str, ChooserRecord]] | None = None,
) -> list[dict[str, str]]:
    """Messages for the "frag" / "seed" variant: state, cost breakdown,
    instance structure and the costliest soft points (the plan is feasible);
    with a non-empty `memory` (select_memory) also the earlier choosers."""
    seed = variant == VARIANT_SEED
    task = (
        "Write `choose_seeds` so that its seeds point at the lessons whose "
        "re-arrangement can remove the costliest violations above."
        if seed
        else "Write `choose_fragment` so that the fragments it returns contain the "
        "lessons whose re-arrangement can remove the costliest violations above."
    )
    user_parts = [
        "## Current solver state",
        f"Cost: infeasibility={diagnostic.infeasibility}, "
        f"objective={diagnostic.objective} (the plan is feasible: all the "
        "remaining cost is soft)",
        f"Stagnant iterations: {diagnostic.stagnant_iterations}",
        "",
        "## Constraint violation breakdown",
        _constraint_summary(diagnostic),
        "",
        "## Instance structure",
        _fragment_structure(diagnostic.instance),
        "",
        "## Costliest soft-constraint violations (positions within a day count from 1)",
        _point_examples(diagnostic, required=False),
        "",
    ]
    if memory:
        user_parts += [_memory_section(memory, _entry(variant)[0]), ""]
    user_parts += [
        "## Your task",
        task + " Return ONLY the raw Python function code.",
    ]
    return [
        {"role": "system", "content": _SEED_SYSTEM_PROMPT if seed else _SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def fragment_error(
    instance: Instance,
    solution: Solution,
    result: object,
    max_len: int = MAX_FRAGMENT,
) -> str | None:
    """Why `result` is not a valid fragment (or seed list, max_len MAX_SEEDS)
    of `solution`, or None. Never raises."""
    try:
        if not isinstance(result, list | tuple):
            return f"choose_fragment returned {type(result).__name__}, not a list"
        if not all(isinstance(k, int) and not isinstance(k, bool) for k in result):
            return "the fragment must hold int indices into solution.events"
        if len(set(result)) != len(result):
            return "the fragment holds an index twice"
        if len(result) > max_len:
            return f"the fragment has {len(result)} events, more than {max_len}"
        movable = set(movable_event_indices(instance, solution))
        wrong = [k for k in result if k not in movable]
        if wrong:
            return f"indices {wrong[:5]} are not movable events (movable_event_indices)"
        return None
    except Exception as exc:
        return f"malformed fragment: {type(exc).__name__}: {exc}"[:300]


def run_checked_fragment(
    fn: Callable[..., object],
    instance: Instance,
    solution: Solution,
    seed: int,
    runs: int,
    max_len: int = MAX_FRAGMENT,
) -> dict[str, Any]:
    """Steps 2-3 for a chooser (in the child process): call it `runs` times
    and check each result; mirrors sandbox.run_checked. `changed` counts
    non-empty fragments."""
    import pickle
    import traceback

    before = sandbox.fingerprint(solution)
    instance_before = pickle.dumps(instance)
    non_empty = 0
    for k in range(runs):
        try:
            result = fn(solution, instance, random.Random(seed + k))
        except ValueError:
            continue
        except Exception:
            return {"ok": False, "step": 2, "error": traceback.format_exc()[-2000:]}
        if sandbox.fingerprint(solution) != before:
            return {
                "ok": False,
                "step": 3,
                "error": "choose_fragment modified its input",
            }
        if pickle.dumps(instance) != instance_before:
            return {
                "ok": False,
                "step": 3,
                "error": "choose_fragment modified the instance",
            }
        error = fragment_error(instance, solution, result, max_len)
        if error is not None:
            return {"ok": False, "step": 3, "error": error}
        non_empty += bool(result)
    return {"ok": True, "step": None, "error": "", "changed": non_empty}


def _entry(variant: str) -> tuple[str, int]:
    """Function the code must define and the longest list it may return."""
    return (ENTRY_SEED, MAX_SEEDS) if variant == VARIANT_SEED else (ENTRY, MAX_FRAGMENT)


def build_heuristic(
    code: str,
    h_id: str,
    source: str = "llm_fresh",
    variant: str = VARIANT_FRAGMENT,
) -> Heuristic:
    """The LNS operator with the LLM chooser, guarded (see module doc). In
    the "seed" variant the guarded seeds go through src.lns.grow_fragment."""
    entry, max_len = _entry(variant)
    fn = sandbox.compile_function(code, f"<llm:{h_id}>", entry)
    guarded = GuardedApply(
        fn,
        time_limit_s=CHOOSER_TIME_LIMIT_S,
        check=lambda inst, sol, res: fragment_error(inst, sol, res, max_len),
    )
    chooser: Callable[[Solution, Instance, random.Random], list[int]] = guarded
    if variant == VARIANT_SEED:

        def chooser(sol: Solution, inst: Instance, rng: random.Random) -> list[int]:
            return grow_fragment(sol, inst, rng, list(guarded(sol, inst, rng)))

    heuristic = make_lns_heuristic(chooser=chooser, heuristic_id=h_id, source=source)
    return Heuristic(
        id=heuristic.id,
        name=f"LNS, fragment chosen by LLM: {h_id}",
        protected=False,
        apply=heuristic.apply,
        incremental_safe=True,  # the rebuild is trusted code; only the choice is LLM's
        source=source,
        apply_with_evaluator=heuristic.apply_with_evaluator,
        guard=guarded,
        code=code,
    )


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
    variant: str = VARIANT_FRAGMENT,
    evaluator: object = None,
) -> tuple[ValidationResult, Heuristic | None]:
    """The 4-step pipeline for a fragment or seed chooser (the signature of
    src.llm.validator.validate plus `variant`; src.llm.pool dispatches)."""
    # step 4 needs no baseline (the rebuild never worsens the plan) and scores
    # with its own evaluator
    del pool, evaluator
    entry, _ = _entry(variant)
    static = sandbox.static_check(code, entry=entry)
    if not static["ok"]:
        return _fail(1, static["error"], code)

    sub = sandbox.subprocess_run(code, instance, solution, seed=seed, entry=entry)
    if not sub["ok"]:
        return _fail(int(sub.get("step") or 2), str(sub["error"]), code)

    try:
        heuristic = build_heuristic(code, h_id, source=source, variant=variant)
    except Exception as exc:  # compiled fine in the child, so unexpected
        return _fail(2, f"compile error in-process: {exc}", code)

    if skip_effectiveness:
        return ValidationResult(True, None, "", code), heuristic

    rng = random.Random(seed)
    moved = 0
    for _ in range(EFFECTIVENESS_RUNS):
        try:
            heuristic.apply(solution, instance, rng)
        except LLMHeuristicFailure as exc:
            return _fail(4, f"failed in the effectiveness runs: {exc}", code)
        except ValueError:
            continue
        moved += 1
    if moved == 0:
        return _fail(
            4,
            f"the LNS rebuild found no other arrangement for any of the "
            f"{EFFECTIVENESS_RUNS} fragments",
            code,
        )
    heuristic.guard.errors = 0  # the effectiveness runs do not count
    return ValidationResult(True, None, "", code), heuristic


def lns_with(
    chooser_code: str, solution: Solution, instance: Instance, seed: int
) -> Solution:
    """One LNS step with a chooser given as code (for tests and scripts)."""
    chooser = sandbox.compile_function(chooser_code, "<llm:test>", ENTRY)
    return lns_move(solution, instance, random.Random(seed), chooser=chooser)
