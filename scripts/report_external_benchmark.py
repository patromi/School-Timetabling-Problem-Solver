#!/usr/bin/env python
"""Generate external benchmark report (live solvers vs KHE/GOAL + literature).

Writes into --out-dir:
  summary.md                     Aggregate + per-instance tables + Wilcoxon tests
  external_summary.csv           Machine-readable per-(instance, solver) summary
  external_hard_comparison.{png,pdf}   Final hard violations per instance and seed
  external_overview.{png,pdf}          Feasibility rate and mean lexicographic rank
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
import statistics
import sys
import textwrap
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.ticker import FuncFormatter, LogLocator, MaxNLocator, NullFormatter

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import plot_convergence as pc  # noqa: E402
from report_experiment import wilcoxon_exact  # noqa: E402

DEFAULT_CSV = REPO_ROOT / "data" / "results" / "external_benchmark.csv"
DEFAULT_BASELINES = REPO_ROOT / "benchmarks" / "xhstt2014_baselines.csv"
DEFAULT_OUT_DIR = REPO_ROOT / "data" / "results" / "report_external"

SOLVER_PRIORITY = [
    "ours-ucb",
    "ours-ucb-discounted@sa-lex",
    "ours-ucb-discounted",
    "ours-ucb-lex",
    "ours-ucb-preproc",
    "ours-epsilon-greedy",
    "ours-random",
    "goal",
    "khe",
    "khe-single",
]
BASELINE_ORDER = [
    "GOAL-UFOP-2016",
    "Sequence-basedHH",
    "KHE14-ref",
    "Twente-Best",
    "Twente-LB",
]
SOLVER_COLORS = {
    "ours-ucb": "#1baf7a",
    "ours-ucb-discounted@sa-lex": "#008300",
    "ours-ucb-discounted": "#1f9e89",
    "ours-ucb-lex": "#2e8b57",
    "ours-ucb-preproc": "#6250d6",
    "ours-epsilon-greedy": "#eb6834",
    "ours-random": "#2a78d6",
    "goal": "#eda100",
    "khe": "#e34948",
    "khe-single": "#e87ba4",
}


@dataclass(frozen=True)
class LiveGroupStats:
    instance_id: str
    solver: str
    n_total: int
    n_valid: int
    n_feasible: int
    inf_min: int | None
    inf_median: float | None
    inf_mean: float | None
    obj_min: int | None
    obj_median: float | None
    obj_mean: float | None
    best_lex: tuple[int, int] | None
    median_lex: tuple[float, float] | None
    elapsed_mean: float


@dataclass(frozen=True)
class BaselineEntry:
    infeasibility: int
    objective: int
    feasible: bool


def order_solvers(solvers: Iterable[str]) -> list[str]:
    present = set(solvers)
    first = [s for s in SOLVER_PRIORITY if s in present]
    ours_rest = sorted(s for s in present - set(first) if s.startswith("ours-"))
    other = sorted(present - set(first) - set(ours_rest))
    return first + ours_rest + other


def solver_colors(solvers: Iterable[str]) -> dict[str, str]:
    ordered = order_solvers(solvers)
    colors = {s: SOLVER_COLORS[s] for s in ordered if s in SOLVER_COLORS}
    free = [c for c in pc.CATEGORICAL if c not in colors.values()]
    for s in ordered:
        if s not in colors:
            colors[s] = free.pop(0) if free else pc.TEXT_SECONDARY
    return colors


def load_live_csv(
    csv_path: Path,
) -> tuple[
    dict[tuple[str, str], dict[int, tuple[int, int]]],
    dict[tuple[str, str], list[float]],
    dict[tuple[str, str], int],
]:
    """Load external_benchmark.csv into seed scores, elapsed times, and total counts."""
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]] = defaultdict(dict)
    times: dict[tuple[str, str], list[float]] = defaultdict(list)
    totals: dict[tuple[str, str], int] = defaultdict(int)
    with csv_path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row["instance_id"], row["solver"])
            totals[key] += 1
            times[key].append(float(row["elapsed_s"]))
            if row.get("valid", "true").lower() == "true":
                scores[key][int(row["seed"])] = (
                    int(row["infeasibility_after"]),
                    int(row["objective_after"]),
                )
    return scores, times, totals


def load_baselines_csv(path: Path | None) -> dict[tuple[str, str], BaselineEntry]:
    if path is None or not path.is_file():
        return {}
    out: dict[tuple[str, str], BaselineEntry] = {}
    with path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[(row["instance_id"], row["solver"])] = BaselineEntry(
                infeasibility=int(row["infeasibility"]),
                objective=int(row["objective"]),
                feasible=row["feasible"].lower() == "true",
            )
    return out


def compute_group_stats(
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    times: dict[tuple[str, str], list[float]],
    totals: dict[tuple[str, str], int],
) -> dict[tuple[str, str], LiveGroupStats]:
    stats: dict[tuple[str, str], LiveGroupStats] = {}
    for key in sorted(totals):
        inst, solver = key
        seed_map = scores.get(key, {})
        ordered_pairs = sorted(seed_map.values())
        t_list = times.get(key, [0.0])
        if not ordered_pairs:
            stats[key] = LiveGroupStats(
                instance_id=inst,
                solver=solver,
                n_total=totals[key],
                n_valid=0,
                n_feasible=0,
                inf_min=None,
                inf_median=None,
                inf_mean=None,
                obj_min=None,
                obj_median=None,
                obj_mean=None,
                best_lex=None,
                median_lex=None,
                elapsed_mean=statistics.mean(t_list),
            )
            continue
        infs = [p[0] for p in ordered_pairs]
        objs = [p[1] for p in ordered_pairs]
        med_pair = ordered_pairs[len(ordered_pairs) // 2]
        stats[key] = LiveGroupStats(
            instance_id=inst,
            solver=solver,
            n_total=totals[key],
            n_valid=len(ordered_pairs),
            n_feasible=sum(1 for x in infs if x == 0),
            inf_min=min(infs),
            inf_median=float(statistics.median(infs)),
            inf_mean=float(statistics.mean(infs)),
            obj_min=min(objs),
            obj_median=float(statistics.median(objs)),
            obj_mean=float(statistics.mean(objs)),
            best_lex=ordered_pairs[0],
            median_lex=(float(med_pair[0]), float(med_pair[1])),
            elapsed_mean=float(statistics.mean(t_list)),
        )
    return stats


def average_ranks_by_instance(
    stats: dict[tuple[str, str], LiveGroupStats],
    instances: list[str],
    solvers: list[str],
) -> dict[str, float]:
    """Compute average rank across instances sorted by median_lex (lower = better)."""
    per_solver_ranks: dict[str, list[float]] = defaultdict(list)
    for inst in instances:
        present = [
            (stats[(inst, s)].median_lex, s)
            for s in solvers
            if (inst, s) in stats and stats[(inst, s)].median_lex is not None
        ]
        if len(present) < len(solvers):
            continue
        present.sort(key=lambda item: item[0] or (math.inf, math.inf))
        i = 0
        while i < len(present):
            j = i
            while j + 1 < len(present) and present[j + 1][0] == present[i][0]:
                j += 1
            avg_rank = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                per_solver_ranks[present[k][1]].append(avg_rank)
            i = j + 1
    return {
        s: statistics.mean(per_solver_ranks[s]) if per_solver_ranks[s] else math.nan
        for s in solvers
    }


def _fmt_pair(inf: int | float | None, obj: int | float | None) -> str:
    if inf is None or obj is None:
        return "N/A"
    if isinstance(inf, float) and isinstance(obj, float):
        return f"{inf:.1f} / {obj:.1f}"
    return f"{int(inf)} / {int(obj)}"


def _aggregate_lines(
    stats: dict[tuple[str, str], LiveGroupStats],
    baselines: dict[tuple[str, str], BaselineEntry],
    instances: list[str],
    solvers: list[str],
) -> list[str]:
    ranks = average_ranks_by_instance(stats, instances, solvers)
    lines = [
        "## Podsumowanie zagregowane",
        "",
        (
            "| solver | wykonalne (przebiegi) | instancje wykonalne (best) "
            "| <= Twente-Best | śr. ranga (mediana) | śr. czas [s] |"
        ),
        "|---|---|---|---|---|---|",
    ]
    for solver in solvers:
        s_groups = [
            stats[(inst, solver)] for inst in instances if (inst, solver) in stats
        ]
        tot_runs = sum(g.n_total for g in s_groups)
        feas_runs = sum(g.n_feasible for g in s_groups)
        feas_insts = sum(1 for g in s_groups if g.inf_min == 0)
        matched_best = sum(
            1
            for g in s_groups
            if g.best_lex is not None
            and (g.instance_id, "Twente-Best") in baselines
            and g.best_lex
            <= (
                baselines[(g.instance_id, "Twente-Best")].infeasibility,
                baselines[(g.instance_id, "Twente-Best")].objective,
            )
        )
        t_mean = statistics.mean(g.elapsed_mean for g in s_groups) if s_groups else 0.0
        r_str = f"{ranks[solver]:.2f}" if not math.isnan(ranks[solver]) else "-"
        pct = 100.0 * feas_runs / tot_runs if tot_runs else 0.0
        lines.append(
            f"| {solver} | {feas_runs}/{tot_runs} ({pct:.1f}%) "
            f"| {feas_insts}/{len(s_groups)} | {matched_best}/{len(s_groups)} "
            f"| {r_str} | {t_mean:.1f} |"
        )
    return lines


def _instance_section_lines(
    inst: str,
    solvers: list[str],
    stats: dict[tuple[str, str], LiveGroupStats],
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], BaselineEntry],
    bonferroni_alpha: float,
) -> list[str]:
    lines = [
        "",
        f"## {inst}",
        "",
        (
            "| solver | typ | wykonalne | best (inf / obj) "
            "| mediana (inf / obj) | średnia (inf / obj) | t śr. [s] |"
        ),
        "|---|---|---|---|---|---|---|",
    ]
    for solver in solvers:
        g = stats.get((inst, solver))
        if g is None:
            continue
        best_s = _fmt_pair(*g.best_lex) if g.best_lex is not None else "N/A"
        med_s = _fmt_pair(g.inf_median, g.obj_median)
        mean_s = _fmt_pair(g.inf_mean, g.obj_mean)
        lines.append(
            f"| {solver} | live | {g.n_feasible}/{g.n_total} "
            f"| {best_s} | {med_s} | {mean_s} | {g.elapsed_mean:.1f} |"
        )
    for base in BASELINE_ORDER:
        b = baselines.get((inst, base))
        if b is None:
            continue
        feas_str = "1/1" if b.feasible else "0/1"
        val_str = f"{b.infeasibility} / {b.objective}"
        lines.append(f"| {base} | literatura | {feas_str} | {val_str} | - | - | - |")

    pairs = list(itertools.combinations(solvers, 2))
    wilcoxon_rows: list[str] = []
    for a, b_sol in pairs:
        ra, rb = scores.get((inst, a), {}), scores.get((inst, b_sol), {})
        common_seeds = sorted(set(ra) & set(rb))
        if not common_seeds:
            continue
        diffs = [
            (ra[s][0] - rb[s][0]) * 10**9 + (ra[s][1] - rb[s][1]) for s in common_seeds
        ]
        p = wilcoxon_exact(diffs)
        wins_a = sum(x < 0 for x in diffs)
        wins_b = sum(x > 0 for x in diffs)
        wilcoxon_rows.append(
            f"| {a} vs {b_sol} | {wins_a}:{wins_b} | {p:.4f} | "
            f"{'tak' if p < bonferroni_alpha else 'nie'} |"
        )
    if wilcoxon_rows:
        lines += [
            "",
            "| porównanie (pary po seedzie) | wygrane | p | istotne (Bonferroni) |",
            "|---|---|---|---|",
            *wilcoxon_rows,
        ]
    return lines


def write_summary_md(
    stats: dict[tuple[str, str], LiveGroupStats],
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], BaselineEntry],
    output: Path,
) -> None:
    instances = sorted({inst for inst, _ in stats})
    solvers = order_solvers(s for _, s in stats)
    pairs = list(itertools.combinations(solvers, 2))
    n_tests = max(1, len(instances) * len(pairs))
    alpha = 0.05 / n_tests
    lines = [
        "# Benchmark zewnętrzny (XHSTT-2014 / HSEval Ground Truth)",
        "",
        "Wszystkie wyniki (nasz solver, KHE 2025, GOAL/itcgoal oraz rozwiązania "
        "literaturowe) zweryfikowane przez oficjalny ewaluator `hseval` na wspólnych "
        "instancjach z `data/xhstt2014/XHSTT-2014.xml`.",
        f"Test Wilcoxona dla par wiązanych po seedzie, poprawka Bonferroniego "
        f"dla {n_tests} porównań: próg p < {alpha:.4f}.",
        "",
        *_aggregate_lines(stats, baselines, instances, solvers),
    ]
    for inst in instances:
        lines.extend(
            _instance_section_lines(inst, solvers, stats, scores, baselines, alpha)
        )
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_summary_csv(
    stats: dict[tuple[str, str], LiveGroupStats],
    output: Path,
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "instance_id",
                "solver",
                "n_total",
                "n_valid",
                "n_feasible",
                "inf_min",
                "inf_median",
                "inf_mean",
                "obj_min",
                "obj_median",
                "obj_mean",
                "elapsed_mean_s",
            ]
        )
        for (_, _), g in sorted(stats.items()):
            writer.writerow(
                [
                    g.instance_id,
                    g.solver,
                    g.n_total,
                    g.n_valid,
                    g.n_feasible,
                    g.inf_min if g.inf_min is not None else "",
                    f"{g.inf_median:.2f}" if g.inf_median is not None else "",
                    f"{g.inf_mean:.2f}" if g.inf_mean is not None else "",
                    g.obj_min if g.obj_min is not None else "",
                    f"{g.obj_median:.2f}" if g.obj_median is not None else "",
                    f"{g.obj_mean:.2f}" if g.obj_mean is not None else "",
                    f"{g.elapsed_mean:.2f}",
                ]
            )


def _configure_hard_axis(ax: Axes, values: list[int]) -> None:
    if not values:
        return
    positive = [v for v in values if v > 0]
    if max(values) <= 20:
        ax.set_ylim(-0.3, max(values) + 0.6)
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    elif not positive or max(values) / min(positive) < 10:
        ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
        ax.yaxis.set_major_formatter(FuncFormatter(pc._format_count))
    elif min(values) > 0:
        ax.set_yscale("log")
        ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
        ax.yaxis.set_major_formatter(FuncFormatter(pc._format_count))
    else:
        ax.set_yscale("symlog", linthresh=1)
        ax.set_ylim(bottom=0)
        ax.yaxis.set_major_formatter(FuncFormatter(pc._format_count))
    ax.yaxis.set_minor_formatter(NullFormatter())


def plot_hard_comparison(
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    output: Path,
) -> None:
    instances = sorted({inst for inst, _ in scores})
    solvers = order_solvers(s for _, s in scores)
    if not instances or not solvers:
        return
    colors = solver_colors(solvers)
    cols = min(len(instances), 4)
    rows = math.ceil(len(instances) / cols)
    fig, axes = plt.subplots(
        rows,
        cols,
        figsize=(max(6.0, 3.8 * cols), 3.3 * rows),
        squeeze=False,
    )
    flat_axes = [ax for row in axes for ax in row]
    for ax, inst in zip(flat_axes, instances, strict=False):
        vals = [v[0] for s in solvers for v in scores.get((inst, s), {}).values()]
        for x, solver in enumerate(solvers):
            infs = sorted(v[0] for v in scores.get((inst, solver), {}).values())
            if not infs:
                continue
            offsets = [(k - (len(infs) - 1) / 2) * 0.04 for k in range(len(infs))]
            ax.scatter(
                [x + o for o in offsets],
                infs,
                s=22,
                color=colors[solver],
                edgecolors="white",
                linewidths=0.8,
                zorder=3,
            )
            med = statistics.median(infs)
            ax.plot(
                [x - 0.28, x + 0.28],
                [med, med],
                color=pc.TEXT_PRIMARY,
                linewidth=1.4,
                zorder=4,
            )
        _configure_hard_axis(ax, vals)
        width = 14 if len(solvers) <= 4 else 10
        names = [textwrap.fill(s, width, break_long_words=False) for s in solvers]
        ax.set_xticks(range(len(solvers)), names, fontsize=8)
        ax.set_xlim(-0.6, len(solvers) - 0.4)
        ax.set_title(inst, color=pc.TEXT_PRIMARY, fontsize=11, loc="left")
        ax.grid(True, axis="y", color=pc.GRID, linewidth=0.6)
        ax.tick_params(colors=pc.TEXT_SECONDARY, labelsize=8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(pc.GRID)

    for ax in flat_axes[len(instances) :]:
        ax.set_visible(False)

    axes[0][0].set_ylabel(
        "końcowy koszt twardy (HSEval)", color=pc.TEXT_SECONDARY, fontsize=9
    )
    fig.text(
        0.5,
        0.005,
        (
            "Punkt = jeden seed, kreska = mediana. "
            "Niżej = lepiej (0 = rozwiązanie wykonalne)."
        ),
        ha="center",
        fontsize=8,
        color=pc.TEXT_SECONDARY,
    )
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=200, facecolor="white")
    fig.savefig(output.with_suffix(".pdf"), facecolor="white")
    plt.close(fig)


def plot_overview(
    stats: dict[tuple[str, str], LiveGroupStats],
    output: Path,
) -> None:
    instances = sorted({inst for inst, _ in stats})
    solvers = order_solvers(s for _, s in stats)
    if not instances or not solvers:
        return
    colors = solver_colors(solvers)
    ranks = average_ranks_by_instance(stats, instances, solvers)
    feas_rates = []
    for solver in solvers:
        grp = [stats[(inst, solver)] for inst in instances if (inst, solver) in stats]
        tot = sum(g.n_total for g in grp)
        feas = sum(g.n_feasible for g in grp)
        feas_rates.append(100.0 * feas / tot if tot else 0.0)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.0))
    y_pos = list(range(len(solvers)))
    bar_colors = [colors[s] for s in solvers]

    ax1.barh(y_pos, feas_rates, color=bar_colors, height=0.6)
    ax1.set_yticks(y_pos, solvers, fontsize=9)
    ax1.invert_yaxis()
    ax1.set_xlim(0, 108)
    ax1.set_xlabel(
        "% wykonalnych przebiegów (wyżej = lepiej)", color=pc.TEXT_SECONDARY, fontsize=9
    )
    ax1.set_title(
        "Odsetek rozwiązań wykonalnych (inf = 0)",
        color=pc.TEXT_PRIMARY,
        fontsize=10,
        loc="left",
    )
    for idx, val in enumerate(feas_rates):
        ax1.text(
            val + 1.5,
            idx,
            f"{val:.1f}%",
            va="center",
            fontsize=8,
            color=pc.TEXT_PRIMARY,
        )

    rank_vals = [ranks[s] if not math.isnan(ranks[s]) else 0.0 for s in solvers]
    ax2.barh(y_pos, rank_vals, color=bar_colors, height=0.6)
    ax2.set_yticks(y_pos, solvers, fontsize=9)
    ax2.invert_yaxis()
    ax2.set_xlim(0, max(rank_vals, default=1.0) + 0.8)
    ax2.set_xlabel(
        "średnia ranga po medianie (niżej = lepiej)",
        color=pc.TEXT_SECONDARY,
        fontsize=9,
    )
    ax2.set_title(
        "Średnia ranga leksykograficzna (1 = najlepszy)",
        color=pc.TEXT_PRIMARY,
        fontsize=10,
        loc="left",
    )
    for idx, s in enumerate(solvers):
        label = f"{ranks[s]:.2f}" if not math.isnan(ranks[s]) else "N/A"
        ax2.text(
            rank_vals[idx] + 0.08,
            idx,
            label,
            va="center",
            fontsize=8,
            color=pc.TEXT_PRIMARY,
        )

    for ax in (ax1, ax2):
        ax.grid(True, axis="x", color=pc.GRID, linewidth=0.6)
        ax.tick_params(colors=pc.TEXT_SECONDARY, labelsize=8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(pc.GRID)

    fig.tight_layout()
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=200, facecolor="white")
    fig.savefig(output.with_suffix(".pdf"), facecolor="white")
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Raport benchmarku zewnetrznego XHSTT-2014."
    )
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--baselines", type=Path, default=DEFAULT_BASELINES)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    scores, times, totals = load_live_csv(args.csv)
    baselines = load_baselines_csv(args.baselines)
    stats = compute_group_stats(scores, times, totals)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_summary_md(stats, scores, baselines, args.out_dir / "summary.md")
    write_summary_csv(stats, args.out_dir / "external_summary.csv")
    plot_hard_comparison(scores, args.out_dir / "external_hard_comparison.png")
    plot_overview(stats, args.out_dir / "external_overview.png")
    print(f"Raport zewnetrzny zapisany do: {args.out_dir}")


if __name__ == "__main__":
    main()
