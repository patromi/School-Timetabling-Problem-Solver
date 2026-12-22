"""Postęp i wyniki przebiegów scripts/mip_lns.py; działa też w trakcie liczenia.

    uv run python scripts/mip_lns_summary.py data/results/mip_lns_nl03_3d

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
    last, borrowed, moves = None, False, 0
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # half-written last line
            last = entry
            moves += entry["event"] == "move"
            source = entry.get("source")
            borrowed |= source is not None and source != path.stem
    if last is None:
        return None
    instance, lns, seed = path.stem.rsplit("_", 2)
    return {
        "instance": instance,
        "lns": lns,
        "seed": int(seed.removeprefix("seed")),
        "missing": last["best_missing"],
        "soft": last["best_soft"],
        "hours": round(last["elapsed_s"] / 3600, 2),
        "moves": moves,
        "used_shared_plan": borrowed,
    }


def main() -> None:
    folder = Path(sys.argv[1])
    found = [read_run(p) for p in sorted((folder / "logs").glob("*.jsonl"))]
    runs = [r for r in found if r is not None]
    if not runs:
        sys.exit(f"Brak logów w {folder / 'logs'}")
    with (folder / "runs.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(runs[0]))
        writer.writeheader()
        writer.writerows(runs)

    groups = defaultdict(list)
    for r in runs:
        groups[r["instance"], r["lns"]].append(r)
    out = [
        "| instancja | LNS | wykonalne | najlepszy | mediana wykonalnych "
        "| najmniej brakujących grup | godziny | rekord |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for (instance, lns), group in sorted(groups.items()):
        soft = [r["soft"] for r in group if r["missing"] == 0]
        hard, record = RECORDS.get(instance, (0, "?"))
        best = min(soft) if soft else "-"
        middle = round(statistics.median(soft)) if soft else "-"
        out.append(
            f"| {instance} | {lns} | {len(soft)}/{len(group)} | {best} | {middle} "
            f"| {min(r['missing'] for r in group)} "
            f"| {max(r['hours'] for r in group):.1f} | ({hard}, {record}) |"
        )
    text = "\n".join(out) + "\n"
    (folder / "summary.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
