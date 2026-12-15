# expect: pass
import random
from typing import List


def apply(solution, instance, rng: random.Random):
    timed = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    by_duration = collections.defaultdict(list)
    for i in timed:
        by_duration[solution.events[i].duration].append(i)
    groups: List[list] = [g for g in by_duration.values() if len(g) >= 2]
    if not groups:
        raise ValueError("nothing to swap")
    a, b = rng.sample(rng.choice(groups), 2)
    ea, eb = solution.events[a], solution.events[b]
    if ea.time_ref == eb.time_ref:
        raise ValueError("same time")
    events = list(solution.events)
    events[a] = dataclasses.replace(ea, time_ref=eb.time_ref)
    events[b] = dataclasses.replace(eb, time_ref=ea.time_ref)
    return dataclasses.replace(solution, events=events)
