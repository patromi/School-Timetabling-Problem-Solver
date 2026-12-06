# expect: pass
from src.model import Solution, SolutionEvent
import functools


def _neighbours(instance, time_ref, duration):
    ids = valid_start_time_ids(instance, duration)
    k = ids.index(time_ref) if time_ref in ids else 0
    return [ids[j] for j in (k - 1, k + 1) if 0 <= j < len(ids)]


def apply(solution: Solution, instance, rng) -> Solution:
    timed = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    rng.shuffle(timed)
    for i in timed[:10]:
        se: SolutionEvent = solution.events[i]
        near = _neighbours(instance, se.time_ref, se.duration)
        if near:
            events = list(solution.events)
            events[i] = dataclasses.replace(se, time_ref=rng.choice(near))
            return dataclasses.replace(solution, events=events)
    raise ValueError("no neighbour move")


if __name__ == "__main__":
    print("test")
