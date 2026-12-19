#!/bin/bash
# Benchmark zewnętrzny (PUT cluster, partycja obl):
# porównuje nasz solver (UCB, random, UCB-lex, UCB-preproc) z zewnętrznymi
# solverami XHSTT (KHE 2025, GOAL/itcgoal) oraz wynikami literaturowymi
# XHSTT-2014, przy identycznym limicie czasu zegarowego i wspólnej walidacji
# Ground Truth przez official HSEval.
#
# Przed pierwszym uruchomieniem wykonaj na login node:
#   bash scripts/setup_benchmark_cluster.sh
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_benchmark_external.sh
#   BENCH_TIME_LIMIT=300 sbatch -A <KONTO> --export=ALL scripts/slurm_benchmark_external.sh
#   BENCH_SHORT=1 BENCH_PREFIX=smoke sbatch -A <KONTO> --export=ALL scripts/slurm_benchmark_external.sh

#SBATCH -J bench_ext
#SBATCH -p obl
#SBATCH --exclusive
#SBATCH --mem 0
#SBATCH -t 23:00:00
#SBATCH -o slurm_bench_ext_%j.out
#SBATCH -e slurm_bench_ext_%j.err

set -euo pipefail

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

PROJ="${PROJ:-${SLURM_SUBMIT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}}"
PREFIX="${BENCH_PREFIX:-external}"
INSTANCES="${BENCH_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
SOLVERS="${BENCH_SOLVERS:-ours-ucb ours-random ours-ucb-lex ours-ucb-preproc khe goal}"
SEEDS="${BENCH_SEEDS:-$(seq -s' ' 0 9)}"
TIME_LIMIT="${BENCH_TIME_LIMIT:-120}"

# Przy porównaniach wall-clock najlepiej 1 worker per rdzeń fizyczny (bez SMT contention).
THREADS=$(nproc)
if (( THREADS > 12 )); then
    DEFAULT_WORKERS=$(( THREADS / 2 ))
else
    DEFAULT_WORKERS=$THREADS
fi
WORKERS="${BENCH_WORKERS:-$DEFAULT_WORKERS}"

if [[ "${BENCH_SHORT:-0}" == "1" ]]; then
    INSTANCES="BR-SA-00 ZA-WD-09 FI-WP-06 GR-PA-08"
    SOLVERS="${BENCH_SOLVERS:-ours-ucb ours-random khe goal}"
    SEEDS="0 1"
    TIME_LIMIT=5
fi

RESULTS_CSV="$PROJ/data/results/${PREFIX}_benchmark.csv"
LOGS_DIR="$PROJ/data/logs_${PREFIX}"
REPORT_DIR="$PROJ/data/results/report_${PREFIX}"

echo "=== Benchmark zewnętrzny XHSTT-2014 (PUT cluster) ==="
echo "Node       : $(hostname) (${THREADS} wątków, workers=${WORKERS})"
echo "Date       : $(date)"
echo "Job ID     : ${SLURM_JOB_ID:-local}"
echo "Project    : $PROJ ($(git -C "$PROJ" rev-parse --short HEAD 2>/dev/null || echo 'no-git'))"
echo "Instancje  : $INSTANCES"
echo "Solvery    : $SOLVERS"
echo "Seedy      : $(echo "$SEEDS" | wc -w)"
echo "Time limit : ${TIME_LIMIT}s / run"
echo "CSV        : $RESULTS_CSV"
echo "Raport     : $REPORT_DIR/"
echo ""

cd "$PROJ"
mkdir -p "$(dirname "$RESULTS_CSV")" "$LOGS_DIR" "$REPORT_DIR"

if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: data/xhstt2014/XHSTT-2014.xml to wskaźnik LFS — uruchom najpierw setup_benchmark_cluster.sh." >&2
    exit 1
fi

test -x tools/khe/bin/hseval || make -C tools/khe build
test -x tools/khe/bin/khe || make -C tools/khe build
test -x tools/itcgoal/bin/goal || make -C tools/itcgoal build

if [[ ! -s benchmarks/xhstt2014_baselines.csv ]]; then
    echo "Generuję benchmarks/xhstt2014_baselines.csv..."
    uv run python scripts/fetch_xhstt_baselines.py
fi

# shellcheck disable=SC2086
uv run python scripts/benchmark_external.py \
    --instances $INSTANCES \
    --solvers $SOLVERS \
    --seeds $SEEDS \
    --time-limit "$TIME_LIMIT" \
    --workers "$WORKERS" \
    --output "$RESULTS_CSV" \
    --log-dir "$LOGS_DIR" \
    --resume

echo ""
echo "Generuję raport porównawczy..."
uv run python scripts/report_external_benchmark.py \
    --csv "$RESULTS_CSV" \
    --baselines "$PROJ/benchmarks/xhstt2014_baselines.csv" \
    --out-dir "$REPORT_DIR"

echo "Generuję wykresy porównawcze per instancja..."
uv run python scripts/plot_external_per_instance.py \
    --csv "$RESULTS_CSV" \
    --baselines "$PROJ/benchmarks/xhstt2014_baselines.csv" \
    --out-dir "$REPORT_DIR/per_instance"

echo ""
echo "=== Zakończono $(date) ==="
echo "CSV       : $RESULTS_CSV"
echo "Raport    : $REPORT_DIR/summary.md"
echo "Wykresy   : $REPORT_DIR/per_instance/"
