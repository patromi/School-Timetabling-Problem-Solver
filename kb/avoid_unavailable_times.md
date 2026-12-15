# Repair strategy: AvoidUnavailableTimesConstraint

## What this constraint means
Some resources (usually teachers) are unavailable at certain times.  Every
time slot in which such a resource attends an event at an unavailable time
adds to the cost.

## Why it is hard to fix with generic moves
`move_random` does not know which times are forbidden for which resource, so
it moves events into unavailable slots as often as out of them.

## Suggested algorithmic approaches

1. **Move out of unavailable slots**
   - Collect, per constraint of this type, its resources and forbidden slots.
   - Find events of those resources that occupy a forbidden slot.
   - Move one of them to a valid start time whose slots are all allowed for
     every resource of the event and where none of its resources is busy.

2. **Swap with an allowed event**
   - Find an event E1 in a forbidden slot and an event E2 of the same
     duration at an allowed time that shares no resource with E1's problem.
   - Swap their start times if neither ends up in a forbidden slot.

## Useful data
```python
from collections import defaultdict
forbidden = defaultdict(set)          # resource id -> forbidden slot indices
for c in instance.constraints:
    if c.type != "AvoidUnavailableTimesConstraint":
        continue
    resources = constraint_resource_ids(instance, c)   # groups resolved
    slots = {time_index(instance, t["reference"]) for t in c.params.get("Times", [])}
    for tg in c.params.get("TimeGroups", []):
        slots |= {i for i, t in enumerate(instance.times) if tg["reference"] in t.group_refs}
    for r in resources:
        forbidden[r] |= slots

def bad(se):                          # occupies a forbidden slot of its resources?
    occupied = set(time_slots(instance, se))
    return any(forbidden[r] & occupied for r in event_resource_ids(instance, se))
```
Compute such tables once per call; keep the heuristic fast.
