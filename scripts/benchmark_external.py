#!/usr/bin/env python
"""External benchmark runner comparing our solver against KHE 2025 and GOAL.

Runs each selected solver on the same extracted single-instance XHSTT-2014 XML
under an identical wall-clock --time-limit and validates EVERY produced
solution with official HSEval (tools/khe/bin/hseval) as ground truth.

Supported solvers (--solvers):
  ours-ucb             UCB selector + tuned SA acceptance
  ours-random          Random selector + tuned SA acceptance
  ours-epsilon-greedy  Epsilon-greedy selector + SA acceptance
  ours-ucb-lex         UCB (lexicographic reward) + SA acceptance
  ours-ucb-preproc     UCB with preprocessing prior/filter + SA acceptance
  ours-<sel>@<acc>     Custom internal selector + acceptance configuration
  khe                  KHE 2025 multi-start (ps_make=1000, ps_keep=1, ps_threads=1)
  khe-single           KHE 2025 single solve (ps_make=1, ps_keep=1, ps_threads=1)
  goal                 GOAL / itcgoal (SA + ILS)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import experiments as exp  # noqa: E402
import src.lahc as lahc_module  # noqa: E402
from src.acceptance import AcceptanceCriterion, AutoSAAcceptance  # noqa: E402
from src.construct import build_greedy, build_initial  # noqa: E402
from src.cost import cost_by_constraint_type  # noqa: E402
from src.evaluator_ref import evaluate_cost_components  # noqa: E402
from src.heuristics import MANUAL_HEURISTICS  # noqa: E402
from src.lahc import RunStats, run_lahc  # noqa: E402
from src.model import SolutionGroup  # noqa: E402
from src.parser import parse_archive  # noqa: E402
from src.solve_log import SolveLogger  # noqa: E402
from src.validator import HSEvalResult, KHEValidator, _to_wsl_path  # noqa: E402
from src.xml_writer import (  # noqa: E402
    extract_instance_archive,
    render_archive_with_solution_groups,
)

DEFAULT_ARCHIVE = REPO_ROOT / "data" / "xhstt2014" / "XHSTT-2014.xml"
DEFAULT_INSTANCES = [
    "BR-SA-00",
    "BR-SM-00",
    "BR-SN-00",
    "FI-WP-06",
    "FI-MP-06",
    "FI-PB-98",
    "GR-P3-10",
    "GR-PA-08",
    "GR-H1-97",
    "ZA-LW-09",
    "ZA-WD-09",
    "IT-I4-96",
    "KS-PR-11",
]
DEFAULT_SOLVERS = ["ours-ucb", "ours-random", "khe", "goal"]
DEFAULT_SEEDS = list(range(10))
DEFAULT_TIME_LIMIT = 120.0
DEFAULT_KHE_BIN = REPO_ROOT / "tools" / "khe" / "bin" / "khe"
DEFAULT_GOAL_BIN = REPO_ROOT / "tools" / "itcgoal" / "bin" / "goal"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "results" / "external_benchmark.csv"
DEFAULT_LOG_DIR = REPO_ROOT / "data" / "logs_external"

_INTERNAL_SELECTOR_ALIASES = {
    "ucb-preproc": "ucb-preprocessing",
}
_SOLN_GROUP_RE = re.compile(
    r"<SolutionGroup\b[^>]*>.*?</SolutionGroup>",
    re.DOTALL,
)


@dataclass(frozen=True)
class BenchmarkRow:
    instance_id: str
    solver: str
    selector: str
    acceptance: str
    seed: int
    infeasibility_after: int
    objective_after: int
    feasible: bool
    elapsed_s: float
    iterations_done: int
    valid: bool
    infeasibility_internal: int
    objective_internal: int
    notes: str = ""


@dataclass(frozen=True)
class BenchConfig:
    archive: Path
    time_limit: float
    khe_bin: Path
    goal_bin: Path
    construct: str
    log_dir: Path | None
    soln_dir: Path | None
    tuned_config: dict[str, dict[str, Any]] | None = None


def parse_internal_solver(solver_name: str) -> tuple[str, str] | None:
    """Map 'ours-<selector>[@<acceptance>]' to (selector, acceptance), or None."""
    if not solver_name.startswith("ours-"):
        return None
    spec = solver_name.removeprefix("ours-")
    selector_raw, sep, acceptance_raw = spec.partition("@")
    selector = _INTERNAL_SELECTOR_ALIASES.get(selector_raw, selector_raw)
    acceptance = acceptance_raw if sep and acceptance_raw else "sa"
    return selector, acceptance


def splice_solution_group(instance_xml: str, group_xml: str) -> str:
    """Splice a <SolutionGroup> fragment into a single-instance XML archive."""
    match = _SOLN_GROUP_RE.search(group_xml)
    if match is None:
        raise ValueError("Brak znacznika <SolutionGroup> w wyjsciu solvera")
    fragment = match.group(0)
    if "</HighSchoolTimetableArchive>" not in instance_xml:
        raise ValueError("Niepoprawne archiwum XML instancji (brak znacznika konca)")
    return instance_xml.replace(
        "</HighSchoolTimetableArchive>",
        f"<SolutionGroups>{fragment}</SolutionGroups></HighSchoolTimetableArchive>",
        1,
    )


def _format_cmd(binary: Path, args: list[str]) -> list[str]:
    if sys.platform.startswith("win"):
        return ["wsl", _to_wsl_path(binary), *args]
    return [str(binary), *args]


def _format_path_arg(path: Path) -> str:
    if sys.platform.startswith("win"):
        return _to_wsl_path(path)
    return str(path)


def build_khe_command(
    khe_bin: Path,
    xml_path: Path,
    time_limit: float,
    single: bool = False,
) -> list[str]:
    """Build KHE CLI invocation enforcing strict wall-clock and single-thread limits."""
    make_count = 1 if single else 1000
    secs = f"{max(0.1, time_limit):.2f}"
    args = [
        "-S",
        _format_path_arg(xml_path),
        "ps_soln_group=KHE25",
        "ps_threads=1",
        f"ps_make={make_count}",
        "ps_keep=1",
        f"ps_time_limit={secs}",
        f"gs_time_limit={secs}",
    ]
    return _format_cmd(khe_bin, args)


def build_goal_command(
    goal_bin: Path,
    xml_path: Path,
    out_group_path: Path,
    time_limit: float,
    seed: int,
) -> list[str]:
    """Build GOAL (itcgoal) CLI invocation with integer seconds budget and RNG seed."""
    secs = str(max(1, round(time_limit)))
    args = [
        _format_path_arg(xml_path),
        _format_path_arg(out_group_path),
        secs,
        str(seed),
    ]
    return _format_cmd(goal_bin, args)


def _write_optional_solution(
    soln_dir: Path | None,
    instance_id: str,
    solver: str,
    seed: int,
    xml_text: str,
) -> None:
    if soln_dir is None:
        return
    soln_dir.mkdir(parents=True, exist_ok=True)
    safe_solver = solver.replace("@", "_").replace("/", "_")
    out_path = soln_dir / f"{instance_id}_{safe_solver}_seed{seed:02d}.xml"
    out_path.write_text(xml_text, encoding="utf-8")


def _log_path_for(
    log_dir: Path | None,
    instance_id: str,
    solver: str,
    seed: int,
) -> Path | None:
    if log_dir is None:
        return None
    safe_solver = solver.replace("@", "_").replace("/", "_")
    return log_dir / f"{instance_id}_{safe_solver}_seed{seed:02d}.jsonl"


def _load_tuned_config(tuned_arg: str | None) -> dict[str, dict[str, Any]] | None:
    """Load F-race tuned parameters (default configs/tuned.json; 'none' disables)."""
    if tuned_arg is not None:
        if tuned_arg.lower() == "none":
            return None
        path = Path(tuned_arg)
    else:
        path = exp.DEFAULT_TUNED_CONFIG
        if not path.is_file():
            return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _resolve_internal_config(
    selector_name: str,
    acceptance_name: str,
    time_limit: float,
    instance: object,
    tuned_config: dict[str, dict[str, Any]] | None,
) -> tuple[Any, list[Any], AcceptanceCriterion, int, str | None, bool, float]:
    """Build selector, pool, acceptance, and LAHC params matching experiments.py."""
    base_pool: list[Any] = list(MANUAL_HEURISTICS)
    tuned_entry = (
        tuned_config.get(selector_name)
        if tuned_config is not None and acceptance_name == "sa"
        else None
    )

    if selector_name == "ucb-preprocessing":
        selector, pool = exp._preprocessing_selector(instance, base_pool, tuned_entry)
    elif tuned_entry is not None:
        selector = exp._tuned_selector(selector_name, tuned_entry)
        pool = base_pool
    else:
        selector = exp._make_selector(selector_name)
        pool = base_pool

    if tuned_entry is not None:
        acceptance: AcceptanceCriterion = AutoSAAcceptance(
            t0_factor=tuned_entry["t0"],
            t_end=tuned_entry["t_end"],
            time_budget=time_limit,
            iteration_budget=None,
            reheat="remaining",
        )
        idle_limit = int(tuned_entry["idle"])
        reward_mode: str | None = str(tuned_entry["reward"])
        perturbations = bool(tuned_entry["perturb"])
        best_bonus = float(tuned_entry["bonus"])
    else:
        acceptance = exp._make_acceptance(
            acceptance_name, time_limit, None, selector_name
        )
        idle_limit = exp.STAGNATION_LIMIT
        if selector_name.startswith("ucb-discounted"):
            reward_mode = None
        elif selector_name == "ucb-lex":
            reward_mode = "lex"
        else:
            reward_mode = "binary"
        perturbations = False
        best_bonus = 0.1

    return (
        selector,
        pool,
        acceptance,
        idle_limit,
        reward_mode,
        perturbations,
        best_bonus,
    )


def _append_internal_log_summary(
    log_path: Path,
    instance: object,
    initial: object,
    best: object,
    meta: dict[str, object],
) -> None:
    record = {
        "event": "run_summary",
        **meta,
        "by_type_before": cost_by_constraint_type(instance, initial),  # type: ignore[arg-type]
        "by_type_after": cost_by_constraint_type(instance, best),  # type: ignore[arg-type]
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def _eval_and_make_row(
    *,
    instance_id: str,
    solver: str,
    selector: str,
    acceptance: str,
    seed: int,
    elapsed_s: float,
    iterations_done: int,
    hseval_res: HSEvalResult,
    inf_internal: int = -1,
    obj_internal: int = -1,
    extra_note: str = "",
) -> BenchmarkRow:
    notes_parts = [p for p in [extra_note, hseval_res.error_message or ""] if p]
    if (
        inf_internal >= 0
        and hseval_res.is_valid
        and (
            inf_internal != hseval_res.infeasibility
            or obj_internal != hseval_res.objective
        )
    ):
        notes_parts.append(
            f"internal_mismatch=({inf_internal},{obj_internal})!=hseval=({hseval_res.infeasibility},{hseval_res.objective})"
        )
    return BenchmarkRow(
        instance_id=instance_id,
        solver=solver,
        selector=selector,
        acceptance=acceptance,
        seed=seed,
        infeasibility_after=hseval_res.infeasibility,
        objective_after=hseval_res.objective,
        feasible=hseval_res.is_feasible,
        elapsed_s=round(elapsed_s, 2),
        iterations_done=iterations_done,
        valid=hseval_res.is_valid,
        infeasibility_internal=inf_internal,
        objective_internal=obj_internal,
        notes="; ".join(notes_parts),
    )


def run_internal_job(
    instance_id: str,
    solver_name: str,
    selector_name: str,
    acceptance_name: str,
    seed: int,
    cfg: BenchConfig,
    validator: KHEValidator,
) -> BenchmarkRow:
    """Run our hyper-heuristic solver cleanly and validate via HSEval."""
    archive_text = cfg.archive.read_text(encoding="utf-8-sig")
    single_xml = extract_instance_archive(archive_text, instance_id)
    instance = parse_archive(single_xml)[0]

    rng = random.Random(seed)
    initial = (
        build_greedy(instance, rng)
        if cfg.construct == "greedy"
        else build_initial(instance, rng)
    )
    inf0, obj0 = evaluate_cost_components(instance, initial)
    (
        selector,
        pool,
        acceptance,
        idle_limit,
        reward_mode,
        perturbations,
        best_bonus,
    ) = _resolve_internal_config(
        selector_name, acceptance_name, cfg.time_limit, instance, cfg.tuned_config
    )

    iters_done = [0]
    run_stats = RunStats()

    def _on_progress(it: int, _cost: int) -> None:
        iters_done[0] = it

    log_path = _log_path_for(cfg.log_dir, instance_id, solver_name, seed)
    log_file = log_path.open("w", encoding="utf-8") if log_path is not None else None
    logger = (
        SolveLogger(log_file, window_size=exp.LOG_WINDOW_SIZE) if log_file else None
    )
    prev_bonus = lahc_module._BEST_BONUS
    lahc_module._BEST_BONUS = best_bonus
    t0 = time.monotonic()
    try:
        best, _ = run_lahc(
            instance,
            initial,
            rng,
            max_iterations=exp.MAX_ITERATIONS,
            max_seconds=cfg.time_limit,
            selector=selector,
            acceptance=acceptance,
            evaluation="incremental",
            on_progress=_on_progress,
            progress_every=exp.LOG_WINDOW_SIZE,
            logger=logger,
            idle_limit=idle_limit,
            min_relative_improvement=exp.MIN_RELATIVE_IMPROVEMENT,
            reward_mode=reward_mode,
            heuristics=pool,
            perturbations=perturbations,
            seed=seed,
            stats=run_stats,
        )
    finally:
        lahc_module._BEST_BONUS = prev_bonus
        if logger is not None:
            logger.flush()
        if log_file is not None:
            log_file.close()

    elapsed_s = time.monotonic() - t0
    inf1, obj1 = evaluate_cost_components(instance, best)
    if log_path is not None:
        _append_internal_log_summary(
            log_path,
            instance,
            initial,
            best,
            {
                "instance_id": instance_id,
                "selector": solver_name,
                "acceptance": acceptance_name,
                "seed": seed,
                "infeasibility_before": inf0,
                "objective_before": obj0,
                "infeasibility_after": inf1,
                "objective_after": obj1,
                "iterations_done": iters_done[0],
                "elapsed_s": round(elapsed_s, 2),
            },
        )

    group = SolutionGroup(id=f"{solver_name}_s{seed}", solutions=[best])
    soln_xml = render_archive_with_solution_groups(single_xml, [group])
    _write_optional_solution(cfg.soln_dir, instance_id, solver_name, seed, soln_xml)
    hseval_res = validator.validate_xml_string(soln_xml)
    return _eval_and_make_row(
        instance_id=instance_id,
        solver=solver_name,
        selector=selector_name,
        acceptance=acceptance_name,
        seed=seed,
        elapsed_s=elapsed_s,
        iterations_done=iters_done[0],
        hseval_res=hseval_res,
        inf_internal=inf1,
        obj_internal=obj1,
    )


def _subprocess_timeout(time_limit: float) -> float:
    return max(120.0, time_limit * 2.0 + 120.0)


def run_khe_job(
    instance_id: str,
    solver_name: str,
    seed: int,
    cfg: BenchConfig,
    validator: KHEValidator,
) -> BenchmarkRow:
    """Execute KHE 2025 solver CLI and validate stdout XML with HSEval."""
    archive_text = cfg.archive.read_text(encoding="utf-8-sig")
    single_xml = extract_instance_archive(archive_text, instance_id)
    single = solver_name == "khe-single"

    with tempfile.TemporaryDirectory(prefix="bench_khe_") as tmp_dir_str:
        in_xml = Path(tmp_dir_str) / f"{instance_id}.xml"
        in_xml.write_text(single_xml, encoding="utf-8")
        cmd = build_khe_command(cfg.khe_bin, in_xml, cfg.time_limit, single=single)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=_subprocess_timeout(cfg.time_limit),
                check=False,
            )
        except subprocess.TimeoutExpired:
            elapsed_s = time.monotonic() - t0
            return _eval_and_make_row(
                instance_id=instance_id,
                solver=solver_name,
                selector=solver_name,
                acceptance="khe25",
                seed=seed,
                elapsed_s=elapsed_s,
                iterations_done=0,
                hseval_res=HSEvalResult(False, -1, -1, error_message="TimeoutExpired"),
            )
        elapsed_s = time.monotonic() - t0

    if proc.returncode != 0 or "<HighSchoolTimetableArchive" not in proc.stdout:
        msg = f"khe exit={proc.returncode}: {(proc.stderr or '').strip()[:200]}"
        return _eval_and_make_row(
            instance_id=instance_id,
            solver=solver_name,
            selector=solver_name,
            acceptance="khe25",
            seed=seed,
            elapsed_s=elapsed_s,
            iterations_done=0,
            hseval_res=HSEvalResult(False, -1, -1, error_message=msg),
        )

    _write_optional_solution(cfg.soln_dir, instance_id, solver_name, seed, proc.stdout)
    hseval_res = validator.validate_xml_string(proc.stdout)
    return _eval_and_make_row(
        instance_id=instance_id,
        solver=solver_name,
        selector=solver_name,
        acceptance="khe25",
        seed=seed,
        elapsed_s=elapsed_s,
        iterations_done=0,
        hseval_res=hseval_res,
    )


def run_goal_job(
    instance_id: str,
    solver_name: str,
    seed: int,
    cfg: BenchConfig,
    validator: KHEValidator,
) -> BenchmarkRow:
    """Execute GOAL (itcgoal) solver CLI, splice SolutionGroup, and validate."""
    archive_text = cfg.archive.read_text(encoding="utf-8-sig")
    single_xml = extract_instance_archive(archive_text, instance_id)

    with tempfile.TemporaryDirectory(prefix="bench_goal_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        in_xml = tmp_dir / f"{instance_id}.xml"
        out_grp = tmp_dir / f"{instance_id}_grp.xml"
        in_xml.write_text(single_xml, encoding="utf-8")
        cmd = build_goal_command(cfg.goal_bin, in_xml, out_grp, cfg.time_limit, seed)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=_subprocess_timeout(cfg.time_limit),
                check=False,
            )
        except subprocess.TimeoutExpired:
            elapsed_s = time.monotonic() - t0
            return _eval_and_make_row(
                instance_id=instance_id,
                solver=solver_name,
                selector="goal",
                acceptance="sa-ils",
                seed=seed,
                elapsed_s=elapsed_s,
                iterations_done=0,
                hseval_res=HSEvalResult(False, -1, -1, error_message="TimeoutExpired"),
            )
        elapsed_s = time.monotonic() - t0
        grp_text = (
            out_grp.read_text(encoding="utf-8", errors="replace")
            if out_grp.is_file()
            else ""
        )

    if proc.returncode != 0 or "<SolutionGroup" not in grp_text:
        err_tail = (proc.stderr or proc.stdout or "").strip()[:200]
        msg = f"goal exit={proc.returncode}: {err_tail}"
        return _eval_and_make_row(
            instance_id=instance_id,
            solver=solver_name,
            selector="goal",
            acceptance="sa-ils",
            seed=seed,
            elapsed_s=elapsed_s,
            iterations_done=0,
            hseval_res=HSEvalResult(False, -1, -1, error_message=msg),
        )

    soln_xml = splice_solution_group(single_xml, grp_text)
    _write_optional_solution(cfg.soln_dir, instance_id, solver_name, seed, soln_xml)
    hseval_res = validator.validate_xml_string(soln_xml)
    return _eval_and_make_row(
        instance_id=instance_id,
        solver=solver_name,
        selector="goal",
        acceptance="sa-ils",
        seed=seed,
        elapsed_s=elapsed_s,
        iterations_done=0,
        hseval_res=hseval_res,
    )


def _run_one(
    instance_id: str,
    solver_name: str,
    seed: int,
    cfg: BenchConfig,
) -> BenchmarkRow:
    validator = KHEValidator()
    internal = parse_internal_solver(solver_name)
    if internal is not None:
        sel, acc = internal
        return run_internal_job(
            instance_id, solver_name, sel, acc, seed, cfg, validator
        )
    if solver_name in ("khe", "khe-single"):
        return run_khe_job(instance_id, solver_name, seed, cfg, validator)
    if solver_name == "goal":
        return run_goal_job(instance_id, solver_name, seed, cfg, validator)
    raise ValueError(f"Nieznany solver: {solver_name!r}")


def _append_csv(row: BenchmarkRow, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    col_names = [f.name for f in fields(BenchmarkRow)]
    row_dict = {
        k: (str(v).lower() if isinstance(v, bool) else v)
        for k, v in row.__dict__.items()
    }
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=col_names)
        if new_file:
            writer.writeheader()
        writer.writerow(row_dict)


def done_keys(path: Path) -> set[tuple[str, str, int]]:
    """Keys (instance_id, solver, seed) already saved in path for --resume."""
    if not path.is_file():
        return set()
    with path.open(newline="", encoding="utf-8") as f:
        return {
            (row["instance_id"], row["solver"], int(row["seed"]))
            for row in csv.DictReader(f)
        }


def pending_jobs(
    jobs: list[tuple[str, str, int]],
    output: Path,
    resume: bool,
) -> list[tuple[str, str, int]]:
    if not resume:
        output.unlink(missing_ok=True)
        return jobs
    already = done_keys(output)
    print(f"--resume: {len(already)} przebiegow juz w {output}, pomijam je")
    return [job for job in jobs if job not in already]


def _validate_solver_setup(solvers: list[str], cfg: BenchConfig) -> None:
    if not cfg.archive.is_file():
        raise SystemExit(f"Brak archiwum instancji: {cfg.archive}")
    for solver in solvers:
        if parse_internal_solver(solver) is not None:
            continue
        if solver in ("khe", "khe-single"):
            if not cfg.khe_bin.is_file():
                raise SystemExit(
                    f"Brak binarki KHE: {cfg.khe_bin}. Uruchom: make -C tools/khe build"
                )
        elif solver == "goal":
            if not cfg.goal_bin.is_file():
                raise SystemExit(
                    f"Brak binarki GOAL: {cfg.goal_bin}. "
                    "Uruchom: make -C tools/itcgoal build"
                )
        else:
            raise SystemExit(f"Nieobslugiwany solver: {solver!r}")


def _print_summary_table(rows: list[BenchmarkRow]) -> None:
    if not rows:
        return
    groups: dict[tuple[str, str], list[BenchmarkRow]] = defaultdict(list)
    for r in rows:
        groups[(r.instance_id, r.solver)].append(r)
    header = (
        f"{'Instancja':12} {'Solver':20} {'Wykonalne':>9} "
        f"{'inf_avg':>8} {'inf_min':>7} {'obj_avg':>9} {'obj_min':>7} {'t_avg':>7}"
    )
    print("\n" + "=" * len(header))
    print(header)
    print("-" * len(header))
    for (inst, solver), grp in sorted(groups.items()):
        valid_rows = [r for r in grp if r.valid]
        feas = sum(1 for r in valid_rows if r.feasible)
        if valid_rows:
            infs = [r.infeasibility_after for r in valid_rows]
            objs = [r.objective_after for r in valid_rows]
            inf_avg, inf_min = f"{sum(infs) / len(infs):8.1f}", f"{min(infs):7d}"
            obj_avg, obj_min = f"{sum(objs) / len(objs):9.1f}", f"{min(objs):7d}"
        else:
            inf_avg, inf_min, obj_avg, obj_min = (
                "     N/A",
                "    N/A",
                "      N/A",
                "    N/A",
            )
        t_avg = sum(r.elapsed_s for r in grp) / len(grp)
        print(
            f"{inst:12} {solver:20} {f'{feas}/{len(grp)}':>9} "
            f"{inf_avg} {inf_min} {obj_avg} {obj_min} {t_avg:6.1f}s"
        )
    print("=" * len(header))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zewnetrzny benchmark: nasz solver vs KHE 2025 i GOAL (itcgoal)."
    )
    parser.add_argument("--instances", nargs="+", default=list(DEFAULT_INSTANCES))
    parser.add_argument("--solvers", nargs="+", default=list(DEFAULT_SOLVERS))
    parser.add_argument("--seeds", nargs="+", type=int, default=list(DEFAULT_SEEDS))
    parser.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT)
    parser.add_argument(
        "--workers",
        type=int,
        default=min(os.cpu_count() or 4, 8),
    )
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    parser.add_argument("--no-logs", action="store_true")
    parser.add_argument("--soln-dir", type=Path, default=None)
    parser.add_argument("--khe-bin", type=Path, default=DEFAULT_KHE_BIN)
    parser.add_argument("--goal-bin", type=Path, default=DEFAULT_GOAL_BIN)
    parser.add_argument("--construct", choices=["greedy", "naive"], default="greedy")
    parser.add_argument(
        "--tuned",
        default=None,
        help="JSON ze strojenia (domyslnie configs/tuned.json dla SA; 'none' wylacza)",
    )
    parser.add_argument("--resume", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    log_dir: Path | None = None if args.no_logs else args.log_dir
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)

    cfg = BenchConfig(
        archive=args.archive,
        time_limit=args.time_limit,
        khe_bin=args.khe_bin,
        goal_bin=args.goal_bin,
        construct=args.construct,
        log_dir=log_dir,
        soln_dir=args.soln_dir,
        tuned_config=_load_tuned_config(args.tuned),
    )
    _validate_solver_setup(args.solvers, cfg)

    jobs = [
        (inst, solver, seed)
        for inst in args.instances
        for solver in args.solvers
        for seed in args.seeds
    ]
    jobs = pending_jobs(jobs, args.output, args.resume)
    total = len(jobs)
    print(
        f"Benchmark zewnetrzny: {len(args.instances)} instancji x "
        f"{len(args.solvers)} solverow x {len(args.seeds)} seedow = {total} uruchomien"
    )
    print(f"  Limit czasu: {args.time_limit:.0f}s/run  Workers: {args.workers}")
    est_min = args.time_limit * total / max(1, args.workers) / 60.0
    print(f"  Szacowany czas calkowity: ~{est_min:.1f} min\n")

    results: list[BenchmarkRow] = []
    t_wall = time.monotonic()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(_run_one, inst, solver, seed, cfg): (inst, solver, seed)
            for inst, solver, seed in jobs
        }
        for done_idx, fut in enumerate(as_completed(futures), start=1):
            inst, solver, seed = futures[fut]
            try:
                row = fut.result()
                results.append(row)
                _append_csv(row, args.output)
                tag = "OK" if row.valid else "INVALID"
                print(
                    f"  [{done_idx:>3}/{total}] {inst:10} {solver:18} seed={seed}  "
                    f"inf={row.infeasibility_after:>5} obj={row.objective_after:>6}  "
                    f"{row.elapsed_s:5.1f}s [{tag}]"
                )
            except Exception as exc:
                print(
                    f"  [{done_idx:>3}/{total}] {inst} {solver} "
                    f"seed={seed} BLAD: {exc}",
                    file=sys.stderr,
                )

    print(f"\nZakonczono w {(time.monotonic() - t_wall) / 60:.1f} min")
    _print_summary_table(results)
    print(f"\nWyniki zapisane do: {args.output}")


if __name__ == "__main__":
    main()
