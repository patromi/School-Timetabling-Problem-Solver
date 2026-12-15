#!/usr/bin/env python
"""Zestawienie: najlepszy wynik per instancja + która konfiguracja go osiągnęła."""

import csv
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt

RESULTS_DIR = Path("data/results/ucb_compare_v2")
OUT = RESULTS_DIR / "plots" / "table_best_per_instance.pdf"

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
    "UCB-disc + SA":      "#e8a06a",
    "UCB-disc + SA-lex":  "#e57373",
}

rows: dict[str, dict[str, list[tuple[int, int]]]] = defaultdict(lambda: defaultdict(list))
# seed -> (inf, obj, elapsed, acceptance_detail) dla najlepszego wyniku
best_run: dict[str, dict[str, tuple[int, int, float, str, str]]] = defaultdict(dict)

for fname in ("dostrojone_300000.csv", "pr92_sa_300000.csv", "pr92_salex_300000.csv"):
    with open(RESULTS_DIR / fname) as fh:
        for row in csv.DictReader(fh):
            label = CONFIG_LABEL.get((row["selector"], row["acceptance"]))
            if not label:
                continue
            inst = row["instance_id"]
            inf = int(row["infeasibility_after"])
            obj = int(row["objective_after"])
            rows[label][inst].append((inf, obj))
            # śledź najlepszy przebieg per (cfg, inst)
            key = (label, inst)
            cur = best_run[label].get(inst)
            if cur is None or (inf, obj) < (cur[0], cur[1]):
                best_run[label][inst] = (
                    inf, obj,
                    float(row["elapsed_s"]),
                    row["acceptance_detail"],
                    row["seed"],
                )

instances = sorted(
    {inst for d in rows.values() for inst in d},
    key=lambda x: (x[:2], x),
)
configs = [c for c in CONFIG_ORDER if c in rows]

# ── Zbierz najlepszy wynik per instancja ──────────────────────────────────────
# summary: (inst, best_inf, best_obj, winners, elapsed_s, acceptance_detail, seed)
summary = []
for inst in instances:
    best: tuple[int, int] | None = None
    for cfg in configs:
        vals = rows[cfg].get(inst, [])
        if not vals:
            continue
        b = min(vals, key=lambda v: (v[0], v[1]))
        if best is None or (b[0], b[1]) < best:
            best = (b[0], b[1])

    winners = []
    for cfg in configs:
        vals = rows[cfg].get(inst, [])
        if vals:
            b = min(vals, key=lambda v: (v[0], v[1]))
            if b == best:
                winners.append(cfg)

    # szczegóły najlepszego przebiegu (pierwszy zwycięzca)
    w0 = winners[0]
    run = best_run[w0][inst]  # (inf, obj, elapsed, acceptance_detail, seed)
    # skróć acceptance_detail — zostaw tylko parametry bez nazwy
    acc_detail = run[3]
    # wyciągnij t0_factor / p0_h z nawiasów
    import re
    params = re.sub(r"^[^(]+\(", "", acc_detail).rstrip(")")

    summary.append((inst, best[0], best[1], winners, run[2], params, run[4]))  # type: ignore[index]

# ── Tabela ────────────────────────────────────────────────────────────────────
col_labels = ["Instancja", "inf", "obj", "Konfiguracja", "Seed", "Czas [s]", "Parametry SA"]

cell_text = []
cell_colors = []

for ri, (inst, inf, obj, winners, elapsed, params, seed) in enumerate(summary):
    cfg_str = " / ".join(winners)
    cell_text.append([
        inst,
        str(inf),
        str(obj),
        cfg_str,
        str(seed),
        f"{elapsed:.0f}",
        params,
    ])

    base = "#ffffff" if ri % 2 == 0 else "#f4f6f9"
    inf_bg = "#fdecea" if inf > 0 else base
    if len(winners) == 1:
        cfg_bg = COLORS[winners[0]] + "55"
    else:
        cfg_bg = "#fff9c4"
    cell_colors.append([base, inf_bg, base, cfg_bg, base, base, base])

n_rows = len(summary)
fig, ax = plt.subplots(figsize=(17, 0.72 * n_rows + 2.0))
ax.axis("off")
ax.set_position([0, 0.05, 1, 0.9])

tbl = ax.table(
    cellText=cell_text,
    cellColours=cell_colors,
    colLabels=col_labels,
    loc="center",
    cellLoc="center",
)
tbl.auto_set_font_size(False)
tbl.set_fontsize(9)
tbl.scale(1, 2.2)

# Styl nagłówków
header_bg = "#1a3a5c"
for ci in range(len(col_labels)):  # type: ignore[assignment]
    cell = tbl[0, ci]
    cell.set_facecolor(header_bg)
    cell.set_text_props(color="white", fontweight="bold")

# Szerokości kolumn
tbl.auto_set_column_width([0, 1, 2, 3, 4, 5, 6])

ax.set_title(
    "Najlepszy wynik per instancja — 300k iteracji · N=50 seedów\n"
    "min leksykograficzne (inf, obj) spośród wszystkich seedów i konfiguracji",
    fontweight="bold", fontsize=10, pad=14,
)

fig.text(
    0.5, 0.01,
    "inf > 0 = rozwiązanie infeasible (czerwone tło)  ·  "
    "kolor konfiguracji = ta która osiągnęła najlepszy wynik",
    ha="center", va="bottom", fontsize=7.5, color="#555555",
)

fig.savefig(OUT, bbox_inches="tight")
print(f"Zapisano: {OUT}")
