#!/bin/bash
# BR-SM-00 — warm-start z najlepszego wykonalnego rozwiązania (obj=115)
#
# Motywacja: w eksperymencie long_5M solver spędzał 50–83% budżetu (2.5–4.1M
# kroków) na fazie twardej. Jedyna heurystyka robiąca postępy w trybie soft
# to kempe_chain (win_rate ~0.7%). Zaczynając od gotowego wykonalnego
# rozwiązania (seed27, obj=115), wszystkie 5M kroków idą na redukcję soft.
# Ekstrapolacja z long_5M: ~607k kroków potrzeba do obj=51 przy obecnym
# tempie → z 5M kroków na soft szansa jest duża.
#
# Warianty:
#   warm_5M        — 5M kroków, start od seed27_obj115, domyślne p0_soft=0.3
#   warm_5M_hot    — 5M kroków, p0_soft=0.70 (wyższa T w trybie soft → więcej eksploracji)
#
# Oba warianty × 30 seedów (każdy seed ma inny RNG, ale ten sam punkt startowy)
#
# Użycie:
#   sbatch scripts/slurm_br_sm_warmstart.sh
#   EXP_SEEDS="0 1 2" EXP_ITERS=1000000 sbatch --export=ALL scripts/slurm_br_sm_warmstart.sh

#SBATCH -J br_sm_warmstart
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=60
#SBATCH -t 5:00:00
#SBATCH -o slurm_br_sm_warmstart_%j.out
#SBATCH -e slurm_br_sm_warmstart_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-5000000}"
WORKERS="${EXP_WORKERS:-30}"

BEST_XML="$PROJ/data/results/br_sm_long/br_sm_long/xml_long_1M/BR-SM-00_ucb-discounted_sa-lex_seed27_obj115.xml"
OUT="$PROJ/data/results/br_sm_warmstart"
LOGS="$PROJ/data/logs_br_sm_warmstart"

echo "=== BR-SM-00 warm-start od obj=115 (UCB-disc + SA-lex) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancja : $INSTANCE"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Iteracje  : $ITERS"
echo "Workers   : $WORKERS per wariant"
echo "Start XML : $BEST_XML"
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

if [[ ! -f "$BEST_XML" ]]; then
    echo "BŁĄD: brak pliku startowego: $BEST_XML" >&2
    echo "Uruchom najpierw slurm_br_sm_long.sh i pobierz wyniki." >&2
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
        --initial-xml "$BEST_XML" \
        --resume \
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 2 warianty równolegle (60 przebiegów na 256 wątkach)..."
echo ""

# Domyślne p0_soft=0.3 — jak w long_5M, ale 100% budżetu na soft
run_bg "warm_5M"
pid_warm=$!

# Wyższe p0_soft=0.70 — więcej eksploracji w trybie soft
run_bg "warm_5M_hot" --sa-lex-p0-soft 0.70
pid_hot=$!

echo "  warm_5M      PID=$pid_warm"
echo "  warm_5M_hot  PID=$pid_hot"
echo ""
echo "Start: $(date)"

rc=0
for pid_name in "$pid_warm:warm_5M" "$pid_hot:warm_5M_hot"; do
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

# Podsumowanie
echo "── Wyniki warm-start vs long_5M (baseline) ──"
uv run python3 - "$OUT" << 'PYEOF'
import sys, csv, numpy as np
from pathlib import Path

out_dir = Path(sys.argv[1])

baseline_csv = Path("data/results/br_sm_long/br_sm_long/long_1M.csv")
variants = [
    ("long_5M   p0_s=0.30 (ref)",  baseline_csv),
    ("warm_5M   p0_s=0.30",        out_dir / "warm_5M.csv"),
    ("warm_5M   p0_s=0.70",        out_dir / "warm_5M_hot.csv"),
]

print(f"  {'Wariant':<28}  {'Wykonal.':>9}  {'inf med':>7}  {'obj min':>8}  {'obj med':>8}")
print("  " + "-" * 68)
for name, path in variants:
    if not path.exists():
        print(f"  {name:<28}  brak pliku")
        continue
    rows = list(csv.DictReader(path.open()))
    if not rows:
        print(f"  {name:<28}  pusty")
        continue
    infs = [int(r["infeasibility_after"]) for r in rows]
    objs = [int(r["objective_after"])     for r in rows]
    feas = sum(1 for x in infs if x == 0)
    best_obj = min((o for i, o in zip(infs, objs) if i == 0), default=-1)
    med_obj  = np.median([o for i, o in zip(infs, objs) if i == 0]) if feas else float("nan")
    print(f"  {name:<28}  {feas:>3}/{len(rows):<3} ({100*feas/len(rows):>3.0f}%)  "
          f"{np.median(infs):>7.1f}  {best_obj:>8}  {med_obj:>8.1f}")
PYEOF
