"""Solver z LNS + LNS z MIP (src/lns_mip.py): jeden przebieg na jednym wątku.

    uv sync --extra mip
    uv run python scripts/mip_lns.py NL-KP-03 wyniki/ --lns random --seed 0 --hours 70

1. Solver (UCB discounted + sa-lex, wybrany LNS w puli) buduje plan startowy
   (`--start-iterations`) albo bierzemy gotowy plan (`--plan`).
2. Lekcje łamiące ograniczenia twarde są wyjmowane z planu; MIP układa je od nowa.
3. Do końca czasu: wybierz ruch, wykonaj, zostaw lepszy plan. Ruchy to trzy
   fragmenty MIP oraz `solver`, czyli krótki, zimny przebieg solvera z LNS od
   bieżącego planu. Częściej losowany jest ruch o większym zysku na sekundę.
4. Stagnacja (`--patience` wywołań bez nowego rekordu): MIP dostaje karę za
   pozostawienie lekcji na miejscu, więc plan się zmienia i może być trochę gorszy.
   Gdy i to nie pomoże, wracamy do najlepszego planu, a po `--share-after`
   czasu do jednego z 5 najlepszych planów wszystkich przebiegów tej instancji.

Grupa kontrolna `--no-mip`: ten sam czas, ale tylko krok 1 powtarzany od nowa
z innym planem zachłannym; zostaje najlepszy plan. Nie korzysta z cudzych planów.

Jeden długi start: `--start-hours H` zamiast `--start-iterations`. Solver liczy
H godzin i chłodzi się według czasu, więc kończy zimny niezależnie od szybkości.
Z `--no-mip` i H równym `--hours` cały czas to jeden przebieg solvera.

Pliki w katalogu wyników: `xml/` najlepszy plan wykonalny, `state/` stan do
wznowienia (ponowne uruchomienie liczy dalej), `logs/` JSONL.
"""

import argparse
import json
import os
import random
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ruff: noqa: E402 — sys.path above
from src.acceptance import LexicographicSAAcceptance
from src.construct import build_greedy
from src.evaluator_ref import INFEASIBILITY_WEIGHT, evaluate_cost_components
from src.heuristics import MANUAL_HEURISTICS, Heuristic
from src.lahc import run_lahc
from src.lns import (
    LNS_HEURISTIC,
    VIOLATION_LNS_HEURISTIC,
    make_adaptive_lns_heuristic,
)
from src.lns_mip import (
    CHOOSERS,
    UNSCHEDULED,
    MipIndex,
    Plan,
    rebuild_mip,
    unscheduled_lessons,
)
from src.model import Instance, Solution, SolutionGroup
from src.parser import parse_archive, parse_solution_groups
from src.selectors import DiscountedUCBSelector
from src.xml_writer import (
    extract_instance_archive,
    render_archive_with_solution_groups,
)

ARCHIVE = ROOT / "data/xhstt2014/XHSTT-2014.xml"
LNS: dict[str, Callable[[], list[Heuristic]]] = {
    "none": lambda: [],
    "random": lambda: [LNS_HEURISTIC],
    "adaptive": lambda: [make_adaptive_lns_heuristic()],
    "violation": lambda: [VIOLATION_LNS_HEURISTIC],
}
SOLVER = "solver"
UNLIMITED = 10**12  # iterations of a start plan limited by time only
MIN_SIZE, MAX_SIZE = 20.0, 1500.0
IDLE_LIMIT = 6000  # stagnation buckets of the selector state, as in experiments.py


def run_solver(
    instance: Instance,
    start: Solution,
    rng: random.Random,
    lns: str,
    iterations: int,
    p0_soft: float = 0.30,
    max_seconds: float | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cool_by_time: bool = False,
) -> Solution:
    """The solver of experiments.py: ucb-discounted + sa-lex, no tuning.

    With `cool_by_time` the temperature follows `max_seconds`, not `iterations`.
    """
    if cool_by_time:
        assert max_seconds is not None
        acceptance = LexicographicSAAcceptance(time_budget=max_seconds, p0_soft=p0_soft)
    else:
        acceptance = LexicographicSAAcceptance(
            iteration_budget=iterations, p0_soft=p0_soft
        )
    best, _ = run_lahc(
        instance,
        start,
        rng,
        max_iterations=iterations,
        max_seconds=max_seconds,
        selector=DiscountedUCBSelector(),
        acceptance=acceptance,
        idle_limit=IDLE_LIMIT,
        perturbations=False,
        on_progress=on_progress,
        progress_every=iterations,
        progress_seconds=600.0,
        heuristics=[*MANUAL_HEURISTICS, *LNS[lns]()],
    )
    return best


def write_atomic(path: Path, text: str) -> None:
    """Never leaves a half-written file: other runs read these."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".tmp{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


class Search:
    """State of one run: the current plan, the best plan and the statistics."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.name = f"{args.instance}_{args.lns}_seed{args.seed:02d}"
        archive_xml = ARCHIVE.read_text(encoding="utf-8-sig")
        self.archive_xml = extract_instance_archive(archive_xml, args.instance)
        self.instance = parse_archive(self.archive_xml)[0]
        self.index = MipIndex(self.instance)
        self.budget = args.hours * 3600.0
        self.state_path = args.output / "state" / f"{self.name}.json"
        self.spent = 0.0  # seconds of earlier, interrupted runs
        self.calls = 0
        self.idle = 0  # calls since the best plan improved
        self.began = time.monotonic()
        # move -> [gain per second (moving average), fragment size]
        self.arms = {a: [0.0, float(args.size)] for a in args.moves}

        path = args.output / "logs" / f"{self.name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = path.open("a", encoding="utf-8")
        resumed = self.state_path.exists()
        if resumed:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.spent, self.calls = state["elapsed_s"], state["calls"]
            self.arms |= {a: v for a, v in state["arms"].items() if a in self.arms}
            self.plan = self._plan_from(state)
        self.rng = random.Random(f"{self.name}/{self.calls}")
        if not resumed:
            self.plan = self._first_plan()
        self.best = self.plan
        self.log(
            "resume" if resumed else "start",
            mip_s=0 if args.no_mip else args.mip_seconds,
            start_iterations=args.start_iterations,
            start_hours=args.start_hours,
        )
        self.save()

    @property
    def elapsed(self) -> float:
        return self.spent + time.monotonic() - self.began

    def _first_plan(self) -> Plan:
        args = self.args
        if args.plan is not None:
            groups = parse_solution_groups(args.plan.read_text(encoding="utf-8-sig"))
            solution = groups[0].solutions[0]
        else:
            by_time = args.start_hours is not None
            left = max(1.0, self.budget - self.elapsed)
            if by_time:
                limit = min(left, args.start_hours * 3600.0)
            else:
                limit = left if args.no_mip else self.budget / 3
            solution = run_solver(
                self.instance,
                build_greedy(self.instance, self.rng),
                self.rng,
                args.lns,
                UNLIMITED if by_time else args.start_iterations,
                max_seconds=limit,
                on_progress=self._log_solver,
                cool_by_time=by_time,
            )
        return Plan(self.index, solution, unscheduled_lessons(self.index, solution))

    def _log_solver(self, iteration: int, cost: int) -> None:
        """A start plan can take hours: a sign of life every 10 minutes."""
        entry = {
            "event": "solver",
            "elapsed_s": round(self.elapsed, 1),
            "iteration": iteration,
            "hard": cost // INFEASIBILITY_WEIGHT,
            "soft": cost % INFEASIBILITY_WEIGHT,
        }
        self.log_file.write(json.dumps(entry) + "\n")
        self.log_file.flush()

    def _plan_from(self, state: dict) -> Plan:  # type: ignore[type-arg]
        solution = parse_solution_groups(state["xml"])[0].solutions[0]
        return Plan(self.index, solution, frozenset(state["unscheduled"]))

    def log(self, event: str, **fields: object) -> None:
        entry = {
            "event": event,
            "elapsed_s": round(self.elapsed, 1),
            "budget_s": self.budget,
            "calls": self.calls,
            "missing": self.plan.cost // UNSCHEDULED,
            "soft": self.plan.cost % UNSCHEDULED,
            "best_missing": self.best.cost // UNSCHEDULED,
            "best_soft": self.best.cost % UNSCHEDULED,
            **fields,
        }
        self.log_file.write(json.dumps(entry) + "\n")
        self.log_file.flush()

    def save(self) -> None:
        """State for resuming and sharing; the XML once the plan is feasible."""
        group = SolutionGroup(id=self.name, solutions=[self.best.solution])
        bare = "<HighSchoolTimetableArchive></HighSchoolTimetableArchive>"
        state = {
            "cost": self.best.cost,
            "elapsed_s": self.elapsed,
            "calls": self.calls,
            "arms": self.arms,
            "unscheduled": sorted(self.best.unscheduled),
            "xml": render_archive_with_solution_groups(bare, [group]),
        }
        write_atomic(self.state_path, json.dumps(state))
        if self.best.unscheduled:
            return
        folder = self.args.output / "xml"
        path = folder / f"{self.name}_obj{self.best.cost}.xml"
        if not path.exists():
            full = render_archive_with_solution_groups(self.archive_xml, [group])
            write_atomic(path, full)
            for old in folder.glob(f"{self.name}_obj*.xml"):
                if old != path:
                    old.unlink()

    def choose_move(self) -> str:
        """In proportion to the gain per second, with a floor for every move."""
        moves = [m for m in self.arms if m != SOLVER or not self.plan.unscheduled]
        rates = [self.arms[m][0] for m in moves]
        floor = 0.25 * max(rates) + 1e-9
        return str(self.rng.choices(moves, [r + floor for r in rates])[0])

    def solver_move(self) -> tuple[Plan, dict[str, object]]:
        """A short cold run from the current plan; never returns a worse one."""
        solution = run_solver(
            self.instance,
            self.plan.solution,
            self.rng,
            self.args.lns,
            self.args.solver_iterations,
            p0_soft=0.001,
            max_seconds=self.args.solver_seconds,
        )
        out = unscheduled_lessons(self.index, solution)
        return Plan(self.index, solution, out), {}

    def mip_move(self, move: str, stay: float) -> tuple[Plan, dict[str, object]]:
        arm = self.arms[move]
        units = CHOOSERS[move](self.plan, self.rng, int(arm[1]))
        if not units:
            return self.plan, {}
        result = rebuild_mip(
            self.plan,
            units,
            min(self.args.mip_seconds, max(1.0, self.budget - self.elapsed)),
            self.args.mip_nodes,
            self.rng.randrange(2**31),
            stay / len(units),
        )
        if result.status == "optimal":
            arm[1] = min(MAX_SIZE, arm[1] * 1.1)
        elif result.gain <= 0:
            arm[1] = max(MIN_SIZE, arm[1] * 0.85)
        new = self.plan
        if result.solution is not None:
            new = Plan(self.index, result.solution, result.unscheduled)
        return new, {
            "status": result.status,
            "lessons": sum(len(self.plan.units[u]) for u in units),
            "columns": result.columns,
            "nodes": result.nodes,
        }

    def accept(self, new: Plan, limit: float) -> bool:
        """Take the plan if its cost is at most `limit`; a complete plan is
        checked by the evaluator, which also sees the rooms."""
        if new is self.plan or new.cost > limit:
            return False
        if not new.unscheduled:
            cost = evaluate_cost_components(self.instance, new.solution)
            if cost != (0, new.cost):
                self.log("rejected", evaluator=cost, model=new.cost)
                return False
        self.plan = new
        return True

    def step(self) -> None:
        self.calls += 1
        patience = self.args.patience
        # allowed worsening, only while stagnating
        stay = 0.0
        if self.idle >= patience and not self.plan.unscheduled:
            share = self.args.worsening * 10 ** self.rng.random()  # up to 10 times
            stay = max(2.0, share * self.best.cost)
        move, before = self.choose_move(), self.plan.cost
        began = time.monotonic()
        if move == SOLVER:
            new, info = self.solver_move()
        else:
            new, info = self.mip_move(move, stay)
        accepted = self.accept(new, before + stay)
        seconds = time.monotonic() - began
        gain = before - self.plan.cost
        arm = self.arms[move]
        arm[0] += 0.05 * (min(max(gain, 0), UNSCHEDULED / 10) / seconds - arm[0])
        self.idle += 1
        improved = self.plan.cost < self.best.cost
        if improved:
            self.best, self.idle = self.plan, 0
        self.log(
            "move",
            move=move,
            seconds=round(seconds, 2),
            gain=gain,
            accepted=accepted,
            stay=round(stay, 1),
            **info,
        )
        if improved or self.calls % 50 == 0:
            self.save()
        if self.idle >= 4 * patience:
            self.restart()

    def restart(self) -> None:
        """Back to the best plan, later also to another run's good plan."""
        self.idle = 0
        self.plan = self.best
        if self.elapsed < self.args.share_after * self.budget:
            self.log("restart")
            return
        found = []
        for path in self.state_path.parent.glob(f"{self.args.instance}_*.json"):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # being replaced by its run
            found.append((state["cost"], path.stem, state))
        found.sort(key=lambda entry: entry[:2])
        cost, name, state = self.rng.choice(found[:5])
        # only the current plan: this run's own best keeps its own origin
        self.plan = self._plan_from(state)
        self.log("restart", source=name, source_cost=cost)

    def multistart(self) -> None:
        """--no-mip: the whole solver run again from a new greedy plan."""
        self.calls += 1
        began = time.monotonic()
        self.plan = self._first_plan()
        improved = self.plan.cost < self.best.cost
        if improved:
            self.best = self.plan
        seconds = round(time.monotonic() - began, 1)
        self.log("move", move="multistart", seconds=seconds, accepted=improved)
        self.save()

    def run(self) -> None:
        step = self.multistart if self.args.no_mip else self.step
        while self.elapsed < self.budget:
            step()
        self.save()
        self.log("end")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("instance")
    parser.add_argument("output", type=Path, help="katalog wyników")
    parser.add_argument("--plan", type=Path, help="XML z planem startowym")
    parser.add_argument("--lns", choices=sorted(LNS), default="random")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--hours", type=float, default=1.0)
    parser.add_argument("--start-iterations", type=int, default=300_000)
    parser.add_argument(
        "--start-hours", type=float, help="jeden długi start, chłodzony według czasu"
    )
    parser.add_argument("--solver-iterations", type=int, default=20_000)
    parser.add_argument("--solver-seconds", type=float, default=120.0)
    parser.add_argument("--mip-seconds", type=float, default=30.0)
    parser.add_argument("--mip-nodes", type=int, default=2_000)
    parser.add_argument("--size", type=int, default=100, help="lekcje na start")
    parser.add_argument("--patience", type=int, default=30)
    parser.add_argument("--worsening", type=float, default=0.01)
    parser.add_argument("--share-after", type=float, default=0.5)
    parser.add_argument("--no-mip", action="store_true", help="grupa kontrolna")
    parser.add_argument("--moves", nargs="+", default=[*sorted(CHOOSERS), SOLVER])
    search = Search(parser.parse_args())
    search.run()
    print(f"{search.name}: brakuje {search.best.cost // UNSCHEDULED}", end=", ")
    print(f"koszt miękki {search.best.cost % UNSCHEDULED}")


if __name__ == "__main__":
    main()
