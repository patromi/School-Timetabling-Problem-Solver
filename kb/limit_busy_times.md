# Repair strategy: LimitBusyTimesConstraint

## What this constraint means
A resource (teacher, student group) must be busy for a number of time slots
within each specified TimeGroup (e.g. each day) that falls within [Minimum,
Maximum].  Violation: too many or too few events on a given day.

The deviation is the SUM across all target TimeGroups of the per-group
shortfall/excess, and the cost function is applied once to that total.

## Why it is hard to fix with generic moves
`move_random` redistributes events randomly — it may fix one day while
breaking another.  A targeted move that explicitly counts busy slots per
TimeGroup and moves events away from over-loaded (or toward under-loaded)
groups is far more effective.

## Suggested algorithmic approaches

1. **Over-loaded day relief**
   - For each resource in the constraint's AppliesTo, count busy time slots
     per TimeGroup.
   - Find a TimeGroup where the count exceeds Maximum.
   - Pick one event assigned to that group at random.
   - Move it to a slot in a TimeGroup that is below Maximum (or below Minimum
     if the resource is under-loaded there).

2. **Under-loaded day fill**
   - Find a TimeGroup where the resource's busy count is below Minimum.
   - Among all events assigned to that resource, find one that is NOT in
     that TimeGroup.
   - Move it to a slot inside the under-loaded TimeGroup.

3. **Swap across days**
   - Find two events assigned to the same resource: one in an over-loaded
     TimeGroup, one in an under-loaded one.
   - Swap their time slots if both new slots are valid.

## Useful data available in `instance` and `solution`
```python
# The constraint's time groups and limits (params values are strings)
groups = [tg["reference"] for tg in constraint.params["TimeGroups"]]
lo = int(constraint.params.get("Minimum", 0))
hi = int(constraint.params.get("Maximum", 10**9))
slot_groups = [set(t.group_refs) for t in instance.times]  # slot index -> group ids

# Busy slots of a resource per time group (all resources of each event)
from collections import Counter
busy = Counter()
for se in solution.events:
    if target_resource_id in event_resource_ids(instance, se):
        for slot in time_slots(instance, se):
            for g in slot_groups[slot] & set(groups):
                busy[g] += 1

# Valid start times for an event of given duration (already available)
starts = valid_start_time_ids(instance, se.duration)
```

## Keep the plan feasible (tight instances)
If a resource is listed as busy in every slot ("Instance structure"), moving
one of its lessons always creates a clash, and the solver rejects any change
that breaks a feasible plan. Make the change as a swap: pick the lesson i you
want elsewhere and a lesson j of the same class in the target slot, check
`swap_is_clash_free(instance, solution, i, j)` and return
`swap_times(solution, i, j)`. For a single move, check
`move_is_clash_free(instance, solution, i, time_ref)` first.
