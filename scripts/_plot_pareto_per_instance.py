#!/usr/bin/env python
"""Scatter (inf, obj) per instancja — która konfiguracja dominuje na obu wymiarach."""

import csv
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np

matplotlib.rcParams.update({"font.size": 8, "figure.dpi": 150})

RESULTS_DIR = Path("data/results/ucb_compare_v2")
OUT = RESULTS_DIR / "plots" / "fig8_pareto_per_instance.png"

CONFIG_LABEL = {
    ("random", "sa"): "random",
    ("epsilon-greedy", "sa"): "ε-greedy",
    ("ucb", "sa"): "UCB (tuned)",
    ("ucb-discounted", "sa"): "UCB-disc + SA",
    ("ucb-discounted", "sa-lex"): "UCB-disc + SA-lex",
}
CONFIG_ORDER = ["random", "ε-greedy", "UCB (tuned)", "UCB-disc + SA", "UCB-disc + SA-lex"]
MARKERS = ["o", "s", "D", "^", "v"]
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

# Układ: 3 kolumny, tyle wierszy ile potrzeba
ncols = 3
nrows = int(np.ceil(len(instances) / ncols))

fig, axes = plt.subplots(nrows, ncols, figsize=(14, nrows * 3.4),
                         gridspec_kw={"hspace": 0.55, "wspace": 0.35})
fig.suptitle(
    "Koszt twardy vs miękki per instancja — mediana (punkt) ± IQR (wąsy)\n"
    "300k iteracji · N=50 seedów · lewy-dolny narożnik = lepszy",
    fontweight="bold", fontsize=10, y=1.0,
)

axes_flat = axes.flatten()

for idx, inst in enumerate(instances):
    ax = axes_flat[idx]

    all_inf, all_obj = [], []
    for ci, cfg in enumerate(configs):
        vals = rows[cfg].get(inst, [])
        if not vals:
            continue
        infs = [v[0] for v in vals]
        objs = [v[1] for v in vals]

        med_inf = np.median(infs)
        med_obj = np.median(objs)
        iqr_inf_lo = med_inf - np.percentile(infs, 25)
        iqr_inf_hi = np.percentile(infs, 75) - med_inf
        iqr_obj_lo = med_obj - np.percentile(objs, 25)
        iqr_obj_hi = np.percentile(objs, 75) - med_obj

        all_inf.append(med_inf)
        all_obj.append(med_obj)

        ax.errorbar(
            med_inf, med_obj,
            xerr=[[iqr_inf_lo], [iqr_inf_hi]],
            yerr=[[iqr_obj_lo], [iqr_obj_hi]],
            fmt=MARKERS[ci],
            color=COLORS[cfg],
            markersize=8,
            capsize=3,
            linewidth=1,
            label=cfg,
            zorder=5,
        )

    ax.set_title(inst, fontweight="bold", fontsize=9, pad=3)
    ax.set_xlabel("inf (←mniej lepiej)")
    ax.set_ylabel("obj (←mniej lepiej)")
    ax.grid(linestyle=":", alpha=0.4)

    # Zaznacz origin jeśli osiągalne
    if all_inf and min(all_inf) == 0:
        ax.axvline(0, color="#27ae60", linewidth=0.8, linestyle="--", alpha=0.6)

    # Marginesy żeby punkty nie leżały na krawędzi
    if all_inf and all_obj:
        x_range = max(all_inf) - min(all_inf)
        y_range = max(all_obj) - min(all_obj)
        pad_x = max(x_range * 0.2, 0.3)
        pad_y = max(y_range * 0.2, 5)
        ax.set_xlim(max(-0.5, min(all_inf) - pad_x), max(all_inf) + pad_x)
        ax.set_ylim(max(-2, min(all_obj) - pad_y), max(all_obj) + pad_y)

# Legenda zbiorcza na wolnym miejscu lub poniżej
for idx in range(len(instances), len(axes_flat)):
    axes_flat[idx].set_visible(False)

handles, labels = axes_flat[0].get_legend_handles_labels()
fig.legend(
    handles, labels,
    loc="lower center",
    ncol=3,
    bbox_to_anchor=(0.5, -0.03),
    frameon=True,
    fontsize=9,
)

fig.savefig(OUT, bbox_inches="tight")
print(f"Zapisano: {OUT}")
