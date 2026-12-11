#!/bin/bash
# Diagnostyka BR-SM-00: czy repair_clash i wyższe p0_hard pomagają?
#
# Konfiguracja bazowa: UCB-discounted + SA-lex  (główna konfiguracja PR #92)
# 4 warianty × 30 seedów × 300 000 iteracji:
#
#   baseline   — domyślne p0_hard=0.25, bez repair_clash
#   repair     — domyślne p0_hard=0.25, z repair_clash
#   hot        — p0_hard=0.40 (Kirkpatrick, ~93% ruchów pogarsza inf), bez repair_clash
#   hot_repair — p0_hard=0.40, z repair_clash
#
# repair_clash domyślnie jest w puli — baseline i hot używają --exclude-heuristic
# aby go wyłączyć dla czystego porównania.
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_diagnose_br_sm.sh
#   EXP_SEEDS="0 1 2" EXP_ITERS=30000 sbatch -A <KONTO> \
#       --export=ALL scripts/slurm_diagnose_br_sm.sh

#SBATCH -J diagnose_br_sm
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 2:00:00
#SBATCH -o slurm_diagnose_br_sm_%j.out
#SBATCH -e slurm_diagnose_br_sm_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-300000}"

# 4 warianty sekwencyjnie, każdy 30 seedów równolegle.
# 256 wątków → 30 procesów (tyle co seedów) + rezerwa na OS.
WORKERS="${EXP_WORKERS:-30}"

OUT="$PROJ/data/results/diagnose_br_sm"
LOGS="$PROJ/data/logs_diagnose_br_sm"

echo "=== Diagnostyka BR-SM-00 (UCB-disc + SA-lex) ==="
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

# run NAZWA [argumenty experiments.py...]
run() {
    local name="$1"
    shift
    echo ""
    echo "────── $name — start $(date +%H:%M) ──────"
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
        "$@"
    echo "────── $name — koniec $(date +%H:%M) ──────"
}

# baseline: domyślne p0_hard=0.25, repair_clash wyłączony
run "baseline" --exclude-heuristic repair_clash

# repair: domyślne p0_hard=0.25, repair_clash w puli
run "repair"

# hot: p0_hard=0.40 (Kirkpatrick), repair_clash wyłączony
run "hot" --sa-lex-p0-hard 0.40 --exclude-heuristic repair_clash

# hot_repair: p0_hard=0.40, repair_clash w puli
run "hot_repair" --sa-lex-p0-hard 0.40

echo ""
echo "=== Zakończono $(date) ==="
echo "CSV: $OUT/"
echo ""

# Szybkie podsumowanie wykonalności
echo "── Wyniki (wykonalność per wariant) ──"
for name in baseline repair hot hot_repair; do
    csv="$OUT/${name}.csv"
    if [[ -f "$csv" ]]; then
        total=$(tail -n +2 "$csv" | wc -l)
        feas=$(awk -F',' 'NR>1 && $5==0 {c++} END {print c+0}' "$csv")
        pct=$(( total > 0 ? feas * 100 / total : 0 ))
        echo "  $name: $feas / $total (${pct}%)"
    fi
done
