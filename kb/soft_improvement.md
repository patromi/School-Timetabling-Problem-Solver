# Soft objective improvement strategy (feasible, low stagnation)

## Context
The solution is already feasible (no hard constraint violations).  The goal is
to reduce the soft (objective) cost — e.g. spread events more evenly across the
week, minimise idle time for teachers, cluster events for student groups.

## Suggested algorithmic approaches

1. **Idle-time minimisation**
   - For each teacher resource, identify their daily schedule.
   - If there are gaps (idle periods between events), try moving an event from
     a gap edge to a slot adjacent to another existing event.

2. **Event spreading**
   - For event groups that should be spread across days
     (SpreadEventsConstraint), pick one group.
   - Find days with too many events from that group.
   - Move one event to a day that has fewer.

3. **Workload balancing**
   - Count how many events each teacher has per day.
   - Move an event from an overloaded teacher/day to a lighter one.

4. **Clash-free swap (the main tool on tight instances)**
   - When classes or teachers are busy in every slot, no single move is
     clash-free; exchange the start times of two lessons instead.
   - Pick a resource with a soft violation (e.g. a teacher with an idle gap)
     and one of its lessons i; try lessons j of the same class at other times
     and keep the first pair with `swap_is_clash_free(instance, solution, i, j)`
     that your own score says improves the violation.
   - Return `swap_times(solution, i, j)`; raise ValueError if no pair fits.

```python
idx = [k for k, ev in enumerate(solution.events) if ev.time_ref is not None]
i = rng.choice(idx)
res_i = set(event_resource_ids(instance, solution.events[i]))
partners = [j for j in idx if j != i
            and res_i & set(event_resource_ids(instance, solution.events[j]))]
rng.shuffle(partners)
swap = next((j for j in partners[:40]
             if swap_is_clash_free(instance, solution, i, j)), None)
# return swap_times(solution, i, swap); raise ValueError when swap is None
```

5. **Clash-free relocation**
   - Pick a random event with a time_ref.
   - Among its valid start times, keep those where none of its resources
     (`event_resource_ids`) is busy in any of the slots it would occupy.
   - Move it to one of them chosen by a simple local score you compute
     yourself (e.g. fewer idle gaps for its teachers).

## Notes
No cost function is available inside `apply`: the solver evaluates the
candidate and its simulated-annealing acceptance decides whether to keep it.
Estimate the effect with your own counts, and keep a hard-feasible solution
feasible: test every change with `move_is_clash_free` /
`swap_is_clash_free` before making it.
