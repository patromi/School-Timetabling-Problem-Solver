#!/usr/bin/env python
"""Plot per-instance comparisons: our solver vs KHE 2025, GOAL, and baselines.

Creates one detailed figure per instance:
  <out-dir>/<instance_id>_external.{png,pdf}
showing both lexicographic cost components:
  - Left panel:  Hard constraint violations (infeasibility) per seed + baselines
  - Right panel: Soft objective (objective), distinguishing feasible vs infeasible

Also creates a cross-instance scorecard matrix when multiple instances exist:
  <out-dir>/per_instance_scorecard.{png,pdf}

Usage:
    uv run python scripts/plot_external_per_instance.py \
        --csv data/results/external_benchmark.csv \
        --baselines benchmarks/xhstt2014_baselines.csv \
        --out-dir data/results/report_external/per_instance
"""

from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Patch, Rectangle
from matplotlib.ticker import FuncFormatter, MaxNLocator

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import plot_convergence as pc  # noqa: E402
import report_external_benchmark as reb  # noqa: E402

BASELINE_COLOR = "#6e6d68"
BEST_LINE_COLOR = "#1baf7a"
LB_LINE_COLOR = "#52514e"


def _row_entries(
    inst: str,
    live_solvers: list[str],
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
) -> tuple[list[tuple[str, bool]], list[str]]:
    """Return ordered list of (solver_name, is_live) and matching baseline names."""
    rows: list[tuple[str, bool]] = [
        (s, True) for s in live_solvers if scores.get((inst, s))
    ]
    used_bases = [b for b in reb.BASELINE_ORDER if (inst, b) in baselines]
    rows.extend((b, False) for b in used_bases)
    return rows, used_bases


def _configure_x_axis(ax: Axes, values: list[int], xlabel: str) -> None:
    ax.set_xlabel(xlabel, color=pc.TEXT_SECONDARY, fontsize=9)
    if not values:
        ax.set_xlim(-0.5, 1.5)
        return
    hi = max(values)
    lo = min(values)
    pos = [v for v in values if v > 0]
    if hi > 50 and pos and hi / max(1, min(pos)) >= 25:
        lt = max(1, min(pos))
        ax.set_xscale("symlog", linthresh=lt)
        ax.set_xlim(left=-0.18 * lt, right=hi * 1.45)
    elif hi <= 10:
        ax.set_xlim(-0.4, max(1.0, hi + 1.2))
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    else:
        span = max(1, hi - lo)
        left = -0.04 * span if lo == 0 else max(-0.04 * span, lo - 0.06 * span)
        ax.set_xlim(left, hi + 0.22 * span)
        ax.xaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.xaxis.set_major_formatter(FuncFormatter(pc._format_count))


def _style_panel(ax: Axes, row_labels: list[str], n_live: int) -> None:
    y_pos = list(range(len(row_labels)))
    ax.set_yticks(y_pos, row_labels, fontsize=8.5)
    ax.invert_yaxis()
    ax.set_ylim(len(row_labels) - 0.35, -0.65)
    if 0 < n_live < len(row_labels):
        ax.axhline(n_live - 0.5, color=pc.GRID, linestyle="-", linewidth=1.2)
    ax.grid(True, axis="x", color=pc.GRID, linewidth=0.6)
    ax.tick_params(colors=pc.TEXT_SECONDARY, labelsize=8.5)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(pc.GRID)


def _draw_live_series(
    ax: Axes,
    y_idx: int,
    pairs: list[tuple[int, int]],
    metric_idx: int,
    color: str,
    distinguish_feasibility: bool,
) -> None:
    vals = [p[metric_idx] for p in pairs]
    offsets = [(k - (len(pairs) - 1) / 2) * 0.055 for k in range(len(pairs))]
    ordered = sorted(zip(vals, pairs, strict=True), key=lambda item: item[0])
    for off, (val, (inf, _obj)) in zip(offsets, ordered, strict=True):
        is_feas = inf == 0
        if distinguish_feasibility and not is_feas:
            ax.scatter(
                [val],
                [y_idx + off],
                s=34,
                facecolors="white",
                edgecolors=color,
                linewidths=1.2,
                marker="o",
                alpha=0.85,
                zorder=3,
            )
        else:
            ax.scatter(
                [val],
                [y_idx + off],
                s=34,
                color=color,
                edgecolors="white",
                linewidths=0.7,
                marker="o",
                zorder=4,
            )

    if len(vals) >= 2:
        q1, med, q3 = statistics.quantiles(vals, n=4, method="inclusive")
        ax.plot(
            [q1, q3], [y_idx, y_idx], color=color, linewidth=2.2, alpha=0.55, zorder=2
        )
    else:
        med = float(vals[0])
    ax.plot(
        [med, med],
        [y_idx - 0.25, y_idx + 0.25],
        color=pc.TEXT_PRIMARY,
        linewidth=1.8,
        zorder=5,
    )


def _draw_baseline_marker(
    ax: Axes,
    y_idx: int,
    val: int,
    feasible: bool,
) -> None:
    ax.scatter(
        [val],
        [y_idx],
        s=48,
        marker="D",
        facecolors=BASELINE_COLOR if feasible else "white",
        edgecolors=pc.TEXT_PRIMARY,
        linewidths=0.9,
        zorder=4,
    )


def _annotate_right(ax: Axes, y_idx: int, text: str) -> None:
    ax.text(
        1.02,
        y_idx,
        text,
        transform=ax.get_yaxis_transform(),
        va="center",
        ha="left",
        fontsize=7.5,
        color=pc.TEXT_SECONDARY,
    )


def _draw_hard_panel(
    ax: Axes,
    inst: str,
    rows: list[tuple[str, bool]],
    n_live: int,
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
    colors: dict[str, str],
) -> None:
    all_vals: list[int] = []
    for y_idx, (name, is_live) in enumerate(rows):
        if is_live:
            pairs = list(scores[(inst, name)].values())
            infs = [p[0] for p in pairs]
            all_vals.extend(infs)
            _draw_live_series(ax, y_idx, pairs, 0, colors[name], False)
            feas_cnt = sum(1 for x in infs if x == 0)
            med = statistics.median(infs)
            _annotate_right(ax, y_idx, f"wyk. {feas_cnt}/{len(infs)} | med {med:.0f}")
        else:
            b = baselines[(inst, name)]
            all_vals.append(b.infeasibility)
            _draw_baseline_marker(ax, y_idx, b.infeasibility, b.feasible)
            _annotate_right(ax, y_idx, f"{b.infeasibility}")

    best_entry = baselines.get((inst, "Twente-Best"))
    if best_entry is not None:
        ax.axvline(
            best_entry.infeasibility,
            color=BEST_LINE_COLOR,
            linestyle="--",
            linewidth=1.0,
            alpha=0.75,
            zorder=1,
        )
    _configure_x_axis(ax, all_vals, "naruszenia twarde (infeasibility, niżej = lepiej)")
    _style_panel(ax, [name for name, _ in rows], n_live)
    ax.set_title("Ograniczenia twarde", color=pc.TEXT_PRIMARY, fontsize=10, loc="left")


def _draw_soft_panel(
    ax: Axes,
    inst: str,
    rows: list[tuple[str, bool]],
    n_live: int,
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
    colors: dict[str, str],
) -> None:
    all_vals: list[int] = []
    for y_idx, (name, is_live) in enumerate(rows):
        if is_live:
            pairs = list(scores[(inst, name)].values())
            objs = [p[1] for p in pairs]
            all_vals.extend(objs)
            _draw_live_series(ax, y_idx, pairs, 1, colors[name], True)
            feas_objs = [o for inf, o in pairs if inf == 0]
            if feas_objs:
                label = f"min {min(feas_objs)} | med {statistics.median(feas_objs):.0f}"
            else:
                label = f"med {statistics.median(objs):.0f} (niewyk.)"
            _annotate_right(ax, y_idx, label)
        else:
            b = baselines[(inst, name)]
            all_vals.append(b.objective)
            _draw_baseline_marker(ax, y_idx, b.objective, b.feasible)
            tag = "" if b.feasible else " (niewyk.)"
            _annotate_right(ax, y_idx, f"{b.objective}{tag}")

    for base_key, col, ls in (
        ("Twente-Best", BEST_LINE_COLOR, "--"),
        ("Twente-LB", LB_LINE_COLOR, ":"),
    ):
        entry = baselines.get((inst, base_key))
        if entry is not None:
            ax.axvline(
                entry.objective,
                color=col,
                linestyle=ls,
                linewidth=1.0,
                alpha=0.75,
                zorder=1,
            )

    _configure_x_axis(ax, all_vals, "funkcja celu (objective, niżej = lepiej)")
    _style_panel(ax, [""] * len(rows), n_live)
    ax.tick_params(axis="y", length=0)
    ax.set_title("Ograniczenia miękkie", color=pc.TEXT_PRIMARY, fontsize=10, loc="left")


def _save_figure(fig: Figure, base_path: Path, fmt: str, dpi: int) -> list[Path]:
    base_path.parent.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    targets = ["png", "pdf"] if fmt == "both" else [fmt]
    for ext in targets:
        out = base_path.with_suffix(f".{ext}")
        fig.savefig(out, dpi=dpi, facecolor="white", bbox_inches="tight")
        written.append(out)
    plt.close(fig)
    return written


def plot_instance_external(
    inst: str,
    live_solvers: list[str],
    scores: dict[tuple[str, str], dict[int, tuple[int, int]]],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
    colors: dict[str, str],
    out_base: Path,
    fmt: str = "both",
    dpi: int = 200,
) -> list[Path]:
    """Generate side-by-side Hard + Soft comparison figure for one XHSTT instance."""
    rows, _used_bases = _row_entries(inst, live_solvers, scores, baselines)
    if not rows:
        return []
    n_live = sum(1 for _, is_live in rows if is_live)
    height = max(3.6, 0.44 * len(rows) + 1.6)
    fig, (ax_hard, ax_soft) = plt.subplots(
        1,
        2,
        figsize=(12.6, height),
        gridspec_kw={"wspace": 0.48},
    )

    _draw_hard_panel(ax_hard, inst, rows, n_live, scores, baselines, colors)
    _draw_soft_panel(ax_soft, inst, rows, n_live, scores, baselines, colors)

    tw_best = baselines.get((inst, "Twente-Best"))
    tw_lb = baselines.get((inst, "Twente-LB"))
    ref_parts = []
    if tw_best is not None:
        ref_parts.append(f"Twente-Best: ({tw_best.infeasibility}, {tw_best.objective})")
    if tw_lb is not None:
        ref_parts.append(f"Twente-LB: ({tw_lb.infeasibility}, {tw_lb.objective})")
    subtitle = "  |  ".join(ref_parts)
    title = f"Instancja {inst} — porównanie z solverami zewnętrznymi i literaturą"
    if subtitle:
        title += f"\n{subtitle}"
    fig.suptitle(title, color=pc.TEXT_PRIMARY, fontsize=11, y=0.98)

    legend_handles = [
        Line2D(
            [0],
            [0],
            marker="o",
            color="none",
            markerfacecolor=pc.TEXT_SECONDARY,
            markersize=6,
            label="seed wykonalny (inf = 0)",
        ),
        Line2D(
            [0],
            [0],
            marker="o",
            color="none",
            markerfacecolor="white",
            markeredgecolor=pc.TEXT_SECONDARY,
            markersize=6,
            label="seed niewykonalny (inf > 0)",
        ),
        Line2D(
            [0],
            [0],
            color=pc.TEXT_PRIMARY,
            linewidth=1.8,
            label="mediana i IQR",
        ),
        Line2D(
            [0],
            [0],
            marker="D",
            color="none",
            markerfacecolor=BASELINE_COLOR,
            markeredgecolor=pc.TEXT_PRIMARY,
            markersize=6,
            label="literatura (XHSTT-2014)",
        ),
        Line2D(
            [0],
            [0],
            color=BEST_LINE_COLOR,
            linestyle="--",
            linewidth=1.0,
            label="Twente-Best",
        ),
    ]
    fig.legend(
        handles=legend_handles,
        loc="lower center",
        ncol=5,
        frameon=False,
        fontsize=8,
        bbox_to_anchor=(0.5, -0.02),
    )
    fig.subplots_adjust(
        left=0.17, right=0.88, top=0.82 if subtitle else 0.86, bottom=0.18
    )
    return _save_figure(fig, out_base, fmt, dpi)


def _cell_style(
    best_pair: tuple[int, int] | None,
    tw_best: reb.BaselineEntry | None,
    worst_inf: int,
) -> tuple[str, str]:
    if best_pair is None:
        return "#f5f5f4", pc.TEXT_SECONDARY
    inf, obj = best_pair
    if inf == 0:
        if tw_best is not None and (inf, obj) <= (
            tw_best.infeasibility,
            tw_best.objective,
        ):
            return "#cceee0", "#0b4f34"
        return "#e7f6ef", "#134e37"
    ratio = min(1.0, inf / max(1, worst_inf))
    if ratio < 0.35:
        return "#fef3d6", "#6b4800"
    return "#fde4dc", "#7a2315"


def _cell_content(
    inst: str,
    col: str,
    is_live: bool,
    stats: dict[tuple[str, str], reb.LiveGroupStats],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
) -> tuple[tuple[int, int] | None, str]:
    if is_live:
        g = stats.get((inst, col))
        if g is None or g.best_lex is None:
            return None, "-"
        return (
            g.best_lex,
            f"{g.best_lex[0]} / {g.best_lex[1]}\n({g.n_feasible}/{g.n_total})",
        )
    b = baselines.get((inst, col))
    if b is None:
        return None, "-"
    pair = (b.infeasibility, b.objective)
    return pair, f"{pair[0]} / {pair[1]}"


def _draw_scorecard_cell(
    ax: Axes,
    r_idx: int,
    c_idx: int,
    pair: tuple[int, int] | None,
    txt: str,
    tw_best: reb.BaselineEntry | None,
    worst_inf: int,
) -> None:
    bg, fg = _cell_style(pair, tw_best, worst_inf)
    rect = Rectangle((c_idx, r_idx), 1, 1, facecolor=bg, edgecolor="white", lw=1.2)
    ax.add_patch(rect)
    weight = "bold" if pair is not None and pair[0] == 0 else "normal"
    ax.text(
        c_idx + 0.5,
        r_idx + 0.5,
        txt,
        ha="center",
        va="center",
        fontsize=7.5,
        color=fg,
        fontweight=weight,
    )


def plot_scorecard_matrix(
    instances: list[str],
    live_solvers: list[str],
    stats: dict[tuple[str, str], reb.LiveGroupStats],
    baselines: dict[tuple[str, str], reb.BaselineEntry],
    out_base: Path,
    fmt: str = "both",
    dpi: int = 200,
) -> list[Path]:
    """Generate an instances x solvers summary matrix showing best (inf/obj)."""
    ref_cols = [
        b
        for b in ("GOAL-UFOP-2016", "Sequence-basedHH", "Twente-Best")
        if any((inst, b) in baselines for inst in instances)
    ]
    cols = [*live_solvers, *ref_cols]
    if not instances or not cols:
        return []

    fig_w = max(8.5, 1.35 * len(cols) + 1.8)
    fig_h = max(3.6, 0.48 * len(instances) + 1.6)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    ax.set_xlim(0, len(cols))
    ax.set_ylim(0, len(instances))
    ax.invert_yaxis()

    for r_idx, inst in enumerate(instances):
        tw_best = baselines.get((inst, "Twente-Best"))
        live_infs = [
            stats[(inst, s)].inf_min or 0
            for s in live_solvers
            if (inst, s) in stats and stats[(inst, s)].inf_min is not None
        ]
        worst_inf = max(live_infs, default=1)
        for c_idx, col in enumerate(cols):
            pair, txt = _cell_content(
                inst, col, c_idx < len(live_solvers), stats, baselines
            )
            _draw_scorecard_cell(ax, r_idx, c_idx, pair, txt, tw_best, worst_inf)

    if 0 < len(live_solvers) < len(cols):
        ax.axvline(
            len(live_solvers), color=pc.TEXT_SECONDARY, linewidth=1.4, linestyle="-"
        )

    ax.set_xticks(
        [i + 0.5 for i in range(len(cols))],
        cols,
        fontsize=8.5,
        rotation=20,
        ha="left",
    )
    ax.xaxis.tick_top()
    ax.set_yticks([i + 0.5 for i in range(len(instances))], instances, fontsize=8.5)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(length=0, colors=pc.TEXT_PRIMARY)

    legend_patches = [
        Patch(facecolor="#cceee0", label="inf = 0 i <= Twente-Best"),
        Patch(facecolor="#e7f6ef", label="inf = 0 (wykonalne)"),
        Patch(facecolor="#fef3d6", label="blisko wykonalności (inf > 0)"),
        Patch(facecolor="#fde4dc", label="duże naruszenia twarde"),
    ]
    fig.legend(
        handles=legend_patches,
        loc="lower center",
        ncol=4,
        frameon=False,
        fontsize=8,
        bbox_to_anchor=(0.5, -0.04),
    )
    ax.set_title(
        "Macierz wyników per instancja: najlepsze (inf / obj) i odsetek wykonalnych",
        color=pc.TEXT_PRIMARY,
        fontsize=10.5,
        pad=14,
    )
    fig.tight_layout()
    return _save_figure(fig, out_base, fmt, dpi)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Wykreśla wykresy porównawcze per instancja "
            "(nasz solver vs KHE/GOAL/literatura)."
        )
    )
    parser.add_argument("--csv", type=Path, default=reb.DEFAULT_CSV)
    parser.add_argument("--baselines", type=Path, default=reb.DEFAULT_BASELINES)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=reb.DEFAULT_OUT_DIR / "per_instance",
    )
    parser.add_argument("--instances", nargs="*", default=None)
    parser.add_argument(
        "--format",
        choices=["png", "pdf", "both"],
        default="both",
    )
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args()

    scores, times, totals = reb.load_live_csv(args.csv)
    baselines = reb.load_baselines_csv(args.baselines)
    stats = reb.compute_group_stats(scores, times, totals)

    all_instances = sorted({inst for inst, _ in totals})
    if args.instances:
        wanted = set(args.instances)
        all_instances = [i for i in all_instances if i in wanted]
    if not all_instances:
        raise SystemExit("Brak pasujących instancji w pliku CSV.")

    live_solvers = reb.order_solvers(s for _, s in totals)
    colors = reb.solver_colors(live_solvers)

    written_count = 0
    for inst in all_instances:
        files = plot_instance_external(
            inst,
            live_solvers,
            scores,
            baselines,
            colors,
            args.out_dir / f"{inst}_external",
            fmt=args.format,
            dpi=args.dpi,
        )
        written_count += len(files)

    if len(all_instances) >= 2:
        scorecard_files = plot_scorecard_matrix(
            all_instances,
            live_solvers,
            stats,
            baselines,
            args.out_dir / "per_instance_scorecard",
            fmt=args.format,
            dpi=args.dpi,
        )
        written_count += len(scorecard_files)

    print(
        f"Wygenerowano {written_count} plikow wykresow dla {len(all_instances)} "
        f"instancji w: {args.out_dir}"
    )


if __name__ == "__main__":
    main()
