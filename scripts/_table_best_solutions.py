#!/usr/bin/env python
"""Tabela najlepszych rozwiązań per instancja per konfiguracja — eksport PDF."""

import csv
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np

matplotlib.rcParams.update({"font.size": 9, "figure.dpi": 150})

RESULTS_DIR = Path("data/results/ucb_compare_v2")
OUT = RESULTS_DIR / "plots" / "table_best_solutions.pdf"

CONFIG_LABEL = {
    ("random", "sa"): "random",
    ("epsilon-greedy", "sa"): "ε-greedy",
    ("ucb", "sa"): "UCB (tuned)",
    ("ucb-discounted", "sa"): "UCB-disc\n+ SA",
    ("ucb-discounted", "sa-lex"): "UCB-disc\n+ SA-lex",
}
CONFIG_ORDER = ["random", "ε-greedy", "UCB (tuned)", "UCB-disc\n+ SA", "UCB-disc\n+ SA-lex"]

COLORS = {
    "random":          "#aab4c4",
    "ε-greedy":        "#6fa8dc",
    "UCB (tuned)":     "#2a6496",
    "UCB-disc\n+ SA":      "#e06c1a",
    "UCB-disc\n+ SA-lex":  "#c0392b",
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

# ── Zbierz dane ───────────────────────────────────────────────────────────────
# best = min leksykograficzne (inf, obj) po 50 seedach
table: list[list[tuple[int, int] | None]] = []
for inst in instances:
    row_data = []
    for cfg in configs:
        vals = rows[cfg].get(inst, [])
        row_data.append(min(vals, key=lambda v: (v[0], v[1])) if vals else None)
    table.append(row_data)

# ── Zbuduj zawartość komórek ──────────────────────────────────────────────────
n_inst = len(instances)
n_cfg = len(configs)

cell_text: list[list[str]] = []
cell_colors: list[list[str]] = []

WIN_COLOR = "#d5f5e3"      # zielony — najlepsza w wierszu
INF_COLOR = "#fdecea"      # czerwony — nadal infeasible
NORM_COLOR = "#ffffff"
ALT_COLOR = "#f7f9fc"      # naprzemienne szare wiersze

for ri, inst in enumerate(instances):
    row_vals = table[ri]
    best_overall: tuple[int, int] | None = None
    for v in row_vals:
        if v is not None:
            if best_overall is None or (v[0], v[1]) < best_overall:
                best_overall = (v[0], v[1])

    row_text = []
    row_color = []
    base_bg = NORM_COLOR if ri % 2 == 0 else ALT_COLOR

    for v in row_vals:
        if v is None:
            row_text.append("—")
            row_color.append(base_bg)
        else:
            inf, obj = v
            cell = f"inf={inf}\nobj={obj}"
            if (inf, obj) == best_overall:
                bg = WIN_COLOR
            elif inf > 0:
                bg = INF_COLOR
            else:
                bg = base_bg
            row_text.append(cell)
            row_color.append(bg)

    cell_text.append(row_text)
    cell_colors.append(row_color)

# ── Rysunek ───────────────────────────────────────────────────────────────────
col_labels = [c.replace("\n", " ") for c in configs]
row_labels = instances

fig, ax = plt.subplots(figsize=(13, 0.85 * n_inst + 1.5))
ax.axis("off")
ax.set_position([0, 0.06, 1, 0.9])

tbl = ax.table(
    cellText=cell_text,
    cellColours=cell_colors,
    rowLabels=row_labels,
    colLabels=col_labels,
    loc="center",
    cellLoc="center",
)
tbl.auto_set_font_size(False)
tbl.set_fontsize(8.5)
tbl.scale(1, 2.1)

# Styl nagłówka kolumn
for ci, cfg in enumerate(configs):
    cell = tbl[0, ci]
    cell.set_facecolor(COLORS[cfg])
    cell.set_text_props(
        color="white" if cfg in ("UCB (tuned)", "UCB-disc\n+ SA", "UCB-disc\n+ SA-lex") else "black",
        fontweight="bold",
    )

# Styl nagłówka wierszy
for ri in range(n_inst):
    cell = tbl[ri + 1, -1]
    cell.set_facecolor("#eaf0fb")
    cell.set_text_props(fontweight="bold")

ax.set_title(
    "Najlepsze rozwiązanie per instancja per konfiguracja\n"
    "300k iteracji · N=50 seedów · min leksykograficzne (inf, obj)",
    fontweight="bold", fontsize=10, pad=14,
)

# Legenda — jako tekst pod tabelą
legend_text = (
    f"  ■ zielony = najlepsza konfiguracja w wierszu   "
    f"■ czerwony = infeasible (inf > 0)   "
    f"■ biały/szary = wykonalne"
)
fig.text(0.5, 0.01, legend_text, ha="center", va="bottom", fontsize=7.5, color="#444444")

fig.savefig(OUT, bbox_inches="tight")
print(f"Zapisano: {OUT}")
