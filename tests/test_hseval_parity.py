"""Regression tests for evaluator rules found by comparing with HSEval 2.14.

Each case below reproduces, on a tiny archive, a disagreement the per-
constraint comparison against HSEval's report found on the XHSTT-2014
archive (issue #90). Every expectation is checked in both engines: the
reference evaluator (`evaluate_constraint_costs`) and the incremental one
(`IncrementalEvaluator.constraint_costs`), since they implement each rule
separately.

The expected numbers are HSEval's own: run on ARCHIVE with the CLASHING
solution, `hseval -c op:report` reports CLASH 2, UNAVAIL 1, PREFER 3 and
WORKLOAD 2 (HSEval 2.14, 29.11.2026). That is also why ARCHIVE has full
MetaData and constraints in schema order -- HSEval rejects it otherwise.
"""

from src.evaluator_ref import evaluate_constraint_costs
from src.incremental import IncrementalEvaluator
from src.model import Instance, Solution, SolutionEvent
from src.parser import parse_archive

# Times: two days of two periods. Teacher T1 is in groups Staff and Seniors.
ARCHIVE = """<HighSchoolTimetableArchive>
  <Instances>
    <Instance Id="I1">
      <MetaData><Name>Parity</Name><Contributor>tests</Contributor><Date>2026</Date>
        <Country>none</Country><Description>HSEval parity cases</Description></MetaData>
      <Times>
        <TimeGroups>
          <Day Id="Mon"><Name>Mon</Name></Day>
          <Day Id="Tue"><Name>Tue</Name></Day>
        </TimeGroups>
        <Time Id="Mon1"><Name>Mon1</Name><Day Reference="Mon"/></Time>
        <Time Id="Mon2"><Name>Mon2</Name><Day Reference="Mon"/></Time>
        <Time Id="Tue1"><Name>Tue1</Name><Day Reference="Tue"/></Time>
        <Time Id="Tue2"><Name>Tue2</Name><Day Reference="Tue"/></Time>
      </Times>
      <Resources>
        <ResourceTypes>
          <ResourceType Id="Teacher"><Name>Teacher</Name></ResourceType>
          <ResourceType Id="Room"><Name>Room</Name></ResourceType>
        </ResourceTypes>
        <ResourceGroups>
          <ResourceGroup Id="Staff"><Name>Staff</Name><ResourceType Reference="Teacher"/></ResourceGroup>
          <ResourceGroup Id="Seniors"><Name>Seniors</Name><ResourceType Reference="Teacher"/></ResourceGroup>
        </ResourceGroups>
        <Resource Id="T1"><Name>T1</Name><ResourceType Reference="Teacher"/>
          <ResourceGroups><ResourceGroup Reference="Staff"/><ResourceGroup Reference="Seniors"/></ResourceGroups></Resource>
        <Resource Id="R1"><Name>R1</Name><ResourceType Reference="Room"/><ResourceGroups></ResourceGroups></Resource>
      </Resources>
      <Events>
        <EventGroups></EventGroups>
        <Event Id="E1"><Name>E1</Name><Duration>1</Duration>
          <Resources>
            <Resource Reference="T1"><Workload>3</Workload></Resource>
            <Resource Reference="R1"></Resource>
          </Resources></Event>
        <Event Id="E2"><Name>E2</Name><Duration>2</Duration>
          <Resources><Resource Reference="T1"><Workload>1</Workload></Resource></Resources></Event>
      </Events>
      <Constraints>
        <PreferTimesConstraint Id="PREFER">
          <Name>p</Name><Required>false</Required><Weight>1</Weight><CostFunction>Linear</CostFunction>
          <AppliesTo><Events><Event Reference="E1"/><Event Reference="E1"/><Event Reference="E1"/></Events></AppliesTo>
          <Times><Time Reference="Mon2"/></Times>
        </PreferTimesConstraint>
        <AvoidClashesConstraint Id="CLASH">
          <Name>c</Name><Required>true</Required><Weight>1</Weight><CostFunction>Linear</CostFunction>
          <AppliesTo><ResourceGroups>
            <ResourceGroup Reference="Staff"/><ResourceGroup Reference="Seniors"/>
          </ResourceGroups></AppliesTo>
        </AvoidClashesConstraint>
        <AvoidUnavailableTimesConstraint Id="UNAVAIL">
          <Name>u</Name><Required>true</Required><Weight>1</Weight><CostFunction>Linear</CostFunction>
          <AppliesTo><Resources><Resource Reference="T1"/></Resources></AppliesTo>
          <TimeGroups><TimeGroup Reference="Tue"/></TimeGroups>
        </AvoidUnavailableTimesConstraint>
        <LimitWorkloadConstraint Id="WORKLOAD">
          <Name>w</Name><Required>false</Required><Weight>1</Weight><CostFunction>Linear</CostFunction>
          <AppliesTo><Resources><Resource Reference="R1"/><Resource Reference="T1"/></Resources></AppliesTo>
          <Minimum>0</Minimum><Maximum>2</Maximum>
        </LimitWorkloadConstraint>
      </Constraints>
    </Instance>
  </Instances>
</HighSchoolTimetableArchive>"""


def _costs(solution_events: list[SolutionEvent]) -> dict[str, int]:
    instance: Instance = parse_archive(ARCHIVE)[0]
    solution = Solution(instance_ref="I1", events=solution_events)
    reference = evaluate_constraint_costs(instance, solution)
    incremental = IncrementalEvaluator(instance, solution).constraint_costs()
    assert incremental == reference
    return {c.id: cost for c, cost in zip(instance.constraints, reference, strict=True)}


# E1 at Mon1; E2 (two periods, split into two halves) at Mon1 and Tue1.
CLASHING = [
    SolutionEvent(event_ref="E1", time_ref="Mon1", duration=1),
    SolutionEvent(event_ref="E2", time_ref="Mon1", duration=1),
    SolutionEvent(event_ref="E2", time_ref="Tue1", duration=1),
]


def test_unavailable_times_given_as_a_time_group_are_charged() -> None:
    # T1 is busy at Tue1, a member of the unavailable Day "Tue".
    assert _costs(CLASHING)["UNAVAIL"] == 1


def test_resource_selected_through_two_groups_is_charged_twice() -> None:
    # One clash of T1 at Mon1; T1 is selected via Staff and via Seniors, so
    # HSEval reports it as two points (GR-PA-08: B1_B in AllSchoolClasses
    # and B1).
    assert _costs(CLASHING)["CLASH"] == 2


def test_event_listed_three_times_is_charged_three_times() -> None:
    # E1 at Mon1 instead of the preferred Mon2: deviation 1 per point, and
    # E1 is listed three times (DK-HG-12 PreferResource4 lists E81 x4).
    assert _costs(CLASHING)["PREFER"] == 3


def test_limit_workload_sums_fractions_and_matches_resource_not_role() -> None:
    # T1: E1 Workload 3, plus E2 Workload 1 split in halves 0.5 + 0.5 -> 4.0,
    # over Maximum 2 by 2. (Rounding each half up would give 5, over by 3.)
    # R1 shares E1's empty role with T1 but has no Workload of its own, so
    # its workload is E1's Duration 1 -- not T1's 3 -- within the maximum.
    assert _costs(CLASHING)["WORKLOAD"] == 2


def test_no_violation_baseline() -> None:
    # E1 at Mon2 (preferred), E2 in one piece at Mon1-Mon2 is impossible
    # without a clash, so put E2 nowhere near Tue and away from E1: Mon1
    # only for half, the other half unassigned.
    costs = _costs(
        [
            SolutionEvent(event_ref="E1", time_ref="Mon2", duration=1),
            SolutionEvent(event_ref="E2", time_ref="Mon1", duration=1),
            SolutionEvent(event_ref="E2", time_ref=None, duration=1),
        ]
    )
    assert costs["UNAVAIL"] == 0
    assert costs["CLASH"] == 0
    assert costs["PREFER"] == 0


def test_limit_workload_ignores_sub_events_without_a_time() -> None:
    # E1 (Workload 3) has no time, so only E2's two timed halves count for
    # T1: 1.0, within Maximum 2. Counting E1 as well would give 4.0, over by
    # 2 -- AU-BG-98 / AU-TE-99 plans with untimed lessons disagreed that way.
    costs = _costs(
        [
            SolutionEvent(event_ref="E1", time_ref=None, duration=1),
            SolutionEvent(event_ref="E2", time_ref="Mon1", duration=1),
            SolutionEvent(event_ref="E2", time_ref="Tue1", duration=1),
        ]
    )
    assert costs["WORKLOAD"] == 0
