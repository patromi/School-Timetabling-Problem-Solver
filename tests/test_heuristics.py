import random
from pathlib import Path

import pytest
from src.construct import build_initial
from src.evaluator_ref import (
    evaluate_constraint,
    resolve_occurrences,
    total_cost,
)
from src.heuristics import (
    MANUAL_HEURISTICS,
    Heuristic,
    move_best,
    repair_hard_violation,
    ruin_and_recreate,
)
from src.model import Instance, Solution, SolutionEvent
from src.parser import parse_archive

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _sudoku_solution() -> tuple:
    instance = parse_archive(_load("ArtificialSudoku4x4.xml"))[0]
    solution = build_initial(instance, random.Random(0))
    return instance, solution


def _snapshot(solution: Solution) -> list:
    return [
        (
            se.event_ref,
            se.time_ref,
            se.duration,
            tuple((r.role, r.resource_ref) for r in se.resources),
        )
        for se in solution.events
    ]


@pytest.mark.parametrize(
    "heuristic",
    [h for h in MANUAL_HEURISTICS if h.incremental_safe and h.applicable is None],
    ids=lambda h: h.id,
)
def test_heuristic_preserves_events_and_does_not_mutate_input(
    heuristic: Heuristic,
) -> None:
    """Covers structural-safe heuristics only. split_resize is structural
    (incremental_safe=False) and has its own test below."""
    instance, solution = _sudoku_solution()
    before = _snapshot(solution)

    new_solution = None
    for seed in range(20):
        try:
            new_solution = heuristic.apply(solution, instance, random.Random(seed))
            break
        except ValueError:
            continue
    assert new_solution is not None, (
        f"{heuristic.id}: no seed in range(20) produced an applicable move"
    )

    assert _snapshot(solution) == before, f"{heuristic.id} mutated its input solution"
    assert new_solution is not solution, (
        f"{heuristic.id} returned the exact same Solution object (no deep copy/immutability)"
    )
    assert new_solution.events is not solution.events, (
        f"{heuristic.id} did not copy the events list/tuple"
    )
    assert isinstance(new_solution, Solution), (
        f"{heuristic.id} did not return a Solution"
    )
    assert sorted(se.event_ref for se in new_solution.events) == sorted(
        se.event_ref for se in solution.events
    ), f"{heuristic.id} lost or duplicated an event"

    for old_se, new_se in zip(
        sorted(solution.events, key=lambda e: e.event_ref),
        sorted(new_solution.events, key=lambda e: e.event_ref),
    ):
        assert old_se.duration == new_se.duration, (
            f"{heuristic.id} changed duration of event {old_se.event_ref}"
        )


def test_split_resize_returns_valid_solution_with_correct_total_duration() -> None:
    """split_resize is structural (incremental_safe=False): changes piece count.
    Uses BrazilInstance1 which has multi-duration split events."""
    from src.heuristics import MANUAL_HEURISTICS

    split_h = next(h for h in MANUAL_HEURISTICS if h.id == "split_resize")

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    solution = build_initial(instance, random.Random(0))
    before_snapshot = _snapshot(solution)

    # Total duration per event_ref before
    total_dur_before: dict[str, int] = {}
    for se in solution.events:
        if se.duration is not None:
            total_dur_before[se.event_ref] = (
                total_dur_before.get(se.event_ref, 0) + se.duration
            )

    new_solution = None
    for seed in range(20):
        try:
            new_solution = split_h.apply(solution, instance, random.Random(seed))
            break
        except ValueError:
            continue
    assert new_solution is not None, (
        "split_resize: no seed produced applicable move on BrazilInstance1"
    )

    # Input must not be mutated
    assert _snapshot(solution) == before_snapshot, "split_resize mutated input"
    assert isinstance(new_solution, Solution)

    # Total duration per event_ref must be preserved
    total_dur_after: dict[str, int] = {}
    for se in new_solution.events:
        if se.duration is not None:
            total_dur_after[se.event_ref] = (
                total_dur_after.get(se.event_ref, 0) + se.duration
            )
    assert total_dur_after == total_dur_before, (
        "split_resize changed total event duration"
    )

    # Every sub-event must have a valid time_ref and duration > 0
    for se in new_solution.events:
        assert se.time_ref is not None
        assert se.duration is not None and se.duration > 0


def test_move_best_never_increases_total_cost() -> None:
    instance, solution = _sudoku_solution()
    before = total_cost(instance, solution)

    ran_at_least_once = False
    for seed in range(20):
        new_solution = move_best(solution, instance, random.Random(seed))
        ran_at_least_once = True
        after = total_cost(instance, new_solution)
        assert after <= before, (
            f"seed={seed}: move_best increased total_cost ({before} -> {after})"
        )
    assert ran_at_least_once


def _infeasibility(instance: Instance, solution: Solution) -> int:
    occurrences = resolve_occurrences(instance, solution)
    return sum(
        evaluate_constraint(instance, occurrences, c)
        for c in instance.constraints
        if c.required
    )


def test_repair_hard_violation_never_increases_infeasibility() -> None:
    instance, solution = _sudoku_solution()
    before = _infeasibility(instance, solution)
    assert before > 0, (
        "fixture/seed must start with a hard violation for this test to matter"
    )

    ran_at_least_once = False
    for seed in range(20):
        try:
            new_solution = repair_hard_violation(
                solution, instance, random.Random(seed)
            )
        except ValueError:
            continue
        ran_at_least_once = True
        after = _infeasibility(instance, new_solution)
        assert after <= before, (
            f"seed={seed}: repair_hard_violation increased infeasibility "
            f"({before} -> {after})"
        )
    assert ran_at_least_once, "no seed in range(20) found a movable violating event"


def test_repair_hard_violation_raises_without_a_violation() -> None:
    instance = parse_archive(
        """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times><TimeGroups></TimeGroups><Time Id="Day_1"><Name>Day_1</Name></Time></Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name>
          <Duration>1</Duration>
          <Resources></Resources>
        </Event>
      </Events>
      <Constraints></Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""
    )[0]
    solution = build_initial(instance, random.Random(0))

    with pytest.raises(ValueError):
        repair_hard_violation(solution, instance, random.Random(0))


def test_repair_hard_violation_targets_the_violating_event_scoped_via_events() -> None:
    # PreferTimesConstraint's AppliesTo targets Events directly -- E2 only.
    # E1/E3 aren't covered by the constraint at all, so repair must never
    # touch them.
    instance = parse_archive(
        """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups></TimeGroups>
        <Time Id="T1"><Name>T1</Name></Time>
        <Time Id="T2"><Name>T2</Name></Time>
      </Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name><Duration>1</Duration><Resources></Resources>
        </Event>
        <Event Id="E2">
          <Name>E2</Name><Duration>1</Duration><Resources></Resources>
        </Event>
        <Event Id="E3">
          <Name>E3</Name><Duration>1</Duration><Resources></Resources>
        </Event>
      </Events>
      <Constraints>
        <PreferTimesConstraint Id="C1">
          <Name>PreferT2ForE2</Name>
          <Required>true</Required>
          <Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo>
            <Events><Event Reference="E2"/></Events>
          </AppliesTo>
          <Times><Time Reference="T2"/></Times>
        </PreferTimesConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""
    )[0]
    solution = Solution(
        instance_ref=instance.id,
        events=[
            SolutionEvent(event_ref="E1", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E2", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E3", time_ref="T1", duration=1),
        ],
    )
    assert _infeasibility(instance, solution) > 0

    for seed in range(20):
        new_solution = repair_hard_violation(solution, instance, random.Random(seed))
        diffs = [
            se.event_ref
            for old, se in zip(solution.events, new_solution.events, strict=True)
            if old.time_ref != se.time_ref
        ]
        assert diffs == ["E2"], f"seed={seed}: repair moved {diffs}, expected only E2"


def test_repair_hard_violation_targets_the_violating_event_scoped_via_resources() -> (
    None
):
    # AvoidClashesConstraint's AppliesTo targets Resources, not Events --
    # this is the case that was invisible to repair_hard_violation before
    # the fix (final-review Finding 1). E1/E2 share resource R1 at the
    # same time (a clash); E3 has no resource assignment and is unrelated.
    instance = parse_archive(
        """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups></TimeGroups>
        <Time Id="T1"><Name>T1</Name></Time>
        <Time Id="T2"><Name>T2</Name></Time>
      </Times>
      <Resources>
        <ResourceTypes>
          <ResourceType Id="Room"><Name>Room</Name></ResourceType>
        </ResourceTypes>
        <ResourceGroups></ResourceGroups>
        <Resource Id="R1"><Name>R1</Name><ResourceType Reference="Room"/></Resource>
      </Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name>
          <Duration>1</Duration>
          <Resources><Resource Reference="R1"><Role>Room</Role></Resource></Resources>
        </Event>
        <Event Id="E2">
          <Name>E2</Name>
          <Duration>1</Duration>
          <Resources><Resource Reference="R1"><Role>Room</Role></Resource></Resources>
        </Event>
        <Event Id="E3">
          <Name>E3</Name><Duration>1</Duration><Resources></Resources>
        </Event>
      </Events>
      <Constraints>
        <AvoidClashesConstraint Id="C1">
          <Name>NoClashes</Name>
          <Required>true</Required>
          <Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo>
            <Resources><Resource Reference="R1"/></Resources>
          </AppliesTo>
        </AvoidClashesConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""
    )[0]
    solution = Solution(
        instance_ref=instance.id,
        events=[
            SolutionEvent(event_ref="E1", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E2", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E3", time_ref="T2", duration=1),
        ],
    )
    assert _infeasibility(instance, solution) > 0

    for seed in range(20):
        new_solution = repair_hard_violation(solution, instance, random.Random(seed))
        diffs = [
            se.event_ref
            for old, se in zip(solution.events, new_solution.events, strict=True)
            if old.time_ref != se.time_ref
        ]
        assert diffs != ["E3"], (
            f"seed={seed}: repair moved E3, which isn't involved in the clash"
        )
        assert diffs and diffs[0] in {"E1", "E2"}, (
            f"seed={seed}: repair moved {diffs}, expected E1 or E2"
        )


def test_ruin_and_recreate_raises_without_a_movable_event() -> None:
    instance = parse_archive(
        """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times><TimeGroups></TimeGroups><Time Id="Day_1"><Name>Day_1</Name></Time></Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name>
          <Duration>1</Duration>
          <Time Reference="Day_1"/>
          <Resources></Resources>
        </Event>
      </Events>
      <Constraints></Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""
    )[0]
    solution = build_initial(instance, random.Random(0))
    assert solution.events == [], (
        "E1 is fully preassigned, so build_initial must skip it"
    )

    with pytest.raises(ValueError):
        ruin_and_recreate(solution, instance, random.Random(0))


def test_ruin_and_recreate_touches_at_most_the_ruin_budget() -> None:
    instance, solution = _sudoku_solution()

    for seed in range(20):
        new_solution = ruin_and_recreate(solution, instance, random.Random(seed))
        diffs = [
            old.event_ref
            for old, new in zip(solution.events, new_solution.events, strict=True)
            if old.time_ref != new.time_ref
        ]
        assert len(diffs) <= 6, (
            f"seed={seed}: touched {len(diffs)} events, expected at most 6"
        )


from src.cost import evaluate_cost
from src.incremental import IncrementalEvaluator, StructuralChangeError


@pytest.mark.parametrize(
    "heuristic",
    [h for h in MANUAL_HEURISTICS if h.incremental_safe and h.applicable is None],
    ids=lambda h: h.id,
)
def test_heuristic_incremental_safety(heuristic: Heuristic) -> None:
    instance, solution = _sudoku_solution()

    changed = False
    for seed in range(50):
        try:
            new_solution = heuristic.apply(solution, instance, random.Random(seed))
        except ValueError:
            continue

        if _snapshot(new_solution) != _snapshot(solution):
            changed = True

            evaluator = IncrementalEvaluator(instance, solution)
            try:
                transaction = evaluator.evaluate(new_solution)
            except StructuralChangeError:
                pytest.fail(
                    f"{heuristic.id} is marked incremental_safe but caused StructuralChangeError"
                )

            incremental_cost = transaction.cost.as_scalar()
            full_cost = evaluate_cost(instance, new_solution).as_scalar()

            assert incremental_cost == full_cost, (
                f"{heuristic.id} failed incremental safety check! "
                f"Incremental cost: {incremental_cost}, Full cost: {full_cost}"
            )

    assert changed, (
        f"{heuristic.id} did not make any structural change to the solution across 50 seeds"
    )


_CLASH_INSTANCE = """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups></TimeGroups>
        <Time Id="T1"><Name>T1</Name></Time>
        <Time Id="T2"><Name>T2</Name></Time>
        <Time Id="T3"><Name>T3</Name></Time>
      </Times>
      <Resources>
        <ResourceTypes>
          <ResourceType Id="Teacher"><Name>Teacher</Name></ResourceType>
        </ResourceTypes>
        <ResourceGroups></ResourceGroups>
        <Resource Id="R1"><Name>R1</Name><ResourceType Reference="Teacher"/></Resource>
        <Resource Id="R2"><Name>R2</Name><ResourceType Reference="Teacher"/></Resource>
      </Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name><Duration>1</Duration>
          <Resources><Resource Reference="R1"><Role>T</Role></Resource></Resources>
        </Event>
        <Event Id="E2">
          <Name>E2</Name><Duration>1</Duration>
          <Resources><Resource Reference="R1"><Role>T</Role></Resource></Resources>
        </Event>
        <Event Id="E3">
          <Name>E3</Name><Duration>1</Duration>
          <Resources><Resource Reference="R2"><Role>T</Role></Resource></Resources>
        </Event>
      </Events>
      <Constraints>
        <AvoidClashesConstraint Id="C1">
          <Name>NoClashes</Name>
          <Required>true</Required>
          <Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo>
            <Resources><Resource Reference="R1"/><Resource Reference="R2"/></Resources>
          </AppliesTo>
        </AvoidClashesConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def test_repair_clash_moves_a_clashing_event_to_a_free_time() -> None:
    # E1 and E2 share teacher R1 at T1; T2 and T3 are free for R1. Every
    # seed must leave the plan without a clash and touch only E1 or E2.
    from src.heuristics import repair_clash

    instance = parse_archive(_CLASH_INSTANCE)[0]
    solution = Solution(
        instance_ref=instance.id,
        events=[
            SolutionEvent(event_ref="E1", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E2", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E3", time_ref="T2", duration=1),
        ],
    )
    assert _infeasibility(instance, solution) > 0

    for seed in range(20):
        new_solution = repair_clash(solution, instance, random.Random(seed))
        assert _infeasibility(instance, new_solution) == 0, f"seed={seed}"
        moved = [
            new.event_ref
            for old, new in zip(solution.events, new_solution.events, strict=True)
            if old.time_ref != new.time_ref
        ]
        assert len(moved) == 1 and moved[0] in {"E1", "E2"}, f"seed={seed}: {moved}"


def test_repair_clash_raises_without_a_clash() -> None:
    from src.heuristics import repair_clash

    instance = parse_archive(_CLASH_INSTANCE)[0]
    solution = Solution(
        instance_ref=instance.id,
        events=[
            SolutionEvent(event_ref="E1", time_ref="T1", duration=1),
            SolutionEvent(event_ref="E2", time_ref="T2", duration=1),
            SolutionEvent(event_ref="E3", time_ref="T1", duration=1),
        ],
    )

    with pytest.raises(ValueError):
        repair_clash(solution, instance, random.Random(0))


def test_repair_clash_never_increases_clashes_on_a_real_instance() -> None:
    from src.heuristics import repair_clash

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    solution = build_initial(instance, random.Random(0))
    clash_ids = {
        c.id for c in instance.constraints if c.type == "AvoidClashesConstraint"
    }

    def clashes(sol: Solution) -> int:
        occurrences = resolve_occurrences(instance, sol)
        return sum(
            evaluate_constraint(instance, occurrences, c)
            for c in instance.constraints
            if c.id in clash_ids
        )

    before = clashes(solution)
    assert before > 0, "fixture must start with clashes for this test to matter"
    for seed in range(10):
        after = clashes(repair_clash(solution, instance, random.Random(seed)))
        assert after < before, f"seed={seed}: clashes {before} -> {after}"


@pytest.mark.parametrize(
    "heuristic",
    [
        h
        for h in MANUAL_HEURISTICS
        if h.apply_with_evaluator is not None and h.applicable is None
    ],
    ids=lambda h: h.id,
)
def test_evaluator_path_matches_apply_and_leaves_the_evaluator_unchanged(
    heuristic: Heuristic,
) -> None:
    # The solver uses apply_with_evaluator whenever it has an incremental
    # evaluator; it must return what apply() returns for the same rng state,
    # or the incremental and full evaluation modes would diverge.
    from src.incremental import IncrementalEvaluator

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    solution = build_initial(instance, random.Random(0))
    evaluator = IncrementalEvaluator(instance, solution)
    cost_before = evaluator.cost

    checked = 0
    for seed in range(10):
        try:
            expected = heuristic.apply(solution, instance, random.Random(seed))
        except ValueError:
            continue
        assert heuristic.apply_with_evaluator is not None
        got = heuristic.apply_with_evaluator(
            solution, instance, random.Random(seed), evaluator
        )
        assert _snapshot(got) == _snapshot(expected), f"seed={seed}"
        assert evaluator.cost == cost_before, f"seed={seed}: evaluator moved"
        checked += 1
    assert checked > 0


# Two days of three periods; classes C1 and C2. E1 (C1) and E2 (C2) form a
# LinkEvents group; E3 (C1) is unlinked. Heuristics with an `applicable`
# test (linked_move) are covered here, not by the pool-wide tests above,
# whose fixtures have no LinkEvents.
LINKED_ARCHIVE = """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups>
          <Day Id="D1"><Name>D1</Name></Day><Day Id="D2"><Name>D2</Name></Day>
        </TimeGroups>
        <Time Id="A1"><Name>A1</Name><Day Reference="D1"/></Time>
        <Time Id="A2"><Name>A2</Name><Day Reference="D1"/></Time>
        <Time Id="A3"><Name>A3</Name><Day Reference="D1"/></Time>
        <Time Id="B1"><Name>B1</Name><Day Reference="D2"/></Time>
        <Time Id="B2"><Name>B2</Name><Day Reference="D2"/></Time>
        <Time Id="B3"><Name>B3</Name><Day Reference="D2"/></Time>
      </Times>
      <Resources>
        <ResourceTypes><ResourceType Id="Class"><Name>Class</Name></ResourceType></ResourceTypes>
        <ResourceGroups></ResourceGroups>
        <Resource Id="C1"><Name>C1</Name><ResourceType Reference="Class"/></Resource>
        <Resource Id="C2"><Name>C2</Name><ResourceType Reference="Class"/></Resource>
      </Resources>
      <Events>
        <EventGroups><EventGroup Id="L1"><Name>L1</Name></EventGroup></EventGroups>
        <Event Id="E1"><Name>E1</Name><Duration>2</Duration>
          <Resources><Resource Reference="C1"><Role>c</Role></Resource></Resources>
          <EventGroups><EventGroup Reference="L1"/></EventGroups></Event>
        <Event Id="E2"><Name>E2</Name><Duration>2</Duration>
          <Resources><Resource Reference="C2"><Role>c</Role></Resource></Resources>
          <EventGroups><EventGroup Reference="L1"/></EventGroups></Event>
        <Event Id="E3"><Name>E3</Name><Duration>1</Duration>
          <Resources><Resource Reference="C1"><Role>c</Role></Resource></Resources></Event>
      </Events>
      <Constraints>
        <LinkEventsConstraint Id="LE1">
          <Name>Link</Name><Required>false</Required><Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo><EventGroups><EventGroup Reference="L1"/></EventGroups></AppliesTo>
        </LinkEventsConstraint>
        <AvoidClashesConstraint Id="AC1">
          <Name>Clash</Name><Required>true</Required><Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo><Resources><Resource Reference="C1"/><Resource Reference="C2"/></Resources></AppliesTo>
        </AvoidClashesConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def _linked_instance() -> Instance:
    return parse_archive(LINKED_ARCHIVE)[0]


def _times(solution: Solution, event_ref: str) -> list[str | None]:
    return [se.time_ref for se in solution.events if se.event_ref == event_ref]


def _unlinked(instance: Instance) -> Solution:
    """E1 and E2 on different times: LinkEvents costs 4."""
    events = [
        SolutionEvent(event_ref="E1", time_ref="A1", duration=2),
        SolutionEvent(event_ref="E2", time_ref="B1", duration=2),
        SolutionEvent(event_ref="E3", time_ref="B3", duration=1),
    ]
    return Solution(instance_ref=instance.id, events=events)


def test_linked_event_groups_lists_the_link_group_in_instance_order() -> None:
    from src.construct import linked_event_groups

    assert linked_event_groups(_linked_instance()) == [["E1", "E2"]]
    sudoku, _ = _sudoku_solution()
    assert linked_event_groups(sudoku) == []


def test_constructors_start_linked_events_on_the_same_times() -> None:
    from src.construct import build_greedy

    instance = _linked_instance()
    for seed in range(10):
        for build in (build_initial, build_greedy):
            solution = build(instance, random.Random(seed))
            assert _times(solution, "E1") == _times(solution, "E2"), build.__name__


def test_linked_move_moves_the_group_together_and_keeps_the_input() -> None:
    from src.heuristics import linked_move

    instance = _linked_instance()
    solution = _unlinked(instance)
    before = _snapshot(solution)
    for seed in range(10):
        moved = linked_move(solution, instance, random.Random(seed))
        assert _snapshot(solution) == before
        assert sorted((se.event_ref, se.duration) for se in moved.events) == sorted(
            (se.event_ref, se.duration) for se in solution.events
        )
        assert _times(moved, "E1") == _times(moved, "E2")
        assert _times(moved, "E3") == ["B3"]
        assert total_cost(instance, moved) < total_cost(instance, solution)


def test_linked_move_is_incremental_safe_and_its_evaluator_path_matches() -> None:
    from src.incremental import IncrementalEvaluator

    heuristic = next(h for h in MANUAL_HEURISTICS if h.id == "linked_move")
    instance = _linked_instance()
    solution = _unlinked(instance)
    evaluator = IncrementalEvaluator(instance, solution)
    cost_before = evaluator.cost
    assert heuristic.apply_with_evaluator is not None
    for seed in range(10):
        expected = heuristic.apply(solution, instance, random.Random(seed))
        got = heuristic.apply_with_evaluator(
            solution, instance, random.Random(seed), evaluator
        )
        assert _snapshot(got) == _snapshot(expected)
        assert evaluator.cost == cost_before
        probe = IncrementalEvaluator(instance, solution).probe(expected)
        assert probe.as_scalar() == total_cost(instance, expected)


def test_linked_move_is_left_out_of_the_pool_without_link_groups() -> None:
    heuristic = next(h for h in MANUAL_HEURISTICS if h.id == "linked_move")
    assert heuristic.applicable is not None
    sudoku, _ = _sudoku_solution()
    assert not heuristic.applicable(sudoku)
    assert heuristic.applicable(_linked_instance())


def test_move_best_moves_a_lined_up_linked_piece_with_its_partners() -> None:
    instance = _linked_instance()
    events = [
        SolutionEvent(event_ref="E1", time_ref="A1", duration=2),
        SolutionEvent(event_ref="E2", time_ref="A1", duration=2),
        SolutionEvent(event_ref="E3", time_ref="A2", duration=1),  # clashes with E1
    ]
    solution = Solution(instance_ref=instance.id, events=events)
    for seed in range(20):
        moved = move_best(solution, instance, random.Random(seed))
        assert _times(moved, "E1") == _times(moved, "E2"), f"seed={seed}"


def test_split_resize_is_left_out_where_no_event_can_be_split_differently() -> None:
    heuristic = next(h for h in MANUAL_HEURISTICS if h.id == "split_resize")
    assert heuristic.applicable is not None
    assert heuristic.applicable(_linked_instance())  # duration 2, bounds (1, 2)
    single_periods = parse_archive(
        LINKED_ARCHIVE.replace("<Duration>2</Duration>", "<Duration>1</Duration>")
    )[0]
    assert not heuristic.applicable(single_periods)
