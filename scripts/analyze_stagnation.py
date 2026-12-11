#!/usr/bin/env python
"""Analiza stagnacji — logi data/logs_v2/.

Cztery sekcje:
1. Trajektoria kosztu (inf + obj) w czasie per selektor
2. Rozkład przerw między poprawami (stagnacja) — histogram + ECDF
3. Aktywność heurystyk w oknach czasowych (avg_reward)
4. Zbiorcze statystyki stagnacji per selektor

Użycie:
    uv run python scripts/analyze_stagnation.py [katalog_logów]
"""

import json
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
import numpy as np

matplotlib.rcParams.update({
    "font.size": 8.5, "axes.titlesize": 9.5, "axes.labelsize": 8.5,
    "xtick.labelsize": 7.5, "ytick.labelsize": 7.5,
    "legend.fontsize": 7.5, "figure.dpi": 150,
})

LOGS_DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/logs_v2")
OUT_DIR = LOGS_DIR.parent / "results" / "stagnation_analysis"
OUT_DIR.mkdir(parents=True, exist_ok=True)

COLORS = {"random": "#aab4c4", "epsilon-greedy": "#6fa8dc", "ucb": "#2a6496"}
LABELS = {"random": "random", "epsilon-greedy": "ε-greedy", "ucb": "UCB"}
LS = {"random": ":", "epsilon-greedy": "--", "ucb": "-"}

# ── Wczytaj wszystkie logi ────────────────────────────────────────────────────
# data[instance][selector] = list of runs, each run = list of new_best events
data: dict[str, dict[str, list[list[dict]]]] = defaultdict(lambda: defaultdict(list))
windows: dict[str, dict[str, list[list[dict]]]] = defaultdict(lambda: defaultdict(list))
summaries: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))

for path in sorted(LOGS_DIR.glob("*.jsonl")):
    events = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    bests = [e for e in events if e["event"] == "new_best"]
    wins  = [e for e in events if e["event"] == "selector_window"]
    summ  = [e for e in events if e["event"] == "run_summary"]
    if not summ:
        continue
    inst = summ[0]["instance_id"]
    sel  = summ[0]["selector"]
    data[inst][sel].append(bests)
    windows[inst][sel].append(wins)
    summaries[inst][sel].append(summ[0])

instances = sorted(data.keys())
selectors = ["random", "epsilon-greedy", "ucb"]

# ── Helper: stagnation gaps ───────────────────────────────────────────────────
def stagnation_gaps_steps(bests: list[dict]) -> list[int]:
    """Liczba kroków między kolejnymi poprawami."""
    gaps = []
    for i in range(1, len(bests)):
        gaps.append(bests[i]["step"] - bests[i - 1]["step"])
    return gaps

def stagnation_gaps_time(bests: list[dict]) -> list[float]:
    gaps = []
    for i in range(1, len(bests)):
        gaps.append(bests[i]["elapsed_s"] - bests[i - 1]["elapsed_s"])
    return gaps

# ═══════════════════════════════════════════════════════════════════════════════
# Rysunek 1: Trajektoria inf i obj w czasie — per instancja, mediany + IQR
# ═══════════════════════════════════════════════════════════════════════════════
n_inst = len(instances)
fig1, axes1 = plt.subplots(n_inst, 2, figsize=(13, 3.6 * n_inst),
                            gridspec_kw={"hspace": 0.5, "wspace": 0.3})
fig1.suptitle("Trajektoria kosztu w czasie — mediana po seedach ± IQR",
              fontweight="bold", fontsize=11)

for ri, inst in enumerate(instances):
    ax_inf = axes1[ri, 0]
    ax_obj = axes1[ri, 1]
    ax_inf.set_title(f"{inst} — naruszenia twarde", loc="left")
    ax_obj.set_title(f"{inst} — objective (wykonalne przebiegi)", loc="left")

    for sel in selectors:
        runs = data[inst][sel]
        if not runs:
            continue
        col = COLORS[sel]
        lab = LABELS[sel]

        # Zbierz max czas przebiegu
        max_t = max(r[-1]["elapsed_s"] for r in runs if r)
        t_grid = np.linspace(0, max_t, 300)

        inf_curves, obj_curves = [], []
        for run in runs:
            if not run:
                continue
            ts = np.array([e["elapsed_s"] for e in run])
            infs = np.array([e["infeasibility"] for e in run])
            objs = np.array([e["objective"] for e in run])
            # interpoluj schodkowo
            inf_curves.append(np.interp(t_grid, ts, infs, left=infs[0], right=infs[-1]))
            obj_curves.append(np.interp(t_grid, ts, objs, left=objs[0], right=objs[-1]))

        if not inf_curves:
            continue
        inf_arr = np.array(inf_curves)
        obj_arr = np.array(obj_curves)

        med_inf = np.median(inf_arr, axis=0)
        q25_inf = np.percentile(inf_arr, 25, axis=0)
        q75_inf = np.percentile(inf_arr, 75, axis=0)

        med_obj = np.median(obj_arr, axis=0)
        q25_obj = np.percentile(obj_arr, 25, axis=0)
        q75_obj = np.percentile(obj_arr, 75, axis=0)

        ax_inf.plot(t_grid, med_inf, color=col, lw=1.5, ls=LS[sel], label=lab)
        ax_inf.fill_between(t_grid, q25_inf, q75_inf, color=col, alpha=0.15)
        ax_obj.plot(t_grid, med_obj, color=col, lw=1.5, ls=LS[sel], label=lab)
        ax_obj.fill_between(t_grid, q25_obj, q75_obj, color=col, alpha=0.15)

    for ax in (ax_inf, ax_obj):
        ax.set_xlabel("Czas [s]")
        ax.legend()
        ax.grid(linestyle=":", alpha=0.4)
        ax.set_ylim(bottom=0)
    ax_inf.set_ylabel("infeasibility")
    ax_obj.set_ylabel("objective")

fig1.savefig(OUT_DIR / "fig1_trajectory.png", bbox_inches="tight")
print("Zapisano fig1_trajectory.png")

# ═══════════════════════════════════════════════════════════════════════════════
# Rysunek 2: Rozkład przerw między poprawami (stagnacja)
# ═══════════════════════════════════════════════════════════════════════════════
fig2, axes2 = plt.subplots(n_inst, 2, figsize=(13, 3.4 * n_inst),
                            gridspec_kw={"hspace": 0.5, "wspace": 0.3})
fig2.suptitle("Rozkład przerw między kolejnymi poprawami najlepszego rozwiązania",
              fontweight="bold", fontsize=11)

for ri, inst in enumerate(instances):
    ax_hist = axes2[ri, 0]
    ax_ecdf = axes2[ri, 1]
    ax_hist.set_title(f"{inst} — histogram (kroki)", loc="left")
    ax_ecdf.set_title(f"{inst} — ECDF (kroki)", loc="left")

    all_gaps: dict[str, list[int]] = {}
    for sel in selectors:
        gaps: list[int] = []
        for run in data[inst][sel]:
            gaps.extend(stagnation_gaps_steps(run))
        if gaps:
            all_gaps[sel] = gaps

    if not all_gaps:
        continue

    max_gap = max(max(g) for g in all_gaps.values())
    bins = np.linspace(0, min(max_gap, np.percentile(
        [g for gs in all_gaps.values() for g in gs], 95)), 40)

    for sel, gaps in all_gaps.items():
        col = COLORS[sel]
        lab = f"{LABELS[sel]} (med={int(np.median(gaps))})"
        ax_hist.hist(gaps, bins=bins, color=col, alpha=0.5, label=lab, density=True)
        # ECDF
        sorted_g = np.sort(gaps)
        ecdf = np.arange(1, len(sorted_g) + 1) / len(sorted_g)
        ax_ecdf.plot(sorted_g, ecdf, color=col, lw=1.5, ls=LS[sel], label=lab)

    ax_hist.set_xlabel("Kroki do następnej poprawy")
    ax_hist.set_ylabel("Gęstość")
    ax_hist.legend()
    ax_hist.grid(linestyle=":", alpha=0.4)

    ax_ecdf.set_xlabel("Kroki do następnej poprawy")
    ax_ecdf.set_ylabel("P(przerwa ≤ x)")
    ax_ecdf.axhline(0.5, color="gray", lw=0.7, linestyle=":")
    ax_ecdf.legend()
    ax_ecdf.grid(linestyle=":", alpha=0.4)

fig2.savefig(OUT_DIR / "fig2_stagnation_gaps.png", bbox_inches="tight")
print("Zapisano fig2_stagnation_gaps.png")

# ═══════════════════════════════════════════════════════════════════════════════
# Rysunek 3: Aktywność heurystyk w oknach — avg_reward per heurystyka w czasie
# ═══════════════════════════════════════════════════════════════════════════════
for inst in instances:
    fig3, axes3 = plt.subplots(1, len(selectors), figsize=(14, 4),
                                gridspec_kw={"wspace": 0.35})
    fig3.suptitle(f"{inst} — avg_reward heurystyk w oknach czasowych",
                  fontweight="bold")

    for ci, sel in enumerate(selectors):
        ax = axes3[ci]
        ax.set_title(LABELS[sel])
        win_runs = windows[inst][sel]
        if not win_runs:
            ax.text(0.5, 0.5, "brak danych", ha="center", va="center",
                    transform=ax.transAxes)
            continue

        # Zbierz wszystkie heurystyki
        h_names: set[str] = set()
        for run in win_runs:
            for w in run:
                h_names.update(w["heuristics"].keys())
        h_names_sorted = sorted(h_names)

        # Dla każdego okna uśrednij po seedach
        # Zakładamy, że okna mają te same indeksy
        n_wins = max(len(run) for run in win_runs)
        h_cmap = plt.colormaps["tab10"]

        for hi, h in enumerate(h_names_sorted):
            rewards_per_win = []
            for w_idx in range(n_wins):
                vals = []
                for run in win_runs:
                    if w_idx < len(run):
                        r = run[w_idx]["heuristics"].get(h, {}).get("avg_reward", None)
                        if r is not None:
                            vals.append(r)
                rewards_per_win.append(np.mean(vals) if vals else np.nan)

            x = np.arange(len(rewards_per_win))
            ax.plot(x, rewards_per_win, marker="o", markersize=3,
                    label=h, color=h_cmap(hi / max(len(h_names_sorted) - 1, 1)),
                    lw=1.2)

        ax.set_xlabel("Numer okna")
        ax.set_ylabel("avg_reward (śr. po seedach)")
        ax.legend(fontsize=6.5, ncol=1, loc="upper right")
        ax.grid(linestyle=":", alpha=0.4)
        ax.set_ylim(bottom=0)

    out_path = OUT_DIR / f"fig3_heuristic_activity_{inst.replace('-', '_')}.png"
    fig3.savefig(out_path, bbox_inches="tight")
    print(f"Zapisano {out_path.name}")
    plt.close(fig3)

# ═══════════════════════════════════════════════════════════════════════════════
# Rysunek 4 + tabela tekstowa: Zbiorcze statystyki stagnacji
# ═══════════════════════════════════════════════════════════════════════════════
print()
print("=" * 80)
print("STATYSTYKI STAGNACJI — przerwy między kolejnymi poprawami (w krokach)")
print("=" * 80)
hdr = f"{'Instancja':<12} {'Selektor':<16} {'N_gaps':>7} {'mediana':>8} {'p75':>8} {'p90':>8} {'p95':>8} {'maks':>8}"
print(hdr)
print("-" * len(hdr))

stats_rows = []
for inst in instances:
    for sel in selectors:
        gaps: list[int] = []
        for run in data[inst][sel]:
            gaps.extend(stagnation_gaps_steps(run))
        if gaps:
            stats_rows.append((inst, LABELS[sel], len(gaps),
                                int(np.median(gaps)),
                                int(np.percentile(gaps, 75)),
                                int(np.percentile(gaps, 90)),
                                int(np.percentile(gaps, 95)),
                                int(np.max(gaps))))
            print(f"{inst:<12} {LABELS[sel]:<16} {len(gaps):>7} "
                  f"{int(np.median(gaps)):>8} {int(np.percentile(gaps,75)):>8} "
                  f"{int(np.percentile(gaps,90)):>8} {int(np.percentile(gaps,95)):>8} "
                  f"{int(np.max(gaps)):>8}")

# Wykres zbiorczy: mediana + p95 stagnacji per inst × sel
fig4, (ax4a, ax4b) = plt.subplots(1, 2, figsize=(12, 4),
                                    gridspec_kw={"wspace": 0.35})
fig4.suptitle("Zbiorcze statystyki stagnacji — przerwy między poprawami (kroki)",
              fontweight="bold")

inst_x = np.arange(len(instances))
n_sel = len(selectors)
width = 0.72 / n_sel

for ci, sel in enumerate(selectors):
    medians = []
    p95s = []
    for inst in instances:
        gaps = []
        for run in data[inst][sel]:
            gaps.extend(stagnation_gaps_steps(run))
        if gaps:
            medians.append(np.median(gaps))
            p95s.append(np.percentile(gaps, 95))
        else:
            medians.append(np.nan)
            p95s.append(np.nan)

    offset = (ci - n_sel / 2 + 0.5) * width
    ax4a.bar(inst_x + offset, medians, width, label=LABELS[sel],
             color=COLORS[sel], alpha=0.85, edgecolor="white", linewidth=0.3)
    ax4b.bar(inst_x + offset, p95s, width, label=LABELS[sel],
             color=COLORS[sel], alpha=0.85, edgecolor="white", linewidth=0.3)

for ax, title in [(ax4a, "Mediana przerwy [kroki]"), (ax4b, "P95 przerwy [kroki]")]:
    ax.set_xticks(inst_x)
    ax.set_xticklabels(instances, rotation=35, ha="right")
    ax.set_ylabel(title)
    ax.legend()
    ax.grid(axis="y", linestyle=":", alpha=0.4)

fig4.savefig(OUT_DIR / "fig4_stagnation_summary.png", bbox_inches="tight")
print()
print(f"Zapisano fig4_stagnation_summary.png")
print(f"\nWszystkie wykresy: {OUT_DIR.resolve()}")
