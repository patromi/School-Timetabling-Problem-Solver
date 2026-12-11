# Repair strategy: ClusterBusyTimesConstraint

## What this constraint means
A resource must be active (have at least one event) in a number of distinct
TimeGroups (typically days) that falls within [Minimum, Maximum].  "Active"
means the resource attends at least one event whose full duration span touches
any time slot in that group — not just the start time.

Violation: the resource is active in too many or too few days.

## Why it is hard to fix with generic moves
`move_random` does not reason about which days a resource is active on.
Moving a single event randomly may leave the resource still active on the
same days if it has other events there.  A targeted move must check whether
relocating an event actually changes the set of active days.

## Suggested algorithmic approaches

1. **Eliminate an extra active day**
   - Count how many distinct TimeGroups the resource is active in.
   - If count > Maximum: find a TimeGroup where the resource has exactly one
     event (removing it would make the resource inactive there).
   - Move that event to a slot inside a TimeGroup the resource is already
     active in (so the active-day count drops by one).

2. **Activate a missing day**
   - If count < Minimum: find a TimeGroup the resource is currently inactive
     in.
   - Pick any event of that resource and move it to a slot in that TimeGroup.

3. **Consolidation swap**
   - If count > Maximum: pick two events of the resource on two different
     "extra" days.
   - Try swapping them so both end up on days the resource was already
     active on.

## Useful data available in `instance` and `solution`
```python
# The constraint's time groups and limits (params values are strings)
groups = [tg["reference"] for tg in constraint.params["TimeGroups"]]
maximum = int(constraint.params.get("Maximum", 10**9))
slot_groups = [set(t.group_refs) for t in instance.times]  # slot index -> group ids

# Which of these groups is a resource active in? (all slots of each event,
# all resources of each event, also events with a time fixed by the instance)
active = set()
for se in solution.events:
    if target_resource_id in event_resource_ids(instance, se):
        for slot in time_slots(instance, se):
            active |= slot_groups[slot] & set(groups)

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
