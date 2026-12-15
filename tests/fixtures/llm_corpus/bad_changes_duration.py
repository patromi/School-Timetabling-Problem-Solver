# expect: fail step 3 (merges two lessons into a longer one)
def apply(solution, instance, rng):
    idx = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    i = rng.choice(idx)
    se = solution.events[i]
    events = list(solution.events)
    events[i] = dataclasses.replace(se, duration=se.duration + 1)
    return dataclasses.replace(solution, events=events)
