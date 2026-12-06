#!/usr/bin/env python
"""Audyt kodu heurystyk od LLM-a: walidacja 4-stopniowa i próba w pętli solvera.

Wejście: pliki `.py` z kodem heurystyk, katalogi z nimi albo pliki cache
odpowiedzi LLM (`llm_cache.jsonl`, pole "content"). Kod z odpowiedzi jest
wyciągany jak w pipeline (pool._extract_code), duplikaty są pomijane.

Dla każdej instancji (start zachłanny, seed 0) każdy kod przechodzi
validator.validate, a każdy zaakceptowany działa potem `--iterations`
iteracji w run_lahc razem z pulą ręczną, w trybie evaluation="verify"
(koszt przyrostowy porównywany z pełnym po każdym ruchu). Wymagane: żaden
wyjątek nie wychodzi z run_lahc (strażnik ma zamienić każdy błąd heurystyki
na nieudany ruch). Kod wyjścia 1, jeśli któryś przebieg padł.

Użycie:
    uv run python scripts/audit_llm_corpus.py tests/fixtures/llm_corpus
    uv run python scripts/audit_llm_corpus.py data/results/exp_l1_llm/llm_cache.jsonl \\
        --instances BR-SA-00 GR-PA-08 --iterations 3000
"""

import argparse
import hashlib
import json
import random
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.construct import build_greedy  # noqa: E402
from src.heuristics import MANUAL_HEURISTICS  # noqa: E402
from src.lahc import RunStats, run_lahc  # noqa: E402
from src.llm import validator  # noqa: E402
from src.llm.pool import _extract_code  # noqa: E402
from src.parser import parse_archive  # noqa: E402
from src.selectors import UCBSelector  # noqa: E402

ARCHIVE = ROOT / "data/xhstt2014/XHSTT-2014.xml"


def load_corpus(paths: list[Path]) -> dict[str, tuple[str, str]]:
    """id -> (source label, code)."""
    corpus: dict[str, tuple[str, str]] = {}

    def add(label: str, code: str) -> None:
        code = code.strip()
        if code:
            corpus.setdefault(hashlib.sha256(code.encode()).hexdigest()[:12], (label, code))

    for path in paths:
        files = sorted(path.glob("*.py")) if path.is_dir() else [path]
        for f in files:
            if f.suffix == ".jsonl":
                for n, line in enumerate(f.open(encoding="utf-8")):
                    try:
                        add(f"{f.name}:{n + 1}", _extract_code(json.loads(line)["content"]))
                    except (json.JSONDecodeError, KeyError, TypeError):
                        continue
            else:
                add(f.name, f.read_text(encoding="utf-8"))
    return corpus


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--instances", nargs="+", default=["BR-SA-00", "GR-PA-08"])
    parser.add_argument("--iterations", type=int, default=2000)
    args = parser.parse_args()

    corpus = load_corpus(args.paths)
    print(f"Korpus: {len(corpus)} unikalnych heurystyk")
    instances = {i.id: i for i in parse_archive(ARCHIVE.read_text(encoding="utf-8-sig"))}
    crashed = 0
    for inst_id in args.instances:
        instance = instances[inst_id]
        initial = build_greedy(instance, random.Random(0))
        steps: Counter[str] = Counter()
        print(f"\n=== {inst_id} ===")
        for h_id, (label, code) in sorted(corpus.items(), key=lambda kv: kv[1][0]):
            started = time.monotonic()
            result, heuristic = validator.validate(
                code, f"llm_{h_id}", instance, initial, list(MANUAL_HEURISTICS), seed=0
            )
            took = time.monotonic() - started
            verdict = "OK" if result.passed else f"krok {result.step_failed}"
            steps[verdict] += 1
            line = f"  {label:42} {verdict:7} {took:5.1f}s"
            if not result.passed:
                print(f"{line}  {result.error.strip().splitlines()[-1][:90]}")
                continue
            assert heuristic is not None
            stats = RunStats()
            selector = UCBSelector()
            pool = [*MANUAL_HEURISTICS, heuristic]
            selector.add_heuristic(heuristic)
            started = time.monotonic()
            try:
                run_lahc(
                    instance,
                    initial,
                    random.Random(1),
                    max_iterations=args.iterations,
                    heuristics=pool,
                    selector=selector,
                    evaluation="verify",
                    stats=stats,
                )
                outcome = (
                    f"pętla {time.monotonic() - started:5.1f}s, błędy "
                    f"{stats.llm_runtime_errors}, usunięta {stats.llm_heuristics_dropped}"
                )
            except Exception:
                crashed += 1
                outcome = "PĘTLA PADŁA: " + traceback.format_exc().splitlines()[-1]
            print(f"{line}  {outcome}")
        print(f"  podsumowanie: {dict(steps)}")
    print(f"\nPrzebiegi, które padły: {crashed}")
    return 1 if crashed else 0


if __name__ == "__main__":
    sys.exit(main())
