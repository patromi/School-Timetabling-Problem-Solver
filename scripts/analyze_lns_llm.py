"""Analiza eksperymentu LNS bez LLM i z LLM (scripts/run_lns_llm_full.sh).

    uv run python scripts/analyze_lns_llm.py data/results/lns_llm_full_2026-12-15

Wynik: <katalog>/summary.md i <katalog>/objective.png. Koszt porównujemy
leksykograficznie (najpierw twarde, potem miękkie). Testy parowane po seedzie:
liczba wygranych/remisów/porażek i test Wilcoxona na różnicy kosztu
spłaszczonego (twarde x 1e6 + miękkie).
"""

import csv
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.stats import wilcoxon

ORDER = ["none", "random", "adaptive", "violation", "seed", "seed+mem", "frag"]
LABEL = {
    "none": "bez LNS",
    "random": "LNS random",
    "adaptive": "LNS adaptive",
    "violation": "LNS violation",
    "seed": "LLM seed",
    "seed+mem": "LLM seed + pamięć",
    "frag": "LLM frag",
}
PAIRS = [
    ("random", "none"),
    ("adaptive", "random"),
    ("violation", "random"),
    ("violation", "none"),
    ("seed", "random"),
    ("seed+mem", "seed"),
    ("seed+mem", "random"),
    ("frag", "random"),
]


def config(row: dict[str, str]) -> str:
    if row["llm_variant"] == "none":
        return row.get("lns") or "none"
    return row["llm_variant"] + ("+mem" if row.get("llm_memory") == "True" else "")


def scalar(row: dict[str, str]) -> int:
    return int(row["infeasibility_after"]) * 1_000_000 + int(row["objective_after"])


def fmt_p(p: float | None) -> str:
    return "—" if p is None else f"{p:.3f}"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    out = Path(sys.argv[1])
    print(f"Pliki: {', '.join(p.name for p in sorted(out.glob('*.csv')))}")
    rows = [
        r
        for path in sorted(out.glob("*.csv"))
        for r in csv.DictReader(path.open(encoding="utf-8"))
    ]
    data: dict[tuple[str, str], dict[int, dict[str, str]]] = defaultdict(dict)
    for r in rows:
        data[(r["instance_id"], config(r))][int(r["seed"])] = r
    instances = sorted({r["instance_id"] for r in rows})
    configs = [c for c in ORDER if any((i, c) in data for i in instances)]

    lines = [f"# LNS bez LLM i z LLM — wyniki ({len(rows)} przebiegów)", ""]
    lines += [
        "Koszt: (twarde, miękkie). Statystyki miękkiego kosztu liczone tylko po "
        "planach wykonalnych. `gap` = miękkie − LB (data/xhstt2014/best_known.csv).",
        "",
    ]
    for inst in instances:
        lines += [
            f"## {inst}",
            "",
            "| konfiguracja | n | wykonalne | mediana | średnia | min | śr. gap "
            "| wywołania LLM | przyjęte | błędy LLM | czas LLM [s] |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for c in configs:
            runs = list(data.get((inst, c), {}).values())
            if not runs:
                continue
            feas = [
                int(r["objective_after"])
                for r in runs
                if r["infeasibility_after"] == "0"
            ]
            gaps = [int(r["gap_to_lb"]) for r in runs if r.get("gap_to_lb")]
            llm = c not in ("none", "random", "adaptive", "violation")

            def avg(key: str, rs: list[dict[str, str]] = runs) -> str:
                return f"{mean(float(r[key]) for r in rs):.1f}"

            lines.append(
                f"| {LABEL[c]} | {len(runs)} | {len(feas)} | "
                f"{median(feas) if feas else '—'} | "
                f"{f'{mean(feas):.1f}' if feas else '—'} | "
                f"{min(feas) if feas else '—'} | "
                f"{f'{mean(gaps):.1f}' if gaps else '—'} | "
                + (
                    f"{avg('llm_calls')} | {avg('llm_accepted')} | "
                    f"{sum(int(r['llm_call_failures']) for r in runs)} | {avg('llm_s')} |"
                    if llm
                    else "— | — | — | — |"
                )
            )
        lines.append("")

    lines += [
        "## Porównania parowane (ten sam seed)",
        "",
        "Wygrana = niższy koszt leksykograficznie. p: test Wilcoxona (dwustronny) "
        "na różnicy kosztu spłaszczonego; — gdy wszystkie pary są równe lub par < 5.",
        "",
        "| porównanie | instancja | par | wygrane | remisy | porażki | mediana różnicy | p |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for a, b in PAIRS:
        pooled: list[int] = []
        for inst in instances + ["razem"]:
            if inst == "razem":
                diffs = pooled
            else:
                da, db = data.get((inst, a), {}), data.get((inst, b), {})
                diffs = [
                    scalar(da[s]) - scalar(db[s]) for s in sorted(set(da) & set(db))
                ]
                pooled += diffs
            if not diffs:
                continue
            nz = [d for d in diffs if d != 0]
            p = wilcoxon(nz).pvalue if len(nz) >= 5 else None
            lines.append(
                f"| {LABEL[a]} vs {LABEL[b]} | {inst} | {len(diffs)} | "
                f"{sum(d < 0 for d in diffs)} | {sum(d == 0 for d in diffs)} | "
                f"{sum(d > 0 for d in diffs)} | {median(diffs):g} | {fmt_p(p)} |"
            )
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))

    ncols = min(4, len(instances))
    nrows = -(-len(instances) // ncols)
    fig, grid = plt.subplots(
        nrows, ncols, figsize=(4.6 * ncols, 5.2 * nrows), squeeze=False
    )
    axes = [a for row in grid for a in row]
    for axis in axes[len(instances) :]:
        axis.axis("off")
    for axis, inst in zip(axes, instances, strict=False):
        present = [c for c in configs if (inst, c) in data]
        values = [
            [
                int(r["objective_after"])
                for r in data[(inst, c)].values()
                if r["infeasibility_after"] == "0"
            ]
            for c in present
        ]
        axis.boxplot(values, showmeans=True)
        axis.set_xticks(range(1, len(present) + 1))
        axis.set_xticklabels(
            [
                f"{LABEL[c]}\n({len(v)}/{len(data[(inst, c)])})"
                for c, v in zip(present, values, strict=True)
            ],
            rotation=45,
            ha="right",
            fontsize=8,
        )
        axis.set_title(inst)
        axis.set_ylabel("koszt miękki (plany wykonalne)")
        axis.grid(axis="y", alpha=0.3)
    iters = {r["iterations_done"] for r in rows}
    fig.suptitle(
        f"Koszt miękki po {max(iters, key=int)} iteracjach; "
        "w nawiasie: wykonalne / wszystkie"
    )
    fig.tight_layout()
    fig.savefig(out / "objective.png", dpi=120)
    print(f"\nZapisano {out / 'summary.md'} i {out / 'objective.png'}")


if __name__ == "__main__":
    main()
