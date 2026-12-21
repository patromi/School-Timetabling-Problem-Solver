#!/usr/bin/env python
"""Strojenie parametrów SA i UCB oraz uczciwy test względem selektora random.

Skrypt jest samodzielny: nie zmienia experiments.py ani src/. Wszystkie
przebiegi używają SA z chłodzeniem przez pozostały budżet (reheat="remaining"),
więc przebieg kończy się przy temperaturze t_end także po perturbacjach.

Etapy (każdy dopisuje wyniki do <out>/<etap>.csv i umie się wznowić):

  sa       t0_factor x idle_limit, osobno dla random i UCB    6 inst. x 10 seedów
  ucb      c x alfa x bonus x liczba stanów (SA z etapu sa)   6 inst. x 10 seedów
  ucb2     dogrywka 8 najlepszych na NOWYCH seedach           6 inst. x 20 seedów
           -> <out>/best_config.json
  test100  4 selektory, 100k iteracji                        13 inst. x 50 seedów
  test300  4 selektory, 300k iteracji                        13 inst. x 30 seedów
  report   werdykt względem random -> <out>/test_report.csv

Druga runda (--stages sa2 sa2final test2_100 test2_300 report2, domyślnie do
data/results/tuning_v2). Pierwsza wskazała t0 = 0,01 i idle = 6000 na granicy
siatki, więc rozszerzamy tylko SA; UCB zostaje przy c = 0,02, alfa = 0,02,
premii 0,1 i 6 stanach:

  sa2        t0 {0,01 0,02 0,05} x idle {6000 12000 25000 bez perturbacji},
             osobno dla random i UCB                         6 inst. x 10 seedów
  sa2final   dogrywka 3 najlepszych każdego selektora        6 inst. x 20 seedów
             -> <out>/best_config.json
  test2_100  4 selektory, 100k iteracji, seedy 300-349      13 inst. x 50 seedów
  test2_300  4 selektory, 300k iteracji, seedy 300-329      13 inst. x 30 seedów
  report2    werdykt względem random -> <out>/test_report.csv

Trzecia runda (--stages reward100 reward300 report3, domyślnie do
data/results/tuning_v3) sprawdza nagrodę leksykograficzną selektora
(src.lahc.selector_reward, REWARD_LEX): w stanie niewykonalnym 1 tylko za
mniej naruszeń twardych, 0,1 za samą poprawę miękką. Bez strojenia, na
konfiguracjach wygranych w drugiej rundzie (V2_BEST):

  reward100  random, ucb, ucb-lex, 100k iteracji, seedy 400-449   13 inst.
  reward300  to samo, 300k iteracji, seedy 400-429                13 inst.
  report3    ucb i ucb-lex względem random oraz ucb-lex względem ucb
             -> <out>/test_report.csv

Czwarta runda (--stages race race_final test4_100 test4_300 report4, domyślnie
do data/results/tuning_v4) stroi łącznie SA i selektor metodą Iterated F-race
(src/frace.py), osobno dla random, epsilon-greedy i UCB, z tym samym budżetem.
Strojone są T0 i t_end SA oraz parametry selektora. Liczona ewaluatorem
zgodnym z HSEval (PR #90); perturbacje wyłączone:

  race        3 wyścigi naraz, 100k iteracji, 6 inst., seedy 500+
              (krok wyścigu = jeden seed na 6 instancjach), do 3500
              przebiegów na selektor -> <out>/race_<selektor>.csv
  race_final  dogrywka elit (do 3 na selektor), 300k it., seedy 550-559
              -> <out>/best_config.json
  test4_100   4 selektory, 100k it., seedy 600-649               13 inst.
  test4_300   4 selektory, 300k it., seedy 600-629               13 inst.
  report4     werdykt względem random -> <out>/test_report.csv

Seedy 200-249 widzieliśmy już w pierwszej rundzie, więc test używa nowych.
Wariant bez perturbacji zachowuje progi stanów UCB z idle = 6000 (idle wyznacza
też te progi), żeby różnił się od niego tylko brakiem perturbacji.

Strojenie widzi tylko 6 instancji i seedy 100-129. Test używa seedów 200-249,
których strojenie nie widziało, oraz wszystkich 13 instancji. Random dostaje
własne najlepsze SA, żeby przewaga UCB nie wynikała z lepszej temperatury.
Epsilon-greedy nie jest strojony i używa SA selektora random.

Konfiguracje porównujemy średnią rangą kosztu leksykograficznego w blokach
(instancja, seed), bo koszty różnych instancji mają różną skalę.

Użycie:
    uv run python scripts/tune_selector.py --stages sa ucb ucb2 test100 test300 report
    uv run python scripts/tune_selector.py --stages sa2 sa2final test2_100 \
        test2_300 report2
    uv run python scripts/tune_selector.py --stages reward100 reward300 report3
    uv run python scripts/tune_selector.py --stages race race_final
    uv run python scripts/tune_selector.py --stages test4_100 test4_300 report4
    uv run python scripts/tune_selector.py --short --out <katalog>   # próba
"""

import argparse
import csv
import itertools
import json
import os
import random
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    as_completed,
    wait,
)
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from scipy.stats import binomtest, rankdata, wilcoxon

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.frace import (  # noqa: E402
    Param,
    ParamSpace,
    Point,
    RaceSettings,
    RaceStatus,
    RunKey,
    plan_race,
    point_id,
)

ARCHIVE = ROOT / "data" / "xhstt2014" / "XHSTT-2014.xml"
STAGES = ["sa", "ucb", "ucb2", "test100", "test300", "report"]
STAGES_V2 = ["sa2", "sa2final", "test2_100", "test2_300", "report2"]
STAGES_V3 = ["reward100", "reward300", "report3"]
STAGES_V4 = ["race", "race_final", "test4_100", "test4_300", "report4"]
ROUNDS = {1: STAGES, 2: STAGES_V2, 3: STAGES_V3, 4: STAGES_V4}
REPORT_STAGES = ("report", "report2", "report3", "report4")
OUT_NAMES = {1: "tuning", 2: "tuning_v2", 3: "tuning_v3", 4: "tuning_v4"}

TUNE_INSTANCES = [
    "BR-SA-00",
    "FI-WP-06",
    "FI-MP-06",
    "GR-PA-08",
    "GR-H1-97",
    "ZA-LW-09",
]
ALL_INSTANCES = [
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
TEST_SELECTORS = ["random", "epsilon-greedy", "ucb", "ucb-preprocessing"]
CONTENDERS = ["epsilon-greedy", "ucb", "ucb-preprocessing"]
V3_SELECTORS = ["random", "ucb", "ucb-lex"]

# waga kosztu twardego: większa niż jakikolwiek koszt miękki w tych instancjach
LEX_WEIGHT = 10**9
LOG_WINDOW = 2000
ALPHA_TEST = 0.05

CSV_FIELDS = [
    "config_id",
    "selector",
    "t0",
    "idle",
    "c",
    "alpha",
    "bonus",
    "states",
    "perturb",
    "reward",
    "epsilon",
    "eps_alpha",
    "t_end",
    "instance",
    "seed",
    "iterations",
    "inf_before",
    "obj_before",
    "inf",
    "obj",
    "elapsed_s",
]


@dataclass(frozen=True)
class Grid:
    """Przestrzeń strojenia i rozmiar eksperymentu (pełny albo próbny)."""

    tune_instances: tuple[str, ...]
    test_instances: tuple[str, ...]
    t0: tuple[float, ...]
    idle: tuple[int, ...]
    c: tuple[float, ...]
    alpha: tuple[float, ...]
    bonus: tuple[float, ...]
    states: tuple[int, ...]
    top_k: int
    tune_iterations: int
    test_budgets: dict[str, int]
    seeds_tune: tuple[int, ...]
    seeds_final: tuple[int, ...]
    seeds_test: dict[str, tuple[int, ...]]
    # czwarta runda (Iterated F-race); w starszych rundach nieużywane
    race_budget: int = 0
    race_seed_base: int = 500
    race_final_seeds: tuple[int, ...] = ()
    race_final_iterations: int = 0
    race_final_top: int = 3


FULL = Grid(
    tune_instances=tuple(TUNE_INSTANCES),
    test_instances=tuple(ALL_INSTANCES),
    t0=(1e-2, 1e-3, 1e-4),
    idle=(1500, 3000, 6000),
    c=(0.005, 0.02, 0.1, 0.3),
    alpha=(0.005, 0.02, 0.08),
    bonus=(0.1, 1.0),
    states=(2, 6),
    top_k=8,
    tune_iterations=100_000,
    test_budgets={"test100": 100_000, "test300": 300_000},
    seeds_tune=tuple(range(100, 110)),
    seeds_final=tuple(range(110, 130)),
    seeds_test={
        "test100": tuple(range(200, 250)),
        "test300": tuple(range(200, 230)),
    },
)
SHORT = Grid(
    tune_instances=("GR-PA-08", "ZA-LW-09"),
    test_instances=("GR-PA-08", "ZA-LW-09"),
    t0=(1e-2, 1e-3),
    idle=(60, 120),
    c=(0.02, 0.1),
    alpha=(0.02,),
    bonus=(0.1, 1.0),
    states=(2, 6),
    top_k=2,
    tune_iterations=300,
    test_budgets={"test100": 300, "test300": 600},
    seeds_tune=(100, 101),
    seeds_final=(110, 111),
    seeds_test={"test100": (200, 201), "test300": (200, 201)},
)

# wartość w siatce idle oznaczająca wariant bez perturbacji
NO_PERTURB = 0
FULL_V2 = replace(
    FULL,
    t0=(0.01, 0.02, 0.05),
    idle=(6000, 12000, 25000, NO_PERTURB),
    top_k=3,
    test_budgets={"test2_100": 100_000, "test2_300": 300_000},
    seeds_test={
        "test2_100": tuple(range(300, 350)),
        "test2_300": tuple(range(300, 330)),
    },
)
SHORT_V2 = replace(
    SHORT,
    t0=(0.01, 0.02),
    idle=(60, 120, NO_PERTURB),
    top_k=2,
    test_budgets={"test2_100": 300, "test2_300": 600},
    seeds_test={"test2_100": (300, 301), "test2_300": (300, 301)},
)
FULL_V3 = replace(
    FULL,
    test_budgets={"reward100": 100_000, "reward300": 300_000},
    seeds_test={
        "reward100": tuple(range(400, 450)),
        "reward300": tuple(range(400, 430)),
    },
)
SHORT_V3 = replace(
    SHORT,
    test_budgets={"reward100": 300, "reward300": 600},
    seeds_test={"reward100": (400, 401), "reward300": (400, 401)},
)
FULL_V4 = replace(
    FULL,
    test_budgets={"test4_100": 100_000, "test4_300": 300_000},
    seeds_test={
        "test4_100": tuple(range(600, 650)),
        "test4_300": tuple(range(600, 630)),
    },
    race_budget=3500,
    race_final_seeds=tuple(range(550, 560)),
    race_final_iterations=300_000,
)
SHORT_V4 = replace(
    SHORT,
    test_budgets={"test4_100": 300, "test4_300": 600},
    seeds_test={"test4_100": (600, 601), "test4_300": (600, 601)},
    race_budget=60,
    race_final_seeds=(550, 551),
    race_final_iterations=600,
    race_final_top=2,
)
GRIDS = {
    (1, False): FULL,
    (1, True): SHORT,
    (2, False): FULL_V2,
    (2, True): SHORT_V2,
    (3, False): FULL_V3,
    (3, True): SHORT_V3,
    (4, False): FULL_V4,
    (4, True): SHORT_V4,
}


@dataclass(frozen=True)
class Config:
    """Jedna konfiguracja solvera."""

    selector: str
    t0: float
    idle: int
    c: float = 0.02
    alpha: float = 0.02
    bonus: float = 0.1
    states: int = 6
    perturb: bool = True
    reward: str = "binary"  # src.lahc.REWARD_BINARY albo REWARD_LEX
    # epsilon-greedy; domyślne jak w EpsilonGreedySelector (rundy 1-3)
    epsilon: float = 0.1
    eps_alpha: float = 0.05
    # końcowa temperatura SA; 1 jak w AutoSAAcceptance (rundy 1-3)
    t_end: float = 1.0

    @property
    def id(self) -> str:
        suffix = "" if self.perturb else "|bez_perturbacji"
        if self.reward != "binary":
            suffix += f"|nagroda={self.reward}"
        if (self.epsilon, self.eps_alpha) != (0.1, 0.05):
            suffix += f"|eps={self.epsilon:g}|eps_a={self.eps_alpha:g}"
        if self.t_end != 1.0:
            suffix += f"|t_end={self.t_end:g}"
        return (
            f"{self.selector}|t0={self.t0:g}|idle={self.idle}|c={self.c:g}"
            f"|a={self.alpha:g}|b={self.bonus:g}|s={self.states}{suffix}"
        )


Task = tuple[Config, str, int, int, str | None]
Row = dict[str, Any]

_instances: dict[str, Any] = {}
_evaluation: str = "numba"


def _load_instances() -> dict[str, Any]:
    """Parsuje archiwum raz na proces roboczy (albo dziedziczy przez fork)."""
    if not _instances:
        from src.parser import parse_archive

        text = ARCHIVE.read_text(encoding="utf-8-sig")
        _instances.update({i.id: i for i in parse_archive(text)})
    return _instances


def _instance(instance_id: str) -> Any:
    """Instancja z archiwum; parsowana raz na proces roboczy."""
    return _load_instances()[instance_id]


def _init_worker(evaluation: str, warmup_instance_id: str | None) -> None:
    global _evaluation
    _evaluation = evaluation
    instances = _load_instances()
    if evaluation != "numba" or not instances:
        return
    from src.construct import build_initial
    from src.lahc import run_lahc

    inst = (
        instances[warmup_instance_id]
        if warmup_instance_id is not None and warmup_instance_id in instances
        else next(iter(instances.values()))
    )
    rng = random.Random(0)
    run_lahc(
        inst,
        build_initial(inst, rng),
        rng,
        max_iterations=15,
        evaluation="numba",
    )


def _make_selector(
    cfg: Config, instance: Any, pool: list[Any]
) -> tuple[Any, list[Any]]:
    from src.preprocessing import (
        analyze_instance,
        filter_heuristic_pool,
        get_initial_q_map,
    )
    from src.selectors import EpsilonGreedySelector, RandomSelector, UCBSelector

    ucb_args = {
        "c": cfg.c,
        "alpha": cfg.alpha,
        "collapse_stagnation": cfg.states == 2,
    }
    if cfg.selector == "random":
        return RandomSelector(), pool
    if cfg.selector == "epsilon-greedy":
        return EpsilonGreedySelector(epsilon=cfg.epsilon, alpha=cfg.eps_alpha), pool
    if cfg.selector in ("ucb", "ucb-lex"):
        return UCBSelector(**ucb_args), pool
    if cfg.selector == "ucb-preprocessing":
        profile = analyze_instance(instance)
        selector = UCBSelector(initial_q_map=get_initial_q_map(profile), **ucb_args)
        return selector, filter_heuristic_pool(profile, pool)
    raise ValueError(f"Nieznany selektor: {cfg.selector}")


def run_task(task: Task, evaluation: str | None = None) -> Row:
    """Jeden przebieg solvera w procesie roboczym."""
    import src.lahc as lahc_module
    from src.acceptance import AutoSAAcceptance
    from src.construct import build_greedy
    from src.evaluator_ref import evaluate_cost_components
    from src.heuristics import MANUAL_HEURISTICS
    from src.solve_log import SolveLogger

    eval_mode = _evaluation if evaluation is None else evaluation
    cfg, instance_id, seed, iterations, log_path = task
    instance = _instance(instance_id)
    # premia za nowe najlepsze jest stałą modułu; proces wykonuje jeden
    # przebieg naraz, więc ustawienie jej tutaj nie wpływa na inne przebiegi
    lahc_module._BEST_BONUS = cfg.bonus

    rng = random.Random(seed)
    initial = build_greedy(instance, rng)
    if eval_mode == "numba":
        from src.numba_eval import NumbaIncrementalEvaluator

        init_ev = NumbaIncrementalEvaluator(instance, initial)
        inf0, obj0 = init_ev.cost.infeasibility, init_ev.cost.objective
    else:
        inf0, obj0 = evaluate_cost_components(instance, initial)
    selector, pool = _make_selector(cfg, instance, list(MANUAL_HEURISTICS))
    acceptance = AutoSAAcceptance(
        t0_factor=cfg.t0,
        t_end=cfg.t_end,
        iteration_budget=iterations,
        reheat="remaining",
    )

    log_file = None
    logger = None
    if log_path is not None:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_file = Path(log_path).open("w", encoding="utf-8")
        logger = SolveLogger(log_file, window_size=LOG_WINDOW)
    started = time.monotonic()
    try:
        best, _ = lahc_module.run_lahc(
            instance,
            initial,
            rng,
            max_iterations=iterations,
            selector=selector,
            acceptance=acceptance,
            evaluation=eval_mode,
            progress_every=LOG_WINDOW,
            logger=logger,
            idle_limit=cfg.idle,
            min_relative_improvement=0.0,
            heuristics=pool,
            perturbations=cfg.perturb,
            reward_mode=cfg.reward,
            seed=seed,
        )
    finally:
        if logger is not None:
            logger.flush()
        if log_file is not None:
            log_file.close()
    elapsed = time.monotonic() - started
    if eval_mode == "numba":
        from src.numba_eval import NumbaIncrementalEvaluator

        final_ev = NumbaIncrementalEvaluator(instance, best)
        inf1, obj1 = final_ev.cost.infeasibility, final_ev.cost.objective
    else:
        inf1, obj1 = evaluate_cost_components(instance, best)

    if log_path is not None:
        summary = {
            "event": "run_summary",
            "instance_id": instance_id,
            "selector": cfg.selector,
            "acceptance": "sa",
            "acceptance_detail": acceptance.name,
            "config_id": cfg.id,
            "seed": seed,
            "infeasibility_before": inf0,
            "objective_before": obj0,
            "infeasibility_after": inf1,
            "objective_after": obj1,
            "iterations_done": iterations,
            "elapsed_s": round(elapsed, 1),
        }
        with Path(log_path).open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary, separators=(",", ":")) + "\n")

    return {
        "config_id": cfg.id,
        **asdict(cfg),
        "instance": instance_id,
        "seed": seed,
        "iterations": iterations,
        "inf_before": inf0,
        "obj_before": obj0,
        "inf": inf1,
        "obj": obj1,
        "elapsed_s": round(elapsed, 1),
    }


# ── wyniki ─────────────────────────────────────────────────────────────────


def read_rows(path: Path) -> list[Row]:
    if not path.exists():
        return []
    ints = (
        "idle",
        "states",
        "seed",
        "iterations",
        "inf_before",
        "obj_before",
        "inf",
        "obj",
    )
    floats = ("t0", "c", "alpha", "bonus", "elapsed_s")
    with path.open(newline="", encoding="utf-8") as f:
        rows: list[Row] = list(csv.DictReader(f))
    for r in rows:
        r.update({k: int(r[k]) for k in ints})
        r.update({k: float(r[k]) for k in floats})
        # pliki sprzed drugiej rundy nie mają tej kolumny (zawsze z perturbacjami)
        r["perturb"] = r.get("perturb", "True") == "True"
        # pliki sprzed trzeciej rundy: zawsze nagroda binarna
        r["reward"] = r.get("reward") or "binary"
        # pliki sprzed czwartej rundy: domyślne epsilon-greedy
        r["epsilon"] = float(r.get("epsilon") or 0.1)
        r["eps_alpha"] = float(r.get("eps_alpha") or 0.05)
        r["t_end"] = float(r.get("t_end") or 1.0)
    return rows


def lex(row: Row) -> int:
    return int(row["inf"]) * LEX_WEIGHT + int(row["obj"])


def config_of(row: Row) -> Config:
    return Config(
        selector=row["selector"],
        t0=row["t0"],
        idle=row["idle"],
        c=row["c"],
        alpha=row["alpha"],
        bonus=row["bonus"],
        states=row["states"],
        perturb=row["perturb"],
        reward=row["reward"],
        epsilon=row["epsilon"],
        eps_alpha=row["eps_alpha"],
        t_end=row["t_end"],
    )


def rank_blocks(rows: list[Row]) -> dict[str, list[float]]:
    """Rangi kosztu każdej konfiguracji w blokach (instancja, seed); tylko
    bloki z kompletem konfiguracji. Lista rang ma wspólną kolejność bloków."""
    configs = sorted({r["config_id"] for r in rows})
    blocks: dict[tuple[str, int], dict[str, int]] = defaultdict(dict)
    for r in rows:
        blocks[(r["instance"], r["seed"])][r["config_id"]] = lex(r)
    ranks: dict[str, list[float]] = {c: [] for c in configs}
    for key in sorted(blocks):
        block = blocks[key]
        if len(block) != len(configs):
            continue
        values = rankdata([block[c] for c in configs])
        for c, value in zip(configs, values, strict=True):
            ranks[c].append(float(value))
    return ranks


def ranking(rows: list[Row]) -> list[Row]:
    """Konfiguracje od najlepszej: średnia ranga, potem odsetek wykonalnych."""
    ranks = rank_blocks(rows)
    by_config: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_config[r["config_id"]].append(r)
    table = []
    for config_id, config_rows in by_config.items():
        feasible = sum(r["inf"] == 0 for r in config_rows)
        table.append(
            {
                "config_id": config_id,
                "mean_rank": round(sum(ranks[config_id]) / len(ranks[config_id]), 4),
                "feasible_pct": round(100 * feasible / len(config_rows), 2),
                "n": len(config_rows),
                "config": config_of(config_rows[0]),
            }
        )
    table.sort(key=lambda t: (t["mean_rank"], -t["feasible_pct"], t["config_id"]))
    return table


def write_ranking(path: Path, table: list[Row]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["config_id", "mean_rank", "feasible_pct", "n_runs"])
        for t in table:
            writer.writerow([t["config_id"], t["mean_rank"], t["feasible_pct"], t["n"]])


def complete_rows(out: Path, stage: str, tasks: list[Task]) -> list[Row]:
    """Wyniki etapu; przerywa, jeśli brakuje przebiegów, żeby nie wybierać
    konfiguracji na niepełnych danych."""
    wanted = {(t[0].id, t[1], t[2]) for t in tasks}
    rows = [
        r
        for r in read_rows(out / f"{stage}.csv")
        if (r["config_id"], r["instance"], r["seed"]) in wanted
    ]
    missing = len(wanted) - len(
        {(r["config_id"], r["instance"], r["seed"]) for r in rows}
    )
    if missing:
        raise SystemExit(
            f"Etap {stage}: brakuje {missing} z {len(wanted)} przebiegów. "
            f"Uruchom ponownie --stages {stage}."
        )
    return rows


# ── plan etapów ────────────────────────────────────────────────────────────


def tasks_for(
    configs: list[Config], instances: Any, seeds: Any, iters: int
) -> list[Task]:
    return [(c, i, s, iters, None) for c in configs for i in instances for s in seeds]


def sa_tasks(grid: Grid) -> list[Task]:
    configs = [
        Config(selector=sel, t0=t0, idle=idle)
        for sel in ("random", "ucb")
        for t0, idle in itertools.product(grid.t0, grid.idle)
    ]
    return tasks_for(
        configs, grid.tune_instances, grid.seeds_tune, grid.tune_iterations
    )


def best_sa(out: Path, grid: Grid, selector: str) -> Config:
    rows = complete_rows(out, "sa", sa_tasks(grid))
    return ranking([r for r in rows if r["selector"] == selector])[0]["config"]


def ucb_tasks(out: Path, grid: Grid) -> list[Task]:
    base = best_sa(out, grid, "ucb")
    configs = [
        Config("ucb", base.t0, base.idle, c, alpha, bonus, states)
        for c, alpha, bonus, states in itertools.product(
            grid.c, grid.alpha, grid.bonus, grid.states
        )
    ]
    return tasks_for(
        configs, grid.tune_instances, grid.seeds_tune, grid.tune_iterations
    )


def ucb2_tasks(out: Path, grid: Grid) -> list[Task]:
    rows = complete_rows(out, "ucb", ucb_tasks(out, grid))
    top = [t["config"] for t in ranking(rows)[: grid.top_k]]
    return tasks_for(top, grid.tune_instances, grid.seeds_final, grid.tune_iterations)


def best_configs(out: Path, grid: Grid) -> dict[str, Config]:
    """Konfiguracje do testu; zwycięzca UCB wyłącznie z seedów dogrywki."""
    rows = complete_rows(out, "ucb2", ucb2_tasks(out, grid))
    ucb = ranking(rows)[0]["config"]
    rnd = best_sa(out, grid, "random")
    return {
        "random": rnd,
        "epsilon-greedy": Config("epsilon-greedy", rnd.t0, rnd.idle),
        "ucb": ucb,
        "ucb-preprocessing": Config(
            "ucb-preprocessing",
            ucb.t0,
            ucb.idle,
            ucb.c,
            ucb.alpha,
            ucb.bonus,
            ucb.states,
        ),
    }


def sa2_tasks(grid: Grid) -> list[Task]:
    # bez perturbacji: progi stanów UCB jak przy najmniejszym idle z siatki
    state_idle = grid.idle[0]
    configs = [
        Config(selector=sel, t0=t0, idle=idle)
        if idle != NO_PERTURB
        else Config(selector=sel, t0=t0, idle=state_idle, perturb=False)
        for sel in ("random", "ucb")
        for t0, idle in itertools.product(grid.t0, grid.idle)
    ]
    return tasks_for(
        configs, grid.tune_instances, grid.seeds_tune, grid.tune_iterations
    )


def sa2final_tasks(out: Path, grid: Grid) -> list[Task]:
    rows = complete_rows(out, "sa2", sa2_tasks(grid))
    top = [
        t["config"]
        for sel in ("random", "ucb")
        for t in ranking([r for r in rows if r["selector"] == sel])[: grid.top_k]
    ]
    return tasks_for(top, grid.tune_instances, grid.seeds_final, grid.tune_iterations)


def best_configs_v2(out: Path, grid: Grid) -> dict[str, Config]:
    """Konfiguracje do testu drugiej rundy; zwycięzcy tylko z seedów dogrywki."""
    rows = complete_rows(out, "sa2final", sa2final_tasks(out, grid))
    rnd = ranking([r for r in rows if r["selector"] == "random"])[0]["config"]
    ucb = ranking([r for r in rows if r["selector"] == "ucb"])[0]["config"]
    return {
        "random": rnd,
        "epsilon-greedy": replace(rnd, selector="epsilon-greedy"),
        "ucb": ucb,
        "ucb-preprocessing": replace(ucb, selector="ucb-preprocessing"),
    }


# Zwycięzcy drugiej rundy (data/results/tuning_v2/best_config.json); trzecia
# runda ich nie stroi, tylko zmienia nagrodę UCB.
V2_BEST = {
    "random": Config("random", t0=0.01, idle=6000, perturb=False),
    "ucb": Config("ucb", t0=0.02, idle=6000, perturb=False),
    "ucb-lex": Config("ucb-lex", t0=0.02, idle=6000, perturb=False, reward="lex"),
}


# ── czwarta runda: Iterated F-race ─────────────────────────────────────────

RACE_SELECTORS = ("random", "epsilon-greedy", "ucb")
_T0 = Param("t0", "real", 1e-4, 1e-1, log=True)
# temperatura końcowa w jednostkach kosztu: przy 1 pogorszenie o 1 punkt miękki
# przechodzi na końcu z prawdopodobieństwem ok. 37%
_T_END = Param("t_end", "real", 1e-2, 10.0, log=True)
RACE_SPACES: dict[str, ParamSpace] = {
    "random": (_T0, _T_END),
    "epsilon-greedy": (
        _T0,
        _T_END,
        Param("epsilon", "real", 0.01, 0.5, log=True),
        Param("alpha", "real", 1e-3, 0.2, log=True),
    ),
    "ucb": (
        _T0,
        _T_END,
        Param("c", "real", 1e-3, 1.0, log=True),
        Param("alpha", "real", 1e-3, 0.2, log=True),
        Param("bonus", "real", 0.0, 1.0),
        Param("states", "cat", choices=(2, 6)),
        Param("reward", "cat", choices=("binary", "lex")),
        Param("idle", "int", 1500, 25000, log=True),
    ),
}
# bez perturbacji idle wyznacza tylko progi stanów UCB; pozostałe selektory
# dostają wartość z rundy 2
RACE_IDLE = 6000
# losowanie konfiguracji: osobny, stały seed dla każdego wyścigu
RACE_RNG_SEED = {"random": 4001, "epsilon-greedy": 4002, "ucb": 4003}


def config_from_point(selector: str, point: Point) -> Config:
    """Konfiguracja wyścigu -> konfiguracja solvera."""
    base = Config(
        selector,
        t0=float(point["t0"]),
        idle=RACE_IDLE,
        perturb=False,
        t_end=float(point["t_end"]),
    )
    if selector == "epsilon-greedy":
        return replace(
            base, epsilon=float(point["epsilon"]), eps_alpha=float(point["alpha"])
        )
    if selector == "ucb":
        return replace(
            base,
            c=float(point["c"]),
            alpha=float(point["alpha"]),
            bonus=float(point["bonus"]),
            states=int(point["states"]),
            reward=str(point["reward"]),
            idle=int(point["idle"]),
        )
    return base


def point_from_config(cfg: Config) -> Point:
    """Odwrotność config_from_point (do odczytu wyników wyścigu z CSV)."""
    sa: Point = {"t0": cfg.t0, "t_end": cfg.t_end}
    if cfg.selector == "epsilon-greedy":
        return {**sa, "epsilon": cfg.epsilon, "alpha": cfg.eps_alpha}
    if cfg.selector == "ucb":
        return {
            **sa,
            "c": cfg.c,
            "alpha": cfg.alpha,
            "bonus": cfg.bonus,
            "states": cfg.states,
            "reward": cfg.reward,
            "idle": cfg.idle,
        }
    return sa


def race_settings(grid: Grid) -> list[RaceSettings]:
    return [
        RaceSettings(
            name=sel,
            space=RACE_SPACES[sel],
            instances=grid.tune_instances,
            budget=grid.race_budget,
            seed_base=grid.race_seed_base,
            rng_seed=RACE_RNG_SEED[sel],
        )
        for sel in RACE_SELECTORS
    ]


def race_path(out: Path, selector: str) -> Path:
    return out / f"race_{selector}.csv"


def race_results(rows: list[Row]) -> dict[RunKey, float]:
    """Wyniki wyścigu w kluczach src.frace: (id punktu, instancja, seed)."""
    return {
        (point_id(point_from_config(config_of(r))), r["instance"], r["seed"]): float(
            lex(r)
        )
        for r in rows
    }


def append_rows(path: Path, rows: list[Row]) -> None:
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerows(rows)


class RaceRunner:
    """Trzy wyścigi w jednej puli procesów.

    Każdy wyścig czeka tylko na własne przebiegi: gdy skończą się wszystkie,
    o które poprosił, plan_race podejmuje kolejne decyzje i zleca następne.
    Wyniki trafiają do CSV po każdej partii, więc przerwane zadanie SLURM
    wznawia się od ostatniej zapisanej partii.
    """

    def __init__(self, out: Path, grid: Grid, pool: ProcessPoolExecutor) -> None:
        self.out = out
        self.grid = grid
        self.pool = pool
        self.races = {s.name: s for s in race_settings(grid)}
        self.results = {
            name: race_results(read_rows(race_path(out, name))) for name in self.races
        }
        self.finished: dict[str, RaceStatus] = {}
        self.in_flight: dict[Future[Row], tuple[str, Task]] = {}
        self.unsaved: dict[str, list[Row]] = defaultdict(list)
        self.failures: dict[tuple[str, str, int], int] = defaultdict(int)

    def save(self, name: str) -> None:
        if not self.unsaved[name]:
            return
        try:
            append_rows(race_path(self.out, name), self.unsaved[name])
            self.unsaved[name] = []
        except OSError as exc:  # NFS: spróbujemy przy następnej partii
            _safe_print(f"  {name}: zapis CSV nieudany ({exc!r}), ponowię")

    def refill(self, name: str) -> None:
        self.save(name)
        settings = self.races[name]
        status = plan_race(settings, self.results[name])
        if status.done:
            self.finished[name] = status
            best = point_id(status.elites[0]) if status.elites else "-"
            _safe_print(f"  {name}: koniec ({status.used} przebiegów), elita: {best}")
            return
        _safe_print(
            f"  {name}: zlecam {len(status.pending)} przebiegów "
            f"(zużyte {status.used}/{settings.budget})"
        )
        for point, instance, seed in status.pending:
            cfg = config_from_point(name, point)
            task: Task = (cfg, instance, seed, self.grid.tune_iterations, None)
            self.in_flight[self.pool.submit(run_task, task)] = (name, task)

    def collect(self, future: Future[Row]) -> str:
        name, task = self.in_flight.pop(future)
        cfg, instance, seed = task[0], task[1], task[2]
        try:
            row = future.result()
        except Exception as exc:  # brakujący wynik zostanie zlecony ponownie
            key = (cfg.id, instance, seed)
            self.failures[key] += 1
            _safe_print(f"BŁĄD {cfg.id} {instance} seed {seed}: {exc!r}")
            if self.failures[key] >= 2:
                raise SystemExit(f"Przebieg {key} zawiódł dwa razy.") from exc
            return name
        self.unsaved[name].append(row)
        key_f = (point_id(point_from_config(cfg)), instance, seed)
        self.results[name][key_f] = float(lex(row))
        return name

    def run(self) -> dict[str, RaceStatus]:
        for name in self.races:
            self.refill(name)
        while self.in_flight:
            done, _ = wait(self.in_flight, return_when=FIRST_COMPLETED)
            touched = {self.collect(future) for future in done}
            busy = {name for name, _ in self.in_flight.values()}
            for name in sorted(touched - busy):
                self.refill(name)
        for name in self.races:
            self.save(name)
        if any(self.unsaved.values()):
            raise SystemExit("Nie udało się zapisać wszystkich wyników wyścigu.")
        return self.finished


def run_races(
    out: Path, grid: Grid, workers: int, evaluation: str = "numba"
) -> None:
    _safe_print(
        f"\n=== race: {len(RACE_SELECTORS)} wyścigi, budżet {grid.race_budget} ==="
    )
    _load_instances()
    warmup_id = grid.tune_instances[0] if grid.tune_instances else None
    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
        initargs=(evaluation, warmup_id),
    ) as pool:
        finished = RaceRunner(out, grid, pool).run()
    elites = {}
    for name, status in finished.items():
        with (out / f"race_{name}_log.jsonl").open("w", encoding="utf-8") as f:
            for entry in status.log:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        elites[name] = [asdict(config_from_point(name, p)) for p in status.elites]
    (out / "race_elites.json").write_text(
        json.dumps(elites, indent=2), encoding="utf-8"
    )
    _safe_print(f"  zapisano {out / 'race_elites.json'}")


def race_elites(out: Path, grid: Grid) -> dict[str, list[Config]]:
    """Elity zakończonych wyścigów, odtworzone z CSV (najlepsza pierwsza)."""
    elites = {}
    for settings in race_settings(grid):
        rows = read_rows(race_path(out, settings.name))
        status = plan_race(settings, race_results(rows))
        if not status.done:
            raise SystemExit(
                f"Wyścig {settings.name} niedokończony. Uruchom ponownie --stages race."
            )
        elites[settings.name] = [
            config_from_point(settings.name, p)
            for p in status.elites[: grid.race_final_top]
        ]
    return elites


def race_final_tasks(out: Path, grid: Grid) -> list[Task]:
    configs = [c for cs in race_elites(out, grid).values() for c in cs]
    return tasks_for(
        configs, grid.tune_instances, grid.race_final_seeds, grid.race_final_iterations
    )


def best_configs_v4(out: Path, grid: Grid) -> dict[str, Config]:
    """Zwycięzcy dogrywki elit przy 300k iteracji, osobno dla każdego selektora."""
    rows = complete_rows(out, "race_final", race_final_tasks(out, grid))
    best = {
        sel: ranking([r for r in rows if r["selector"] == sel])[0]["config"]
        for sel in RACE_SELECTORS
    }
    best["ucb-preprocessing"] = replace(best["ucb"], selector="ucb-preprocessing")
    return best


def round_of(stage: str) -> int:
    return next(r for r, stages in ROUNDS.items() if stage in stages)


def test_selectors(stage: str) -> list[str]:
    return V3_SELECTORS if stage in STAGES_V3 else TEST_SELECTORS


def test_tasks(out: Path, grid: Grid, stage: str) -> list[Task]:
    if stage in STAGES_V4:
        configs = best_configs_v4(out, grid)
    elif stage in STAGES_V3:
        configs = V2_BEST
    elif stage in STAGES_V2:
        configs = best_configs_v2(out, grid)
    else:
        configs = best_configs(out, grid)
    tasks = []
    for sel in test_selectors(stage):
        for instance, seed in itertools.product(
            grid.test_instances, grid.seeds_test[stage]
        ):
            log = out / "logs" / stage / f"{instance}_{sel}_seed{seed:03d}.jsonl"
            tasks.append(
                (configs[sel], instance, seed, grid.test_budgets[stage], str(log))
            )
    return tasks


def stage_tasks(out: Path, grid: Grid, stage: str) -> list[Task]:
    if stage == "sa":
        return sa_tasks(grid)
    if stage == "ucb":
        return ucb_tasks(out, grid)
    if stage == "ucb2":
        return ucb2_tasks(out, grid)
    if stage == "sa2":
        return sa2_tasks(grid)
    if stage == "sa2final":
        return sa2final_tasks(out, grid)
    if stage == "race_final":
        return race_final_tasks(out, grid)
    return test_tasks(out, grid, stage)


def _safe_print(*args: object) -> None:
    """print() odporny na EIO — stdout idzie przez SLURM do pliku na NFS."""
    try:
        print(*args, flush=True)
    except OSError:
        pass


def run_stage(
    out: Path, grid: Grid, stage: str, workers: int, evaluation: str = "numba"
) -> None:
    tasks = stage_tasks(out, grid, stage)
    path = out / f"{stage}.csv"
    done = {(r["config_id"], r["instance"], r["seed"]) for r in read_rows(path)}
    pending = [t for t in tasks if (t[0].id, t[1], t[2]) not in done]
    _safe_print(
        f"\n=== {stage}: {len(tasks)} przebiegów, zrobione {len(tasks) - len(pending)}, "
        f"do zrobienia {len(pending)} ==="
    )
    failed = 0
    if pending:
        # dopisując do starszego pliku trzymamy się jego nagłówka;
        # pusty plik (np. po nieudanym git lfs pull) traktujemy jak nowy
        fields = CSV_FIELDS
        dest_new = not path.exists()
        if not dest_new:
            try:
                with path.open(newline="", encoding="utf-8") as existing:
                    try:
                        fields = next(csv.reader(existing))
                    except StopIteration:
                        dest_new = True  # plik pusty — zacznij od nagłówka
            except OSError:
                pass
        # piszemy do /tmp (lokalny dysk węzła) żeby uniknąć EIO na NFS
        # podczas długiego przebiegu; wyniki dołączamy do path jednorazowo po zakończeniu
        fd, tmp_name = tempfile.mkstemp(suffix=f"_{stage}.csv", prefix="tune_")
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as tmp_f:
                writer = csv.DictWriter(tmp_f, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                _load_instances()
                warmup_id = pending[0][1]
                with ProcessPoolExecutor(
                    max_workers=workers,
                    initializer=_init_worker,
                    initargs=(evaluation, warmup_id),
                ) as pool:
                    futures = {pool.submit(run_task, t): t for t in pending}
                    for n, future in enumerate(as_completed(futures), 1):
                        task = futures[future]
                        try:
                            writer.writerow(future.result())
                            tmp_f.flush()
                        except Exception as exc:  # jeden błąd nie przerywa etapu
                            failed += 1
                            _safe_print(
                                f"BŁĄD {task[0].id} {task[1]} seed {task[2]}: {exc!r}"
                            )
                        if n % max(1, len(pending) // 20) == 0:
                            _safe_print(f"  {stage}: {n}/{len(pending)}")
            # jednorazowy zapis wyników do NFS po zakończeniu puli
            out.mkdir(parents=True, exist_ok=True)
            with open(tmp_name, newline="", encoding="utf-8") as src:
                new_rows = list(csv.DictReader(src))
            with path.open("a", newline="", encoding="utf-8") as dst:
                w2 = csv.DictWriter(dst, fieldnames=fields, extrasaction="ignore")
                if dest_new:
                    w2.writeheader()
                w2.writerows(new_rows)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    if failed:
        raise SystemExit(f"Etap {stage}: {failed} przebiegów zakończonych błędem.")

    summarize_stage(out, grid, stage, complete_rows(out, stage, tasks))


def summarize_stage(out: Path, grid: Grid, stage: str, rows: list[Row]) -> None:
    """Rankingi etapu strojenia i best_config.json po etapach dogrywki."""
    if stage == "sa":
        for sel in ("random", "ucb"):
            table = ranking([r for r in rows if r["selector"] == sel])
            write_ranking(out / f"ranking_sa_{sel}.csv", table)
            print(f"  najlepsze SA dla {sel}: {table[0]['config_id']}")
    elif stage in ("ucb", "ucb2"):
        table = ranking(rows)
        write_ranking(out / f"ranking_{stage}.csv", table)
        print(f"  najlepsza konfiguracja: {table[0]['config_id']}")
    elif stage == "race_final":
        for sel in RACE_SELECTORS:
            table = ranking([r for r in rows if r["selector"] == sel])
            write_ranking(out / f"ranking_race_final_{sel}.csv", table)
            print(f"  najlepsza dla {sel}: {table[0]['config_id']}")
    elif stage in ("sa2", "sa2final"):
        for sel in ("random", "ucb"):
            table = ranking([r for r in rows if r["selector"] == sel])
            write_ranking(out / f"ranking_{stage}_{sel}.csv", table)
            print(f"  najlepsze SA dla {sel}: {table[0]['config_id']}")
    if stage in ("ucb2", "sa2final", "race_final"):
        choose = {
            "ucb2": best_configs,
            "sa2final": best_configs_v2,
            "race_final": best_configs_v4,
        }[stage]
        chosen = choose(out, grid)
        best = {k: asdict(v) for k, v in chosen.items()}
        (out / "best_config.json").write_text(
            json.dumps(best, indent=2), encoding="utf-8"
        )
        print(f"  zapisano {out / 'best_config.json'}")


# ── test końcowy ───────────────────────────────────────────────────────────


def holm(pvalues: list[float]) -> list[float]:
    """Skorygowane p metodą Holma."""
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    adjusted = [1.0] * len(pvalues)
    running = 0.0
    for position, i in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - position) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def mcnemar_p(a_only: int, b_only: int) -> float:
    """Dokładny test McNemara na przebiegach, gdzie wykonalny jest tylko jeden."""
    total = a_only + b_only
    return float(binomtest(a_only, total, 0.5).pvalue) if total else 1.0


def verdict(better: list[bool], worse: list[bool]) -> str:
    if any(worse) and not any(better):
        return "gorszy"
    if any(worse):
        return "niejednoznaczny"
    return "lepszy" if any(better) else "brak istotnej różnicy"


def report_stage(
    rows: list[Row],
    stage: str,
    selectors: list[str] | None = None,
    baseline: str = "random",
) -> list[Row]:
    """Porównania z `baseline` na blokach z kompletem `selectors` (domyślnie
    czterech selektorów testu)."""
    selectors = selectors or TEST_SELECTORS
    contenders = [s for s in selectors if s != baseline]
    blocks: dict[tuple[str, int], dict[str, Row]] = defaultdict(dict)
    for r in rows:
        blocks[(r["instance"], r["seed"])][r["selector"]] = r
    full = [b for _, b in sorted(blocks.items()) if all(s in b for s in selectors)]
    if not full:
        return []
    ranks: dict[str, list[float]] = {s: [] for s in selectors}
    for block in full:
        values = rankdata([lex(block[s]) for s in selectors])
        for s, value in zip(selectors, values, strict=True):
            ranks[s].append(float(value))

    raw: list[float] = []
    for sel in contenders:
        diffs = [a - b for a, b in zip(ranks[sel], ranks[baseline], strict=True)]
        raw.append(float(wilcoxon(diffs).pvalue) if any(diffs) else 1.0)
        sel_only = sum(b[sel]["inf"] == 0 and b[baseline]["inf"] != 0 for b in full)
        base_only = sum(b[baseline]["inf"] == 0 and b[sel]["inf"] != 0 for b in full)
        raw.append(mcnemar_p(sel_only, base_only))
    adjusted = holm(raw)

    pct = {s: 100 * sum(b[s]["inf"] == 0 for b in full) / len(full) for s in selectors}
    mean = {s: sum(ranks[s]) / len(ranks[s]) for s in selectors}
    table = [
        {
            "stage": stage,
            "baseline": baseline,
            "selector": baseline,
            "n_blocks": len(full),
            "feasible_pct": round(pct[baseline], 2),
            "mean_rank": round(mean[baseline], 4),
            "p_cost_holm": "",
            "p_feasible_holm": "",
            "verdict": "punkt odniesienia",
        }
    ]
    for j, sel in enumerate(contenders):
        p_cost, p_feas = adjusted[2 * j], adjusted[2 * j + 1]
        better = [
            p_cost < ALPHA_TEST and mean[sel] < mean[baseline],
            p_feas < ALPHA_TEST and pct[sel] > pct[baseline],
        ]
        worse = [
            p_cost < ALPHA_TEST and mean[sel] > mean[baseline],
            p_feas < ALPHA_TEST and pct[sel] < pct[baseline],
        ]
        table.append(
            {
                "stage": stage,
                "baseline": baseline,
                "selector": sel,
                "n_blocks": len(full),
                "feasible_pct": round(pct[sel], 2),
                "mean_rank": round(mean[sel], 4),
                "p_cost_holm": round(p_cost, 5),
                "p_feasible_holm": round(p_feas, 5),
                "verdict": verdict(better, worse),
            }
        )
    return table


def write_report(out: Path, grid: Grid) -> None:
    table: list[Row] = []
    per_instance = []
    for stage in grid.test_budgets:
        rows = read_rows(out / f"{stage}.csv")
        if not rows:
            print(f"  {stage}: brak wyników, pomijam")
            continue
        selectors = test_selectors(stage)
        expected = (
            len(selectors) * len(grid.test_instances) * len(grid.seeds_test[stage])
        )
        if len(rows) < expected:
            print(f"  UWAGA: {stage} niepełny ({len(rows)}/{expected} przebiegów)")
        table.extend(report_stage(rows, stage, selectors))
        if stage in STAGES_V3:
            # właściwe pytanie trzeciej rundy: czy nowa nagroda poprawia UCB
            table.extend(report_stage(rows, stage, ["ucb", "ucb-lex"], baseline="ucb"))
        groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
        for r in rows:
            groups[(r["instance"], r["selector"])].append(r)
        for instance in grid.test_instances:
            for sel in selectors:
                g = groups.get((instance, sel), [])
                if g:
                    k = sum(r["inf"] == 0 for r in g)
                    per_instance.append(
                        [stage, instance, sel, len(g), k, round(100 * k / len(g), 1)]
                    )
    if not table:
        raise SystemExit("Brak wyników testu do raportu.")
    with (out / "test_report.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(table[0]))
        writer.writeheader()
        writer.writerows(table)
    with (out / "test_per_instance.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["stage", "instance", "selector", "n_runs", "n_feasible", "feasible_pct"]
        )
        writer.writerows(per_instance)
    print("\n=== Werdykt względem punktu odniesienia (Holm, p < 0,05) ===")
    for t in table:
        print(
            f"{t['stage']:9} vs {t['baseline']:7} {t['selector']:18} "
            f"wykonalne {t['feasible_pct']:6.2f}%  "
            f"ranga {t['mean_rank']:.3f}  p koszt {t['p_cost_holm']!s:8} "
            f"p wyk. {t['p_feasible_holm']!s:8} {t['verdict']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Strojenie SA i UCB oraz test względem random."
    )
    parser.add_argument(
        "--stages",
        nargs="+",
        choices=STAGES + STAGES_V2 + STAGES_V3 + STAGES_V4,
        default=STAGES,
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="domyślnie data/results/tuning, tuning_v2, tuning_v3 albo tuning_v4",
    )
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--short", action="store_true", help="krótka próba działania")
    parser.add_argument(
        "--evaluation",
        choices=["numba", "incremental"],
        default="numba",
        help="ewaluator używany przez solver (domyślnie numba)",
    )
    args = parser.parse_args()
    global _evaluation
    _evaluation = args.evaluation
    rounds = {round_of(stage) for stage in args.stages}
    if len(rounds) > 1:
        parser.error("etapów różnych rund nie można łączyć")
    round_no = rounds.pop()
    if args.out is None:
        args.out = ROOT / "data" / "results" / OUT_NAMES[round_no]
    grid = GRIDS[(round_no, args.short)]
    args.out.mkdir(parents=True, exist_ok=True)
    for stage in ROUNDS[round_no]:
        if stage not in args.stages:
            continue
        if stage in REPORT_STAGES:
            write_report(args.out, grid)
        elif stage == "race":
            run_races(args.out, grid, args.workers, args.evaluation)
        else:
            run_stage(args.out, grid, stage, args.workers, args.evaluation)
    print(f"\nGotowe: {args.out}")


if __name__ == "__main__":
    main()
