# Repair strategy: PreferTimesConstraint

## What this constraint means
Events of the constraint's event groups should start at one of the preferred
times (params "Times" and "TimeGroups"); the optional "Duration" limits it to
events of that duration.  Each event starting elsewhere adds to the cost.

## Suggested algorithmic approaches

1. **Move to a preferred start**
   - Find events of the constraint that start outside the preferred times.
   - Move one of them to a preferred valid start time where none of its
     resources (`event_resource_ids`) is busy.

2. **Swap into a preferred slot**
   - If every preferred start is busy for the event's resources, swap its
     start time with an event of the same duration that is not bound by the
     constraint and sits in a preferred slot.

## Useful data
```python
for c in instance.constraints:
    if c.type != "PreferTimesConstraint":
        continue
    events = set(constraint_event_refs(instance, c))   # groups and Courses resolved
    preferred = {t["reference"] for t in c.params.get("Times", [])}
    for tg in c.params.get("TimeGroups", []):
        preferred |= {t.id for t in instance.times if tg["reference"] in t.group_refs}
    duration = int(c.params["Duration"]) if "Duration" in c.params else None
# events with time_ref None have a fixed time: leave them
```

## Keep the plan feasible (tight instances)
If a resource is listed as busy in every slot ("Instance structure"), moving
one of its lessons always creates a clash, and the solver rejects any change
that breaks a feasible plan. Make the change as a swap: pick the lesson i you
want elsewhere and a lesson j of the same class in the target slot, check
`swap_is_clash_free(instance, solution, i, j)` and return
`swap_times(solution, i, j)`. For a single move, check
`move_is_clash_free(instance, solution, i, time_ref)` first.
