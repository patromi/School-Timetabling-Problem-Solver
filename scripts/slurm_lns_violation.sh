#!/bin/bash
# LNS wokół naruszeń (--lns violation, issue #107) na 13 instancjach celu.
#
# Liczy tylko violation (13 instancji × 10 seedów × 100 tys. it. = 130
# przebiegów); bez LNS i LNS random/adaptive z tymi samymi seedami są już
# w data/results/lns_llm_full_2026-12-15/A_bez_llm.csv (job 1207831) --
# odbudowa ma budżet w węzłach, więc wynik zależy tylko od seeda i odtwarza
# się co do wartości (sprawdzone lokalnie: BR-SA-00 seed 1, random = 55).
# Analiza bierze oba CSV, więc summary.md ma pary violation vs random / none.
#
# 1 przebieg = 1 proces = 1 wątek; workerów tyle, ile przydzielonych wątków.
#
# Zlecenie (z katalogu repo):
#   sbatch -A inz_school_tt scripts/slurm_lns_violation.sh
# Mniej wątków (np. 104 wolne na obl2) -- część przebiegów poczeka w kolejce:
#   sbatch -A inz_school_tt -w obl2 -c 104 scripts/slurm_lns_violation.sh

#SBATCH -J lns_violation
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=130
#SBATCH --mem=64G
#SBATCH -t 12:00:00
#SBATCH -o slurm_lns_violation_%j.out
#SBATCH -e slurm_lns_violation_%j.err

set -uo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
cd "$PROJ"

INSTANCES="${EXP_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
SEEDS="${EXP_SEEDS:-0 1 2 3 4 5 6 7 8 9}"
ITERS="${EXP_ITERS:-100000}"
OUT="${EXP_OUT:-data/results/lns_violation_2026-12-15}"
BASELINE="${EXP_BASELINE:-data/results/lns_llm_full_2026-12-15/A_bez_llm.csv}"

export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1
CPUS="${SLURM_CPUS_PER_TASK:-$(nproc)}"
RUNS=$(( $(wc -w <<< "$INSTANCES") * $(wc -w <<< "$SEEDS") ))
WORKERS=$(( RUNS < CPUS ? RUNS : CPUS ))

echo "=== LNS violation (PUT cluster) ==="
echo "Node    : $(hostname) ($(nproc) wątków)  Job: ${SLURM_JOB_ID:-lokalnie}"
echo "Project : $PROJ ($(git rev-parse --short HEAD), $(git rev-parse --abbrev-ref HEAD))"
echo "Przebiegi: $RUNS po $ITERS it., workery: $WORKERS (1 przebieg = 1 wątek)"

git lfs pull
uv sync
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi

mkdir -p "$OUT"
{
    echo "start: $(date)  host: $(hostname)"
    echo "commit: $(git rev-parse HEAD) ($(git rev-parse --abbrev-ref HEAD))"
    echo "instancje: $INSTANCES"
    echo "seedy: $SEEDS; iteracje: $ITERS; punkt odniesienia: $BASELINE"
} | tee -a "$OUT/run_info.txt"
git diff HEAD > "$OUT/code_uncommitted.patch"

# shellcheck disable=SC2086
uv run python experiments.py --instances $INSTANCES --seeds $SEEDS \
    --selectors ucb --lns violation --iterations "$ITERS" --workers "$WORKERS" \
    --output "$OUT/violation.csv" --log-dir "$OUT/logs" --resume \
    > "$OUT/violation.out" 2>&1
echo "$(date): violation koniec (kod $?)" | tee -a "$OUT/run_info.txt"

if [ -f "$BASELINE" ]; then
    cp "$BASELINE" "$OUT/baseline_random_none.csv"
else
    echo "UWAGA: brak $BASELINE — summary.md bez par z random / bez LNS." | tee -a "$OUT/run_info.txt"
fi
uv run python scripts/analyze_lns_llm.py "$OUT" > "$OUT/analysis.out" 2>&1
echo "$(date): koniec; wyniki: $OUT/summary.md" | tee -a "$OUT/run_info.txt"
echo "=== Zakończono $(date) ==="
