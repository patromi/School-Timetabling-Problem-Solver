# Diversification strategy (high stagnation, feasible solution)

## Context
The solver has been feasible for many iterations without improving the best
known solution.  It is likely stuck in a local optimum.  Standard single-event
moves are insufficient — a larger perturbation that breaks the current structure
is needed.

## Suggested algorithmic approaches

1. **Ruin-and-recreate (medium scale)**
   - Randomly select 5–15% of all events.
   - Reassign each to a completely random valid time slot (ignoring cost).
   - Recreate them one by one in a random order, each to a slot where none of
     its resources (`event_resource_ids`) is busy, if there is one.

2. **Day-based shuffle**
   - Pick a random day: `days = [g.id for g in instance.time_groups if g.kind == "Day"]`;
     a slot belongs to day d when `d in instance.times[slot].group_refs`.
   - Collect all events assigned to that day.
   - Randomly shuffle their time slots among themselves (swap within the day).

3. **Kempe-chain perturbation**
   - Pick two random time slots T1 and T2.
   - Find all events at T1 that share a resource with any event at T2.
   - Swap T1↔T2 for that connected component.

4. **Resource-group scatter**
   - Pick a resource group (`instance.resource_groups`; its members are the
     resources whose `group_refs` contain its id).
   - For constraint targets use `constraint_event_refs(instance, c)` and
     `constraint_resource_ids(instance, c)` (event groups are mostly Courses,
     not listed in `Event.group_refs`).
   - For each resource in the group, move all its events to new random slots.

## Notes
After a large perturbation the solver may temporarily worsen — this is
intentional.  The solver's simulated-annealing acceptance decides whether the
worse candidate is kept; the heuristic only proposes it.

Keep it bounded: move a few percent of the events, not all of them, and
only events with a time_ref (None = time fixed by the instance).
