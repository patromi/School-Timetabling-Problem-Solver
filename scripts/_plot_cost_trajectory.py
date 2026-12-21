#!/usr/bin/env python
"""Trajektoria kosztu twardego i miękkiego w czasie — wyraźne dwie fazy."""

import json
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np

matplotlib.rcParams.update({
    "font.size": 9, "axes.titlesize": 10, "axes.labelsize": 9,
    "xtick.labelsize": 8, "ytick.labelsize": 8,
    "legend.fontsize": 8.5, "figure.dpi": 150,
})

LOGS_DIR = Path("data/logs_v2")
OUT_DIR = Path("data/results/stagnation_analysis")

COLORS = {"random": "#aab4c4", "epsilon-greedy": "#6fa8dc", "ucb": "#2a6496"}
LABELS = {"random": "random", "epsilon-greedy": "ε-greedy", "ucb": "UCB"}
LS     = {"random": ":", "epsilon-greedy": "--", "ucb": "-"}

# ── Wczytaj logi ─────────────────────────────────────────────────────────────
data: dict[str, dict[str, list[list[dict]]]] = defaultdict(lambda: defaultdict(list))
summaries: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))

for path in sorted(LOGS_DIR.glob("*.jsonl")):
    events = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    bests = [e for e in events if e["event"] == "new_best"]
    summ  = [e for e in events if e["event"] == "run_summary"]
    if not summ:
        continue
    inst = summ[0]["instance_id"]
    sel  = summ[0]["selector"]
    data[inst][sel].append(bests)
    summaries[inst][sel].append(summ[0])

instances = sorted(data.keys())
selectors = ["random", "epsilon-greedy", "ucb"]

# ── Per instancja: jeden rysunek, dwa panele (inf i obj), czas na osi X ──────
for inst in instances:
    fig, (ax_top, ax_bot) = plt.subplots(
        2, 1, figsize=(10, 7),
        gridspec_kw={"hspace": 0.12, "height_ratios": [1, 1]},
        sharex=True,
    )
    fig.suptitle(f"{inst} — trajektoria kosztu w czasie", fontweight="bold", fontsize=11)

    # Szary pasek tła gdy inf > 0 (faza twarda)
    # Wyznacz moment gdy mediana UCB osiąga inf=0
    feasible_t = {}
    for sel in selectors:
        runs = data[inst][sel]
        if not runs:
            continue
        t0s = []
        for run in runs:
            for e in run:
                if e["infeasibility"] == 0:
                    t0s.append(e["elapsed_s"])
                    break
        if t0s:
            feasible_t[sel] = np.median(t0s)

    for sel in selectors:
        runs = data[inst][sel]
        if not runs:
            continue
        col = COLORS[sel]
        lab = LABELS[sel]

        max_t = max((r[-1]["elapsed_s"] for r in runs if r), default=0)
        t_grid = np.linspace(0, max_t, 500)

        inf_curves, obj_curves = [], []
        for run in runs:
            if not run:
                continue
            ts   = np.array([e["elapsed_s"] for e in run])
            infs = np.array([e["infeasibility"] for e in run], dtype=float)
            objs = np.array([e["objective"] for e in run], dtype=float)
            inf_curves.append(np.interp(t_grid, ts, infs, left=infs[0], right=infs[-1]))
            obj_curves.append(np.interp(t_grid, ts, objs, left=objs[0], right=objs[-1]))

        inf_arr = np.array(inf_curves)
        obj_arr = np.array(obj_curves)

        med_inf = np.median(inf_arr, axis=0)
        q25_inf = np.percentile(inf_arr, 25, axis=0)
        q75_inf = np.percentile(inf_arr, 75, axis=0)

        med_obj = np.median(obj_arr, axis=0)
        q25_obj = np.percentile(obj_arr, 25, axis=0)
        q75_obj = np.percentile(obj_arr, 75, axis=0)

        ft = feasible_t.get(sel)
        label_full = f"{lab}" + (f"  (inf→0 @ {ft:.0f}s)" if ft else "")

        ax_top.plot(t_grid, med_inf, color=col, lw=2, ls=LS[sel], label=label_full)
        ax_top.fill_between(t_grid, q25_inf, q75_inf, color=col, alpha=0.15)

        ax_bot.plot(t_grid, med_obj, color=col, lw=2, ls=LS[sel], label=label_full)
        ax_bot.fill_between(t_grid, q25_obj, q75_obj, color=col, alpha=0.15)

        # Pionowa linia — moment osiągnięcia wykonalności
        if ft:
            ax_top.axvline(ft, color=col, lw=0.9, ls=LS[sel], alpha=0.5)
            ax_bot.axvline(ft, color=col, lw=0.9, ls=LS[sel], alpha=0.5)

    # Szary pasek tła = faza twarda (przed min(feasible_t))
    if feasible_t:
        phase_end = min(feasible_t.values())
        for ax in (ax_top, ax_bot):
            ax.axvspan(0, phase_end, color="#f0f0f0", zorder=0)

    # Styl paneli
    ax_top.set_ylabel("naruszenia twarde (inf)", fontsize=9)
    ax_top.axhline(0, color="black", lw=0.8)
    ax_top.set_ylim(bottom=0)
    ax_top.legend(loc="upper right")
    ax_top.grid(axis="both", linestyle=":", alpha=0.4)
    ax_top.annotate("← faza twarda", xy=(0.01, 0.92), xycoords="axes fraction",
                    fontsize=7.5, color="#888")

    ax_bot.set_ylabel("objective (koszt miękki)", fontsize=9)
    ax_bot.set_xlabel("Czas [s]", fontsize=9)
    ax_bot.set_ylim(bottom=0)
    ax_bot.legend(loc="upper right")
    ax_bot.grid(axis="both", linestyle=":", alpha=0.4)

    # Adnotacja fazy
    if feasible_t:
        phase_end = min(feasible_t.values())
        max_t_all = max(
            r[-1]["elapsed_s"]
            for sel in selectors
            for runs in [data[inst][sel]]
            for r in runs if r
        )
        mid_soft = (phase_end + max_t_all) / 2
        ax_bot.annotate("← faza miękka →",
                        xy=(mid_soft, ax_bot.get_ylim()[1] * 0.95),
                        ha="center", fontsize=7.5, color="#666")

    out = OUT_DIR / f"trajectory_{inst.replace('-', '_')}.png"
    fig.savefig(out, bbox_inches="tight")
    plt.close(fig)
    print(f"Zapisano: {out.name}")
