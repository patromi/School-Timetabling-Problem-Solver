#!/bin/bash
# LNS bez LLM i z wyborem fragmentu przez LLM (issue #106) na węźle obl.
# Sam eksperyment: scripts/run_lns_llm_full.sh (opis konfiguracji tam).
#
# Wymaga działającego serwera R1 na hgx2 (scripts/slurm_vllm_r1.sh,
# --served-model-name deepseek-r1); zadanie czeka na niego do 30 min przed
# każdą fazą z LLM. Zlecać z katalogu repo na klastrze:
#   sbatch -A inz_school_tt scripts/slurm_lns_llm_full.sh
# Próba (2 seedy, 20 tys. iteracji, osobny katalog):
#   EXP_SEEDS="0 1" EXP_FRAG_SEEDS="0" EXP_ITERS=20000 \
#   EXP_OUT=data/results/lns_llm_proba sbatch -A inz_school_tt --export=ALL \
#   scripts/slurm_lns_llm_full.sh

#SBATCH -J lns_llm_full
#SBATCH -p obl
# bez --exclusive: cały węzeł bywa niedostępny przez 1-2 zajęte wątki innych
# zadań; liczba workerów idzie z przydzielonych wątków (nadpisz z CLI, np.
# sbatch -c 90 --mem=80G -p pmem ...)
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=250
#SBATCH --mem=96G
#SBATCH -t 13:00:00
#SBATCH -o slurm_lns_llm_full_%j.out
#SBATCH -e slurm_lns_llm_full_%j.err

set -uo pipefail

PROJ="${PROJ:-$SLURM_SUBMIT_DIR}"
cd "$PROJ"

VLLM_HOST="${VLLM_HOST:-hgx2}"
VLLM_PORT="${VLLM_PORT:-8000}"
export OPENAI_BASE_URL="http://${VLLM_HOST}:${VLLM_PORT}/v1"
export OPENAI_MODEL="${VLLM_MODEL:-deepseek-r1}"

# 13 instancji celu (docs/cel_optimum.md) bez LLM; z LLM 4, na których LNS
# był już mierzony (08.12 i 15.12.2026), żeby zmieścić się w przepustowości R1
export EXP_STATIC_INSTANCES="${EXP_STATIC_INSTANCES:-BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11}"
export EXP_LLM_INSTANCES="${EXP_LLM_INSTANCES:-BR-SA-00 GR-PA-08 FI-WP-06 FI-MP-06}"
# fazy LLM po CPUS/6 workerów (najwyżej 40: tyle przebiegów ma faza; czekają
# głównie na R1), faza A (390 przebiegów) dostaje resztę bez 10 wątków dla
# podprocesów sandboksa przy walidacji kodu od LLM
CPUS="${SLURM_CPUS_PER_TASK:-$(nproc)}"
W_LLM_DEFAULT=$(( CPUS / 6 < 40 ? CPUS / 6 : 40 ))
export EXP_W_LLM="${EXP_W_LLM:-$W_LLM_DEFAULT}"
export EXP_W_STATIC="${EXP_W_STATIC:-$(( CPUS - 3 * EXP_W_LLM - 10 ))}"

echo "=== LNS bez LLM / z LLM (PUT cluster) ==="
echo "Node    : $(hostname) ($(nproc) wątków)  Job: $SLURM_JOB_ID"
echo "Project : $PROJ ($(git rev-parse --short HEAD), $(git rev-parse --abbrev-ref HEAD))"
echo "LLM     : $OPENAI_MODEL @ $OPENAI_BASE_URL"
echo "Wątki   : $CPUS (workery: A $EXP_W_STATIC, fazy LLM po $EXP_W_LLM)"
curl -sf -m 10 "$OPENAI_BASE_URL/models" > /dev/null \
    && echo "R1 odpowiada." \
    || echo "UWAGA: R1 jeszcze nie odpowiada; fazy z LLM poczekają do 30 min."

git lfs pull
uv sync
if head -c 200 data/xhstt2014/XHSTT-2014.xml | grep -q "git-lfs"; then
    echo "BŁĄD: XHSTT-2014.xml to wskaźnik LFS — git lfs pull nie zadziałał." >&2
    exit 1
fi

bash scripts/run_lns_llm_full.sh
echo "=== Zakończono $(date) ==="
