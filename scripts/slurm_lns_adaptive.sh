#!/bin/bash
# LNS w puli: bez LNS, LNS ze stałym rozmiarem fragmentu i z adaptacyjnym
# (Ye i in., ICML 2025, sek. 3.2; docs/plan_lns_2026-12-09.md). Równy czas
# na przebieg, bo wywołanie LNS kosztuje dużo więcej niż zwykły ruch.
#
# Użycie (z katalogu repo):
#   sbatch -A inz_school_tt scripts/slurm_lns_adaptive.sh
#   EXP_SEEDS="0 1" EXP_TIME=60 sbatch -A inz_school_tt --export=ALL scripts/slurm_lns_adaptive.sh  # próba

#SBATCH -J lns_adaptive
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 23:00:00
#SBATCH -o slurm_lns_adaptive_%j.out
#SBATCH -e slurm_lns_adaptive_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
PREFIX="${EXP_PREFIX:-lns_adaptive}"
INSTANCES="${EXP_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 9)}"
TIME="${EXP_TIME:-600}"
LNS="${EXP_LNS:-none random adaptive}"

THREADS=$(nproc)
if (( THREADS > 12 )); then
    WORKERS="${EXP_WORKERS:-$(( THREADS - 6 ))}"
else
    WORKERS="${EXP_WORKERS:-$THREADS}"
fi

RESULTS_DIR="$PROJ/data/results/${PREFIX}"
LOGS_DIR="$PROJ/data/logs_${PREFIX}"

echo "=== LNS: stały vs adaptacyjny rozmiar fragmentu (PUT cluster) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancje : $INSTANCES"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Czas      : ${TIME} s / przebieg"
echo "LNS       : $LNS"
echo "Workers   : $WORKERS"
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
uv run python experiments.py \
    --selectors ucb \
    --lns $LNS \
    --instances $INSTANCES \
    --seeds $SEEDS \
    --time-limit "$TIME" \
    --workers "$WORKERS" \
    --log-dir "$LOGS_DIR" \
    --output "$RESULTS_DIR/lns_adaptive.csv" \
    --resume

echo ""
echo "=== Zakończono $(date) ==="
