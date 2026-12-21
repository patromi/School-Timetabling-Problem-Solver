#!/bin/bash
# Długie przebiegi: LNS random vs bez LNS, 5 mln iteracji, 13 instancji celu.
#
# Pytania: czy LNS dalej poprawia plan przy długim budżecie (czy tylko szybciej
# dochodzi do tego samego), ile brakuje do dolnego ograniczenia (best_known.csv)
# i czy długi przebieg daje plan wykonalny na BR-SM-00, FI-PB-98, KS-PR-11,
# ZA-LW-09 (po 100 tys. it. 0/30), gdzie dopiero wtedy włącza się LNS.
# LNS random, bo adaptive przegrał z nim 20/11/39 (lns_llm_full_2026-12-15).
#
# 130 przebiegów LNS (10 seedów) + 65 bez LNS (5 seedów) = 195, wszystkie naraz.
# Szacunek (×50 z przebiegów na 100 tys. it.): większość 3-15 h, GR-P3-10 i
# KS-PR-11 ok. 24 h, IT-I4-96 do ok. 40 h -> limit 3 doby.
#
# Zlecenie (z katalogu repo):
#   sbatch -A inz_school_tt scripts/slurm_lns_long.sh
# Próba (2 instancje, 1 seed, 20 tys. it., osobny katalog):
#   EXP_INSTANCES="BR-SA-00 GR-PA-08" EXP_SEEDS_LNS="0" EXP_SEEDS_NONE="0" \
#   EXP_ITERS=20000 EXP_OUT=data/results/lns_long_proba \
#   sbatch -A inz_school_tt -t 01:00:00 --export=ALL scripts/slurm_lns_long.sh

#SBATCH -J lns_long
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=200
#SBATCH --mem=96G
#SBATCH -t 3-00:00:00
#SBATCH -o slurm_lns_long_%j.out
#SBATCH -e slurm_lns_long_%j.err

set -uo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
cd "$PROJ"

INSTANCES="${EXP_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
SEEDS_LNS="${EXP_SEEDS_LNS:-0 1 2 3 4 5 6 7 8 9}"
SEEDS_NONE="${EXP_SEEDS_NONE:-0 1 2 3 4}"
ITERS="${EXP_ITERS:-5000000}"
OUT="${EXP_OUT:-data/results/lns_long_5M}"

# 1 przebieg = 1 proces = 1 wątek: experiments.py uruchamia każdy przebieg
# w osobnym procesie (ProcessPoolExecutor, workerów tyle, ile przebiegów),
# a biblioteki numeryczne nie mogą dokładać własnych wątków
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1

n_inst=$(wc -w <<< "$INSTANCES")
W_LNS=$(( n_inst * $(wc -w <<< "$SEEDS_LNS") ))
W_NONE=$(( n_inst * $(wc -w <<< "$SEEDS_NONE") ))

echo "=== LNS random vs bez LNS, długie przebiegi (PUT cluster) ==="
echo "Node    : $(hostname) ($(nproc) wątków)  Job: ${SLURM_JOB_ID:-lokalnie}"
echo "Project : $PROJ ($(git rev-parse --short HEAD), $(git rev-parse --abbrev-ref HEAD))"
echo "Iteracje: $ITERS  przebiegi: LNS $W_LNS, bez LNS $W_NONE (każdy na 1 wątku, wszystkie naraz)"
CPUS="${SLURM_CPUS_PER_TASK:-$(nproc)}"
if (( W_LNS + W_NONE > CPUS )); then
    echo "UWAGA: $(( W_LNS + W_NONE )) przebiegów > $CPUS wątków — część poczeka w kolejce."
fi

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
    echo "seedy LNS: $SEEDS_LNS; seedy bez LNS: $SEEDS_NONE; iteracje: $ITERS"
} | tee -a "$OUT/run_info.txt"
git diff HEAD > "$OUT/code_uncommitted.patch"

note() { echo "$(date): $*" | tee -a "$OUT/run_info.txt"; }

# osobny CSV na konfigurację (dwa procesy naraz); --resume pomija przebiegi,
# które już są w CSV, więc ponowne zlecenie dokończy przerwany eksperyment
run() {  # nazwa, seedy, workery, potem argumenty experiments.py
    local name=$1 seeds=$2 workers=$3
    shift 3
    note "$name start"
    # shellcheck disable=SC2086
    uv run python experiments.py --instances $INSTANCES --seeds $seeds \
        --selectors ucb --iterations "$ITERS" --workers "$workers" \
        --output "$OUT/$name.csv" --log-dir "$OUT/logs" --resume "$@" \
        > "$OUT/$name.out" 2>&1
    note "$name koniec (kod $?)"
}

run lns_random "$SEEDS_LNS" "$W_LNS" --lns random &
run bez_lns "$SEEDS_NONE" "$W_NONE" --lns none &
wait

uv run python scripts/analyze_lns_llm.py "$OUT" > "$OUT/analysis.out" 2>&1
note "koniec; wyniki: $OUT/summary.md"
echo "=== Zakończono $(date) ==="
