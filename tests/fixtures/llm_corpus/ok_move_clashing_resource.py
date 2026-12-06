# expect: pass
from collections import defaultdict


def apply(solution, instance, rng):
    pos = {t.id: k for k, t in enumerate(instance.times)}
    fixed = {}
    for ev in instance.events:
        fixed[ev.id] = [er.resource_ref for er in ev.resources if er.resource_ref]
    busy = defaultdict(lambda: defaultdict(list))
    for i, se in enumerate(solution.events):
        if se.time_ref is None:
            continue
        res = fixed.get(se.event_ref, []) + [r.resource_ref for r in se.resources]
        for k in range(pos[se.time_ref], pos[se.time_ref] + se.duration):
            for r in res:
                busy[r][k].append(i)
    clashing = sorted({i for slots in busy.values() for ids in slots.values()
                       if len(ids) > 1 for i in ids})
    if not clashing:
        raise ValueError("no clashes")
    i = rng.choice(clashing)
    se = solution.events[i]
    res = fixed.get(se.event_ref, []) + [r.resource_ref for r in se.resources]

    def load(t):
        start = pos[t]
        return sum(len(busy[r][k]) for r in res for k in range(start, start + se.duration))

    options = [t for t in valid_start_time_ids(instance, se.duration) if t != se.time_ref]
    if not options:
        raise ValueError("no options")
    best = min(load(t) for t in options)
    new_time = rng.choice([t for t in options if load(t) == best])
    events = list(solution.events)
    events[i] = dataclasses.replace(se, time_ref=new_time)
    return dataclasses.replace(solution, events=events)
