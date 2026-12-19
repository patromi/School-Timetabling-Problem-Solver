"""LLM as a direct move operator — three variants.

Unlike the code-generation pipeline (pool.py), these operators call the LLM
at solve time to decide which moves to make, rather than generating a reusable
Python function.  Each fits the standard heuristic contract:

    apply(solution, instance, rng) -> Solution

Variant 1 — JSON moves:
    LLM receives violated events + their valid slots, returns a JSON list of
    {"event_ref": ..., "new_time_ref": ...} moves.  Solver applies them directly.

Variant 2 — Event filter:
    LLM selects which violated events to prioritise.  Solver moves each to its
    locally best slot (using _best_time_for_event, same as move_best).

Variant 3 — Chain-of-thought:
    LLM reasons step by step and outputs a sequence of MOVE: {...} lines.
    Solver applies them in order.

Every event piece in a prompt has its own id ("e<index in solution.events>"):
an event may be split into several pieces with the same event_ref and
different durations, so event_ref cannot name the piece to move. Each piece
comes with its clash-free start times over the whole week (start times where
none of its resources is busy), and a move is applied only if the new time is
a legal start for that piece's own duration.

All three raise ValueError when:
  - no hard violations exist (nothing to repair)
  - the LLM response cannot be parsed
  - the LLM suggests no valid moves

ValueError is the standard signal to the solver that this heuristic cannot
be applied in the current state; the selector handles it gracefully.
"""

import json
import random
import re
from collections import Counter
from dataclasses import replace
from typing import Any

from src.evaluator_ref import valid_start_time_ids
from src.heuristics import Heuristic, _best_time_for_event, _movable_violating_indices
from src.incremental import IncrementalEvaluator
from src.llm.helpers import event_resource_ids, time_index, time_slots
from src.model import Instance, Solution


class NothingToRepair(ValueError):
    """No hard violation in the solution: the operator does not call the LLM."""


# Maximum violated events sent to LLM — keeps prompts short on large instances.
_MAX_EVENTS_IN_PROMPT = 15
# Maximum start times listed per event, spread over the whole week (the
# first N alone would cover only its first day or two).
_MAX_SLOTS_IN_PROMPT = 24


def _ensure_evaluator(
    instance: Instance, solution: Solution, evaluator: IncrementalEvaluator | None
) -> Any:
    eval_sol: object = getattr(evaluator, "solution", None)
    if evaluator is not None and eval_sol is solution:
        return evaluator
    from src.numba_eval import NumbaIncrementalEvaluator

    return NumbaIncrementalEvaluator(instance, solution)


def _format_violations(instance: Instance, constraint_costs: tuple[int, ...]) -> str:
    lines = []
    for c, cost in zip(instance.constraints, constraint_costs, strict=True):
        if cost > 0:
            kind = "HARD" if c.required else "soft"
            lines.append(f"  {kind} {c.type}: cost={cost}")
    return "\n".join(lines) if lines else "  (none)"


def _spread(items: list[str], limit: int) -> list[str]:
    """At most `limit` items evenly spaced over the whole list."""
    if len(items) <= limit:
        return items
    step = len(items) / limit
    return [items[int(k * step)] for k in range(limit)]


def _piece_id(index: int) -> str:
    return f"e{index}"


def _clash_free(
    instance: Instance,
    busy: Counter[tuple[str, int]],
    resources: list[str],
    own: set[int],
    start: str,
    duration: int,
) -> bool:
    """No resource of the piece is busy (apart from the piece itself) in any
    slot it would occupy when starting at `start`."""
    first = time_index(instance, start)
    return all(
        busy[(r, slot)] - (slot in own) == 0
        for r in resources
        for slot in range(first, first + duration)
    )


def _violated_events_payload(
    instance: Instance,
    solution: Solution,
    evaluator: IncrementalEvaluator,
) -> list[dict[str, Any]]:
    """Violated, movable event pieces with their clash-free start times
    (all legal starts when none is clash-free), JSON-serialisable."""
    indices = _movable_violating_indices(instance, solution, evaluator)
    busy: Counter[tuple[str, int]] = Counter()
    for se in solution.events:
        for r in event_resource_ids(instance, se):
            for slot in time_slots(instance, se):
                busy[(r, slot)] += 1
    payload = []
    for idx in indices[:_MAX_EVENTS_IN_PROMPT]:
        se = solution.events[idx]
        assert se.duration is not None
        resources = event_resource_ids(instance, se)
        own = set(time_slots(instance, se))
        starts = list(valid_start_time_ids(instance, se.duration))
        free = [
            t
            for t in starts
            if t != se.time_ref
            and _clash_free(instance, busy, resources, own, t, se.duration)
        ]
        payload.append(
            {
                "id": _piece_id(idx),
                "event_ref": se.event_ref,
                "duration": se.duration,
                "current_time": se.time_ref,
                "resources": resources,
                "free_slots": _spread(free or starts, _MAX_SLOTS_IN_PROMPT),
            }
        )
    return payload


# a flat JSON array, possibly of flat objects (moves)
_ARRAY = re.compile(r"\[[^\[\]]*(?:\{[^{}]*\}[^\[\]]*)*\]")


def _parse_json_list(text: str) -> list[Any]:
    """Extract a JSON array from LLM output, tolerating markdown fences."""
    text = text.strip()
    # Strip ```json ... ``` fences if present
    text = re.sub(r"^```[a-z]*\n?", "", text)
    text = re.sub(r"\n?```$", "", text.strip())
    # Try direct parse first
    try:
        result = json.loads(text)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass
    # Fallback: the last [...] block (reasoning may precede the answer)
    for match in reversed(list(_ARRAY.finditer(text))):
        try:
            result = json.loads(match.group())
        except json.JSONDecodeError:
            continue
        if isinstance(result, list):
            return result
    raise ValueError(f"no JSON array found in LLM response: {text[:300]!r}")


def _piece_index(move: dict[str, Any], payload: list[dict[str, Any]]) -> int | None:
    """Index in solution.events of the piece a move names: by its id, or by
    event_ref when exactly one listed piece has it."""
    ids = {e["id"]: int(e["id"][1:]) for e in payload}
    piece = move.get("id")
    if isinstance(piece, str) and piece in ids:
        return ids[piece]
    matching = [e for e in payload if e["event_ref"] == move.get("event_ref")]
    return int(matching[0]["id"][1:]) if len(matching) == 1 else None


def _apply_moves(
    solution: Solution,
    instance: Instance,
    moves: list[Any],
    payload: list[dict[str, Any]],
    limit: int | None = None,
) -> Solution:
    """Apply the moves that name a listed piece and a legal start time for
    that piece's duration; ValueError if none does."""
    events = list(solution.events)
    applied = 0
    for move in moves:
        if limit is not None and applied >= limit:
            break
        if not isinstance(move, dict):
            continue
        idx = _piece_index(move, payload)
        new_time = move.get("new_time_ref")
        if idx is None or not isinstance(new_time, str):
            continue
        duration = events[idx].duration
        assert duration is not None
        if new_time not in valid_start_time_ids(instance, duration):
            continue
        events[idx] = replace(events[idx], time_ref=new_time)
        applied += 1
    if applied == 0:
        raise ValueError("LLM suggested no valid moves")
    return replace(solution, events=events)


_PIECES_NOTE = (
    'Each event piece has an id (e.g. "e12"); several pieces may share an '
    "event_ref, so name the piece by its id. free_slots are start times where "
    "none of the piece's resources is busy."
)


# ---------------------------------------------------------------------------
# Variant 1 — JSON moves
# ---------------------------------------------------------------------------


def _apply_json_moves(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    evaluator: IncrementalEvaluator | None = None,
) -> Solution:
    from src.llm import client as llm_client

    scorer = _ensure_evaluator(instance, solution, evaluator)
    violated = _violated_events_payload(instance, solution, scorer)
    if not violated:
        raise NothingToRepair("no violated events — nothing to repair")

    constraint_costs = scorer.constraint_costs()
    violations_text = _format_violations(instance, constraint_costs)

    messages = [
        {
            "role": "system",
            "content": (
                "You are a school timetabling repair expert. "
                "Return only valid JSON — no explanation, no markdown."
            ),
        },
        {
            "role": "user",
            "content": (
                "## Constraint violations\n"
                f"{violations_text}\n\n"
                "## Event pieces involved in hard violations\n"
                f"{_PIECES_NOTE}\n"
                f"{json.dumps(violated, indent=1)}\n\n"
                "Return a JSON array of moves that reduce violations.\n"
                'Each move: {"id": "...", "new_time_ref": "..."}\n'
                "Choose new_time_ref from that piece's free_slots.\n"
                "Return ONLY the JSON array."
            ),
        },
    ]

    resp = llm_client.call(messages)
    return _apply_moves(solution, instance, _parse_json_list(resp.content), violated)


# ---------------------------------------------------------------------------
# Variant 2 — Event filter + best-slot search
# ---------------------------------------------------------------------------


def _apply_filter(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    evaluator: IncrementalEvaluator | None = None,
) -> Solution:
    from src.llm import client as llm_client

    scorer = _ensure_evaluator(instance, solution, evaluator)
    violated = _violated_events_payload(instance, solution, scorer)
    if not violated:
        raise NothingToRepair("no violated events — nothing to repair")

    constraint_costs = scorer.constraint_costs()
    violations_text = _format_violations(instance, constraint_costs)
    pieces = [
        {k: e[k] for k in ("id", "event_ref", "duration", "current_time", "resources")}
        for e in violated
    ]

    messages = [
        {
            "role": "system",
            "content": (
                "You are a school timetabling repair expert. "
                "Return only valid JSON — no explanation, no markdown."
            ),
        },
        {
            "role": "user",
            "content": (
                "## Constraint violations\n"
                f"{violations_text}\n\n"
                "## Event pieces involved in hard violations\n"
                f"{json.dumps(pieces, indent=1)}\n\n"
                "Select 1-3 pieces most likely to reduce violations when moved.\n"
                'Return a JSON array of their ids, e.g. ["e12", "e40"].\n'
                "Return ONLY the JSON array."
            ),
        },
    ]

    resp = llm_client.call(messages)
    selected: list[int] = []
    for item in _parse_json_list(resp.content):
        move = item if isinstance(item, dict) else {"id": item, "event_ref": item}
        idx = _piece_index(move, violated)
        if idx is not None and idx not in selected:
            selected.append(idx)
    if not selected:
        raise ValueError("LLM selected no valid events")

    current = solution
    clone_fn = getattr(scorer, "clone", None)
    if evaluator is not scorer:
        local_evaluator: Any = scorer
    elif callable(clone_fn):
        local_evaluator = clone_fn()
    else:
        local_evaluator = IncrementalEvaluator(instance, current)
    for idx in selected[:3]:
        current = _best_time_for_event(
            instance, current, idx, local_evaluator, rng=rng
        )
        local_evaluator.commit(current)
    return current


# ---------------------------------------------------------------------------
# Variant 3 — Chain-of-thought MOVE: lines
# ---------------------------------------------------------------------------

_MOVE_PATTERN = re.compile(r"MOVE:\s*(\{[^}]+\})")


def _apply_chain(
    solution: Solution,
    instance: Instance,
    rng: random.Random,
    n_moves: int = 5,
    evaluator: IncrementalEvaluator | None = None,
) -> Solution:
    from src.llm import client as llm_client

    scorer = _ensure_evaluator(instance, solution, evaluator)
    violated = _violated_events_payload(instance, solution, scorer)
    if not violated:
        raise NothingToRepair("no violated events — nothing to repair")

    constraint_costs = scorer.constraint_costs()
    violations_text = _format_violations(instance, constraint_costs)
    events_desc = "\n".join(
        f'  {e["id"]}: event "{e["event_ref"]}" dur={e["duration"]} '
        f'at "{e["current_time"]}" resources={e["resources"]} '
        f"free_slots={e['free_slots']}"
        for e in violated
    )

    messages = [
        {
            "role": "system",
            "content": "You are a school timetabling repair expert.",
        },
        {
            "role": "user",
            "content": (
                "## Constraint violations\n"
                f"{violations_text}\n\n"
                "## Event pieces involved in hard violations\n"
                f"{_PIECES_NOTE}\n"
                f"{events_desc}\n\n"
                "Think step by step about which moves remove violations "
                "without creating new clashes.\n"
                f"Then output up to {n_moves} moves, one line each:\n"
                '  MOVE: {"id": "...", "new_time_ref": "..."}\n'
                "Choose new_time_ref from that piece's free_slots."
            ),
        },
    ]

    # no max_tokens override: a reasoning model (DeepSeek-R1) spends
    # thousands of tokens before the answer; 512 left every answer empty
    resp = llm_client.call(messages)

    moves: list[Any] = []
    for match in _MOVE_PATTERN.finditer(resp.content):
        try:
            moves.append(json.loads(match.group(1)))
        except json.JSONDecodeError:
            continue
    if not moves:
        raise ValueError(
            f"LLM returned no parseable MOVE lines: {resp.content[:300]!r}"
        )
    return _apply_moves(solution, instance, moves, violated, limit=n_moves)


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------

LLM_OPERATOR_HEURISTICS: list[Heuristic] = [
    Heuristic(
        id="llm_op_json_moves",
        name="LLM operator: JSON move list",
        protected=True,
        apply=_apply_json_moves,
        incremental_safe=False,
        apply_with_evaluator=_apply_json_moves,
    ),
    Heuristic(
        id="llm_op_filter",
        name="LLM operator: event filter + best-slot search",
        protected=True,
        apply=_apply_filter,
        incremental_safe=False,
        apply_with_evaluator=_apply_filter,
    ),
    Heuristic(
        id="llm_op_chain",
        name="LLM operator: chain-of-thought MOVE lines",
        protected=True,
        apply=lambda sol, inst, rng: _apply_chain(sol, inst, rng),
        incremental_safe=False,
        apply_with_evaluator=lambda sol, inst, rng, ev: _apply_chain(
            sol, inst, rng, evaluator=ev
        ),
    ),
]
