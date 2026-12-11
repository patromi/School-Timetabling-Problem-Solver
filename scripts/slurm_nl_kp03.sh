#!/bin/bash
# Eksperyment NL-KP-03 — UCB-discounted + SA-lex
#
# Cel: wyniki referencyjne + sprawdzenie wpływu perturbacji na koszt miękki.
# NL-KP-03 jest zdominowany przez LimitBusyTimes/LimitIdleTimes (soft) —
# feasibility jest łatwa, wyzwaniem jest minimalizacja objective.
#
# UWAGA: NL-KP-03 ≈ 6 it/s lokalnie (1156 zdarzeń, duży inkrementalny ewaluator).
# Na klastrze szacunkowo 20–40 it/s. Domyślne 50k iteracji ≈ 20–40 min per seed.
# Dla dłuższego przebiegu: EXP_ITERS=200000 sbatch ...
#
# 2 warianty × 20 seedów × 50k iteracji, uruchamiane równolegle:
#   baseline — bez perturbacji (domyślne)
#   perturb  — perturbacje włączone, idle_limit=20000
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_nl_kp03.sh
#   EXP_SEEDS="0 1 2 3 4" EXP_ITERS=200000 sbatch -A <KONTO> \
#       --export=ALL scripts/slurm_nl_kp03.sh

#SBATCH -J nl_kp03
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 2:00:00
#SBATCH -o slurm_nl_kp03_%j.out
#SBATCH -e slurm_nl_kp03_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="NL-KP-03"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 19)}"
ITERS="${EXP_ITERS:-50000}"
# 2 warianty × 20 seedów = 40 procesów na 256 wątkach
WORKERS="${EXP_WORKERS:-20}"

OUT="$PROJ/data/results/nl_kp03"
LOGS="$PROJ/data/logs_nl_kp03"

echo "=== NL-KP-03 (UCB-disc + SA-lex) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancja : $INSTANCE"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Iteracje  : $ITERS"
echo "Workers   : $WORKERS per wariant (łącznie $(( WORKERS * 2 )) równolegle)"
echo "Wyniki    : $OUT/"
echo ""

mkdir -p "$OUT" "$LOGS"
cd "$PROJ"

git lfs pull
uv sync
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi

# run_bg NAZWA [argumenty experiments.py...] — startuje w tle; $! to PID
# Wywołuj BEZ $() żeby proces był dzieckiem tego shella.
run_bg() {
    local name="$1"
    shift
    mkdir -p "$LOGS/$name"
    uv run python experiments.py \
        --instances $INSTANCE \
        --seeds $SEEDS \
        --iterations "$ITERS" \
        --workers "$WORKERS" \
        --selectors ucb-discounted \
        --acceptance sa-lex \
        --tuned none \
        --log-dir "$LOGS/$name" \
        --output "$OUT/${name}_${ITERS}.csv" \
        --resume \
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 2 warianty równolegle..."
echo ""

# baseline: domyślna konfiguracja, bez perturbacji
run_bg "baseline"
pid_baseline=$!

# perturb: perturbacje włączone, idle_limit=20000 (większy próg dla dużej instancji)
run_bg "perturb" --perturbations --idle-limit 20000
pid_perturb=$!

echo "  baseline  PID=$pid_baseline"
echo "  perturb   PID=$pid_perturb"
echo ""
echo "Start: $(date)"

rc=0
for pid_name in "$pid_baseline:baseline" "$pid_perturb:perturb"; do
    pid="${pid_name%%:*}"
    name="${pid_name##*:}"
    if wait "$pid"; then
        echo "  ✓ $name — zakończony $(date +%H:%M)"
    else
        echo "  ✗ $name — BŁĄD (kod $?) $(date +%H:%M)" >&2
        rc=1
    fi
done

echo ""
echo "=== Zakończono $(date) ==="
[[ $rc -ne 0 ]] && echo "UWAGA: co najmniej jeden wariant zakończył się błędem." >&2
echo ""

# Podsumowanie wyników
echo "── Wyniki ──"
python3 - "$OUT" "$ITERS" << 'PYEOF'
import sys, csv
import numpy as np
from pathlib import Path

out_dir = Path(sys.argv[1])
iters   = sys.argv[2]

for name in ("baseline", "perturb"):
    csv_path = out_dir / f"{name}_{iters}.csv"
    if not csv_path.exists():
        print(f"  {name}: brak pliku")
        continue
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    if not rows:
        print(f"  {name}: pusty plik")
        continue
    infs = [int(r["infeasibility_after"]) for r in rows]
    objs = [int(r["objective_after"])     for r in rows]
    ts   = [float(r["elapsed_s"])         for r in rows]
    feas = sum(1 for x in infs if x == 0)
    objs_feas = [o for i, o in zip(infs, objs) if i == 0]
    print(f"  {name}:")
    print(f"    N={len(rows)}  wykonalne={feas} ({100*feas/len(rows):.0f}%)")
    print(f"    inf  med={np.median(infs):.0f}  min={min(infs)}")
    if objs_feas:
        print(f"    obj  med={np.median(objs_feas):.0f}  min={min(objs_feas)}  (feasible)")
    print(f"    obj* med={np.median(objs):.0f}  min={min(objs)}  (wszystkie)")
    print(f"    czas avg={np.mean(ts):.0f}s  max={max(ts):.0f}s")
PYEOF
