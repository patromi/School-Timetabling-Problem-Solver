"""LLM-based policy induction: prompt building and IF-THEN rule parsing.

Stage 2 of the Trace-Driven LLM-ALNS pipeline (Nguyen 2026 / GECCO):
offline phase turns positive trace examples into an interpretable policy
that the online solver executes without further LLM calls.
"""

import random
import re

from src.llm.client import DEFAULT_MAX_TOKENS, DEFAULT_MODEL
from src.llm.client import call as llm_call
from src.selectors import PolicyRule
from src.trace_collector import TraceEntry

_MAX_EXAMPLES = 50

_FEATURES_LEGEND = """\
Features (numeric, computed per solver iteration):
  f1 — iterations without improvement (stagnation length)
  f2 — current cost (flattened scalar)
  f3 — best cost reached so far
  f4 — infeasibility (sum of hard-constraint penalties)
  f5 — number of constraint types with cost > 0
  f6 — std-dev of per-constraint costs (spread of violations)
  f7 — recent success rate (fraction of last 20 moves that improved cost)
  f8 — best_cost / current_cost ratio (1.0 = at local optimum)"""

_RULE_FORMAT = """\
Output ONLY rules in this exact format, one per line:
  IF <condition> [AND <condition> ...] THEN <heuristic_id>
where <condition> is  <feature> <op> <threshold>
and <op> is one of: < <= > >= == !=
Example:
  IF f1 >= 100.0 AND f4 == 0.0 THEN swap_events
  IF f7 < 0.2 THEN repair_clash
Output nothing else — no explanations, no code, no blank lines."""


def _format_examples(examples: list[TraceEntry], rng: random.Random) -> str:
    sample = (
        examples
        if len(examples) <= _MAX_EXAMPLES
        else rng.sample(examples, _MAX_EXAMPLES)
    )
    rows = ["f1,f2,f3,f4,f5,f6,f7,f8,heuristic"]
    for e in sample:
        f = e.features
        rows.append(
            f"{f.f1:.1f},{f.f2:.0f},{f.f3:.0f},{f.f4:.0f},"
            f"{f.f5:.0f},{f.f6:.2f},{f.f7:.3f},{f.f8:.4f},{e.heuristic_id}"
        )
    return "\n".join(rows)


def build_induction_prompt(
    examples: list[TraceEntry],
    heuristic_ids: list[str],
    rng: random.Random,
) -> list[dict[str, str]]:
    """Build an OpenAI-style chat prompt for rule induction.

    Args:
        examples: positive trace entries from TraceCollector.positive_examples().
        heuristic_ids: heuristic ids available in the pool.
        rng: used to sample when len(examples) > _MAX_EXAMPLES.
    """
    heuristics_str = ", ".join(heuristic_ids)
    examples_csv = _format_examples(examples, rng)
    system_msg = (
        "You are an expert optimizer analysing a local-search solver for school "
        "timetabling. Your task is to induce a compact set of IF-THEN selection "
        "rules from solver execution traces."
    )
    user_msg = (
        f"{_FEATURES_LEGEND}\n\n"
        f"Available heuristics: {heuristics_str}\n\n"
        f"The following CSV contains {len(examples)} positive solver trace examples\n"
        f"(iterations where the chosen heuristic led to a cost improvement):\n"
        f"{examples_csv}\n\n"
        f"{_RULE_FORMAT}"
    )
    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]


_CONDITION_RE = re.compile(r"(f[1-8])\s*(<=|>=|<|>|==|!=)\s*([+-]?\d+(?:\.\d+)?)")
_RULE_RE = re.compile(r"^\s*IF\s+(.+?)\s+THEN\s+(\S+)\s*$", re.IGNORECASE)

_DEFAULT_TOP_K = 10


def parse_rules(text: str) -> list[PolicyRule]:
    """Parse LLM output into PolicyRule objects; skip malformed lines silently.

    Expected format per line:
        IF f1 >= 50.0 AND f4 == 0.0 THEN repair_clash
    """
    rules: list[PolicyRule] = []
    for line in text.splitlines():
        m = _RULE_RE.match(line)
        if not m:
            continue
        conditions_str = m.group(1)
        heuristic_id = m.group(2).strip()
        conditions: list[tuple[str, str, float]] = [
            (cm.group(1), cm.group(2), float(cm.group(3)))
            for cm in _CONDITION_RE.finditer(conditions_str)
        ]
        if conditions:
            rules.append(PolicyRule(conditions=conditions, heuristic_id=heuristic_id))
    return rules


def _rule_specificity(
    rule: PolicyRule, matched: frozenset[int], examples: list[TraceEntry]
) -> float:
    """Precision of rule over training examples (0.0 when rule matches nothing)."""
    if not matched:
        return 0.0
    correct = sum(1 for i in matched if examples[i].heuristic_id == rule.heuristic_id)
    return correct / len(matched)


def _diversity(candidate: frozenset[int], selected: list[frozenset[int]]) -> float:
    """1 - max Jaccard overlap between candidate and any already-selected rule."""
    if not selected:
        return 1.0
    return 1.0 - max(len(candidate & s) / max(1, len(candidate | s)) for s in selected)


def _score_rules(
    candidates: list[PolicyRule],
    examples: list[TraceEntry],
    k: int,
) -> list[PolicyRule]:
    """Select top-k rules by greedy scoring on three criteria.

    Score = specificity + simplicity + diversity, evaluated greedily:

    - specificity: precision of the rule over training examples.
    - simplicity: fewer conditions → higher score (1 - cond_count/(max+1)).
    - diversity: 1 - max Jaccard overlap with already-selected rules.
    """
    if not candidates:
        return []
    if not examples:
        return candidates[:k]

    matched: list[frozenset[int]] = [
        frozenset(i for i, e in enumerate(examples) if rule.matches(e.features))
        for rule in candidates
    ]
    specificity = [
        _rule_specificity(r, matched[i], examples) for i, r in enumerate(candidates)
    ]
    max_conds = max(len(r.conditions) for r in candidates)
    simplicity = [1.0 - len(r.conditions) / (max_conds + 1) for r in candidates]

    selected: list[int] = []
    sel_matched: list[frozenset[int]] = []

    for _ in range(min(k, len(candidates))):
        best_score = -1.0
        best_i = -1
        for i in range(len(candidates)):
            if i in selected:
                continue
            score = specificity[i] + simplicity[i] + _diversity(matched[i], sel_matched)
            if score > best_score:
                best_score = score
                best_i = i
        if best_i == -1:
            break
        selected.append(best_i)
        sel_matched.append(matched[best_i])

    return [candidates[i] for i in selected]


def induce_policy(
    examples: list[TraceEntry],
    heuristic_ids: list[str],
    rng: random.Random,
    model: str = DEFAULT_MODEL,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.3,
    use_cache: bool = True,
    top_k: int = _DEFAULT_TOP_K,
) -> list[PolicyRule]:
    """Call the LLM to induce IF-THEN policy rules from positive trace examples.

    Rules are scored by specificity, simplicity and diversity; the top-k are
    returned (Nguyen 2026 / GECCO, Algorithm 1 line 22).

    Returns an empty list when examples is empty or the LLM response contains
    no parseable rules.
    """
    if not examples:
        return []
    messages = build_induction_prompt(examples, heuristic_ids, rng)
    response = llm_call(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        use_cache=use_cache,
    )
    rules = parse_rules(response.content)
    return _score_rules(rules, examples, top_k)
