# expect: fail step 3 (modifies input: shallow copy of the list)
def apply(solution, instance, rng):
    new_events = solution.events[:]
    idx = [i for i, se in enumerate(new_events) if se.time_ref is not None]
    i = rng.choice(idx)
    new_events[i].time_ref = rng.choice(valid_start_time_ids(instance, new_events[i].duration))
    return dataclasses.replace(solution, events=new_events)
