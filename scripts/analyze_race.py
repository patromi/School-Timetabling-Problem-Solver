#!/usr/bin/env python
"""Analiza czwartej rundy strojenia (Iterated F-race, tune_selector.py).

Trzy części, wszystkie z plików w <katalog> (domyślnie data/results/tuning_v4):

1. Przebieg wyścigów: kandydaci, testy Friedmana i eliminacje w iteracjach
   (race_<selektor>_log.jsonl).
2. Wpływ parametrów na wspólnych blokach startowych: każda konfiguracja
   wyścigu przeszła seedy 500 i 501 na 6 instancjach strojenia, więc na tych
   12 blokach można porównać wszystkie konfiguracje bez skrzywienia
   wynikającego z tego, która dłużej przeżyła. Ranga znormalizowana 0..1
   (0 = najlepsza) i odsetek planów wykonalnych w przedziałach parametru.
3. Dogrywka przy 300k: zwycięzcy selektorów na tych samych 60 blokach
   (Friedman, Wilcoxon względem random) i wyniki per instancja.

Użycie:
    uv run python scripts/analyze_race.py [katalog]
"""

import json
import math
import sys
from collections import defaultdict
from itertools import pairwise
from pathlib import Path
from statistics import mean, median

from scipy.stats import friedmanchisquare, rankdata, spearmanr, wilcoxon

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.tune_selector import (  # noqa: E402
    RACE_SELECTORS,
    RACE_SPACES,
    Config,
    Row,
    config_of,
    lex,
    point_from_config,
    read_rows,
)
from src.frace import Param  # noqa: E402

COMMON_SEEDS = (500, 501)
BIN_EDGES = {
    "t0": [1e-4, 1e-3, 3e-3, 1e-2, 3e-2, 0.1],
    "t_end": [0.01, 0.03, 0.1, 0.3, 1, 3, 10],
    "c": [1e-3, 1e-2, 0.1, 1],
    "alpha": [1e-3, 3e-3, 1e-2, 3e-2, 0.2],
    "epsilon": [0.01, 0.03, 0.1, 0.3, 0.5],
    "bonus": [0, 0.33, 0.66, 1],
    "idle": [1500, 4000, 10000, 25000],
}


def race_log(out: Path) -> None:
    print("=== 1. Przebieg wyścigów ===")
    for sel in RACE_SELECTORS:
        path = out / f"race_{sel}_log.jsonl"
        entries = [json.loads(line) for line in path.open(encoding="utf-8")]
        rows = read_rows(out / f"race_{sel}.csv")
        feasible = 100 * sum(r["inf"] == 0 for r in rows) / len(rows)
        n_configs = len({r["config_id"] for r in rows})
        print(
            f"\n{sel}: {len(rows)} przebiegów, {n_configs} konfiguracji, "
            f"wykonalne {feasible:.1f}%"
        )
        for it in sorted({e["iteration"] for e in entries}):
            group = [e for e in entries if e["iteration"] == it]
            start = next(e for e in group if "candidates" in e)
            tests = [e for e in group if "alive" in e]
            with_drop = sum(bool(e["dropped"]) for e in tests)
            survivors = (
                tests[-1]["alive"] - len(tests[-1]["dropped"])
                if tests
                else start["candidates"]
            )
            pvals = " ".join(f"{e['p_friedman']:.2g}" for e in tests)
            print(
                f"  it{it}: kandydaci {start['candidates']:3}, testów "
                f"{len(tests):2}, z eliminacją {with_drop}, ocalało "
                f"{survivors:3}; p: {pvals}"
            )


def _bin_label(prm: Param, value: float) -> str:
    edges = BIN_EDGES[prm.name]
    for lo, hi in pairwise(edges):
        if value < hi or hi == edges[-1]:
            return f"[{lo:g}; {hi:g}]" if hi == edges[-1] else f"[{lo:g}; {hi:g})"
    return f"[{edges[-2]:g}; {edges[-1]:g}]"


def common_blocks(out: Path, selector: str) -> dict[str, dict[tuple[str, int], Row]]:
    """Konfiguracje z kompletem 12 wspólnych bloków startowych."""
    by: dict[str, dict[tuple[str, int], Row]] = defaultdict(dict)
    for r in read_rows(out / f"race_{selector}.csv"):
        if r["seed"] in COMMON_SEEDS:
            by[r["config_id"]][(r["instance"], r["seed"])] = r
    n_blocks = max(len(b) for b in by.values())
    return {c: b for c, b in by.items() if len(b) == n_blocks}


def parameter_effects(out: Path) -> None:
    print("\n=== 2. Wpływ parametrów (wspólne bloki startowe) ===")
    for sel in RACE_SELECTORS:
        full = common_blocks(out, sel)
        cids = list(full)
        keys = sorted(next(iter(full.values())))
        norm_rank: dict[str, list[float]] = defaultdict(list)
        for k in keys:
            values = rankdata([lex(full[c][k]) for c in cids])
            for c, v in zip(cids, values, strict=True):
                norm_rank[c].append(float(v) / len(cids))
        score = {c: mean(norm_rank[c]) for c in cids}
        feas = {c: sum(full[c][k]["inf"] == 0 for k in keys) / len(keys) for c in cids}
        points = {
            c: point_from_config(config_of(next(iter(full[c].values())))) for c in cids
        }
        print(
            f"\n{sel}: {len(cids)} konfiguracji x {len(keys)} bloków "
            "(ranga 0 = najlepsza)"
        )
        for prm in RACE_SPACES[sel]:
            groups: dict[str, list[str]] = defaultdict(list)
            header = f"  {prm.name}"
            if prm.kind == "cat":
                for c in cids:
                    groups[str(points[c][prm.name])].append(c)
            else:
                xs = [float(points[c][prm.name]) for c in cids]
                rho, p = spearmanr(
                    [math.log(x) if prm.log else x for x in xs],
                    [score[c] for c in cids],
                )
                header += f" (Spearman rho = {rho:+.2f}, p = {p:.1g})"
                for c, x in zip(cids, xs, strict=True):
                    groups[_bin_label(prm, x)].append(c)
            print(header)
            if prm.kind == "cat":
                order = sorted(groups)
            else:  # przedziały od najmniejszej wartości
                order = sorted(groups, key=lambda g: float(g[1:].split(";")[0]))
            for g in order:
                cs = groups[g]
                print(
                    f"    {g:16} n={len(cs):3}  ranga "
                    f"{mean(score[c] for c in cs):.2f}  wykonalne "
                    f"{100 * mean(feas[c] for c in cs):5.1f}%"
                )


def final_round(out: Path) -> None:
    print("\n=== 3. Dogrywka: zwycięzcy na wspólnych blokach ===")
    rows = read_rows(out / "race_final.csv")
    best = json.loads((out / "best_config.json").read_text(encoding="utf-8"))
    winner = {sel: Config(**best[sel]).id for sel in RACE_SELECTORS}
    blocks: dict[tuple[str, int], dict[str, Row]] = defaultdict(dict)
    for r in rows:
        blocks[(r["instance"], r["seed"])][r["config_id"]] = r
    ranks: dict[str, list[float]] = {s: [] for s in RACE_SELECTORS}
    for b in blocks.values():
        values = rankdata([lex(b[winner[s]]) for s in RACE_SELECTORS])
        for s, v in zip(RACE_SELECTORS, values, strict=True):
            ranks[s].append(float(v))
    for s in RACE_SELECTORS:
        runs = [b[winner[s]] for b in blocks.values()]
        objs = [r["obj"] for r in runs if r["inf"] == 0]
        print(
            f"  {s:15} ranga {mean(ranks[s]):.3f}  wykonalne "
            f"{sum(r['inf'] == 0 for r in runs)}/{len(runs)}  mediana obj "
            f"(wykonalne) {median(objs) if objs else '-'}"
        )
    print(f"  Friedman p = {friedmanchisquare(*ranks.values()).pvalue:.4f}")
    for s in RACE_SELECTORS[1:]:
        diffs = [a - b for a, b in zip(ranks[s], ranks["random"], strict=True)]
        print(f"  {s} vs random: Wilcoxon p = {wilcoxon(diffs).pvalue:.4f}")
    print("  per instancja: wykonalne/n, mediana inf, mediana obj")
    for inst in sorted({r["instance"] for r in rows}):
        cells = []
        for s in RACE_SELECTORS:
            rs = [
                r for r in rows if r["instance"] == inst and r["config_id"] == winner[s]
            ]
            cells.append(
                f"{s}: {sum(r['inf'] == 0 for r in rs)}/{len(rs)} "
                f"inf {median(r['inf'] for r in rs):g} "
                f"obj {median(r['obj'] for r in rs):g}"
            )
        print(f"    {inst:9} " + " | ".join(cells))


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data/results/tuning_v4"
    race_log(out)
    parameter_effects(out)
    final_round(out)


if __name__ == "__main__":
    main()
