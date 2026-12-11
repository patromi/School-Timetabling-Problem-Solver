#!/usr/bin/env python
"""Wykres porównawczy kosztu twardego i miękkiego — ucb_compare_v2, budżet 300k."""

import csv
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np

matplotlib.rcParams.update(
    {
        "font.size": 8.5,
        "axes.titlesize": 9,
        "axes.labelsize": 8.5,
        "xtick.labelsize": 7.5,
        "ytick.labelsize": 7.5,
        "legend.fontsize": 8,
        "figure.dpi": 150,
    }
)

RESULTS_DIR = Path("data/results/ucb_compare_v2")
OUT = RESULTS_DIR / "plots" / "fig7_hard_soft_compare.png"

CONFIG_LABEL = {
    ("random", "sa"): "random",
    ("epsilon-greedy", "sa"): "ε-greedy",
    ("ucb", "sa"): "UCB (tuned)",
    ("ucb-discounted", "sa"): "UCB-disc + SA",
    ("ucb-discounted", "sa-lex"): "UCB-disc + SA-lex",
}

CONFIG_ORDER = ["random", "ε-greedy", "UCB (tuned)", "UCB-disc + SA", "UCB-disc + SA-lex"]

COLORS = {
    "random":             "#aab4c4",
    "ε-greedy":           "#6fa8dc",
    "UCB (tuned)":        "#2a6496",
    "UCB-disc + SA":      "#e06c1a",
    "UCB-disc + SA-lex":  "#c0392b",
}

rows: dict[str, dict[str, list[tuple[int, int]]]] = defaultdict(lambda: defaultdict(list))

for fname in ("dostrojone_300000.csv", "pr92_sa_300000.csv", "pr92_salex_300000.csv"):
    with open(RESULTS_DIR / fname) as fh:
        for row in csv.DictReader(fh):
            label = CONFIG_LABEL.get((row["selector"], row["acceptance"]))
            if not label:
                continue
            rows[label][row["instance_id"]].append(
                (int(row["infeasibility_after"]), int(row["objective_after"]))
            )

instances = sorted(
    {inst for d in rows.values() for inst in d},
    key=lambda x: (x[:2], x),
)
configs = [c for c in CONFIG_ORDER if c in rows]

n_inst = len(instances)
n_cfg = len(configs)
x = np.arange(n_inst)
width = 0.72 / n_cfg

fig, (ax_hard, ax_soft) = plt.subplots(
    2, 1, figsize=(15, 9), sharex=True,
    gridspec_kw={"hspace": 0.08},
)
fig.suptitle(
    "Koszt twardy (naruszenia) i miękki (objective) — 300k iteracji, N=50 seedów",
    fontweight="bold", fontsize=11,
)

# ── Panel górny: koszt twardy (infeasibility) — mediana + IQR ────────────────
for ci, cfg in enumerate(configs):
    medians, q25, q75 = [], [], []
    for inst in instances:
        vals = [v[0] for v in rows[cfg].get(inst, [])]
        if vals:
            medians.append(np.median(vals))
            q25.append(np.percentile(vals, 25))
            q75.append(np.percentile(vals, 75))
        else:
            medians.append(np.nan)
            q25.append(np.nan)
            q75.append(np.nan)

    medians_arr = np.array(medians, dtype=float)
    q25_arr = np.array(q25, dtype=float)
    q75_arr = np.array(q75, dtype=float)
    offset = (ci - n_cfg / 2 + 0.5) * width

    bars = ax_hard.bar(
        x + offset, medians_arr, width,
        color=COLORS[cfg], alpha=0.85, label=cfg,
        edgecolor="white", linewidth=0.3,
    )
    # IQR jako error bar (zakres kwartylu, nie std)
    yerr_lo = np.where(np.isnan(medians_arr), 0, medians_arr - q25_arr)
    yerr_hi = np.where(np.isnan(medians_arr), 0, q75_arr - medians_arr)
    ax_hard.errorbar(
        x + offset, medians_arr,
        yerr=[yerr_lo, yerr_hi],
        fmt="none", color="black", linewidth=0.8, capsize=2,
    )

ax_hard.set_ylabel("Naruszenia twarde (mediana ± IQR)")
ax_hard.set_ylim(bottom=0)
ax_hard.axhline(0, color="black", linewidth=0.6)
ax_hard.legend(ncol=3, loc="upper right")
ax_hard.grid(axis="y", linestyle=":", alpha=0.4)

# Annotate instances where all configs reach inf=0
for ii, inst in enumerate(instances):
    all_zero = all(
        all(v[0] == 0 for v in rows[cfg].get(inst, []))
        for cfg in configs
        if rows[cfg].get(inst)
    )
    if all_zero:
        ax_hard.text(ii, ax_hard.get_ylim()[1] * 0.02, "✓", ha="center",
                     va="bottom", fontsize=8, color="#27ae60", fontweight="bold")

# ── Panel dolny: koszt miękki (objective) — tylko wykonalne przebiegi ─────────
for ci, cfg in enumerate(configs):
    medians, q25, q75 = [], [], []
    for inst in instances:
        feasible = [v[1] for v in rows[cfg].get(inst, []) if v[0] == 0]
        if feasible:
            medians.append(np.median(feasible))
            q25.append(np.percentile(feasible, 25))
            q75.append(np.percentile(feasible, 75))
        else:
            medians.append(np.nan)
            q25.append(np.nan)
            q75.append(np.nan)

    medians_arr = np.array(medians, dtype=float)
    q25_arr = np.array(q25, dtype=float)
    q75_arr = np.array(q75, dtype=float)
    offset = (ci - n_cfg / 2 + 0.5) * width

    ax_soft.bar(
        x + offset, medians_arr, width,
        color=COLORS[cfg], alpha=0.85, label=cfg,
        edgecolor="white", linewidth=0.3,
    )
    yerr_lo = np.where(np.isnan(medians_arr), 0, medians_arr - q25_arr)
    yerr_hi = np.where(np.isnan(medians_arr), 0, q75_arr - medians_arr)
    ax_soft.errorbar(
        x + offset, medians_arr,
        yerr=[yerr_lo, yerr_hi],
        fmt="none", color="black", linewidth=0.8, capsize=2,
    )

ax_soft.set_ylabel("Objective — feasible (mediana ± IQR)")
ax_soft.set_ylim(bottom=0)
ax_soft.axhline(0, color="black", linewidth=0.6)
ax_soft.set_xticks(x)
ax_soft.set_xticklabels(instances, rotation=40, ha="right")
ax_soft.grid(axis="y", linestyle=":", alpha=0.4)

# Footnote
fig.text(
    0.01, 0.01,
    "Górny panel: mediana naruszeń twardych (słupki) ± IQR (wąsy). "
    "✓ = wszystkie konfiguracje zawsze wykonalne.\n"
    "Dolny panel: mediana objective tylko dla wykonalnych przebiegów. "
    "Brak słupka = żaden przebieg nie był wykonalny.",
    fontsize=7, va="bottom", color="#555555",
)

fig.savefig(OUT, bbox_inches="tight")
print(f"Zapisano: {OUT}")
