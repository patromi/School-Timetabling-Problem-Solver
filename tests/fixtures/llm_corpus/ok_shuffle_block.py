# expect: pass
import itertools


def apply(solution, instance, rng):
    timed = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    if len(timed) < 3:
        raise ValueError("too few events")
    duration = solution.events[rng.choice(timed)].duration
    same = [i for i in timed if solution.events[i].duration == duration]
    chosen = rng.sample(same, min(4, len(same)))
    times = [solution.events[i].time_ref for i in chosen]
    rng.shuffle(times)
    events = list(solution.events)
    for i, t in zip(chosen, times):
        events[i] = dataclasses.replace(events[i], time_ref=t)
    return Solution(instance_ref=solution.instance_ref, events=events)
