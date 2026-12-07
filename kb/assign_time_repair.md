# Repair strategy: AssignTimeConstraint

## What this constraint means
An event has no start time.  In this solver every movable event always has a
start time: the initial solution assigns one and heuristics only change it.
A SolutionEvent with `time_ref is None` is NOT unassigned — its time is fixed
by the instance, and it must stay None (setting a time there is rejected).

So this constraint is not repaired by a heuristic.  When it is the dominant
violation, the remaining hard cost comes from clashes between events: build a
heuristic that moves a clashing event (an event sharing a resource and a time
slot with another one) to a start time where its resources are free.

## Useful data
```python
# all resources of an event (preassigned ones are not in se.resources)
resources = event_resource_ids(instance, se)
# slot indices the event occupies, also for a time fixed by the instance
slots = time_slots(instance, se)
movable = [se for se in solution.events if se.time_ref is not None]
```
