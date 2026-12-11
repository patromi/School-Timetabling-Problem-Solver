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
#SBATCH -t 1:30:00
#SBATCH -o slurm_diagnose_br_sm_%j.out
#SBATCH -e slurm_diagnose_br_sm_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-300000}"

# 4 warianty × 30 seedów = 120 przebiegów równolegle.
# 256 wątków → 30 procesów na wariant, 4 warianty jednocześnie = 120 procesów.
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

# run_bg NAZWA [argumenty experiments.py...] — startuje w tle; $! to PID
# Wywołuj BEZ $() żeby proces był dzieckiem tego shella, nie subshellu.
run_bg() {
    local name="$1"
    shift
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
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 4 warianty równolegle (łącznie 120 przebiegów na 256 wątkach)..."
echo ""

run_bg "baseline" --exclude-heuristic repair_clash;  pid_baseline=$!
run_bg "repair";                                      pid_repair=$!
run_bg "hot" --sa-lex-p0-hard 0.40 \
             --exclude-heuristic repair_clash;        pid_hot=$!
run_bg "hot_repair" --sa-lex-p0-hard 0.40;           pid_hot_repair=$!

echo "  baseline   PID=$pid_baseline"
echo "  repair     PID=$pid_repair"
echo "  hot        PID=$pid_hot"
echo "  hot_repair PID=$pid_hot_repair"
echo ""
echo "Start: $(date)"

# Czekaj na wszystkie i zbierz kody wyjścia
rc=0
for pid_name in "$pid_baseline:baseline" "$pid_repair:repair" \
                "$pid_hot:hot" "$pid_hot_repair:hot_repair"; do
    pid="${pid_name%%:*}"
    name="${pid_name##*:}"
    if wait "$pid"; then
        echo "  ✓ $name — zakończony $(date +%H:%M)"
    else
        echo "  ✗ $name — BŁĄD (kod $?) $(date +%H:%M)" >&2
        rc=1
    fi
done

echo ""
echo "=== Zakończono $(date) ==="
[[ $rc -ne 0 ]] && echo "UWAGA: co najmniej jeden wariant zakończył się błędem." >&2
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
