#!/bin/bash
# Porównanie selektora i SA z PR #92 z konfiguracją ze strojenia, na tym samym
# kodzie heurystyk (po naprawie kempe_chain_move z PR #92):
#
#   dostrojone  random, epsilon-greedy, ucb (nagroda lex) -- configs/tuned.json
#   pr92        ucb-discounted (Discounted UCB + lex + work_scale 0.20)
#               z akceptacją sa-lex (dwutrybowe leksykograficzne SA)
#               oraz ucb-discounted ze zwykłym sa (izolowany wpływ selektora)
#
# Te same instancje i seedy w obu fazach; każda faza ma osobny CSV.
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_compare_ucb_variants.sh
#   sbatch -A <KONTO> -p pmem -w pmem-1 scripts/slurm_compare_ucb_variants.sh
#   EXP_PREFIX=ucb_cmp EXP_SEEDS="0 1 2" EXP_BUDGETS=20000 sbatch -A <KONTO> #       --export=ALL scripts/slurm_compare_ucb_variants.sh   # próba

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
BUDGETS="${EXP_BUDGETS:-100000 300000}"

THREADS=$(nproc)
if (( THREADS > 12 )); then
    WORKERS="${EXP_WORKERS:-$(( THREADS - 6 ))}"
else
    WORKERS="${EXP_WORKERS:-$THREADS}"
fi

RESULTS_DIR="$PROJ/data/results/${PREFIX}"
LOGS_DIR="$PROJ/data/logs_${PREFIX}"

echo "=== PR #92 vs konfiguracja ze strojenia (PUT cluster) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancje : $INSTANCES"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Budżety   : $BUDGETS"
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

# run NAZWA LIMIT_ITERS [argumenty experiments.py...]
run() {
    local name="$1" iters="$2"
    shift 2
    echo ""
    echo "────── $name (${iters} it / przebieg) — start $(date +%H:%M) ──────"
    mkdir -p "$LOGS_DIR/$name"
    # shellcheck disable=SC2086
    uv run python experiments.py         --instances $INSTANCES         --seeds $SEEDS         --iterations "$iters"         --workers "$WORKERS"         --log-dir "$LOGS_DIR/$name"         --output "$RESULTS_DIR/${name}.csv"         --resume         "$@"
    echo "────── $name — koniec $(date +%H:%M) ──────"
}

for it in $BUDGETS; do
    # konfiguracja ze strojenia (domyślna w experiments.py)
    run "dostrojone_${it}" "$it" --selectors random epsilon-greedy ucb
    # PR #92: własna kalibracja temperatur, bez configs/tuned.json
    run "pr92_salex_${it}" "$it" --selectors ucb-discounted --acceptance sa-lex --tuned none
    run "pr92_sa_${it}" "$it" --selectors ucb-discounted --tuned none
done

echo ""
echo "=== Zakończono $(date) ==="
echo "CSV: $RESULTS_DIR/"
