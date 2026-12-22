"""Postęp i wyniki przebiegów scripts/mip_lns.py; działa też w trakcie liczenia.

    uv run python scripts/mip_lns_summary.py data/results/mip_lns_nl03_v2

Zapisuje runs.csv (jeden wiersz na przebieg) i summary.md w katalogu wyników.
Sam plan sprawdza HSEval: scripts/verify_saved_xml.py <katalog>/xml.
"""

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

# rekordy z tabeli z 12.2026: (naruszenia twarde, koszt miękki)
RECORDS = {
    "NL-KP-03": (0, 101),
    "NL-KP-05": (0, 393),
    "NL-KP-09": (0, 430),
    "UK-SP-06": (2, 604),
}


def read_run(path: Path) -> dict[str, object] | None:
    last, half, borrowed, moves, mip_s = None, None, False, 0, None
    start, start_hours = None, None
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # half-written last line
            if entry["event"] == "solver":
                continue  # the start plan is still being built
            last = entry
            start = entry.get("start_iterations", start)
            start_hours = entry.get("start_hours", start_hours)
            mip_s = entry.get("mip_s", mip_s)
            if entry["elapsed_s"] <= entry["budget_s"] / 2:
                half = entry
            moves += entry["event"] == "move"
            source = entry.get("source")
            borrowed |= source is not None and source != path.stem
    if last is None:
        return None
    instance, lns, seed = path.stem.rsplit("_", 2)
    return {
        "instance": instance,
        "lns": lns,
        "mip_s": mip_s,
        "start_iterations": start if start_hours is None else None,
        "start_hours": start_hours,
        "seed": int(seed.removeprefix("seed")),
        "missing": last["best_missing"],
        "soft": last["best_soft"],
        # before runs may take each other's plans
        "missing_half": half["best_missing"] if half else None,
        "soft_half": half["best_soft"] if half else None,
        "hours": round(last["elapsed_s"] / 3600, 2),
        "moves": moves,
        "used_shared_plan": borrowed,
    }


def main() -> None:
    folder = Path(sys.argv[1])
    logs = [*folder.glob("logs/*.jsonl"), *folder.glob("bez_mip/logs/*.jsonl")]
    found = [read_run(p) for p in sorted(logs)]
    runs = [r for r in found if r is not None]
    print(f"Przebiegi: {len(found)}, z planem startowym: {len(runs)}")
    if not runs:
        sys.exit("Żaden przebieg nie ma jeszcze planu startowego.")
    with (folder / "runs.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(runs[0]))
        writer.writeheader()
        writer.writerows(runs)

    groups = defaultdict(list)
    for r in runs:
        if r["start_hours"] is not None:
            start_name = f"{r['start_hours']:g} h"
        else:
            start_name = f"{r['start_iterations']:,} it.".replace(",", " ")
        groups[
            r["instance"], "tak" if r["mip_s"] else "nie", start_name, r["lns"]
        ].append(r)
    out = [
        "| instancja | MIP | start | LNS | wykonalne "
        "| najlepszy | mediana wykonalnych "
        "| mediana w połowie czasu "
        "| najmniej brakujących grup | godziny | rekord |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for (instance, mip, start, lns), group in sorted(groups.items()):
        soft = [r["soft"] for r in group if r["missing"] == 0]
        early = [r["soft_half"] for r in group if r["missing_half"] == 0]
        middle_early = round(statistics.median(early)) if early else "-"
        hard, record = RECORDS.get(instance, (0, "?"))
        best = min(soft) if soft else "-"
        middle = round(statistics.median(soft)) if soft else "-"
        out.append(
            f"| {instance} | {mip} | {start} | {lns} | {len(soft)}/{len(group)} "
            f"| {best} | {middle} "
            f"| {middle_early} "
            f"| {min(r['missing'] for r in group)} "
            f"| {max(r['hours'] for r in group):.1f} | ({hard}, {record}) |"
        )
    text = "\n".join(out) + "\n"
    (folder / "summary.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
