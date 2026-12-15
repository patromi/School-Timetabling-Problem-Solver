#!/bin/bash
# Pełne porównanie LNS bez LLM i z wyborem fragmentu przez LLM (issue #106).
# Na klastrze uruchamia go scripts/slurm_lns_llm_full.sh; lokalnie:
#   bash scripts/run_lns_llm_full.sh        (R1 pod $OPENAI_BASE_URL)
#
# Konfiguracje (UCB z configs/tuned.json, SA, start build_greedy):
#   none      bez LNS                                        } faza A, bez LLM,
#   random    LNS, fragment 4 zasoby x 2 dni                 } STATIC_INSTANCES
#   adaptive  LNS, limit lekcji 8-24 dobierany w trakcie     }
#   seed      LLM wskazuje ziarna, grow_fragment buduje fragment   faza B
#   seed+mem  to samo z pamięcią wyników (--llm-memory)            faza C
#   frag      LLM wybiera cały fragment                            faza D
# Fazy B-D idą na LLM_INSTANCES.
#
# Budżet w iteracjach: wynik zależy tylko od seeda, a nie od obciążenia
# maszyny i kolejności faz. Czas przeszukiwania (bez czasu LLM) jest w
# kolumnie elapsed_s. A, B i D biegną równolegle; C startuje po B, bo jej
# pierwsze wywołanie LLM ma ten sam prompt co w B (pamięć jest jeszcze pusta)
# i bierze odpowiedź z cache: oba warianty zaczynają od tych samych chooserów,
# a różnią się dopiero od drugiego wywołania.
#
# Wznowienie po przerwaniu: to samo polecenie (wszystkie fazy mają --resume).

set -uo pipefail

OUT="${EXP_OUT:-data/results/lns_llm_full_2026-12-15}"
STATIC_INSTANCES="${EXP_STATIC_INSTANCES:-BR-SA-00 GR-PA-08 FI-WP-06 FI-MP-06}"
LLM_INSTANCES="${EXP_LLM_INSTANCES:-BR-SA-00 GR-PA-08 FI-WP-06 FI-MP-06}"
SEEDS="${EXP_SEEDS:-0 1 2 3 4 5 6 7 8 9}"
FRAG_SEEDS="${EXP_FRAG_SEEDS:-0 1 2 3 4}"
ITERS="${EXP_ITERS:-100000}"
PERIOD="${EXP_LLM_PERIOD:-25000}"
W_STATIC="${EXP_W_STATIC:-6}"
W_LLM="${EXP_W_LLM:-12}"
DEADLINE="${EXP_DEADLINE:-14:30}"

export LLM_BACKEND="${LLM_BACKEND:-openai}"
export OPENAI_BASE_URL="${OPENAI_BASE_URL:-http://localhost:8000/v1}"
export OPENAI_MODEL="${OPENAI_MODEL:-deepseek-r1}"
export OPENAI_API_KEY="${OPENAI_API_KEY:-EMPTY}"
export LLM_MAX_TOKENS="${LLM_MAX_TOKENS:-16384}"
export LLM_HTTP_TIMEOUT="${LLM_HTTP_TIMEOUT:-1800}"

mkdir -p "$OUT"
# każda faza ma własny CSV (fazy biegną równolegle jako osobne procesy);
# analyze_lns_llm.py czyta wszystkie *.csv z katalogu
COMMON=(--selectors ucb --iterations "$ITERS" --log-dir "$OUT/logs"
        --llm-dir "$OUT/llm" --resume)
LLM=(--instances $LLM_INSTANCES --lns none --llm-trigger 1 --llm-on-feasible
     --llm-feasible-period "$PERIOD")

{
    echo "start: $(date)  host: $(hostname)"
    echo "commit: $(git rev-parse HEAD) ($(git rev-parse --abbrev-ref HEAD))"
    echo "faza A (bez LLM): $STATIC_INSTANCES"
    echo "fazy B-D (LLM):   $LLM_INSTANCES"
    echo "seedy: $SEEDS (frag: $FRAG_SEEDS), iteracje: $ITERS, LLM co $PERIOD it."
    echo "LLM: $OPENAI_MODEL @ $OPENAI_BASE_URL"
    echo "workery: A $W_STATIC, każda faza LLM $W_LLM"
} | tee -a "$OUT/run_info.txt"
git diff HEAD > "$OUT/code_uncommitted.patch"

note() { echo "$(date): $*" | tee -a "$OUT/run_info.txt"; }

wait_for_llm() {
    local waited=0
    until curl -sf -m 10 "$OPENAI_BASE_URL/models" | grep -q "\"$OPENAI_MODEL\""; do
        if (( waited >= 1800 )); then
            note "LLM ($OPENAI_MODEL) niedostępny od 30 min, pomijam fazę $1"
            return 1
        fi
        sleep 60
        waited=$(( waited + 60 ))
    done
}

phase() {  # nazwa, potem argumenty experiments.py
    local name=$1; shift
    note "faza $name start"
    uv run python experiments.py "${COMMON[@]}" --output "$OUT/$name.csv" "$@" \
        > "$OUT/$name.out" 2>&1
    note "faza $name koniec (kod $?)"
}

# analiza na tym, co już jest, o godzinie $DEADLINE: wynik jest gotowy nawet
# wtedy, gdy ostatnia faza jeszcze trwa; pełna analiza i tak na końcu
(
    secs=$(( $(date -d "$DEADLINE" +%s) - $(date +%s) ))
    if (( secs > 0 )); then
        sleep "$secs"
        uv run python scripts/analyze_lns_llm.py "$OUT" > "$OUT/analysis_deadline.out" 2>&1
        note "analiza na termin ($DEADLINE) zapisana w $OUT/summary.md"
    fi
) &

phase A_bez_llm --instances $STATIC_INSTANCES --lns none random adaptive \
    --llm-variants none --seeds $SEEDS --workers "$W_STATIC" &
PID_A=$!

PID_D=""
if wait_for_llm D_frag; then
    phase D_frag "${LLM[@]}" --llm-variants frag --seeds $FRAG_SEEDS \
        --workers "$W_LLM" &
    PID_D=$!
fi

wait_for_llm B_seed && phase B_seed "${LLM[@]}" --llm-variants seed \
    --seeds $SEEDS --workers "$W_LLM"
wait_for_llm C_seed_mem && phase C_seed_mem "${LLM[@]}" --llm-variants seed \
    --llm-memory --seeds $SEEDS --workers "$W_LLM"

wait "$PID_A"
[[ -n "$PID_D" ]] && wait "$PID_D"
uv run python scripts/analyze_lns_llm.py "$OUT" > "$OUT/analysis.out" 2>&1
note "koniec; wyniki: $OUT/summary.md, $OUT/objective.png"
