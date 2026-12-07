# Repair strategy: OrderEventsConstraint

## What this constraint means
For each event pair (A, B), the gap between the end of A's last sub-event and
the start of B's first sub-event must fall within [MinSeparation, MaxSeparation].
Gap = (position of B's earliest start) - (position of A's latest end) - 1.

Violation: gap < MinSeparation (B starts too soon after A) or
           gap > MaxSeparation (B starts too late after A).

## Why it is hard to fix with generic moves
`move_random` ignores the ordering relationship between event pairs entirely.
The repair must know which event in the pair to move and in which direction.

## Suggested algorithmic approaches

1. **Close the gap (gap too large)**
   - If gap > MaxSeparation: move event B earlier (toward A) until the gap
     is within [MinSeparation, MaxSeparation].
   - Try start times for B in decreasing order (earlier slots first) and
     pick the first valid one that satisfies the constraint.

2. **Widen the gap (gap too small)**
   - If gap < MinSeparation: move event B later (away from A) until the gap
     is within range.
   - Alternatively, move event A earlier so there is more room before B.

3. **Binary search over valid slots**
   - Enumerate `valid_start_time_ids` for B.
   - Filter to those whose position relative to A's end gives a gap in
     [MinSeparation, MaxSeparation].
   - Among the filtered candidates prefer one where none of B's resources
     (`event_resource_ids`) is busy, so the move does not create a clash.

## Useful data available in `instance` and `solution`
```python
# Slot indices an event occupies (also for a time fixed by the instance)
end_pos_a = time_slots(instance, se_a)[-1]
start_b = time_slots(instance, se_b)[0]
gap = start_b - end_pos_a - 1

# Index of a candidate start time; valid start times (already available)
starts = valid_start_time_ids(instance, se_b.duration)
positions = {t: time_index(instance, t) for t in starts}
```
