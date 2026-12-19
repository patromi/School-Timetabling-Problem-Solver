#!/bin/bash
# BR-SM-00 — eksperyment reheat/perturbacje
#
# Motywacja: analiza logów diagnose_br_sm pokazuje, że solver utyka przy inf=6–8
# po ~160k kroków i stagnuje 130k iteracji bez poprawy (temp spada do ~0.05).
# Perturbacje wywołują criterion.reset() = reheat do T0.
#
# 3 warianty × 30 seedów × 300k iteracji:
#   perturb_6k        — perturbacje co 6k stagnant iters, reheat=remaining
#   perturb_6k_full   — perturbacje co 6k stagnant iters, reheat=full (budżet resetuje się)
#   perturb_20k       — perturbacje co 20k stagnant iters, reheat=remaining
#
# Baseline (bez perturbacji) jest już w data/results/diagnose_br_sm/baseline.csv
#
# Użycie:
#   sbatch scripts/slurm_br_sm_reheat.sh
#   EXP_SEEDS="0 1 2" EXP_ITERS=50000 sbatch --export=ALL scripts/slurm_br_sm_reheat.sh

#SBATCH -J br_sm_reheat
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 2:00:00
#SBATCH -o slurm_br_sm_reheat_%j.out
#SBATCH -e slurm_br_sm_reheat_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-300000}"
WORKERS="${EXP_WORKERS:-30}"

OUT="$PROJ/data/results/br_sm_reheat"
LOGS="$PROJ/data/logs_br_sm_reheat"

echo "=== BR-SM-00 reheat/perturbacje (UCB-disc + SA-lex) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancja : $INSTANCE"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Iteracje  : $ITERS"
echo "Workers   : $WORKERS per wariant"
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
        --output "$OUT/${name}.csv" \
        --resume \
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 3 warianty równolegle (90 przebiegów na 256 wątkach)..."
echo ""

run_bg "perturb_6k"      --perturbations --idle-limit 6000
pid_p6k=$!

run_bg "perturb_6k_full" --perturbations --idle-limit 6000  --reheat full
pid_p6k_full=$!

run_bg "perturb_20k"     --perturbations --idle-limit 20000
pid_p20k=$!

echo "  perturb_6k       PID=$pid_p6k"
echo "  perturb_6k_full  PID=$pid_p6k_full"
echo "  perturb_20k      PID=$pid_p20k"
echo ""
echo "Start: $(date)"

rc=0
for pid_name in "$pid_p6k:perturb_6k" "$pid_p6k_full:perturb_6k_full" "$pid_p20k:perturb_20k"; do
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

# Podsumowanie + porównanie z baseline
echo "── Wyniki vs baseline ──"
python3 - "$OUT" << 'PYEOF'
import sys, csv, numpy as np
from pathlib import Path

out_dir = Path(sys.argv[1])

baseline_csv = Path("data/results/diagnose_br_sm/baseline.csv")
variants = [("baseline (ref)", baseline_csv),
            ("perturb_6k",      out_dir / "perturb_6k.csv"),
            ("perturb_6k_full", out_dir / "perturb_6k_full.csv"),
            ("perturb_20k",     out_dir / "perturb_20k.csv")]

print(f"  {'Wariant':<20}  {'Wykonal.':>9}  {'inf med':>8}  {'inf min':>8}  {'obj min':>9}")
print("  " + "-" * 65)
for name, path in variants:
    if not path.exists():
        print(f"  {name:<20}  brak pliku")
        continue
    rows = list(csv.DictReader(path.open()))
    if not rows:
        print(f"  {name:<20}  pusty")
        continue
    infs = [int(r["infeasibility_after"]) for r in rows]
    objs = [int(r["objective_after"])     for r in rows]
    feas = sum(1 for x in infs if x == 0)
    best_inf = min(infs)
    best_obj = min(o for i, o in zip(infs, objs) if i == best_inf)
    print(f"  {name:<20}  {feas:>3}/{len(rows):<3} ({100*feas/len(rows):>3.0f}%)  "
          f"{np.median(infs):>8.1f}  {best_inf:>8}  {best_obj:>9}")
PYEOF
