#!/usr/bin/env python
"""Zgodność naszego ewaluatora z HSEval, ograniczenie po ograniczeniu (DoD etapu 2).

Dla każdej instancji archiwum generuje rozwiązania w kilku reżimach kosztu:

  R0, R1  build_initial, seedy 0 i 1     -- losowe, dużo naruszeń
  G0      build_greedy, seed 0           -- mniej konfliktów
  L0      G0 po krótkim przebiegu solvera -- blisko wykonalnego, małe odchylenia
  U0      R0 z ~15% zdarzeń bez czasu     -- niepełny plan (AssignTime)

Każde rozwiązanie liczy naszym ewaluatorem (`evaluate_constraint_costs`) i
HSEval (`KHEValidator`, tryb `op:report`), po czym porównuje koszt KAŻDEGO
ograniczenia osobno -- zgodność samej sumy mogłaby ukryć dwa znoszące się
błędy. Wynik: tabela na stdout i `results.json` w katalogu wyjściowym; kod
wyjścia 1, jeśli jest choć jedna różnica.

Wymaga obrazu Dockera z HSEval: `docker build -t khe-validator tools/khe`.

    uv run python scripts/verify_evaluator_hseval.py
    uv run python scripts/verify_evaluator_hseval.py BR-SA-00 GR-PA-08 -s 5
"""

import argparse
import dataclasses
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.resolve()))

from src.construct import build_greedy, build_initial
from src.evaluator_ref import evaluate_constraint_costs
from src.lahc import run_lahc
from src.model import Instance, Solution
from src.parser import parse_archive
from src.validator import KHEValidator
from src.xml_writer import extract_instance_archive

ARCHIVE = Path("data/xhstt2014/XHSTT-2014.xml")


def make_solutions(instance: Instance, solver_seconds: float) -> dict[str, Solution]:
    solutions = {
        "R0": build_initial(instance, random.Random(0)),
        "R1": build_initial(instance, random.Random(1)),
        "G0": build_greedy(instance, random.Random(0)),
    }
    solutions["L0"], _ = run_lahc(
        instance,
        solutions["G0"],
        random.Random(0),
        max_iterations=10**9,
        max_seconds=solver_seconds,
    )
    rng = random.Random(7)
    preassigned = {e.id for e in instance.events if e.time_ref is not None}
    solutions["U0"] = dataclasses.replace(
        solutions["R0"],
        events=[
            dataclasses.replace(se, time_ref=None)
            if se.event_ref not in preassigned and rng.random() < 0.15
            else se
            for se in solutions["R0"].events
        ],
    )
    return solutions


def compare(
    instance: Instance, solution: Solution, archive_xml: str, validator: KHEValidator
) -> dict:  # type: ignore[type-arg]
    ours = dict(
        zip(
            (c.id for c in instance.constraints),
            evaluate_constraint_costs(instance, solution),
            strict=True,
        )
    )
    required = {c.id: c.required for c in instance.constraints}
    row: dict = {  # type: ignore[type-arg]
        "ours": [
            sum(v for k, v in ours.items() if required[k]),
            sum(v for k, v in ours.items() if not required[k]),
        ]
    }
    result = validator.validate_solution(archive_xml, solution)
    if not result.is_valid:
        row["hseval_error"] = result.error_message or result.raw_output[-500:]
        return row
    row["hseval"] = [result.infeasibility, result.objective]
    types = {c.id: c.type for c in instance.constraints}
    row["diffs"] = [
        {
            "constraint": cid,
            "type": types.get(cid, "?"),
            "ours": ours.get(cid, 0),
            "hseval": result.constraint_costs.get(cid, 0),
        }
        for cid in sorted(set(ours) | set(result.constraint_costs))
        if ours.get(cid, 0) != result.constraint_costs.get(cid, 0)
    ]
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "instances", nargs="*", help="Id instancji (domyślnie wszystkie)"
    )
    parser.add_argument("-s", "--solver-seconds", type=float, default=15.0)
    parser.add_argument("--out", type=Path, default=Path("data/results/hseval_parity"))
    args = parser.parse_args()

    archive_xml = ARCHIVE.read_text(encoding="utf-8")
    validator = KHEValidator(backend="docker")
    results = []
    for instance in parse_archive(archive_xml):
        if args.instances and instance.id not in args.instances:
            continue
        started = time.time()
        single = extract_instance_archive(archive_xml, instance.id)
        rows = []
        for name, solution in make_solutions(instance, args.solver_seconds).items():
            row = {"instance": instance.id, "solution": name}
            row.update(compare(instance, solution, single, validator))
            rows.append(row)
        results.extend(rows)
        ok = all(r.get("diffs") == [] for r in rows)
        cells = "  ".join(
            f"{r['solution']}:{tuple(r['ours'])}"
            + ("" if r.get("diffs") == [] else f"≠{tuple(r.get('hseval', ('BŁĄD',)))}")
            for r in rows
        )
        print(
            f"{instance.id:10s} {'OK' if ok else 'RÓŻNICE':8s} "
            f"{time.time() - started:5.1f}s  {cells}",
            flush=True,
        )

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(
        json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    bad = [r for r in results if r.get("diffs") != []]
    n_instances = len({r["instance"] for r in results})
    print(
        f"\nZgodnych rozwiązań: {len(results) - len(bad)}/{len(results)} "
        f"na {n_instances} instancjach. Szczegóły: {args.out / 'results.json'}"
    )
    for r in bad:
        detail = r.get("hseval_error") or "; ".join(
            f"{d['constraint']} ({d['type']}): {d['ours']} vs {d['hseval']}"
            for d in r["diffs"][:3]
        )
        print(f"  {r['instance']} {r['solution']}: {detail}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
