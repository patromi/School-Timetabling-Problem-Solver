# expect: usually passes validation; rare runtime IndexError -> guard in the loop
def apply(solution, instance, rng):
    idx = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    i = rng.choice(idx)
    se = solution.events[i]
    options = list(valid_start_time_ids(instance, se.duration))
    if rng.random() < 0.01:
        new_time = options[len(options)]  # off-by-one on a rare path
    else:
        new_time = rng.choice(options)
    events = list(solution.events)
    events[i] = dataclasses.replace(se, time_ref=new_time)
    return dataclasses.replace(solution, events=events)
