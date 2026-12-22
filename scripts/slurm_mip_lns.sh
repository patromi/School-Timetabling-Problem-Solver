#!/bin/bash
# Próba pobicia rekordu NL-KP-03 (101): solver z LNS + LNS z MIP, do 3 dób.
#
# Każdy przebieg (scripts/mip_lns.py) buduje plan solverem z jednym z czterech
# LNS (none, random, adaptive, violation), a potem do końca czasu poprawia go
# przez MIP i krótkie przebiegi solvera. Limit na jeden MIP zależy od seeda:
# 60 s, 300 s albo 900 s (seed mod 3), bo przy koszcie ok. 3000 małe fragmenty
# nie dawały już poprawy, a duże potrzebują minut.
# Pierwsza połowa czasu: przebiegi niezależne, więc można porównywać LNS.
# Druga połowa: przebieg w stagnacji może wziąć jeden z 5 najlepszych planów.
#
# 192 przebiegi = 4 LNS × 48 seedów; 1 przebieg = 1 proces = 1 wątek.
#
# Próba (kilkanaście minut):
#   EXP_HOURS=0.15 EXP_START_ITERS=5000 EXP_SEEDS="0 1 2" \
#   EXP_OUT=data/results/mip_lns_proba \
#   sbatch -A inz_school_tt -t 00:40:00 -c 12 --mem=32G --export=ALL scripts/slurm_mip_lns.sh
# Całość (z katalogu repo):
#   sbatch -A inz_school_tt scripts/slurm_mip_lns.sh
# Postęp w trakcie:
#   uv run python scripts/mip_lns_summary.py data/results/mip_lns_nl03_3d
# Inne instancje, które obsługuje model: EXP_INSTANCES="NL-KP-05 NL-KP-09 UK-SP-06"
# (przebiegów jest instancje × LNS × seedy, dobierz EXP_SEEDS do 192 wątków).
# Ponowne zlecenie z tym samym EXP_OUT wznawia przebiegi z zapisanego stanu;
# większe EXP_HOURS (łączny czas, razem z wcześniejszym) je przedłuża.

#SBATCH -J mip_lns
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=192
#SBATCH --mem=400G
#SBATCH -t 3-00:00:00
#SBATCH -o slurm_mip_lns_%j.out
#SBATCH -e slurm_mip_lns_%j.err

set -uo pipefail

PROJ="${PROJ:-${SLURM_SUBMIT_DIR:-$PWD}}"
cd "$PROJ" || exit 1

LNS="${EXP_LNS:-none random adaptive violation}"
INSTANCES="${EXP_INSTANCES:-NL-KP-03}"
SEEDS="${EXP_SEEDS:-$(seq -s ' ' 0 47)}"
HOURS="${EXP_HOURS:-70}"
START_ITERS="${EXP_START_ITERS:-300000}"
OUT="${EXP_OUT:-data/results/mip_lns_nl03_3d}"

# biblioteki numeryczne nie mogą dokładać własnych wątków
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 NUMBA_NUM_THREADS=1

git lfs pull
uv sync --extra mip || exit 1
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi
PY=.venv/bin/python
"$PY" -c "import highspy" || { echo "BŁĄD: brak highspy" >&2; exit 1; }

mkdir -p "$OUT/out"
note() { echo "$(date): $*" | tee -a "$OUT/run_info.txt"; }
note "start na $(hostname), job ${SLURM_JOB_ID:-lokalnie}, commit $(git rev-parse HEAD)"
note "instancje: $INSTANCES; LNS: $LNS; seedy: $SEEDS; godziny: $HOURS; start: $START_ITERS it."
git diff HEAD > "$OUT/code_uncommitted.patch"

# Jeden krótki przebieg najpierw: numba zapisuje skompilowany kod do cache,
# inaczej wszystkie procesy kompilowałyby to samo naraz.
"$PY" scripts/mip_lns.py NL-KP-03 "$OUT/rozgrzewka" --hours 0.02 \
    --start-iterations 2000 > "$OUT/out/rozgrzewka.txt" 2>&1 \
    || { echo "BŁĄD: rozgrzewka, zob. $OUT/out/rozgrzewka.txt" >&2; exit 1; }

run() {  # instancja, LNS, seed
    local limits=(60 300 900)
    local mip=${limits[$(( $3 % 3 ))]}
    "$PY" scripts/mip_lns.py "$1" "$OUT" --lns "$2" --seed "$3" \
        --hours "$HOURS" --start-iterations "$START_ITERS" \
        --mip-seconds "$mip" --mip-nodes 1000000 \
        > "$OUT/out/$1_$2_$3.txt" 2>&1 \
        || note "BŁĄD: $1 $2 seed $3 (zob. out/$1_$2_$3.txt)"
}

for lns in $LNS; do
    for instance in $INSTANCES; do
        for seed in $SEEDS; do run "$instance" "$lns" "$seed" & done
    done
done
note "uruchomione przebiegi: $(jobs -rp | wc -l)"
wait

"$PY" scripts/mip_lns_summary.py "$OUT"
note "koniec; wyniki: $OUT/summary.md, plany: $OUT/xml"
