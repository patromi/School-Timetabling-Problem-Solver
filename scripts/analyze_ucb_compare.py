#!/usr/bin/env python
"""Analiza eksperymentu porównującego warianty UCB (PR #92 vs konfiguracja dostrojona).

Pliki wejściowe (data/results/ucb_compare_v2/):
  dostrojone_{100000,300000}.csv  — random / epsilon-greedy / ucb z dostrojonym SA
  pr92_sa_{100000,300000}.csv     — ucb-discounted + SA
  pr92_salex_{100000,300000}.csv  — ucb-discounted + SA-lex

Wyniki: data/results/ucb_compare_v2/plots/  (PNG + PDF zbiorczy)

Użycie:
    uv run python scripts/analyze_ucb_compare.py [katalog]
"""

import csv
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
from scipy import stats as scipy_stats

matplotlib.rcParams.update(
    {
        "font.size": 9,
        "axes.titlesize": 10,
        "axes.labelsize": 9,
        "xtick.labelsize": 8,
        "ytick.labelsize": 8,
        "legend.fontsize": 8,
        "figure.dpi": 150,
    }
)

RESULTS_DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/results/ucb_compare_v2")
PLOTS_DIR = RESULTS_DIR / "plots"
PLOTS_DIR.mkdir(exist_ok=True)

# ── Wczytanie danych ─────────────────────────────────────────────────────────

CONFIG_FILES = {
    100_000: [
        ("dostrojone_100000.csv", None),
        ("pr92_sa_100000.csv", None),
        ("pr92_salex_100000.csv", None),
    ],
    300_000: [
        ("dostrojone_300000.csv", None),
        ("pr92_sa_300000.csv", None),
        ("pr92_salex_300000.csv", None),
    ],
}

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

# rows[budget][config_label][instance] = list of (inf, obj, elapsed)
rows: dict[int, dict[str, dict[str, list[tuple[int, int, float]]]]] = {}

for budget, file_list in CONFIG_FILES.items():
    rows[budget] = defaultdict(lambda: defaultdict(list))
    for fname, _ in file_list:
        path = RESULTS_DIR / fname
        if not path.exists():
            print(f"[WARN] brak pliku: {path}")
            continue
        with open(path) as fh:
            for row in csv.DictReader(fh):
                sel = row["selector"]
                acc = row["acceptance"]
                label = CONFIG_LABEL.get((sel, acc))
                if label is None:
                    continue
                inst = row["instance_id"]
                inf = int(row["infeasibility_after"])
                obj = int(row["objective_after"])
                elapsed = float(row["elapsed_s"])
                rows[budget][label][inst].append((inf, obj, elapsed))

instances = sorted(
    {inst for d in rows.values() for cfg in d.values() for inst in cfg},
    key=lambda x: (x[:2], x),
)
configs = [c for c in CONFIG_ORDER if any(c in rows[b] for b in rows)]
budgets = [100_000, 300_000]


def feas_rate(data: list[tuple[int, int, float]]) -> float:
    if not data:
        return float("nan")
    return sum(1 for inf, _, __ in data if inf == 0) / len(data)


def inf_avg(data: list[tuple[int, int, float]]) -> float:
    if not data:
        return float("nan")
    return sum(inf for inf, _, __ in data) / len(data)


def obj_feasible(data: list[tuple[int, int, float]]) -> list[int]:
    return [obj for inf, obj, _ in data if inf == 0]


# ── Rysunek 1: Heatmapa współczynnika wykonalności ───────────────────────────

fig1, axes1 = plt.subplots(1, 2, figsize=(13, 4.5))
fig1.suptitle("Współczynnik wykonalności — UCB warianty (PR #92 vs tuned)", fontweight="bold")

for ax, budget in zip(axes1, budgets):
    matrix = np.full((len(configs), len(instances)), np.nan)
    for ci, cfg in enumerate(configs):
        for ii, inst in enumerate(instances):
            d = rows[budget].get(cfg, {}).get(inst, [])
            matrix[ci, ii] = feas_rate(d) * 100

    im = ax.imshow(matrix, aspect="auto", vmin=0, vmax=100, cmap="RdYlGn")
    ax.set_xticks(range(len(instances)))
    ax.set_xticklabels(instances, rotation=45, ha="right")
    ax.set_yticks(range(len(configs)))
    ax.set_yticklabels(configs)
    ax.set_title(f"Budżet: {budget // 1000}k iteracji")

    for ci in range(len(configs)):
        for ii in range(len(instances)):
            v = matrix[ci, ii]
            if not np.isnan(v):
                ax.text(ii, ci, f"{v:.0f}%", ha="center", va="center",
                        fontsize=7, color="black" if 20 < v < 80 else "white")

plt.colorbar(im, ax=axes1, label="% wykonalnych", shrink=0.8)
fig1.tight_layout()
fig1.savefig(PLOTS_DIR / "fig1_feasibility_heatmap.png", bbox_inches="tight")
print("Zapisano fig1_feasibility_heatmap.png")

# ── Rysunek 2: Słupki współczynnika wykonalności (100k vs 300k) ───────────────

fig2, axes2 = plt.subplots(2, 1, figsize=(14, 9), sharex=True)
fig2.suptitle("Współczynnik wykonalności per instancja — wszystkie konfiguracje",
              fontweight="bold")

x = np.arange(len(instances))
n_cfg = len(configs)
width = 0.75 / n_cfg

for ax, budget in zip(axes2, budgets):
    for ci, cfg in enumerate(configs):
        vals = [feas_rate(rows[budget].get(cfg, {}).get(inst, [])) * 100
                for inst in instances]
        offset = (ci - n_cfg / 2 + 0.5) * width
        bars = ax.bar(x + offset, vals, width, label=cfg,
                      color=COLORS[cfg], alpha=0.9, edgecolor="white", linewidth=0.3)

    ax.set_ylim(0, 115)
    ax.set_yticks(range(0, 101, 20))
    ax.set_ylabel("% wykonalnych")
    ax.set_title(f"Budżet: {budget // 1000}k iteracji")
    ax.axhline(100, color="gray", linestyle=":", linewidth=0.8)
    ax.legend(ncol=3, loc="upper right")
    ax.set_xticks(x)
    ax.set_xticklabels(instances, rotation=45, ha="right")

fig2.tight_layout()
fig2.savefig(PLOTS_DIR / "fig2_feasibility_bars.png", bbox_inches="tight")
print("Zapisano fig2_feasibility_bars.png")

# ── Rysunek 3: Jakość rozwiązań wykonalnych (boxploty, 300k) ─────────────────

# Wybierz instancje, gdzie przynajmniej jeden config ma wykonalne rozwiązania
feasible_instances = [
    inst for inst in instances
    if any(obj_feasible(rows[300_000].get(cfg, {}).get(inst, [])) for cfg in configs)
]

fig3, axes3 = plt.subplots(
    len(feasible_instances), 1,
    figsize=(12, 2.5 * len(feasible_instances)),
    squeeze=False,
)
fig3.suptitle("Koszt mięki (objective) — tylko wykonalne przebiegi, budżet 300k",
              fontweight="bold", y=1.0)

for ii, inst in enumerate(feasible_instances):
    ax = axes3[ii, 0]
    data_per_cfg = []
    labels_used = []
    for cfg in configs:
        d = obj_feasible(rows[300_000].get(cfg, {}).get(inst, []))
        if d:
            data_per_cfg.append(d)
            labels_used.append(cfg)

    bp = ax.boxplot(data_per_cfg, vert=True, patch_artist=True,
                    medianprops=dict(color="black", linewidth=1.5),
                    flierprops=dict(marker=".", markersize=3, alpha=0.5))
    for patch, cfg in zip(bp["boxes"], labels_used):
        patch.set_facecolor(COLORS[cfg])
        patch.set_alpha(0.75)

    ax.set_xticks(range(1, len(labels_used) + 1))
    ax.set_xticklabels(labels_used, rotation=15, ha="right")
    ax.set_title(inst, loc="left", fontsize=9, fontweight="bold")
    ax.set_ylabel("objective")
    ax.grid(axis="y", linestyle=":", alpha=0.5)

fig3.tight_layout()
fig3.savefig(PLOTS_DIR / "fig3_objective_boxplots.png", bbox_inches="tight")
print("Zapisano fig3_objective_boxplots.png")

# ── Rysunek 4: Poprawa 100k → 300k (współczynnik wykonalności) ───────────────

fig4, ax4 = plt.subplots(figsize=(12, 5))
fig4.suptitle("Przyrost wykonalności przy przejściu 100k → 300k iteracji",
              fontweight="bold")

x = np.arange(len(instances))
width = 0.75 / n_cfg

for ci, cfg in enumerate(configs):
    deltas = []
    for inst in instances:
        f100 = feas_rate(rows[100_000].get(cfg, {}).get(inst, []))
        f300 = feas_rate(rows[300_000].get(cfg, {}).get(inst, []))
        deltas.append((f300 - f100) * 100 if not (np.isnan(f100) or np.isnan(f300)) else 0.0)
    offset = (ci - n_cfg / 2 + 0.5) * width
    ax4.bar(x + offset, deltas, width, label=cfg,
            color=COLORS[cfg], alpha=0.9, edgecolor="white", linewidth=0.3)

ax4.axhline(0, color="black", linewidth=0.8)
ax4.set_xticks(x)
ax4.set_xticklabels(instances, rotation=45, ha="right")
ax4.set_ylabel("Δ % wykonalnych (300k − 100k)")
ax4.legend(ncol=3)
ax4.grid(axis="y", linestyle=":", alpha=0.4)
fig4.tight_layout()
fig4.savefig(PLOTS_DIR / "fig4_budget_improvement.png", bbox_inches="tight")
print("Zapisano fig4_budget_improvement.png")

# ── Rysunek 5: Zagregowane rankingi (Wilcoxon vs UCB tuned, 300k) ─────────────

# Dla każdej pary (config, instance) zbieramy vektory inf i porównujemy z UCB-tuned
fig5, axes5 = plt.subplots(1, 2, figsize=(14, 5))
fig5.suptitle("Porównanie par: Wilcoxon (rank-sum) relative to UCB (tuned), 300k",
              fontweight="bold")

baseline_cfg = "UCB (tuned)"
other_cfgs = [c for c in configs if c != baseline_cfg]

for ax, metric_name in zip(axes5, ["infeasibility_after", "objective_after"]):
    pvals = np.full((len(other_cfgs), len(instances)), np.nan)
    dirs = np.zeros((len(other_cfgs), len(instances)))  # +1 lepiej, -1 gorzej

    for ci, cfg in enumerate(other_cfgs):
        for ii, inst in enumerate(instances):
            base = rows[300_000].get(baseline_cfg, {}).get(inst, [])
            comp = rows[300_000].get(cfg, {}).get(inst, [])
            if not base or not comp:
                continue
            if metric_name == "infeasibility_after":
                b_vals = [v[0] for v in base]
                c_vals = [v[0] for v in comp]
            else:
                b_vals = [v[1] for v in base if v[0] == 0]
                c_vals = [v[1] for v in comp if v[0] == 0]
            if len(b_vals) < 5 or len(c_vals) < 5:
                continue
            try:
                stat, p = scipy_stats.mannwhitneyu(c_vals, b_vals, alternative="two-sided")
                pvals[ci, ii] = p
                dirs[ci, ii] = 1 if np.median(c_vals) < np.median(b_vals) else -1
            except Exception:
                pass

    # Heatmapa p-wartości z kierunkiem
    cmap = matplotlib.colors.LinearSegmentedColormap.from_list(
        "pval", ["#2ecc71", "#ecf0f1", "#e74c3c"]
    )
    # Przekształć: zielony = lepsza (dirs=-1 to dla inf mniejsze), czerwony = gorsza
    sign_p = np.where(np.isnan(pvals), np.nan, dirs * (1 - pvals))
    im5 = ax.imshow(sign_p, aspect="auto", vmin=-1, vmax=1, cmap=cmap)
    ax.set_xticks(range(len(instances)))
    ax.set_xticklabels(instances, rotation=45, ha="right")
    ax.set_yticks(range(len(other_cfgs)))
    ax.set_yticklabels(other_cfgs)

    label = "naruszeń twardych" if metric_name == "infeasibility_after" else "objective (feasible)"
    ax.set_title(f"Metryka: {label}\n(zielony = lepsza od UCB tuned, p < 0.05)")

    for ci2 in range(len(other_cfgs)):
        for ii2 in range(len(instances)):
            p = pvals[ci2, ii2]
            if not np.isnan(p):
                marker = "✓" if p < 0.05 else ("·" if p < 0.1 else "")
                ax.text(ii2, ci2, f"{p:.2f}\n{marker}", ha="center", va="center",
                        fontsize=6.5, color="black")

    plt.colorbar(im5, ax=ax, shrink=0.6)

fig5.tight_layout()
fig5.savefig(PLOTS_DIR / "fig5_wilcoxon_heatmap.png", bbox_inches="tight")
print("Zapisano fig5_wilcoxon_heatmap.png")

# ── Rysunek 6: Zbiorczy ranking — mediany per config ─────────────────────────

fig6, axes6 = plt.subplots(1, 2, figsize=(12, 5))
fig6.suptitle("Zbiorczy wynik — mediana wykonalności i objective po wszystkich instancjach",
              fontweight="bold")

for ax, budget in zip(axes6, budgets):
    cfg_feas = {}
    cfg_obj = {}
    for cfg in configs:
        feas_vals = []
        obj_vals = []
        for inst in instances:
            d = rows[budget].get(cfg, {}).get(inst, [])
            if d:
                feas_vals.append(feas_rate(d) * 100)
                feasible = obj_feasible(d)
                if feasible:
                    obj_vals.append(np.median(feasible))
        cfg_feas[cfg] = feas_vals
        cfg_obj[cfg] = obj_vals

    # Wykres: mediana wykonalności vs mediana objective
    for cfg in configs:
        if cfg_feas[cfg] and cfg_obj[cfg]:
            ax.scatter(
                np.median(cfg_feas[cfg]),
                np.median(cfg_obj[cfg]),
                s=120, color=COLORS[cfg], label=cfg,
                edgecolors="black", linewidths=0.6, zorder=5,
            )
            ax.errorbar(
                np.median(cfg_feas[cfg]),
                np.median(cfg_obj[cfg]),
                xerr=[[np.median(cfg_feas[cfg]) - np.percentile(cfg_feas[cfg], 25)],
                      [np.percentile(cfg_feas[cfg], 75) - np.median(cfg_feas[cfg])]],
                yerr=[[np.median(cfg_obj[cfg]) - np.percentile(cfg_obj[cfg], 25)],
                      [np.percentile(cfg_obj[cfg], 75) - np.median(cfg_obj[cfg])]],
                color=COLORS[cfg], alpha=0.4, linewidth=1,
            )

    ax.set_xlabel("Mediana % wykonalnych (per instancja)")
    ax.set_ylabel("Mediana objective — feasible (per instancja)")
    ax.set_title(f"Budżet: {budget // 1000}k iteracji")
    ax.legend()
    ax.grid(linestyle=":", alpha=0.4)

fig6.tight_layout()
fig6.savefig(PLOTS_DIR / "fig6_aggregate_scatter.png", bbox_inches="tight")
print("Zapisano fig6_aggregate_scatter.png")

# ── Tekstowe podsumowanie ─────────────────────────────────────────────────────

print()
print("=" * 90)
print("PODSUMOWANIE — budżet 300k, N=50 seedów per instancja")
print("=" * 90)

headers = ["Konfiguracja", "feas% (avg)", "feas% (min inst)", "obj med (feasible)", "wins vs UCB-tuned"]
print(f"{'Konfiguracja':<22} {'feas% avg':>10} {'feas% min':>10} {'obj med':>12}")
print("-" * 58)

for cfg in configs:
    feas_vals = []
    obj_vals = []
    for inst in instances:
        d = rows[300_000].get(cfg, {}).get(inst, [])
        if d:
            feas_vals.append(feas_rate(d) * 100)
            feasible = obj_feasible(d)
            if feasible:
                obj_vals.append(np.median(feasible))
    if feas_vals:
        print(f"{cfg:<22} {np.mean(feas_vals):>10.1f}% {min(feas_vals):>9.0f}%  {np.median(obj_vals):>11.1f}")

print()
print(f"Wykresy zapisane do: {PLOTS_DIR.resolve()}")
print()
print("Pliki PNG:")
for p in sorted(PLOTS_DIR.glob("*.png")):
    print(f"  {p.name}")
