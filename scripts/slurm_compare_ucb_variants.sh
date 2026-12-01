#!/bin/bash
# Porównanie wariantów UCB (wymaga gałęzi sa_ucb_upgrade zmergowanej do main):
#
#   ucb-classic   stary UCBSelector,  nagroda binarna   (baseline)
#   ucb-lex       stary UCBSelector,  nagroda lex        (izolowany test nagrody)
#   ucb           DiscountedUCBSelector + lex + work_scale=0.20  (PR #92)
#   random        punkt odniesienia
#
# Cel: ocenić ile daje sam przełącznik nagrody (ucb-lex vs ucb-classic) a ile
# nowy selektor Marcina w całości (ucb vs ucb-lex).
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_compare_ucb_variants.sh
#   sbatch -A <KONTO> -p pmem -w pmem-1 scripts/slurm_compare_ucb_variants.sh
#   EXP_PREFIX=ucb_cmp EXP_SEEDS="0 1 2" sbatch -A <KONTO> --export=ALL \
#       scripts/slurm_compare_ucb_variants.sh   # próba

#SBATCH -J ucb_compare
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 23:00:00
#SBATCH -o slurm_ucb_compare_%j.out
#SBATCH -e slurm_ucb_compare_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
PREFIX="${EXP_PREFIX:-ucb_compare}"
INSTANCES="${EXP_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 49)}"

THREADS=$(nproc)
if (( THREADS > 12 )); then
    WORKERS="${EXP_WORKERS:-$(( THREADS - 6 ))}"
else
    WORKERS="${EXP_WORKERS:-$THREADS}"
fi

RESULTS_DIR="$PROJ/data/results/${PREFIX}"
LOGS_DIR="$PROJ/data/logs_${PREFIX}"

echo "=== Porównanie wariantów UCB (PUT cluster) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancje : $INSTANCES"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Workers   : $WORKERS"
echo "Wyniki    : $RESULTS_DIR/"
echo ""

mkdir -p "$RESULTS_DIR" "$LOGS_DIR"
cd "$PROJ"

git lfs pull
uv sync
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi

# shellcheck disable=SC2086
run() {
    local name="$1" iters="$2"
    echo ""
    echo "────── $name (${iters} it / przebieg) — start $(date +%H:%M) ──────"
    mkdir -p "$LOGS_DIR/$name"
    uv run python experiments.py \
        --selectors random ucb-classic ucb-lex ucb \
        --instances $INSTANCES \
        --seeds $SEEDS \
        --iterations "$iters" \
        --workers "$WORKERS" \
        --log-dir "$LOGS_DIR/$name" \
        --output "$RESULTS_DIR/${name}.csv" \
        --resume
    echo "────── $name — koniec $(date +%H:%M) ──────"
}

run "100k" 100000
run "300k" 300000

echo ""
echo "=== Zakończono $(date) ==="
echo "CSV: $RESULTS_DIR/"
