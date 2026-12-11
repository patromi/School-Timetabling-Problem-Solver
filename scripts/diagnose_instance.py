#!/usr/bin/env python
"""Diagnostyka instancji: kalibracja T0 SA-lex + ocena potrzeby repair_clash.

Konfiguracja bazowa: UCB-discounted + LexicographicSAAcceptance (sa-lex).
Eksperyment porównuje 4 warianty tej konfiguracji:
  baseline   — domyślne p0_hard=0.25, bez repair_clash
  repair     — domyślne p0_hard=0.25, z repair_clash
  hot        — p0_hard z próbkowania Kirkpatricka, bez repair_clash
  hot+repair — p0_hard z próbkowania Kirkpatricka, z repair_clash

Użycie:
    uv run python scripts/diagnose_instance.py BR-SM-00
    uv run python scripts/diagnose_instance.py BR-SM-00 --seeds 20 --iterations 50000
    uv run python scripts/diagnose_instance.py --list
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.acceptance import LexicographicSAAcceptance
from src.construct import build_greedy
from src.evaluator_ref import total_cost
from src.heuristics import MANUAL_HEURISTICS
from src.lahc import run_lahc
from src.parser import parse_archive
from src.selectors import DiscountedUCBSelector

ARCHIVE = Path("data/xhstt2014/XHSTT-2014.xml")
OUT_DIR = Path("data/results/diagnose")
_HARD_MULT = 1_000_000


def _split(flat: int) -> tuple[int, int]:
    return flat // _HARD_MULT, flat % _HARD_MULT


# ── CLI ───────────────────────────────────────────────────────────────────────

parser = argparse.ArgumentParser(
    description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
)
parser.add_argument("instance_id", nargs="?", default=None)
parser.add_argument("--list", action="store_true")
parser.add_argument("--seeds", type=int, default=10)
parser.add_argument("--iterations", type=int, default=30_000)
parser.add_argument("--sample-moves", type=int, default=500,
                    help="Ruchów do próbkowania Δ+ (domyślnie 500)")
parser.add_argument("--archive", type=Path, default=ARCHIVE)
args = parser.parse_args()

instances = parse_archive(args.archive.read_bytes())

if args.list:
    for inst in instances:
        print(inst.id)
    sys.exit(0)

if args.instance_id is None:
    parser.error("Podaj instance_id lub --list")

inst = next((i for i in instances if i.id == args.instance_id), None)
if inst is None:
    print(f"Nieznana instancja: {args.instance_id!r}", file=sys.stderr)
    print("Dostępne:", " ".join(i.id for i in instances), file=sys.stderr)
    sys.exit(1)

OUT_DIR.mkdir(parents=True, exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# 1. ANALIZA STRUKTURALNA
# ══════════════════════════════════════════════════════════════════════════════

def _blocked_times(inst_obj: object) -> dict[str, set[str]]:  # type: ignore[type-arg]
    result: dict[str, set[str]] = defaultdict(set)
    for c in inst_obj.constraints:  # type: ignore[union-attr]
        if c.type != "AvoidUnavailableTimesConstraint":
            continue
        blocked: set[str] = set()
        for t_ref in c.params.get("Times", []):
            blocked.add(t_ref["reference"])
        for tg_ref in c.params.get("TimeGroups", []):
            tg_id = tg_ref["reference"]
            blocked |= {t.id for t in inst_obj.times if tg_id in t.group_refs}  # type: ignore[union-attr]
        for r_id in c.applies_to.resources:
            result[r_id] |= blocked
        for rg_id in c.applies_to.resource_groups:
            for r in inst_obj.resources:  # type: ignore[union-attr]
                if hasattr(r, "group_refs") and rg_id in r.group_refs:
                    result[r.id] |= blocked
    return result


n_slots = len(inst.times)
load: dict[str, int] = defaultdict(int)
for ev in inst.events:
    for er in ev.resources:
        load[er.resource_ref] += ev.duration

blocked = _blocked_times(inst)
avail: dict[str, int] = {
    r.id: n_slots - len(blocked.get(r.id, set())) for r in inst.resources
}

classes  = [r for r in inst.resources if r.resource_type_ref == "Class"]
teachers = [r for r in inst.resources if r.resource_type_ref == "Teacher"]

zero_slack_classes  = [r for r in classes  if load[r.id] == avail[r.id] and load[r.id] > 0]
zero_slack_teachers = [r for r in teachers if load[r.id] == avail[r.id] and load[r.id] > 0]
class_util = np.mean([load[r.id] / avail[r.id] for r in classes  if avail[r.id] > 0])

print()
print("=" * 68)
print(f"  DIAGNOSTYKA: {inst.id}  (konfiguracja: UCB-disc + SA-lex)")
print("=" * 68)
print()
print("── 1. ANALIZA STRUKTURALNA ──────────────────────────────────────")
print(f"  Sloty: {n_slots}   Zdarzenia: {len(inst.events)}"
      f"   Łączna długość: {sum(e.duration for e in inst.events)}")
print(f"  Nauczyciele: {len(teachers)}   Klasy: {len(classes)}")
print()
print(f"  Średnie wykorzystanie klas:        {class_util*100:.1f}%")
print(f"  Klasy ze slack=0:   {len(zero_slack_classes)}/{len(classes)}", end="")
if zero_slack_classes:
    print("  →  " + "  ".join(r.id for r in zero_slack_classes))
else:
    print()
print(f"  Nauczyciele ze slack=0:  {len(zero_slack_teachers)}/{len(teachers)}", end="")
if zero_slack_teachers:
    print("  →  " + "  ".join(r.id for r in zero_slack_teachers))
else:
    print()

repair_clash_signal = (
    class_util >= 0.95
    or len(zero_slack_classes) >= len(classes) // 2
    or len(zero_slack_teachers) >= 2
)
print()
if repair_clash_signal:
    print("  ⚠  repair_clash ZALECANY  "
          f"(util={class_util*100:.0f}%, zero-slack classes={len(zero_slack_classes)}, "
          f"teachers={len(zero_slack_teachers)})")
else:
    print("  ✓  repair_clash opcjonalny")

# ══════════════════════════════════════════════════════════════════════════════
# 2. PRÓBKOWANIE Δ+ — estymacja p0_hard dla SA-lex
# ══════════════════════════════════════════════════════════════════════════════

print()
print("── 2. PRÓBKOWANIE Δ+ (kalibracja SA-lex) ───────────────────────")
print(f"  {args.sample_moves} losowych ruchów z rozwiązania startowego (seed=0)")

rng_s = random.Random(0)
sol0  = build_greedy(inst, rng_s)
c0_flat = total_cost(inst, sol0)
c0 = _split(c0_flat)
print(f"  Koszt startowy: inf={c0[0]}  obj={c0[1]}")

sample_heuristics = [h for h in MANUAL_HEURISTICS if h.id in ("move_random", "swap")]

delta_hard_plus: list[int] = []   # Δ infeasibility > 0
delta_soft_plus: list[int] = []   # Δ objective > 0 (gdy Δinf == 0)

for _ in range(args.sample_moves):
    h = rng_s.choice(sample_heuristics)
    cand = h.apply(sol0, inst, rng_s)
    cand_flat = total_cost(inst, cand)
    cand_inf, cand_obj = _split(cand_flat)
    d_hard = cand_inf - c0[0]
    d_soft = cand_obj - c0[1]
    if d_hard > 0:
        delta_hard_plus.append(d_hard)
    elif d_hard == 0 and d_soft > 0:
        delta_soft_plus.append(d_soft)

# Odsetek ruchów pogarszających infeasibility
pct_hard_worse = 100 * len(delta_hard_plus) / args.sample_moves
pct_soft_worse = 100 * len(delta_soft_plus) / args.sample_moves

print(f"  Ruchy pogarszające inf:  {len(delta_hard_plus)}/{args.sample_moves} ({pct_hard_worse:.0f}%)")
print(f"  Ruchy pogarszające obj (przy Δinf=0):  {len(delta_soft_plus)}/{args.sample_moves} ({pct_soft_worse:.0f}%)")

# SA-lex używa p0_hard aby skalibrować T0_hard przez:
#   T0_hard = -median(Δ+_hard) / ln(p0_hard)
# Chcemy T0_hard takie, żeby rzeczywiście akceptować z prawdopodobieństwem p0_hard.
# Możemy odwrócić: dla danego rozkładu Δ+_hard, jakie p0_hard daje sensowne T0_hard?
# Albo: jaki ułamek pogarszających ruchów chcemy akceptować?

p0_hard_recommended: float = LexicographicSAAcceptance.__init__.__defaults__[0]  # type: ignore[index]
p0_hard_recommended = 0.25  # domyślna wartość

if delta_hard_plus:
    median_dh = float(np.median(delta_hard_plus))
    t0_hard_default = -median_dh / math.log(0.25)   # domyślne p0_hard=0.25
    # Kirkpatrick: ile faktycznie powinniśmy akceptować na starcie?
    # Jeśli instancja ma dużo pogarszających ruchów (>60%) → niższe p0 → zimniejszy start
    # Jeśli mało (<20%) → wyższe p0 → cieplejszy start żeby explorować
    if pct_hard_worse > 60:
        p0_hard_recommended = 0.40   # dużo kolizji → wyższa akceptacja żeby przejść przez plateau
    elif pct_hard_worse < 20:
        p0_hard_recommended = 0.15   # mało kolizji → zimny start wystarczy
    else:
        p0_hard_recommended = 0.25   # domyślna
    t0_hard_recommended = -median_dh / math.log(p0_hard_recommended)
    print(f"\n  median Δ+_hard = {median_dh:.1f}")
    print(f"  T0_hard przy p0=0.25 (domyślne): {t0_hard_default:.2f}")
    print(f"  T0_hard przy p0={p0_hard_recommended} (zalecane): {t0_hard_recommended:.2f}")
    if abs(p0_hard_recommended - 0.25) > 0.02:
        print(f"  ⚠  Zalecane p0_hard={p0_hard_recommended} "
              f"({'wyższe' if p0_hard_recommended > 0.25 else 'niższe'} niż domyślne 0.25)")
    else:
        print(f"  ✓  Domyślne p0_hard=0.25 odpowiada rozkładowi Δ+")
else:
    print("\n  Brak ruchów pogarszających inf — instancja startuje z inf=0?")

# ══════════════════════════════════════════════════════════════════════════════
# 3. EKSPERYMENT PORÓWNAWCZY  (UCB-disc + SA-lex, 4 warianty)
# ══════════════════════════════════════════════════════════════════════════════

print()
print("── 3. EKSPERYMENT PORÓWNAWCZY  (UCB-disc + SA-lex) ─────────────")
print(f"  {args.seeds} seedów × {args.iterations:,} iteracji per wariant")
print()

_base_ids  = {"move_random", "swap", "repair_hard_violation",
              "move_best", "kempe_chain", "ruin_and_recreate"}
_repair_id = "repair_clash"

pool_no_repair = [h for h in MANUAL_HEURISTICS
                  if h.id in _base_ids
                  and (h.applicable is None or h.applicable(inst))]
pool_repair    = [h for h in MANUAL_HEURISTICS
                  if (h.id in _base_ids or h.id == _repair_id)
                  and (h.applicable is None or h.applicable(inst))]

CONFIGS: list[dict] = [  # type: ignore[type-arg]
    {
        "name": "baseline",
        "label": f"p0_hard=0.25 (domyślne), bez repair_clash",
        "p0_hard": 0.25,
        "pool": pool_no_repair,
    },
    {
        "name": "repair",
        "label": f"p0_hard=0.25 (domyślne), z repair_clash",
        "p0_hard": 0.25,
        "pool": pool_repair,
    },
    {
        "name": "hot",
        "label": f"p0_hard={p0_hard_recommended} (próbkowanie), bez repair_clash",
        "p0_hard": p0_hard_recommended,
        "pool": pool_no_repair,
    },
    {
        "name": "hot+repair",
        "label": f"p0_hard={p0_hard_recommended} (próbkowanie), z repair_clash",
        "p0_hard": p0_hard_recommended,
        "pool": pool_repair,
    },
]

seeds = list(range(args.seeds))
results: dict[str, list[tuple[int, int]]] = {cfg["name"]: [] for cfg in CONFIGS}

for cfg in CONFIGS:
    print(f"  [{cfg['name']:<12}]  {cfg['label']}")
    for seed in seeds:
        rng = random.Random(seed)
        sol_init = build_greedy(inst, rng)
        acceptance = LexicographicSAAcceptance(
            p0_hard=cfg["p0_hard"],
            iteration_budget=args.iterations,
        )
        selector = DiscountedUCBSelector()
        for h in cfg["pool"]:
            selector.add_heuristic(h)
        best_sol, best_flat = run_lahc(
            inst, sol_init, rng,
            max_iterations=args.iterations,
            heuristics=cfg["pool"],
            selector=selector,
            acceptance=acceptance,
            perturbations=False,
        )
        results[cfg["name"]].append(_split(best_flat))

    runs = results[cfg["name"]]
    feasible = sum(1 for inf, _ in runs if inf == 0)
    inf_vals  = [inf for inf, _ in runs]
    obj_feas  = [obj for inf, obj in runs if inf == 0]
    feas_str  = f"{feasible}/{args.seeds} ({100*feasible/args.seeds:.0f}%)"
    inf_str   = f"inf med={np.median(inf_vals):.0f}"
    obj_str   = f"obj med={np.median(obj_feas):.0f}" if obj_feas else "obj —"
    print(f"    wykonalne: {feas_str}   {inf_str}   {obj_str}")

# ── Wnioski ───────────────────────────────────────────────────────────────────

print()
print("── WNIOSKI ──────────────────────────────────────────────────────")

def _feas(name: str) -> int:
    return sum(1 for inf, _ in results[name] if inf == 0)

baseline_f = _feas("baseline")
repair_f   = _feas("repair")
hot_f      = _feas("hot")
full_f     = _feas("hot+repair")
n = args.seeds

def _gain(val: int) -> str:
    diff = val - baseline_f
    pct  = 100 * diff / n
    if diff <= 0:
        return "brak efektu"
    if pct >= 30:
        return f"duży efekt (+{pct:.0f}pp)"
    if pct >= 10:
        return f"umiarkowany efekt (+{pct:.0f}pp)"
    return f"mały efekt (+{pct:.0f}pp)"

print(f"  repair_clash przy domyślnym p0_hard: {_gain(repair_f)}")
print(f"  wyższe p0_hard bez repair:           {_gain(hot_f)}")
print(f"  wyższe p0_hard + repair_clash:        {_gain(full_f)}")
print()

best_name = max(CONFIGS, key=lambda c: _feas(c["name"]))["name"]
best_f    = _feas(best_name)
print(f"  Najlepsza konfiguracja: [{best_name}]  {best_f}/{n} wykonalnych")
print()

if _feas("repair") > baseline_f:
    print("  ZALECENIE: dodaj repair_clash do puli selektora.")
if p0_hard_recommended != 0.25 and hot_f > baseline_f:
    print(f"  ZALECENIE: zwiększ p0_hard do {p0_hard_recommended} dla tej instancji.")
if full_f > repair_f and full_f > hot_f:
    print("  ZALECENIE: oba zmiany łącznie dają największy efekt.")
if best_f == 0:
    print(f"  ⚠  0% wykonalności we wszystkich wariantach przy {args.iterations:,} it.")
    print(f"     Spróbuj --iterations {args.iterations * 5}.")

# ── CSV ───────────────────────────────────────────────────────────────────────

import csv

out_csv = OUT_DIR / f"diagnose_{inst.id}.csv"
with open(out_csv, "w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(["config", "seed", "infeasibility", "objective"])
    for cfg in CONFIGS:
        for seed, (inf_v, obj_v) in zip(seeds, results[cfg["name"]]):
            w.writerow([cfg["name"], seed, inf_v, obj_v])

print(f"  Wyniki CSV: {out_csv}")
print()
