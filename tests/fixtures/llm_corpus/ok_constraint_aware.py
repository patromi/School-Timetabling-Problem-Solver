# expect: pass
import math


def apply(solution, instance, rng):
    hard_types = {c.type for c in instance.constraints if c.required}
    weights = [getattr(c, "weight", 1) for c in instance.constraints]
    scale = max(1, int(math.log(sum(weights) + 1)))
    timed = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    if not timed:
        raise ValueError("no events")
    events = list(solution.events)
    for _ in range(min(scale, 3) if "AvoidClashesConstraint" in hard_types else 1):
        i = rng.choice(timed)
        se = events[i]
        options = valid_start_time_ids(instance, se.duration)
        if len(options) < 2:
            continue
        events[i] = dataclasses.replace(se, time_ref=rng.choice(options))
    return dataclasses.replace(solution, events=events)
