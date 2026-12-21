"""Wykresy do eksperymentu LNS bez LLM / z LLM (scripts/slurm_lns_llm_full.sh).

Użycie: uv run python scripts/plot_lns_llm_full.py data/results/lns_llm_full_2026-12-15

Zapisuje PNG do <katalog>/wykresy/:
  1_wykonalnosc.png   — ile przebiegów doszło do planu wykonalnego (13 instancji)
  2_lns_vs_bez.png    — koszt miękki: bez LNS / random / adaptive
  3_llm.png           — koszt miękki: random / seed / seed+pamięć / frag
  4_pary.png          — wygrane / remisy / porażki w parach (ten sam seed)
  5_udzial_lns.png    — udział LNS w wywołaniach i skuteczność jednego wywołania
  6_rowny_czas.png    — LNS ucięty do czasu przebiegu bez LNS
  7_zbieznosc.png     — mediana najlepszego kosztu w funkcji iteracji
"""

from __future__ import annotations

import csv
import json
import re
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# kolor = konfiguracja (stały na wszystkich wykresach); paleta referencyjna
# skilla dataviz, sloty 1-5 w ustalonej kolejności; wariant bazowy szary
CFG = {
    "none": ("bez LNS", "#8c8c8c"),
    "random": ("LNS random", "#257de0"),
    "adaptive": ("LNS adaptive", "#f47230"),
    "seed": ("LLM seed", "#00b894"),
    "seed+mem": ("LLM seed + pamięć", "#f2a600"),
    "frag": ("LLM frag", "#ee7fac"),
}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"
STATIC = ("none", "random", "adaptive")
LLM_CFGS = ("random", "seed", "seed+mem", "frag")
LLM_INST = ("BR-SA-00", "GR-PA-08", "FI-WP-06", "FI-MP-06")
LOG_RE = re.compile(r"(.+?)_ucb_(?:(lns-\w+?|llm-\w+?)_)?sa_seed(\d+)\.jsonl")
LOG_CFG = {
    None: "none",
    "lns-random": "random",
    "lns-adaptive": "adaptive",
    "llm-seed": "seed",
    "llm-seed_mem": "seed+mem",
    "llm-frag": "frag",
}

plt.rcParams.update(
    {
        "font.size": 10,
        "axes.edgecolor": GRID,
        "axes.labelcolor": TEXT2,
        "xtick.color": TEXT2,
        "ytick.color": TEXT2,
        "axes.titlesize": 11,
        "axes.titlecolor": TEXT,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "axes.grid.axis": "y",
        "grid.color": GRID,
        "grid.linewidth": 0.8,
        "axes.axisbelow": True,
        "savefig.dpi": 160,
        "savefig.bbox": "tight",
        "savefig.facecolor": "white",
    }
)


def cfg_of(row: dict[str, str]) -> str:
    """Nazwa konfiguracji wiersza CSV."""
    v = row["llm_variant"]
    if v in ("", "none"):
        return row["lns"]
    return v + ("+mem" if row["llm_memory"] == "True" else "")


def load_rows(out: Path) -> dict[tuple[str, str], dict[int, tuple[int, int]]]:
    """(instancja, konfiguracja) -> {seed: (twarde, miękkie)}."""
    res: dict[tuple[str, str], dict[int, tuple[int, int]]] = defaultdict(dict)
    for path in sorted(out.glob("*.csv")):
        for r in csv.DictReader(path.open(encoding="utf-8")):
            res[(r["instance_id"], cfg_of(r))][int(r["seed"])] = (
                int(r["infeasibility_after"]),
                int(r["objective_after"]),
            )
    return res


def parse_logs(out: Path) -> dict[tuple[str, str, int], dict[str, object]]:
    """Z logów: udział i skuteczność LNS, przebieg najlepszego kosztu, czas."""
    info: dict[tuple[str, str, int], dict[str, object]] = {}
    for f in sorted((out / "logs").glob("*.jsonl")):
        m = LOG_RE.match(f.name)
        if m is None:
            continue
        key = (m.group(1), LOG_CFG[m.group(2)], int(m.group(3)))
        calls = lns_calls = lns_better = 0
        best: list[tuple[int, float, int, int]] = []  # krok, czas, twarde, miękkie
        elapsed = 0.0
        for line in f.open(encoding="utf-8"):
            e = json.loads(line)
            if e["event"] == "selector_window":
                for h, s in e["heuristics"].items():
                    calls += s["calls"]
                    if "lns" in h or h.startswith("seed_llm"):
                        lns_calls += s["calls"]
                        lns_better += s["accepted_better"]
            elif e["event"] == "new_best":
                best.append(
                    (e["step"], e["elapsed_s"], e["infeasibility"], e["objective"])
                )
            elif e["event"] == "run_summary":
                elapsed = float(e["elapsed_s"])
        info[key] = {
            "share": lns_calls / max(1, calls),
            "lns_calls": lns_calls,
            "rate": lns_better / lns_calls if lns_calls else float("nan"),
            "best": best,
            "elapsed": elapsed,
        }
    return info


def strip(ax: plt.Axes, data: dict[str, list[float]], cfgs: tuple[str, ...]) -> None:
    """Punkty per seed + kreska mediany, jedna kolumna na konfigurację."""
    for i, c in enumerate(cfgs):
        vals = data.get(c, [])
        if not vals:
            ax.text(i, 0.5, "brak\nwykonalnych", transform=ax.get_xaxis_transform(),
                    ha="center", va="center", color=TEXT2, fontsize=8)
            continue
        xs = [i + (k - (len(vals) - 1) / 2) * 0.045 for k in range(len(vals))]
        ax.scatter(xs, sorted(vals), s=26, color=CFG[c][1], edgecolor="white",
                   linewidth=1.0, zorder=3)
        med = st.median(vals)
        ax.plot([i - 0.3, i + 0.3], [med, med], color=TEXT, lw=2, zorder=4)
        ax.annotate(f"{med:g}", (i + 0.32, med), va="center", fontsize=8, color=TEXT)
    ax.set_xticks(range(len(cfgs)))
    ax.set_xticklabels([CFG[c][0].replace(" + ", "\n+ ") for c in cfgs], fontsize=8)
    ax.set_xlim(-0.6, len(cfgs) - 0.3)


def feasible_obj(runs: dict[int, tuple[int, int]]) -> list[float]:
    return [float(o) for h, o in runs.values() if h == 0]


def fig_feasibility(rows: dict, insts: list[str], dest: Path) -> None:
    fig, ax = plt.subplots(figsize=(8.5, 5.2))
    y = list(range(len(insts)))
    h = 0.26
    for j, c in enumerate(STATIC):
        vals = [sum(1 for hh, _ in rows[(i, c)].values() if hh == 0) for i in insts]
        ax.barh([k + (j - 1) * h for k in y], vals, height=h - 0.04,
                color=CFG[c][1], label=CFG[c][0])
    ax.set_yticks(y)
    ax.set_yticklabels(insts)
    ax.invert_yaxis()
    ax.set_xlim(0, 10.5)
    ax.set_xlabel("przebiegi z planem wykonalnym (na 10 seedów)")
    ax.grid(axis="x", color=GRID)
    ax.grid(axis="y", visible=False)
    for k, i in enumerate(insts):
        if all(hh != 0 for c in STATIC for hh, _ in rows[(i, c)].values()):
            ax.text(0.1, k, "0/10 we wszystkich — LNS nie działa", va="center",
                    fontsize=8, color=TEXT2)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncols=3, frameon=False)
    ax.set_title("Plan wykonalny po 100 tys. iteracji — LNS działa tylko na takim planie",
                 loc="left")
    fig.savefig(dest)
    plt.close(fig)


def fig_lns_vs_none(rows: dict, dest: Path) -> None:
    insts = ["BR-SA-00", "FI-WP-06", "GR-PA-08", "GR-P3-10", "IT-I4-96",
             "FI-MP-06", "ZA-WD-09", "BR-SN-00"]
    fig, axes = plt.subplots(2, 4, figsize=(14, 7.2))
    for ax, inst in zip(axes.flat, insts, strict=True):
        strip(ax, {c: feasible_obj(rows[(inst, c)]) for c in STATIC}, STATIC)
        n = "/".join(str(len(feasible_obj(rows[(inst, c)]))) for c in STATIC)
        ax.set_title(f"{inst}  (wykonalne {n})", loc="left")
    axes[0][0].set_ylabel("koszt miękki (planów wykonalnych)")
    axes[1][0].set_ylabel("koszt miękki (planów wykonalnych)")
    fig.suptitle("LNS bez LLM: koszt miękki po 100 tys. iteracji, punkt = seed, "
                 "kreska = mediana", x=0.01, ha="left", fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(dest)
    plt.close(fig)


def fig_llm(rows: dict, dest: Path) -> None:
    fig, axes = plt.subplots(1, 4, figsize=(15, 4.6))
    for ax, inst in zip(axes, LLM_INST, strict=True):
        strip(ax, {c: feasible_obj(rows[(inst, c)]) for c in LLM_CFGS}, LLM_CFGS)
        ax.set_title(inst, loc="left")
    axes[0].set_ylabel("koszt miękki (planów wykonalnych)")
    fig.suptitle("Wybór fragmentu LNS: losowy vs przez LLM (R1), 100 tys. iteracji",
                 x=0.01, ha="left", fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(dest)
    plt.close(fig)


def wtl(rows: dict, a: str, b: str, insts: list[str]) -> tuple[int, int, int]:
    w = t = lo = 0
    for i in insts:
        ra, rb = rows.get((i, a), {}), rows.get((i, b), {})
        for s in ra.keys() & rb.keys():
            if ra[s] < rb[s]:
                w += 1
            elif ra[s] == rb[s]:
                t += 1
            else:
                lo += 1
    return w, t, lo


def fig_pairs(rows: dict, dest: Path) -> None:
    acting = ["BR-SA-00", "FI-WP-06", "GR-PA-08", "GR-P3-10", "IT-I4-96",
              "FI-MP-06", "ZA-WD-09"]
    pairs = [
        ("LNS random vs bez LNS\n(7 instancji z planem wykonalnym)", "random", "none",
         acting),
        ("LNS adaptive vs LNS random\n(7 instancji)", "adaptive", "random", acting),
        ("LLM seed vs LNS random\n(4 instancje)", "seed", "random", list(LLM_INST)),
        ("LLM frag vs LNS random\n(4 instancje, 5 seedów)", "frag", "random",
         list(LLM_INST)),
        ("LLM seed + pamięć vs LLM seed\n(4 instancje)", "seed+mem", "seed",
         list(LLM_INST)),
    ]
    fig, ax = plt.subplots(figsize=(10, 4.6))
    win, tie, loss = "#257de0", "#d4d4d4", "#f47230"
    for k, (label, a, b, insts) in enumerate(pairs):
        w, t, lo = wtl(rows, a, b, insts)
        n = w + t + lo
        left = 0.0
        for v, col, name in ((w, win, "wygrane"), (t, tie, "remisy"),
                             (lo, loss, "porażki")):
            frac = v / n
            ax.barh(k, frac, left=left, color=col, height=0.6,
                    edgecolor="white", linewidth=2,
                    label=name if k == 0 else None)
            if frac > 0.06:
                ax.text(left + frac / 2, k, str(v), ha="center", va="center",
                        fontsize=9, color=TEXT)
            left += frac
    ax.set_yticks(range(len(pairs)))
    ax.set_yticklabels([p[0] for p in pairs], fontsize=9)
    ax.invert_yaxis()
    ax.axvline(0.5, color=TEXT2, lw=1, ls=(0, (3, 3)))
    ax.set_xlim(0, 1)
    ax.set_xticks([0, 0.25, 0.5, 0.75, 1])
    ax.set_xticklabels(["0%", "25%", "50%", "75%", "100%"])
    ax.grid(axis="y", visible=False)
    ax.legend(ncols=3, loc="upper center", bbox_to_anchor=(0.5, -0.1), frameon=False)
    ax.set_title("Porównania parowane (ten sam seed): pierwsza konfiguracja wygrywa / "
                 "remisuje / przegrywa", loc="left")
    fig.savefig(dest)
    plt.close(fig)


def fig_share(info: dict, dest: Path) -> None:
    insts = ["BR-SA-00", "FI-WP-06", "GR-PA-08"]
    cfgs = ("random", "seed", "seed+mem", "frag")
    fig, axes = plt.subplots(1, 2, figsize=(13, 4.6))
    w = 0.2
    for j, c in enumerate(cfgs):
        sh, rt = [], []
        for i in insts:
            runs = [v for (ii, cc, _), v in info.items() if ii == i and cc == c]
            sh.append(100 * st.median(r["share"] for r in runs))
            rt.append(100 * st.median(r["rate"] for r in runs if r["lns_calls"]))
        xs = [k + (j - 1.5) * w for k in range(len(insts))]
        axes[0].bar(xs, sh, width=w - 0.03, color=CFG[c][1], label=CFG[c][0])
        axes[1].bar(xs, rt, width=w - 0.03, color=CFG[c][1])
        for x, v in zip(xs, sh, strict=True):
            axes[0].text(x, v + 0.6, f"{v:.0f}", ha="center", fontsize=8, color=TEXT)
        for x, v in zip(xs, rt, strict=True):
            axes[1].text(x, v + 0.6, f"{v:.0f}", ha="center", fontsize=8, color=TEXT)
    for ax in axes:
        ax.set_xticks(range(len(insts)))
        ax.set_xticklabels(insts)
    axes[0].set_ylabel("% wszystkich wywołań heurystyk")
    axes[0].set_title("Ile budżetu UCB oddaje LNS (mediana)", loc="left")
    axes[1].set_ylabel("% wywołań LNS z kandydatem lepszym od bieżącego")
    axes[1].set_title("Skuteczność jednego wywołania LNS (mediana)", loc="left")
    axes[0].legend(frameon=False, fontsize=8)
    fig.suptitle("Choosery LLM dostają kilka razy więcej wywołań, "
                 "ale każde rzadziej poprawia plan", x=0.01, ha="left",
                 fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(dest)
    plt.close(fig)


def best_at(best: list, limit: float, idx: int) -> tuple[int, int] | None:
    """Najlepszy (twarde, miękkie) do kroku/czasu `limit` (idx 0 = krok, 1 = czas)."""
    cur = None
    for b in best:
        if b[idx] <= limit:
            cur = (b[2], b[3])
    return cur


def fig_equal_time(info: dict, rows: dict, dest: Path) -> None:
    insts = ["BR-SA-00", "FI-WP-06", "GR-PA-08", "GR-P3-10", "FI-MP-06", "ZA-WD-09"]
    fig, axes = plt.subplots(1, len(insts), figsize=(15, 4.4))
    for ax, inst in zip(axes, insts, strict=True):
        series = {"none": [], "random@T": [], "random": []}
        for s in range(10):
            n, r = info.get((inst, "none", s)), info.get((inst, "random", s))
            if not n or not r:
                continue
            a = best_at(n["best"], 1e18, 0)
            b = best_at(r["best"], n["elapsed"], 1)
            c = best_at(r["best"], 1e18, 0)
            for k, v in (("none", a), ("random@T", b), ("random", c)):
                if v and v[0] == 0:
                    series[k].append(v[1])
        labels = ["bez LNS", "random,\nczas jak\nbez LNS", "random,\n100 tys. it."]
        cols = [CFG["none"][1], "#9dc3ef", CFG["random"][1]]
        for k, (key, col) in enumerate(zip(series, cols, strict=True)):
            vals = series[key]
            if vals:
                ax.scatter([k] * len(vals), vals, s=22, color=col, edgecolor="white",
                           zorder=3)
                med = st.median(vals)
                ax.plot([k - 0.28, k + 0.28], [med, med], color=TEXT, lw=2, zorder=4)
                ax.annotate(f"{med:g}", (k + 0.3, med), va="center", fontsize=8)
        ax.set_xticks(range(3))
        ax.set_xticklabels(labels, fontsize=7.5)
        ax.set_xlim(-0.5, 2.7)
        ax.set_title(inst, loc="left")
    axes[0].set_ylabel("koszt miękki (planów wykonalnych)")
    fig.suptitle("Równy czas: przebieg z LNS ucięty do czasu przebiegu bez LNS "
                 "(pesymistyczne dla LNS — SA jeszcze gorące)", x=0.01, ha="left",
                 fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(dest)
    plt.close(fig)


def fig_convergence(info: dict, dest: Path) -> None:
    grid = list(range(0, 100_001, 1000))
    cfgs = ("none", "random", "seed", "seed+mem", "frag")
    fig, axes = plt.subplots(1, 4, figsize=(15, 4.4))
    for ax, inst in zip(axes, LLM_INST, strict=True):
        ends = []
        for c in cfgs:
            runs = [v for (i, cc, _), v in info.items() if i == inst and cc == c]
            med = []
            for g in grid:
                vals = [b[1] for r in runs if (b := best_at(r["best"], g, 0)) and b[0] == 0]
                # mediana tylko gdy większość przebiegów jest już wykonalna
                med.append(st.median(vals) if len(vals) > len(runs) / 2 else None)
            xs = [g for g, m in zip(grid, med, strict=True) if m is not None]
            ys = [m for m in med if m is not None]
            if xs:
                ax.plot([x / 1000 for x in xs], ys, color=CFG[c][1], lw=2,
                        label=CFG[c][0])
                ends.append(ys[-1])
        ax.set_title(inst, loc="left")
        ax.set_xlabel("iteracja [tys.]")
        if ends:
            lo, hi = min(ends), max(ends)
            ax.set_ylim(max(0, lo - 0.6 * (hi - lo + 5)), hi + 3 * (hi - lo + 5))
    axes[0].set_ylabel("mediana najlepszego kosztu miękkiego")
    axes[0].legend(frameon=False, fontsize=8)
    fig.suptitle("Przebieg najlepszego kosztu (mediana po seedach, gdy większość "
                 "przebiegów ma plan wykonalny); SA chłodzi się do końca budżetu", x=0.01, ha="left",
                 fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(dest)
    plt.close(fig)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    out = Path(sys.argv[1])
    dest = out / "wykresy"
    dest.mkdir(exist_ok=True)
    rows = load_rows(out)
    info = parse_logs(out)
    insts = sorted({i for i, _ in rows})
    fig_feasibility(rows, insts, dest / "1_wykonalnosc.png")
    fig_lns_vs_none(rows, dest / "2_lns_vs_bez.png")
    fig_llm(rows, dest / "3_llm.png")
    fig_pairs(rows, dest / "4_pary.png")
    fig_share(info, dest / "5_udzial_lns.png")
    fig_equal_time(info, rows, dest / "6_rowny_czas.png")
    fig_convergence(info, dest / "7_zbieznosc.png")
    print(f"Zapisano wykresy w {dest}")


if __name__ == "__main__":
    main()
