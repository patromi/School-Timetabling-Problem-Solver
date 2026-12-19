import random
from pathlib import Path

from src.construct import build_initial
from src.evaluator_ref import resolve_occurrences
from src.model import Solution
from src.parser import parse_archive

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_build_initial_assigns_a_time_and_resource_to_every_unassigned_slot():
    instance = parse_archive(_load("ArtificialSudoku4x4.xml"))[0]

    solution = build_initial(instance, random.Random(0))
    occurrences = resolve_occurrences(instance, solution)

    assert len(occurrences) == 16
    for o in occurrences:
        assert o.time_ref is not None
        for role, resource_ref in o.resource_assignments:
            assert resource_ref is not None, f"role {role!r} left unassigned"


def test_build_initial_only_assigns_resources_of_the_correct_type():
    instance = parse_archive(_load("ArtificialSudoku4x4.xml"))[0]
    room_ids = {r.id for r in instance.resources if r.resource_type_ref == "Room"}

    solution = build_initial(instance, random.Random(0))
    occurrences = resolve_occurrences(instance, solution)

    for o in occurrences:
        for role, resource_ref in o.resource_assignments:
            if role.startswith("Room"):
                assert resource_ref in room_ids


def test_build_initial_is_deterministic_given_the_same_seed():
    instance = parse_archive(_load("ArtificialSudoku4x4.xml"))[0]

    solution_a = build_initial(instance, random.Random(42))
    solution_b = build_initial(instance, random.Random(42))

    assert solution_a.events == solution_b.events


def test_build_initial_skips_events_that_are_already_fully_preassigned():
    archive = """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times><TimeGroups></TimeGroups><Time Id="Day_1"><Name>Day_1</Name></Time></Times>
      <Resources>
        <ResourceTypes><ResourceType Id="Teacher"><Name>Teacher</Name></ResourceType></ResourceTypes>
        <ResourceGroups></ResourceGroups>
        <Resource Id="T1"><Name>T1</Name><ResourceType Reference="Teacher"/><ResourceGroups></ResourceGroups></Resource>
      </Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1">
          <Name>E1</Name>
          <Duration>1</Duration>
          <Time Reference="Day_1"/>
          <Resources><Resource Reference="T1"><Role>Teacher</Role></Resource></Resources>
        </Event>
      </Events>
      <Constraints></Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""
    instance = parse_archive(archive)[0]

    solution = build_initial(instance, random.Random(0))

    assert solution.events == []


def test_build_initial_does_not_crash_on_a_real_world_instance():
    instance = parse_archive(_load("BrazilInstance1.xml"))[0]

    solution = build_initial(instance, random.Random(0))
    occurrences = resolve_occurrences(instance, solution)

    for o in occurrences:
        assert o.time_ref is not None


def _split_events_archive(duration: int, min_duration: int, max_duration: int) -> str:
    # 5 times on one Day group -- mirrors the real-world shape (a week of
    # single-day blocks) that exposed the original bug on BrazilInstance1.
    times_xml = "".join(
        f'<Time Id="T{i}"><Name>T{i}</Name><TimeGroups><TimeGroup Reference="gr_Day"/></TimeGroups></Time>'
        for i in range(1, 6)
    )
    return f"""<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups><TimeGroup Id="gr_Day"><Name>Day</Name></TimeGroup></TimeGroups>
        {times_xml}
      </Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups><EventGroup Id="gr_All"><Name>All</Name></EventGroup></EventGroups>
        <Event Id="E1">
          <Name>E1</Name>
          <Duration>{duration}</Duration>
          <Resources></Resources>
          <EventGroups><EventGroup Reference="gr_All"/></EventGroups>
        </Event>
      </Events>
      <Constraints>
        <SplitEventsConstraint Id="SE1">
          <Name>Split</Name>
          <Required>true</Required>
          <Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo><EventGroups><EventGroup Reference="gr_All"/></EventGroups></AppliesTo>
          <MinimumDuration>{min_duration}</MinimumDuration>
          <MaximumDuration>{max_duration}</MaximumDuration>
          <MinimumAmount>1</MinimumAmount>
          <MaximumAmount>999</MaximumAmount>
        </SplitEventsConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def test_build_initial_splits_duration_according_to_split_events_constraint():
    # Mirrors BrazilInstance1's real T1-S3 event exactly: Duration=3,
    # MinimumDuration=1, MaximumDuration=2 -- must become multiple
    # sub-events, each within [1, 2], summing back to 3.
    instance = parse_archive(
        _split_events_archive(duration=3, min_duration=1, max_duration=2)
    )[0]

    solution = build_initial(instance, random.Random(0))

    sub_events = [se for se in solution.events if se.event_ref == "E1"]
    assert len(sub_events) >= 2
    for se in sub_events:
        assert 1 <= se.duration <= 2
    assert sum(se.duration for se in sub_events) == 3


def test_build_initial_never_places_a_sub_event_past_the_last_time():
    # Regression test for the exact real-world HSEval rejection this fix
    # addresses: "<Time> 'Fr_4' not assignable to <Event> 'T1-S3'" -- a
    # duration-3 event naively placed 2 slots before the end of the week
    # overflowed past the last defined Time. Every generated sub-event's
    # [start, start+duration-1] span must stay within instance.times.
    instance = parse_archive(
        _split_events_archive(duration=3, min_duration=1, max_duration=2)
    )[0]
    all_time_ids = [t.id for t in instance.times]

    for seed in range(20):
        solution = build_initial(instance, random.Random(seed))
        for se in solution.events:
            start = all_time_ids.index(se.time_ref)
            assert start + se.duration <= len(all_time_ids), (
                f"seed={seed}: {se.event_ref} at {se.time_ref} dur={se.duration} overflows"
            )


def test_build_initial_keeps_a_single_piece_when_duration_already_fits():
    # No splitting needed when the event's duration is already within
    # MaximumDuration -- must not fragment it unnecessarily.
    instance = parse_archive(
        _split_events_archive(duration=2, min_duration=1, max_duration=2)
    )[0]

    solution = build_initial(instance, random.Random(0))

    sub_events = [se for se in solution.events if se.event_ref == "E1"]
    assert len(sub_events) == 1
    assert sub_events[0].duration == 2


def test_build_initial_splits_brazil_instance_without_overflowing_any_time():
    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    all_time_ids = [t.id for t in instance.times]

    solution = build_initial(instance, random.Random(0))

    for se in solution.events:
        start = all_time_ids.index(se.time_ref)
        assert start + se.duration <= len(all_time_ids)


def _prefer_times_split_archive(
    event_duration: int, forbidden_durations: list[int]
) -> str:
    """Mini-archive with one event and PreferTimesConstraint entries that
    declare certain durations as having no valid times (empty <Times>).
    Simulates the AU-SA-96 pattern where splitting is implied by
    PreferTimesConstraint rather than stated by SplitEventsConstraint."""
    times_xml = "".join(
        f'<Time Id="T{i}"><Name>T{i}</Name></Time>' for i in range(1, 13)
    )
    forbidden_constraints = "".join(
        f"""<PreferTimesConstraint Id="PCT_dur{d}">
              <Name>PCT_dur{d}</Name><Required>true</Required>
              <Weight>1000</Weight><CostFunction>Linear</CostFunction>
              <AppliesTo><EventGroups><EventGroup Reference="gr_All"/></EventGroups></AppliesTo>
              <Duration>{d}</Duration>
            </PreferTimesConstraint>"""
        for d in forbidden_durations
    )
    return f"""<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups></TimeGroups>
        {times_xml}
      </Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups><EventGroup Id="gr_All"><Name>All</Name></EventGroup></EventGroups>
        <Event Id="E1">
          <Name>E1</Name><Duration>{event_duration}</Duration>
          <Resources></Resources>
          <EventGroups><EventGroup Reference="gr_All"/></EventGroups>
        </Event>
      </Events>
      <Constraints>{forbidden_constraints}</Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def test_build_initial_infers_split_from_prefer_times_when_large_durations_forbidden():
    # Duration=6 event; PreferTimesConstraint marks durations 3,4,5,6 as
    # having no valid times → inferred max_d = 2 → pieces must be ≤ 2.
    instance = parse_archive(
        _prefer_times_split_archive(event_duration=6, forbidden_durations=[3, 4, 5, 6])
    )[0]

    solution = build_initial(instance, random.Random(0))

    sub_events = [se for se in solution.events if se.event_ref == "E1"]
    assert len(sub_events) >= 2
    for se in sub_events:
        assert se.duration is not None
        assert se.duration <= 2, f"piece has duration {se.duration}, expected ≤ 2"
    assert sum(se.duration for se in sub_events) == 6  # type: ignore[arg-type]


def test_build_initial_does_not_split_when_no_forbidden_durations():
    # No constraints → single piece of full duration.
    instance = parse_archive(
        _prefer_times_split_archive(event_duration=4, forbidden_durations=[])
    )[0]

    solution = build_initial(instance, random.Random(0))

    sub_events = [se for se in solution.events if se.event_ref == "E1"]
    assert len(sub_events) == 1
    assert sub_events[0].duration == 4


def _clash_cost(instance, solution) -> int:  # type: ignore[no-untyped-def]
    from src.evaluator_ref import evaluate_constraint

    occurrences = resolve_occurrences(instance, solution)
    return sum(
        evaluate_constraint(instance, occurrences, c)
        for c in instance.constraints
        if c.type == "AvoidClashesConstraint"
    )


def test_build_greedy_creates_the_same_event_pieces_as_build_initial():
    # Only the chosen times differ: the same events, split into the same
    # durations, with every slot filled.
    from collections import Counter

    from src.construct import build_greedy

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    naive = build_initial(instance, random.Random(0))
    greedy = build_greedy(instance, random.Random(0))

    def pieces(sol):  # type: ignore[no-untyped-def]
        return Counter((se.event_ref, se.duration) for se in sol.events)

    assert pieces(greedy) == pieces(naive)
    for o in resolve_occurrences(instance, greedy):
        assert o.time_ref is not None
        assert all(ref is not None for _, ref in o.resource_assignments)


def test_build_greedy_starts_with_fewer_clashes_than_build_initial():
    from src.construct import build_greedy

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    for seed in range(5):
        naive = _clash_cost(instance, build_initial(instance, random.Random(seed)))
        greedy = _clash_cost(instance, build_greedy(instance, random.Random(seed)))
        assert greedy < naive, f"seed={seed}: greedy {greedy} vs naive {naive}"


def test_build_greedy_is_deterministic_given_the_same_seed():
    from src.construct import build_greedy

    instance = parse_archive(_load("BrazilInstance1.xml"))[0]
    a = build_greedy(instance, random.Random(3))
    b = build_greedy(instance, random.Random(3))
    assert a == b


# Two days of three periods; E1 lasts five periods and no SplitEventsConstraint
# covers it, so in one piece it fits no day (issue #90, ZA-LW-09 / ZA-WD-09).
LONGER_THAN_A_DAY_ARCHIVE = """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups>
          <Day Id="D1"><Name>D1</Name></Day>
          <Day Id="D2"><Name>D2</Name></Day>
        </TimeGroups>
        <Time Id="A1"><Name>A1</Name><Day Reference="D1"/></Time>
        <Time Id="A2"><Name>A2</Name><Day Reference="D1"/></Time>
        <Time Id="A3"><Name>A3</Name><Day Reference="D1"/></Time>
        <Time Id="B1"><Name>B1</Name><Day Reference="D2"/></Time>
        <Time Id="B2"><Name>B2</Name><Day Reference="D2"/></Time>
        <Time Id="B3"><Name>B3</Name><Day Reference="D2"/></Time>
      </Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1"><Name>E1</Name><Duration>5</Duration><Resources></Resources></Event>
      </Events>
      <Constraints></Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def test_build_initial_splits_an_event_longer_than_any_day_into_placeable_pieces() -> (
    None
):
    from src.evaluator_ref import valid_start_time_ids

    instance = parse_archive(LONGER_THAN_A_DAY_ARCHIVE)[0]
    for seed in range(5):
        solution = build_initial(instance, random.Random(seed))
        pieces = [se for se in solution.events if se.event_ref == "E1"]
        assert sorted(se.duration or 0 for se in pieces) == [2, 3]
        for se in pieces:
            assert se.time_ref in valid_start_time_ids(instance, se.duration or 1)


# One day of six periods. E1 (duration 4) is covered by a SpreadEventsConstraint;
# E2 (duration 2) by a SplitEventsConstraint only when `with_split` is set.
def _spread_archive(with_split: bool) -> str:
    times_xml = "".join(
        f'<Time Id="T{i}"><Name>T{i}</Name><Day Reference="D1"/></Time>'
        for i in range(1, 7)
    )
    split_xml = (
        """<SplitEventsConstraint Id="SE1">
          <Name>Split</Name><Required>true</Required><Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo><Events><Event Reference="E2"/></Events></AppliesTo>
          <MinimumDuration>1</MinimumDuration><MaximumDuration>2</MaximumDuration>
          <MinimumAmount>1</MinimumAmount><MaximumAmount>2</MaximumAmount>
        </SplitEventsConstraint>"""
        if with_split
        else ""
    )
    return f"""<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Test</Name></MetaData>
      <Times>
        <TimeGroups><Day Id="D1"><Name>D1</Name></Day></TimeGroups>
        {times_xml}
      </Times>
      <Resources><ResourceTypes></ResourceTypes><ResourceGroups></ResourceGroups></Resources>
      <Events>
        <EventGroups><EventGroup Id="gr_S"><Name>S</Name></EventGroup></EventGroups>
        <Event Id="E1"><Name>E1</Name><Duration>4</Duration><Resources></Resources>
          <EventGroups><EventGroup Reference="gr_S"/></EventGroups></Event>
        <Event Id="E2"><Name>E2</Name><Duration>2</Duration><Resources></Resources></Event>
      </Events>
      <Constraints>
        {split_xml}
        <SpreadEventsConstraint Id="SP1">
          <Name>Spread</Name><Required>true</Required><Weight>1</Weight>
          <CostFunction>Linear</CostFunction>
          <AppliesTo><EventGroups><EventGroup Reference="gr_S"/></EventGroups></AppliesTo>
          <TimeGroups>
            <TimeGroup Reference="D1"><Minimum>0</Minimum><Maximum>4</Maximum></TimeGroup>
          </TimeGroups>
        </SpreadEventsConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def _piece_durations(solution: Solution, event_ref: str) -> list[int]:
    return sorted(
        se.duration or 0 for se in solution.events if se.event_ref == event_ref
    )


def test_spread_without_split_constraints_gives_single_periods() -> None:
    # No SplitEventsConstraint in the instance: XHSTT allows any split, and the
    # SpreadEvents per-day limit only makes sense for split events (ZA-WD-09).
    instance = parse_archive(_spread_archive(with_split=False))[0]
    solution = build_initial(instance, random.Random(0))
    assert _piece_durations(solution, "E1") == [1, 1, 1, 1]
    assert _piece_durations(solution, "E2") == [2]  # no SpreadEvents: stays whole


def test_spread_events_stay_whole_when_instance_has_split_constraints() -> None:
    # The instance chooses which events to split (GR-P3-10): E1 stays in one piece.
    instance = parse_archive(_spread_archive(with_split=True))[0]
    solution = build_initial(instance, random.Random(0))
    assert _piece_durations(solution, "E1") == [4]
    assert _piece_durations(solution, "E2") == [2]


def test_za_wd_09_classes_fit_their_week_after_splitting() -> None:
    # In whole pieces no ZA-WD-09 class fits its 6 days x 7 periods (at least
    # 42 clashes whatever the times); in single periods every piece fits a day.
    import pytest

    archive = Path(__file__).parent.parent / "data" / "xhstt2014" / "XHSTT-2014.xml"
    if (
        not archive.exists()
        or archive.read_text(encoding="utf-8")[:200].find("git-lfs") >= 0
    ):
        pytest.skip("brak archiwum XHSTT-2014")
    instance = next(
        i
        for i in parse_archive(archive.read_text(encoding="utf-8"))
        if i.id == "ZA-WD-09"
    )
    solution = build_initial(instance, random.Random(0))
    by_event: dict[str, int] = {}
    for se in solution.events:
        assert se.duration == 1
        by_event[se.event_ref] = by_event.get(se.event_ref, 0) + 1
    assert by_event == {e.id: e.duration for e in instance.events}
