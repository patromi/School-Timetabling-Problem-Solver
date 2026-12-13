#!/bin/bash
# Ablacja: phase-aware heuristic pool vs. brak filtrowania faz — BR-SM-00
#
# Pytanie: czy filtrowanie puli heurystyk wg fazy (soft/hard/both) pomaga?
#
# W wariancie phase_warm:
#   - heurystyki soft (fix_distribute_split, fix_cluster_days) dostępne tylko
#     gdy infeasibility == 0
#   - heurystyki hard (repair_clash) dostępne tylko gdy infeasibility > 0
#   - w fazie soft repair_clash nie zabiera budżetu selektora UCB
#
# W wariancie no_phase_warm (--no-phase):
#   - wszystkie heurystyki dostępne w każdej fazie (phase= ignorowane)
#   - odpowiada zachowaniu sprzed issue#100
#
# Oba warianty startują z tego samego punktu (seed27, obj=115, inf=0):
# solver spędza 100% budżetu na fazie soft.
#
# Referencja: poprzedni warm_5M (main, bez filtrowania) → feas=30/30, min=97, med=115
#
# Użycie:
#   sbatch -A <KONTO> scripts/slurm_phase_ablation.sh
#   EXP_SEEDS="0 1 2" EXP_ITERS=1000000 sbatch -A <KONTO> \
#       --export=ALL scripts/slurm_phase_ablation.sh

#SBATCH -J phase_ablation
#SBATCH -p obl
#SBATCH --nodes=1
#SBATCH --ntasks=30
#SBATCH -t 7:00:00
#SBATCH -o slurm_phase_ablation_%j.out
#SBATCH -e slurm_phase_ablation_%j.err

set -euo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
INSTANCE="BR-SM-00"
SEEDS="${EXP_SEEDS:-$(seq -s' ' 0 29)}"
ITERS="${EXP_ITERS:-5000000}"
WORKERS="${EXP_WORKERS:-15}"

BEST_XML="$PROJ/data/results/br_sm_long/xml_long_1M/BR-SM-00_ucb-discounted_sa-lex_seed27_obj115.xml"
OUT="$PROJ/data/results/phase_ablation"
LOGS="$PROJ/data/logs_phase_ablation"

echo "=== BR-SM-00 ablacja: phase-aware vs no-phase (UCB-disc + SA-lex) ==="
echo "Node      : $(hostname)  ($(nproc) wątków)"
echo "Date      : $(date)"
echo "Job ID    : $SLURM_JOB_ID"
echo "Project   : $PROJ  ($(git -C "$PROJ" rev-parse --short HEAD))"
echo "Instancja : $INSTANCE"
echo "Seedy     : $(echo "$SEEDS" | wc -w)"
echo "Iteracje  : $ITERS"
echo "Workers   : $WORKERS per wariant (łącznie $(( WORKERS * 2 )) równolegle)"
echo "Start XML : $BEST_XML"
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

if [[ ! -f "$BEST_XML" ]]; then
    echo "BŁĄD: brak pliku startowego: $BEST_XML" >&2
    echo "Uruchom najpierw slurm_br_sm_long.sh i pobierz wyniki." >&2
    exit 1
fi

# run_bg NAZWA [argumenty experiments.py...] — startuje w tle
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
        --initial-xml "$BEST_XML" \
        --resume \
        "$@" \
        > "$OUT/${name}.log" 2>&1 &
}

echo "Uruchamiam 2 warianty równolegle (30 przebiegów, 15 workerów per wariant)..."
echo ""

# phase_warm: filtrowanie faz aktywne (domyślne)
run_bg "phase_warm"
pid_phase=$!

# no_phase_warm: bez filtrowania faz (ablacja)
run_bg "no_phase_warm" --no-phase
pid_nophase=$!

echo "  phase_warm    PID=$pid_phase"
echo "  no_phase_warm PID=$pid_nophase"
echo ""
echo "Start: $(date)"

rc=0
for pid_name in "$pid_phase:phase_warm" "$pid_nophase:no_phase_warm"; do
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
echo ""

# Podsumowanie wyników
echo "── Wyniki ablacji phase-aware vs no-phase ──"
uv run python3 - "$OUT" << 'PYEOF'
import sys, csv, numpy as np
from pathlib import Path
from scipy.stats import wilcoxon

out_dir = Path(sys.argv[1])

# Referencja: poprzedni warm_5M (main, bez phase-aware)
ref_csv = Path("data/results/br_sm_warmstart/warm_5M.csv")
variants = [
    ("warm_5M (main ref, no-phase)", ref_csv),
    ("phase_warm  (issue#100)",       out_dir / "phase_warm.csv"),
    ("no_phase_warm (issue#100)",      out_dir / "no_phase_warm.csv"),
]

print(f"  {'Wariant':<32}  {'Wykonal.':>9}  {'obj min':>8}  {'obj med':>8}  {'obj avg':>8}")
print("  " + "-" * 72)

objs_by_variant = {}
for name, path in variants:
    if not path.exists():
        print(f"  {name:<32}  brak pliku")
        continue
    rows = list(csv.DictReader(path.open()))
    if not rows:
        print(f"  {name:<32}  pusty")
        continue
    infs = [int(r["infeasibility_after"]) for r in rows]
    objs = [int(r["objective_after"])     for r in rows]
    feas = sum(1 for x in infs if x == 0)
    objs_f = [o for i, o in zip(infs, objs) if i == 0]
    best_obj = min(objs_f) if objs_f else -1
    med_obj  = float(np.median(objs_f)) if objs_f else float("nan")
    avg_obj  = float(np.mean(objs_f))   if objs_f else float("nan")
    print(f"  {name:<32}  {feas:>3}/{len(rows):<3} ({100*feas/len(rows):>3.0f}%)  "
          f"{best_obj:>8}  {med_obj:>8.1f}  {avg_obj:>8.1f}")
    objs_by_variant[name] = objs_f

# Test Wilcoxona: phase_warm vs no_phase_warm
k1 = "phase_warm  (issue#100)"
k2 = "no_phase_warm (issue#100)"
if k1 in objs_by_variant and k2 in objs_by_variant:
    a, b = objs_by_variant[k1], objs_by_variant[k2]
    n = min(len(a), len(b))
    if n >= 2:
        try:
            stat, p = wilcoxon(a[:n], b[:n], alternative="less")
            print(f"\n  Wilcoxon (phase < no_phase): stat={stat:.1f}  p={p:.4f}")
            stat2, p2 = wilcoxon(a[:n], b[:n])
            print(f"  Wilcoxon (two-sided):        stat={stat2:.1f}  p={p2:.4f}")
        except Exception as e:
            print(f"\n  Wilcoxon: {e}")
PYEOF
