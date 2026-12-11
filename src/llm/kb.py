"""Rule-based knowledge base retrieval for RAG prompt augmentation.

Maps the current solver diagnostic state to one or more instruction files
from kb/.  Retrieval is deterministic and rule-based (no embeddings), so
experiments are fully reproducible and the mechanism is easy to describe
in the thesis.

Retrieval priority:
  1. If the solution is infeasible, pick the KB entry for the constraint
     type that contributes the most hard-violation cost (summed over all
     constraints of that type).
  2. If feasible, pick the KB entry for the soft constraint type with the
     highest total cost (what is left between the plan and the optimum).
  3. Feasible with no KB entry for that type: the diversification entry when
     highly stagnant (>= STAGNATION_HIGH_THRESHOLD iterations), else the
     soft-improvement entry.
"""

from pathlib import Path

from src.model import Instance

KB_DIR = Path(__file__).parent.parent.parent / "kb"

STAGNATION_HIGH_THRESHOLD = 500

# Maps XHSTT constraint type tag → kb file name.
# Listed in descending "repair priority": AvoidClashes is almost always
# the hardest constraint to fix, so it gets the first match.
_CONSTRAINT_TO_KB: list[tuple[str, str]] = [
    ("AvoidClashesConstraint", "avoid_clashes_repair.md"),
    ("AssignTimeConstraint", "assign_time_repair.md"),
    ("AvoidUnavailableTimesConstraint", "avoid_unavailable_times.md"),
    ("LimitIdleTimesConstraint", "limit_idle_times.md"),
    ("LimitBusyTimesConstraint", "limit_busy_times.md"),
    ("ClusterBusyTimesConstraint", "cluster_busy_times.md"),
    ("SpreadEventsConstraint", "spread_events.md"),
    ("LinkEventsConstraint", "link_events.md"),
    ("OrderEventsConstraint", "order_events.md"),
    ("PreferTimesConstraint", "prefer_times.md"),
    ("PreferResourcesConstraint", "soft_improvement.md"),
]


def _dominant_type(
    instance: Instance,
    constraint_costs: tuple[int, ...],
    *,
    required: bool,
) -> str | None:
    """Constraint type with the highest total cost among the Required
    (`required=True`) or the soft constraints, or None.

    Summed per type, not taken from the single costliest constraint: an
    instance often has one AvoidUnavailableTimes constraint per teacher, so
    its 153 points of cost (FI-MP-06) were split into small pieces and a
    single SpreadEvents constraint worth 22 won."""
    totals: dict[str, int] = {}
    for constraint, cost in zip(instance.constraints, constraint_costs, strict=True):
        if constraint.required == required and cost > 0:
            totals[constraint.type] = totals.get(constraint.type, 0) + cost
    if not totals:
        return None
    return max(totals, key=lambda t: totals[t])


def _dominant_hard_type(
    instance: Instance, constraint_costs: tuple[int, ...]
) -> str | None:
    return _dominant_type(instance, constraint_costs, required=True)


def _kb_for_type(constraint_type: str | None) -> str | None:
    for mapped_type, kb_file in _CONSTRAINT_TO_KB:
        if constraint_type == mapped_type:
            return _load(kb_file)
    return None


def _load(filename: str) -> str | None:
    path = KB_DIR / filename
    return path.read_text(encoding="utf-8") if path.exists() else None


def retrieve(
    instance: Instance,
    infeasibility: int,
    constraint_costs: tuple[int, ...],
    stagnant_iterations: int,
    prompt_variant: str,
) -> str:
    """Return the KB section to inject into the prompt, or empty string.

    Only called when prompt_variant == 'rag'.  Other variants ignore this.
    """
    if prompt_variant != "rag":
        return ""

    if infeasibility > 0:
        text = _kb_for_type(_dominant_hard_type(instance, constraint_costs))
        if text:
            return text
        # Fallback: no specific KB entry found for the dominant constraint
        fallback = _load("avoid_clashes_repair.md")
        return fallback or ""

    # feasible: aim at the soft constraint type that holds most of the gap
    # to the optimum (e.g. LimitIdleTimes on BR-SA-00, GR-PA-08)
    text = _kb_for_type(_dominant_type(instance, constraint_costs, required=False))
    if text:
        return text

    if stagnant_iterations >= STAGNATION_HIGH_THRESHOLD:
        text = _load("diversification.md")
        return text or ""

    text = _load("soft_improvement.md")
    return text or ""
