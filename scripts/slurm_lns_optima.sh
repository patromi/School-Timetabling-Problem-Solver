#!/bin/bash
# Powtórka najlepszych przebiegów LNS random (5 mln it.) z zapisem planów.
#
# Job 1208098 (lns_long_5M) doszedł do optimum na FI-PB-98 (seedy 0, 2, 3, 4)
# i IT-I4-96 (seed 1), ale nie zapisał planów. Ten skrypt liczy te same seedy
# z --save-xml, na ewaluatorze i LNS w Numbie, i porównuje koszt z tamtym
# jobem. Przy okazji powtarza najlepszy seed na 5 innych instancjach.
#
# Zgodność trajektorii sprawdzona lokalnie na początku przebiegów BR-SA-00,
# GR-PA-08, FI-PB-98 (seed 0) i IT-I4-96 (seed 1): te same new_best co w logach.
#
# Zlecenie (z katalogu repo, gałąź issue#108-numba-lns):
#   sbatch -A inz_school_tt scripts/slurm_lns_optima.sh
# Inne przebiegi (instancja:seed:oczekiwany koszt miękki, "-" = nieznany):
#   EXP_RUNS="FI-PB-98:0:0" sbatch -A inz_school_tt --export=ALL scripts/slurm_lns_optima.sh
#
# Potem lokalnie, z włączonym Dockerem:
#   uv run python scripts/verify_saved_xml.py data/results/lns_optima/xml

#SBATCH -J lns_optima
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=10
#SBATCH --mem=32G
#SBATCH -t 12:00:00
#SBATCH -o slurm_lns_optima_%j.out
#SBATCH -e slurm_lns_optima_%j.err

set -uo pipefail

PROJ="${PROJ:-${SLURM_SUBMIT_DIR:-$PWD}}"
cd "$PROJ" || exit 1

RUNS="${EXP_RUNS:-FI-PB-98:0:0 FI-PB-98:2:0 FI-PB-98:3:0 FI-PB-98:4:0 IT-I4-96:1:27 GR-PA-08:1:5 GR-P3-10:1:6 FI-WP-06:5:3 FI-MP-06:1:85 BR-SN-00:2:154}"
# budżet wyznacza chłodzenie SA: inna liczba iteracji = inny przebieg
ITERS="${EXP_ITERS:-5000000}"
OUT="${EXP_OUT:-data/results/lns_optima}"

# 1 przebieg = 1 proces = 1 wątek
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 NUMBA_NUM_THREADS=1

if [ ! -f src/lns_numba.py ]; then
    echo "BŁĄD: brak src/lns_numba.py — przełącz na issue#108-numba-lns." >&2
    exit 1
fi
git lfs pull
uv sync || exit 1
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi

mkdir -p "$OUT/xml" "$OUT/csv"
note() { echo "$(date): $*" | tee -a "$OUT/run_info.txt"; }
note "start na $(hostname), job ${SLURM_JOB_ID:-lokalnie}, commit $(git rev-parse HEAD)"
note "przebiegi: $RUNS; iteracje: $ITERS"
git diff HEAD > "$OUT/code_uncommitted.patch"

run() {  # instancja, seed, iteracje, katalog
    uv run --no-sync python experiments.py --instances "$1" --seeds "$2" \
        --selectors ucb --lns random --evaluation numba --iterations "$3" \
        --workers 1 --save-xml "$4/xml" --output "$4/csv/$1_seed$2.csv" \
        --log-dir "$4/logs" --resume > "$4/csv/$1_seed$2.out" 2>&1
}

# jedna kompilacja JIT do cache, zanim ruszą przebiegi równoległe
WARM=$(mktemp -d)
mkdir -p "$WARM/csv"
run BR-SA-00 0 3000 "$WARM" || { cat "$WARM"/csv/*.out >&2; exit 1; }
rm -rf "$WARM"
note "kompilacja JIT gotowa"

for spec in $RUNS; do
    IFS=: read -r inst seed _ <<< "$spec"
    (run "$inst" "$seed" "$ITERS" "$OUT"; note "$inst seed $seed koniec (kod $?)") &
done
wait

# koszt kontra job 1208098
uv run --no-sync python - "$OUT" $RUNS <<'PY' | tee "$OUT/porownanie.txt"
import csv
import sys
from pathlib import Path

out = Path(sys.argv[1])
for spec in sys.argv[2:]:
    inst, seed, expected = spec.split(":")
    path = out / "csv" / f"{inst}_seed{seed}.csv"
    rows = list(csv.DictReader(path.open(encoding="utf-8"))) if path.exists() else []
    if not rows:
        print(f"{inst} seed {seed}: BRAK WYNIKU (zob. {path.with_suffix('.out')})")
        continue
    r = rows[-1]
    cost = (int(r["infeasibility_after"]), int(r["objective_after"]))
    ok = "" if expected == "-" else "ZGODNY" if cost == (0, int(expected)) else "INNY"
    xml = len(list((out / "xml").glob(f"{inst}_*_seed{int(seed):02d}_obj{cost[1]}.xml")))
    print(
        f"{inst} seed {seed}: {cost}, oczekiwany (0, {expected}) {ok}, "
        f"{float(r['elapsed_s']) / 3600:.2f} h, XML: {'jest' if xml else 'BRAK'}"
    )
PY
note "koniec; plany: $OUT/xml, porównanie: $OUT/porownanie.txt"
