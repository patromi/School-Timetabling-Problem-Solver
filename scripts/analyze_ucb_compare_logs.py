#!/usr/bin/env python
"""Pełna analiza logów ucb_compare_v2 — trajectorie, stagnacja, heurystyki.

Źródło: data/logs_ucb_compare_v2/{dostrojone,pr92_sa,pr92_salex}_{100000,300000}/
5 konfiguracji × 13 instancji × 50 seedów × 2 budżety

Wyniki: data/results/ucb_compare_v2/plots_logs/
"""

import json
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import matplotlib.ticker
import numpy as np

matplotlib.rcParams.update({
    "font.size": 8.5, "axes.titlesize": 9.5, "axes.labelsize": 8.5,
    "xtick.labelsize": 7.5, "ytick.labelsize": 7.5,
    "legend.fontsize": 7.5, "figure.dpi": 150,
})

LOGS_BASE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/logs_ucb_compare_v2")
OUT_DIR = Path("data/results/ucb_compare_v2/plots_logs")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# ── Mapowanie nazw plików → etykiety ─────────────────────────────────────────
def parse_logname(stem: str) -> tuple[str, str, str] | None:
    """Zwraca (instance, selector_label, acceptance_label) lub None."""
    # Format: {inst}_{selector}_{acceptance}_seed{nn}  (bez seed)
    for sel_raw, sel_lab in [
        ("ucb-discounted_sa-lex", "UCB-disc + SA-lex"),
        ("ucb-discounted_sa",     "UCB-disc + SA"),
        ("ucb_sa",                "UCB (tuned)"),
        ("epsilon-greedy_sa",     "ε-greedy"),
        ("random_sa",             "random"),
    ]:
        if sel_raw in stem:
            inst = stem.replace(f"_{sel_raw}", "")
            return inst, sel_lab, sel_raw
    return None

CONFIGS = ["random", "ε-greedy", "UCB (tuned)", "UCB-disc + SA", "UCB-disc + SA-lex"]
COLORS  = {
    "random":             "#aab4c4",
    "ε-greedy":           "#6fa8dc",
    "UCB (tuned)":        "#2a6496",
    "UCB-disc + SA":      "#e06c1a",
    "UCB-disc + SA-lex":  "#c0392b",
}
LS = {
    "random":             ":",
    "ε-greedy":           "--",
    "UCB (tuned)":        "-",
    "UCB-disc + SA":      "-.",
    "UCB-disc + SA-lex":  (0, (3, 1, 1, 1)),
}

# ── Wczytaj logi ─────────────────────────────────────────────────────────────
# runs[budget][cfg][inst] = list of run-dicts {bests, windows, summary}
RunData = dict[str, dict[str, dict[str, list[dict]]]]

def load_logs(budget: int) -> dict[str, dict[str, list[list[dict]]]]:
    """Zwraca data[cfg][inst] = list of list-of-new_best-events."""
    result: dict[str, dict[str, list[list[dict]]]] = defaultdict(lambda: defaultdict(list))
    for subdir in LOGS_BASE.iterdir():
        if not subdir.is_dir():
            continue
        if str(budget) not in subdir.name:
            continue
        for path in sorted(subdir.glob("*.jsonl")):
            stem = path.stem  # bez _seed\d+
            stem_no_seed = "_".join(stem.split("_")[:-1]) if stem.split("_")[-1].startswith("seed") else stem
            parsed = parse_logname(stem_no_seed)
            if parsed is None:
                continue
            inst, cfg, _ = parsed
            events = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
            bests   = [e for e in events if e["event"] == "new_best"]
            result[cfg][inst].append(bests)
    return result

print("Wczytywanie logów 300k…")
data300 = load_logs(300_000)
print("Wczytywanie logów 100k…")
data100 = load_logs(100_000)

instances = sorted({inst for d in data300.values() for inst in d}, key=lambda x: (x[:2], x))
configs   = [c for c in CONFIGS if c in data300]
print(f"Instancje: {instances}")
print(f"Konfiguracje: {configs}")

# ── Helper: interpoluj trajektorię na siatkę czasu ───────────────────────────
def interpolate(runs: list[list[dict]], t_grid: np.ndarray, field: str) -> np.ndarray | None:
    curves = []
    for run in runs:
        if not run:
            continue
        ts   = np.array([e["step"] for e in run], dtype=float)
        vals = np.array([e[field] for e in run], dtype=float)
        curves.append(np.interp(t_grid, ts, vals, left=vals[0], right=vals[-1]))
    if not curves:
        return None
    return np.array(curves)


def stagnation_gaps(runs: list[list[dict]]) -> list[int]:
    gaps = []
    for run in runs:
        for i in range(1, len(run)):
            gaps.append(run[i]["step"] - run[i - 1]["step"])
    return gaps


# ═══════════════════════════════════════════════════════════════════════════════
# Fig 1: Trajektoria inf i obj — per instancja, 5 konfiguracji, 300k
# ═══════════════════════════════════════════════════════════════════════════════
print("\nGeneruję wykresy trajektorii…")

for inst in instances:
    fig, (ax_inf, ax_obj) = plt.subplots(
        2, 1, figsize=(11, 7.5),
        gridspec_kw={"hspace": 0.1, "height_ratios": [1, 1]},
        sharex=True,
    )
    fig.suptitle(f"{inst} — trajektoria kosztu (300k iteracji, 50 seedów)",
                 fontweight="bold", fontsize=11)

    max_step = max(
        (run[-1]["step"] for cfg in configs
         for runs in [data300[cfg].get(inst, [])]
         for run in runs if run),
        default=300_000,
    )
    t_grid = np.linspace(0, max_step, 500)

    feasible_step: dict[str, float] = {}
    for cfg in configs:
        runs = data300[cfg].get(inst, [])
        if not runs:
            continue
        s0s = [next((e["step"] for e in run if e["infeasibility"] == 0), None)
               for run in runs]
        s0s_valid = [s for s in s0s if s is not None]
        if s0s_valid:
            feasible_step[cfg] = float(np.median(s0s_valid))

    # Szary pasek — faza twarda (do najwcześniejszego momentu wykonalności)
    if feasible_step:
        phase_end = min(feasible_step.values())
        for ax in (ax_inf, ax_obj):
            ax.axvspan(0, phase_end, color="#f2f2f2", zorder=0, label="_")

    for cfg in configs:
        runs = data300[cfg].get(inst, [])
        if not runs:
            continue
        col = COLORS[cfg]

        inf_arr = interpolate(runs, t_grid, "infeasibility")
        obj_arr = interpolate(runs, t_grid, "objective")
        if inf_arr is None:
            continue

        fs = feasible_step.get(cfg)
        lab = cfg + (f"  [{fs/1000:.0f}k it]" if fs else "")

        for ax, arr in [(ax_inf, inf_arr), (ax_obj, obj_arr)]:
            med = np.median(arr, axis=0)
            q25 = np.percentile(arr, 25, axis=0)
            q75 = np.percentile(arr, 75, axis=0)
            ax.plot(t_grid, med, color=col, lw=2, ls=LS[cfg],
                    label=lab if ax is ax_inf else cfg)
            ax.fill_between(t_grid, q25, q75, color=col, alpha=0.12)

        if fs:
            ax_inf.axvline(fs, color=col, lw=0.8, ls=LS[cfg], alpha=0.45)
            ax_obj.axvline(fs, color=col, lw=0.8, ls=LS[cfg], alpha=0.45)

    ax_inf.set_ylabel("infeasibility")
    ax_inf.axhline(0, color="black", lw=0.8)
    ax_inf.set_ylim(bottom=0)
    ax_inf.legend(loc="upper right", title="Konfiguracja [it do inf=0]")
    ax_inf.grid(linestyle=":", alpha=0.4)
    ax_inf.annotate("← faza twarda", xy=(0.01, 0.94), xycoords="axes fraction",
                    fontsize=7, color="#888")

    ax_obj.set_ylabel("objective (koszt miękki)")
    ax_obj.set_xlabel("Iteracje")
    ax_obj.xaxis.set_major_formatter(
        matplotlib.ticker.FuncFormatter(lambda x, _: f"{int(x/1000)}k")
    )
    ax_obj.set_ylim(bottom=0)
    ax_obj.legend(loc="upper right")
    ax_obj.grid(linestyle=":", alpha=0.4)

    out = OUT_DIR / f"traj_{inst.replace('-', '_')}.png"
    fig.savefig(out, bbox_inches="tight")
    plt.close(fig)
    print(f"  {out.name}")

# ═══════════════════════════════════════════════════════════════════════════════
# Fig 2: Stagnacja — ECDF przerw między poprawami per instancja (300k)
# ═══════════════════════════════════════════════════════════════════════════════
print("\nGeneruję wykresy stagnacji…")

ncols = 3
nrows = int(np.ceil(len(instances) / ncols))
fig2, axes2 = plt.subplots(nrows, ncols, figsize=(14, 3.8 * nrows),
                            gridspec_kw={"hspace": 0.5, "wspace": 0.3})
fig2.suptitle("ECDF przerw między kolejnymi poprawami (kroki) — 300k iteracji",
              fontweight="bold", fontsize=11)

for idx, inst in enumerate(instances):
    ax = axes2.flat[idx]
    ax.set_title(inst, fontweight="bold", fontsize=9)
    for cfg in configs:
        gaps = stagnation_gaps(data300[cfg].get(inst, []))
        if not gaps:
            continue
        sg = np.sort(gaps)
        ecdf = np.arange(1, len(sg) + 1) / len(sg)
        # Pokaż do P97
        p97 = np.percentile(sg, 97)
        mask = sg <= p97
        ax.plot(sg[mask], ecdf[mask], color=COLORS[cfg], lw=1.4,
                ls=LS[cfg], label=f"{cfg} (med={int(np.median(gaps))})")
    ax.axhline(0.5, color="gray", lw=0.6, linestyle=":")
    ax.axhline(0.9, color="gray", lw=0.6, linestyle=":")
    ax.set_xlabel("kroki do następnej poprawy")
    ax.set_ylabel("P(≤ x)")
    ax.legend(fontsize=6, loc="lower right")
    ax.grid(linestyle=":", alpha=0.4)

for idx in range(len(instances), len(axes2.flat)):
    axes2.flat[idx].set_visible(False)

fig2.savefig(OUT_DIR / "stagnation_ecdf.png", bbox_inches="tight")
plt.close(fig2)
print("  stagnation_ecdf.png")

# ═══════════════════════════════════════════════════════════════════════════════
# Fig 3: Zbiorcze — mediana + P90 stagnacji per instancja per config
# ═══════════════════════════════════════════════════════════════════════════════
fig3, (ax3a, ax3b) = plt.subplots(1, 2, figsize=(14, 5),
                                   gridspec_kw={"wspace": 0.3})
fig3.suptitle("Statystyki stagnacji — mediana i P90 przerw między poprawami (300k)",
              fontweight="bold")

x = np.arange(len(instances))
n_cfg = len(configs)
w = 0.72 / n_cfg

for ci, cfg in enumerate(configs):
    meds, p90s = [], []
    for inst in instances:
        gaps = stagnation_gaps(data300[cfg].get(inst, []))
        meds.append(np.median(gaps) if gaps else np.nan)
        p90s.append(np.percentile(gaps, 90) if gaps else np.nan)
    off = (ci - n_cfg / 2 + 0.5) * w
    ax3a.bar(x + off, meds, w, label=cfg, color=COLORS[cfg], alpha=0.85,
             edgecolor="white", linewidth=0.3)
    ax3b.bar(x + off, p90s, w, label=cfg, color=COLORS[cfg], alpha=0.85,
             edgecolor="white", linewidth=0.3)

for ax, title in [(ax3a, "Mediana przerwy [kroki]"), (ax3b, "P90 przerwy [kroki]")]:
    ax.set_xticks(x)
    ax.set_xticklabels(instances, rotation=40, ha="right")
    ax.set_ylabel(title)
    ax.legend(fontsize=7, ncol=2)
    ax.grid(axis="y", linestyle=":", alpha=0.4)

fig3.savefig(OUT_DIR / "stagnation_summary.png", bbox_inches="tight")
plt.close(fig3)
print("  stagnation_summary.png")

# ═══════════════════════════════════════════════════════════════════════════════
# Fig 4: 100k vs 300k — czas do pierwszej wykonalności (violin)
# ═══════════════════════════════════════════════════════════════════════════════
print("\nGeneruję wykres czasu do wykonalności…")

# Instancje gdzie przynajmniej jeden config bywa wykonalny
feas_instances = [
    inst for inst in instances
    if any(
        any(any(e["infeasibility"] == 0 for e in run)
            for run in data300[cfg].get(inst, []))
        for cfg in configs
    )
]

fig4, axes4 = plt.subplots(
    len(feas_instances), 1,
    figsize=(12, 3.2 * len(feas_instances)),
    gridspec_kw={"hspace": 0.5},
    squeeze=False,
)
fig4.suptitle("Czas do pierwszej wykonalności per seed — 300k iteracji",
              fontweight="bold", fontsize=11)

for ri, inst in enumerate(feas_instances):
    ax = axes4[ri, 0]
    ax.set_title(inst, fontweight="bold", loc="left")
    vdata, vlabels, vcolors = [], [], []
    for cfg in configs:
        s0s = []
        for run in data300[cfg].get(inst, []):
            s0 = next((e["step"] for e in run if e["infeasibility"] == 0), None)
            if s0 is not None:
                s0s.append(s0)
        if len(s0s) >= 3:
            vdata.append(s0s)
            vlabels.append(f"{cfg}\n(n={len(s0s)})")
            vcolors.append(COLORS[cfg])

    if not vdata:
        ax.text(0.5, 0.5, "brak wykonalnych", ha="center", va="center",
                transform=ax.transAxes)
        continue

    parts = ax.violinplot(vdata, positions=range(len(vdata)),
                          showmedians=True, showextrema=True)
    for pc, col in zip(parts["bodies"], vcolors):
        pc.set_facecolor(col)
        pc.set_alpha(0.6)
    for key in ("cmedians", "cmins", "cmaxes", "cbars"):
        parts[key].set_color("black")
        parts[key].set_linewidth(0.8)

    ax.set_xticks(range(len(vlabels)))
    ax.set_xticklabels(vlabels, fontsize=7.5)
    ax.set_ylabel("iteracje do inf=0")
    ax.yaxis.set_major_formatter(
        matplotlib.ticker.FuncFormatter(lambda x, _: f"{int(x/1000)}k")
    )
    ax.grid(axis="y", linestyle=":", alpha=0.4)

fig4.savefig(OUT_DIR / "time_to_feasible.png", bbox_inches="tight")
plt.close(fig4)
print("  time_to_feasible.png")

# ── Podsumowanie tekstowe ─────────────────────────────────────────────────────
print()
print("=" * 85)
print("PODSUMOWANIE — czas do wykonalności i mediana stagnacji (300k)")
print("=" * 85)
print(f"{'Instancja':<12} {'Konfiguracja':<22} {'feas%':>6} {'it_feas med':>12} {'stag med':>9} {'stag P90':>9}")
print("-" * 75)
for inst in instances:
    for cfg in configs:
        runs = data300[cfg].get(inst, [])
        if not runs:
            continue
        t0s = []
        for run in runs:
            t0 = next((e["step"] for e in run if e["infeasibility"] == 0), None)
            if t0 is not None:
                t0s.append(t0)
        feas_pct = len(t0s) / len(runs) * 100
        t_med = f"{int(np.median(t0s)//1000)}k" if t0s else "—"
        gaps = stagnation_gaps(runs)
        stag_med = f"{np.median(gaps):.0f}" if gaps else "—"
        stag_p90 = f"{np.percentile(gaps, 90):.0f}" if gaps else "—"
        print(f"{inst:<12} {cfg:<22} {feas_pct:>5.0f}% {t_med:>11} {stag_med:>9} {stag_p90:>9}")
    print()

print(f"\nWszystkie wykresy: {OUT_DIR.resolve()}")
