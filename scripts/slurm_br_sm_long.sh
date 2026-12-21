#!/bin/bash
# BR-SM-00 — więcej iteracji + wyższe T0
#
# Motywacja: przy 300k iteracji solver utyka przy inf=6–8 z T≈0.055.
# P(akceptacja ruchu +1 inf | T=0.28) = 2.8%, ale po kroku 160k T spada
# do 0.055 i szansa → ~0. Dwa warianty:
#
#   long_1M        — 1 000 000 iteracji, domyślne p0_hard=0.25
#                    solver spędza 840k kroków przy "użytecznej" T zamiast 140k
#   hot_1M         — 1 000 000 iteracji, p0_hard=0.70 (T0≈8.0 zamiast 2.16)
#                    solver pozostaje ciepły przez ~250k kroków przy inf=6
#   vhot_1M        — 1 000 000 iteracji, p0_hard=0.90 (T0≈21.8)
#                    połączenie 1+2: długi przebieg + bardzo wysoka T0
#
# 3 warianty × 30 seedów × 1M iteracji, uruchamiane równolegle.
# BR-SM-00 ≈ 300 it/s w późnej fazie → 1M ≈ ~55 min per seed na klastrze.
#
# Użycie:
#   sbatch scripts/slurm_br_sm_long.sh
#   EXP_SEEDS="0 1 2" EXP_ITERS=300000 sbatch --export=ALL scripts/slurm_br_sm_long.sh

#SBATCH -J br_sm_long
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 3:00:00
#SBATCH -o slurm_br_sm_long_%j.out
#SBATCH -e slurm_br_sm_long_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-1000000}"
WORKERS="${EXP_WORKERS:-30}"

OUT="$PROJ/data/results/br_sm_long"
LOGS="$PROJ/data/logs_br_sm_long"

echo "=== BR-SM-00 długi przebieg + wyższe T0 (UCB-disc + SA-lex) ==="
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
        --save-xml "$OUT/xml_${name}" \
        --resume \
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 3 warianty równolegle (90 przebiegów na 256 wątkach)..."
echo ""

# 1M iteracji, domyślne p0_hard=0.25
run_bg "long_1M"
pid_long=$!

# 1M iteracji, p0_hard=0.70 — T0≈8.0, solver "ciepły" przez ~250k kroków
run_bg "hot_1M" --sa-lex-p0-hard 0.70
pid_hot=$!

# 1M iteracji, p0_hard=0.90 — T0≈21.8, połączenie 1+2
run_bg "vhot_1M" --sa-lex-p0-hard 0.90
pid_vhot=$!

echo "  long_1M  PID=$pid_long"
echo "  hot_1M   PID=$pid_hot"
echo "  vhot_1M  PID=$pid_vhot"
echo ""
echo "Start: $(date)"

rc=0
for pid_name in "$pid_long:long_1M" "$pid_hot:hot_1M" "$pid_vhot:vhot_1M"; do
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
echo "── Wyniki vs baseline (300k) ──"
uv run python3 - "$OUT" << 'PYEOF'
import sys, csv, numpy as np
from pathlib import Path

out_dir = Path(sys.argv[1])

baseline_csv = Path("data/results/diagnose_br_sm/baseline.csv")
variants = [
    ("baseline 300k (ref)",  baseline_csv),
    ("long_1M  (p0=0.25)",   out_dir / "long_1M.csv"),
    ("hot_1M   (p0=0.70)",   out_dir / "hot_1M.csv"),
    ("vhot_1M  (p0=0.90)",   out_dir / "vhot_1M.csv"),
]

print(f"  {'Wariant':<24}  {'Wykonal.':>9}  {'inf med':>7}  {'inf min':>7}  {'obj min':>8}")
print("  " + "-" * 62)
for name, path in variants:
    if not path.exists():
        print(f"  {name:<24}  brak pliku")
        continue
    rows = list(csv.DictReader(path.open()))
    infs = [int(r["infeasibility_after"]) for r in rows]
    objs = [int(r["objective_after"])     for r in rows]
    feas = sum(1 for x in infs if x == 0)
    best_inf = min(infs)
    best_obj = min(o for i, o in zip(infs, objs) if i == best_inf)
    print(f"  {name:<24}  {feas:>3}/{len(rows):<3} ({100*feas/len(rows):>3.0f}%)  "
          f"{np.median(infs):>7.1f}  {best_inf:>7}  {best_obj:>8}")
PYEOF
