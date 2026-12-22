#!/bin/bash
# Jeden długi przebieg solvera na NL-KP-03: bez MIP i z MIP, ten sam łączny czas.
#
#   bez MIP: solver przez całe EXP_HOURS (70 h), jeden ciągły przebieg;
#   z MIP:   solver przez EXP_START_HOURS (35 h), potem MIP do EXP_HOURS.
#
# Uzupełnia scripts/slurm_mip_lns.sh, gdzie grupa bez MIP startuje w kółko od
# nowa po 5 mln iteracji. Solver chłodzi się tu według czasu, nie iteracji.
# Przebiegi są niezależne do końca: żaden nie bierze planu innego.
#
# 96 przebiegów = 4 LNS × 12 seedów × {bez MIP, z MIP}; 1 przebieg = 1 wątek.
# Limit jednego MIP zależy od seeda jak wcześniej: 60, 300 albo 900 s.
#
# Próba (ok. 15 minut):
#   EXP_HOURS=0.15 EXP_START_HOURS=0.07 EXP_SEEDS="0 1" EXP_OUT=data/results/mip_lns_long_proba \
#   sbatch -A inz_school_tt -t 00:40:00 -c 16 --mem=32G --export=ALL scripts/slurm_mip_lns_long.sh
# Całość (z katalogu repo):
#   sbatch -A inz_school_tt scripts/slurm_mip_lns_long.sh
# Postęp:
#   .venv/bin/python scripts/mip_lns_summary.py data/results/mip_lns_nl03_long
#
# UWAGA: plan solvera zapisuje się dopiero na końcu jego przebiegu. Job
# przerwany wcześniej traci przebiegi bez MIP w całości.

#SBATCH -J mip_long
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=96
#SBATCH --mem=200G
#SBATCH -t 3-00:00:00
#SBATCH -o slurm_mip_long_%j.out
#SBATCH -e slurm_mip_long_%j.err

set -uo pipefail

PROJ="${PROJ:-${SLURM_SUBMIT_DIR:-$PWD}}"
cd "$PROJ" || exit 1

INSTANCE="${EXP_INSTANCE:-NL-KP-03}"
LNS="${EXP_LNS:-none random adaptive violation}"
SEEDS="${EXP_SEEDS:-$(seq -s ' ' 0 11)}"
HOURS="${EXP_HOURS:-70}"
START_HOURS="${EXP_START_HOURS:-35}"
OUT="${EXP_OUT:-data/results/mip_lns_nl03_long}"

# biblioteki numeryczne nie mogą dokładać własnych wątków
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 NUMBA_NUM_THREADS=1

# Bez uv sync: środowisko zostawił slurm_mip_lns.sh i może go używać inny job.
PY=.venv/bin/python
"$PY" -c "import highspy" || { echo "BŁĄD: brak highspy (uv sync --extra mip)" >&2; exit 1; }
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS, uruchom git lfs pull" >&2
    exit 1
fi

mkdir -p "$OUT/out"
note() { echo "$(date): $*" | tee -a "$OUT/run_info.txt"; }
note "start na $(hostname), job ${SLURM_JOB_ID:-lokalnie}, commit $(git rev-parse HEAD)"
note "$INSTANCE; LNS: $LNS; seedy: $SEEDS; godziny: $HOURS; solver przed MIP: $START_HOURS h"
git diff HEAD > "$OUT/code_uncommitted.patch"

# Najpierw jeden krótki przebieg: numba zapisuje skompilowany kod do cache.
"$PY" scripts/mip_lns.py "$INSTANCE" "$OUT/rozgrzewka" --hours 0.02 \
    --start-iterations 2000 > "$OUT/out/rozgrzewka.txt" 2>&1 \
    || { echo "BŁĄD: rozgrzewka, zob. $OUT/out/rozgrzewka.txt" >&2; exit 1; }

run() {  # nazwa logu, LNS, seed, katalog wyników, reszta opcji
    local log="$OUT/out/$1_$2_$3.txt" lns="$2" seed="$3" dir="$4"
    shift 4
    "$PY" scripts/mip_lns.py "$INSTANCE" "$dir" --lns "$lns" --seed "$seed" \
        --hours "$HOURS" "$@" > "$log" 2>&1 || note "BŁĄD: zob. $log"
}

limits=(60 300 900)
for lns in $LNS; do
    for seed in $SEEDS; do
        run bez_mip "$lns" "$seed" "$OUT/bez_mip" --no-mip --start-hours "$HOURS" &
        run mip "$lns" "$seed" "$OUT" --start-hours "$START_HOURS" \
            --mip-seconds "${limits[$(( seed % 3 ))]}" --mip-nodes 1000000 \
            --share-after 1 &
    done
done
note "uruchomione przebiegi: $(jobs -rp | wc -l)"
wait

"$PY" scripts/mip_lns_summary.py "$OUT"
note "koniec; wyniki: $OUT/summary.md, plany: $OUT/xml i $OUT/bez_mip/xml"
