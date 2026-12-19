#!/bin/bash
# Jednorazowe przygotowanie węzła dostępowego klastra PUT przed zleceniem
# benchmarku zewnętrznego (sbatch scripts/slurm_benchmark_external.sh).
#
# Uruchom na login node (gdzie jest dostęp do sieci / kompilatora):
#   bash scripts/setup_benchmark_cluster.sh

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

echo "=== Przygotowanie środowiska benchmarku zewnętrznego (PUT cluster) ==="
echo "Maszyna : $(hostname)"
echo "Repo    : $REPO_DIR"
echo "Data    : $(date)"
echo ""

if ! command -v uv &>/dev/null; then
    echo "Instaluję uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
echo "uv: $(uv --version)"

if command -v git-lfs &>/dev/null; then
    git lfs pull
else
    echo "UWAGA: brak git-lfs — upewnij się, że data/xhstt2014/XHSTT-2014.xml nie jest wskaźnikiem LFS." >&2
fi

if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: data/xhstt2014/XHSTT-2014.xml jest wskaźnikiem LFS." >&2
    exit 1
fi

echo "Synchronizuję zależności Python (uv sync)..."
uv python install 3.12 || true
uv sync

echo "Kompiluję KHE 2025 + HSEval (tools/khe/bin/{khe,hseval})..."
make -C tools/khe build

echo "Kompiluję GOAL / itcgoal (tools/itcgoal/bin/goal)..."
make -C tools/itcgoal build

echo "Pobieram i weryfikuję w HSEval wyniki literaturowe XHSTT-2014 (~2 MB)..."
uv run python scripts/fetch_xhstt_baselines.py

echo ""
echo "Szybki test narzędzi..."
./tools/khe/bin/hseval -v 2>&1 | head -n 3 || true
test -x tools/khe/bin/khe
test -x tools/khe/bin/hseval
test -x tools/itcgoal/bin/goal
test -s benchmarks/xhstt2014_baselines.csv

echo ""
echo "=== Setup benchmarku zakończony ==="
echo "Zleć pełny benchmark na partycji obl:"
echo "  sbatch -A <KONTO> scripts/slurm_benchmark_external.sh"
echo "Albo szybki test (~2 min):"
echo "  BENCH_SHORT=1 BENCH_PREFIX=smoke sbatch -A <KONTO> --export=ALL scripts/slurm_benchmark_external.sh"
