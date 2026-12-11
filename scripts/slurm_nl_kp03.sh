#!/bin/bash
# Eksperyment bazowy NL-KP-03 — UCB-discounted + SA-lex
#
# Cel: zebranie wyników referencyjnych dla NL-KP-03 przed optymalizacją.
# Jedna konfiguracja (główna PR #92), wiele seedów.
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_nl_kp03.sh
#   EXP_SEEDS="0 1 2 3 4" EXP_ITERS=100000 sbatch -A <KONTO> \
#       --export=ALL scripts/slurm_nl_kp03.sh

#SBATCH -J nl_kp03_baseline
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 5:00:00
#SBATCH -o slurm_nl_kp03_%j.out
#SBATCH -e slurm_nl_kp03_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="NL-KP-03"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-300000}"
WORKERS="${EXP_WORKERS:-30}"

OUT="$PROJ/data/results/nl_kp03"
LOGS="$PROJ/data/logs_nl_kp03"

echo "=== NL-KP-03 baseline (UCB-disc + SA-lex) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancja : $INSTANCE"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Iteracje  : $ITERS"
echo "Workers   : $WORKERS"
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

echo "Start: $(date)"
uv run python experiments.py \
    --instances $INSTANCE \
    --seeds $SEEDS \
    --iterations "$ITERS" \
    --workers "$WORKERS" \
    --selectors ucb-discounted \
    --acceptance sa-lex \
    --tuned none \
    --log-dir "$LOGS" \
    --output "$OUT/baseline_${ITERS}.csv" \
    --resume

echo ""
echo "=== Zakończono $(date) ==="

# Podsumowanie
csv="$OUT/baseline_${ITERS}.csv"
if [[ -f "$csv" ]]; then
    echo ""
    echo "── Wyniki ──"
    python3 - "$csv" << 'PYEOF'
import sys, csv
import numpy as np

with open(sys.argv[1]) as f:
    rows = list(csv.DictReader(f))

infs = [int(r["infeasibility_after"]) for r in rows]
objs = [int(r["objective_after"])     for r in rows]
ts   = [float(r["elapsed_s"])         for r in rows]
feas = sum(1 for x in infs if x == 0)
objs_feas = [o for i,o in zip(infs,objs) if i==0]

print(f"  N={len(rows)}  wykonalne={feas} ({100*feas/len(rows):.0f}%)")
print(f"  inf  — med={np.median(infs):.0f}  min={min(infs)}  max={max(infs)}")
if objs_feas:
    print(f"  obj  — med={np.median(objs_feas):.0f}  min={min(objs_feas)}  max={max(objs_feas)}  (tylko feasible)")
print(f"  obj* — med={np.median(objs):.0f}  min={min(objs)}  (wszystkie seedy)")
print(f"  czas — avg={np.mean(ts):.0f}s  max={max(ts):.0f}s")
PYEOF
fi
