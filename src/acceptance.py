"""Acceptance criteria for local search: LAHC and Simulated Annealing.

Each criterion exposes three methods called by the solver loop:
  accepts(current_cost, candidate_cost, rng, step) -> bool
  after_step(current_cost, step)
  reset(current_cost)

`step` is the solver loop's iteration index, passed in rather than counted
by the criterion because the loop also advances on failed moves and restarts.
"""

import math
import random
import time
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from src.cost import evaluate_cost
from src.evaluator_ref import INFEASIBILITY_WEIGHT
from src.moves import time_reassign_move, time_swap_move

if TYPE_CHECKING:
    from src.incremental import IncrementalEvaluator
    from src.model import Instance, Solution


@runtime_checkable
class AcceptanceCriterion(Protocol):
    """Protocol for pluggable acceptance criteria."""

    @property
    def name(self) -> str: ...

    def accepts(
        self, current_cost: int, candidate_cost: int, rng: random.Random, step: int
    ) -> bool: ...

    def after_step(self, current_cost: int, step: int) -> None: ...

    def reset(self, current_cost: int) -> None: ...


class LAHCAcceptance:
    """Late Acceptance Hill Climbing (Burke & Bykov 2012).

    A candidate is accepted when it is no worse than the current solution OR
    no worse than the solution accepted L steps ago.
    """

    def __init__(self, history_length: int = 30) -> None:
        self._L = history_length
        self._history: list[int] = [0] * history_length

    @property
    def name(self) -> str:
        return f"lahc(L={self._L})"

    def accepts(
        self, current_cost: int, candidate_cost: int, rng: random.Random, step: int
    ) -> bool:
        v = step % self._L
        return candidate_cost <= current_cost or candidate_cost <= self._history[v]

    def after_step(self, current_cost: int, step: int) -> None:
        v = step % self._L
        self._history[v] = current_cost

    def reset(self, current_cost: int) -> None:
        self._history = [current_cost] * self._L


class SimulatedAnnealingAcceptance:
    """Simulated Annealing with geometric cooling.

    Improvements are always accepted.  Worsenings are accepted with probability
    exp(-delta / T), where delta = candidate_cost - current_cost and T decreases
    geometrically: T <- max(t_end, T * cooling_rate) after every step.
    """

    def __init__(
        self,
        t_start: float = 10_000.0,
        t_end: float = 1.0,
        cooling_rate: float = 0.9999,
    ) -> None:
        if not (0.0 < cooling_rate < 1.0):
            raise ValueError(f"cooling_rate must be in (0, 1), got {cooling_rate}")
        if t_start <= 0 or t_end <= 0:
            raise ValueError("t_start and t_end must be positive")
        self._t_start = t_start
        self._t_end = t_end
        self._cooling_rate = cooling_rate
        self._T: float = t_start

    @property
    def name(self) -> str:
        return (
            f"sa(T0={self._t_start:.0f},"
            f"Tend={self._t_end:.1f},alpha={self._cooling_rate})"
        )

    @property
    def temperature(self) -> float:
        return self._T

    def accepts(
        self, current_cost: int, candidate_cost: int, rng: random.Random, step: int
    ) -> bool:
        if candidate_cost <= current_cost:
            return True
        delta = candidate_cost - current_cost
        return rng.random() < math.exp(-delta / self._T)

    def after_step(self, current_cost: int, step: int) -> None:
        self._T = max(self._t_end, self._T * self._cooling_rate)

    def reset(self, current_cost: int) -> None:
        self._T = self._t_start


class AutoSAAcceptance:
    """Simulated Annealing with time-proportional cooling and auto-calibrated T₀.

    The default t0_factor (0.01, raised from 0.001) came out best in a sweep
    over 1e-2..1e-5 on GR-H1-97, GR-PA-08, ZA-WD-09 and BR-SA-00: colder
    starts left more hard violations, monotonically.

    T₀ is set to `initial_cost * t0_factor` on the first `reset()` call, so
    it scales automatically with the problem's cost magnitude — no per-instance
    tuning required.

    Temperature follows an exponential decay keyed to wall-clock time rather
    than iteration count:

        T(t) = T₀ * (t_end / T₀) ** (elapsed / time_budget)

    This makes the cooling schedule invariant to instance speed: a fast instance
    (many iterations in 120 s) and a slow one (few iterations) both see T₀ at
    the start and t_end at the end of the budget.

    With `iteration_budget` set, the same decay is keyed to the step number
    instead of the clock -- T(step) = T₀ * (t_end / T₀) ** (steps since the
    last reset / iteration_budget) -- so a run is reproducible from its
    seed. That is the mode for iteration-bounded runs (run_solver.py
    without --time-limit); `time_budget` is then ignored.

    After perturbation restarts the criterion re-heats to T₀ and resets its
    internal clock (or step counter), matching LAHCAcceptance.reset().

    `reheat` decides how long the schedule after such a restart lasts:
    "full" (the default, and the only behaviour before 18.10.2026) cools
    over the whole budget again; "remaining" cools over what is left of the
    budget since the first reset(), so the run still ends at t_end. With
    "full" and perturbations every few thousand steps, a long run never
    cools down: on the large instances the temperature stayed in the
    millions for the whole hour and the search stopped improving.
    """

    REHEAT_MODES = ("full", "remaining")

    def __init__(
        self,
        t0_factor: float = 0.01,
        t_end: float = 1.0,
        time_budget: float = 120.0,
        iteration_budget: int | None = None,
        reheat: str = "full",
    ) -> None:
        if t0_factor <= 0:
            raise ValueError(f"t0_factor must be positive, got {t0_factor}")
        if t_end <= 0:
            raise ValueError(f"t_end must be positive, got {t_end}")
        if time_budget <= 0:
            raise ValueError(f"time_budget must be positive, got {time_budget}")
        if iteration_budget is not None and iteration_budget <= 0:
            raise ValueError(
                f"iteration_budget must be positive, got {iteration_budget}"
            )
        if reheat not in self.REHEAT_MODES:
            raise ValueError(
                f"reheat must be one of {self.REHEAT_MODES}, got {reheat!r}"
            )
        self._reheat = reheat
        # length of the current cooling schedule: the whole budget, or (after
        # a "remaining" re-heat) what was left of it
        self._schedule_time = time_budget
        self._schedule_steps = iteration_budget
        # clock time / step of the first reset(), where the budget starts
        self._run_start: float | None = None
        self._run_start_step = 0
        self._t0_factor = t0_factor
        self._t_end = t_end
        self._time_budget = time_budget
        self._t0: float = max(t_end, 1.0)
        self._start: float = time.monotonic()
        self._iteration_budget = iteration_budget
        self._last_step = -1  # last step seen by after_step()
        self._start_step = 0  # step at which the last reset() happened

    @property
    def name(self) -> str:
        budget = (
            f"{self._iteration_budget}it"
            if self._iteration_budget is not None
            else f"{self._time_budget:.0f}s"
        )
        reheat = "" if self._reheat == "full" else f",reheat={self._reheat}"
        return (
            f"sa_auto(t0_factor={self._t0_factor},t_end={self._t_end},"
            f"budget={budget}{reheat})"
        )

    def temperature_for(self, step: int) -> float:
        """Current temperature in either mode -- the step is used only in
        iteration-budget mode."""
        if self._iteration_budget is not None:
            return self.temperature_at(step)
        return self.temperature

    def temperature_at(self, step: int) -> float:
        """Temperature for `step` in iteration-budget mode."""
        assert self._schedule_steps is not None
        ratio = min(1.0, (step - self._start_step) / self._schedule_steps)
        return float(self._t0 * (self._t_end / self._t0) ** ratio)

    @property
    def temperature(self) -> float:
        elapsed = time.monotonic() - self._start
        ratio = min(1.0, elapsed / self._schedule_time)
        return float(self._t0 * (self._t_end / self._t0) ** ratio)

    def accepts(
        self, current_cost: int, candidate_cost: int, rng: random.Random, step: int
    ) -> bool:
        if candidate_cost <= current_cost:
            return True
        T = (
            self.temperature_at(step)
            if self._iteration_budget is not None
            else self.temperature
        )
        if T <= 0.0:
            return False
        delta = candidate_cost - current_cost
        return rng.random() < math.exp(-delta / T)

    def after_step(self, current_cost: int, step: int) -> None:
        # temperature comes from the clock or the step number; only the
        # step is remembered, so reset() knows where a new schedule starts
        self._last_step = step

    def pause(self, seconds: float) -> None:
        """Leave `seconds` of wall-clock time out of the cooling schedule.

        The solver calls it after the LLM generator ran: the temperature
        should follow the search time, not the time spent waiting for the
        LLM and validating its code, so a run with the LLM cools exactly
        like one without it."""
        self._start += seconds
        if self._run_start is not None:
            self._run_start += seconds

    def reset(self, current_cost: int) -> None:
        self._t0 = max(self._t_end, current_cost * self._t0_factor)
        self._start = time.monotonic()
        self._start_step = self._last_step + 1
        if self._run_start is None:
            self._run_start = self._start
            self._run_start_step = self._start_step
        if self._reheat == "remaining":
            # what is left of the budget; never zero, so the next schedule
            # still starts at T₀ (and, past the budget, sits at t_end)
            self._schedule_time = max(
                1e-9, self._time_budget - (self._start - self._run_start)
            )
            if self._iteration_budget is not None:
                self._schedule_steps = max(
                    1,
                    self._iteration_budget - (self._start_step - self._run_start_step),
                )


def _median_sorted(values: list[int]) -> float:
    n = len(values)
    mid = n // 2
    if n % 2 == 1:
        return float(values[mid])
    return 0.5 * (values[mid - 1] + values[mid])


class LexicographicSAAcceptance:
    """Two-mode Simulated Annealing aligned with XHSTT lexicographic (H, S) cost.

    Avoids the scale coupling of flattening cost with INFEASIBILITY_WEIGHT:
    - Infeasible mode (H_curr > 0):
      * H_cand < H_curr is always accepted.
      * H_cand > H_curr is accepted with probability exp(-(H_cand - H_curr) / T_hard),
        where T_hard cools from T0_hard to t_end_hard.
      * H_cand == H_curr is decided on soft delta (S_cand - S_curr) using T0_soft
        (kept uncooled while H_curr > 0 so soft penalties do not block sideways
        hard-plateau traversal).
    - Feasible mode (H_curr == 0):
      * Hard feasibility barrier: any candidate with H_cand > 0 is rejected.
      * H_cand == 0 is decided on soft delta with T_soft cooling from T0_soft
        to eff_t_end_soft over the remaining budget starting from the first
        entry into H == 0.

    T0_hard and T0_soft are calibrated deterministically from `rng` using the
    median positive delta of sampled neighbour moves: T0 = -median(d+) / ln(p0),
    making the schedule invariant to instance size and constraint weights.
    """

    REHEAT_MODES = ("full", "remaining")

    def __init__(
        self,
        p0_hard: float = 0.25,
        p0_soft: float = 0.30,
        t_end_hard: float = 0.05,
        t_end_soft: float = 0.05,
        time_budget: float = 120.0,
        iteration_budget: int | None = None,
        reheat: str = "remaining",
        calibration_samples: int = 64,
    ) -> None:
        if not (0.0 < p0_hard < 1.0):
            raise ValueError(f"p0_hard must be in (0, 1), got {p0_hard}")
        if not (0.0 < p0_soft < 1.0):
            raise ValueError(f"p0_soft must be in (0, 1), got {p0_soft}")
        if t_end_hard <= 0 or t_end_soft <= 0:
            raise ValueError("t_end_hard and t_end_soft must be positive")
        if time_budget <= 0:
            raise ValueError(f"time_budget must be positive, got {time_budget}")
        if iteration_budget is not None and iteration_budget <= 0:
            raise ValueError(
                f"iteration_budget must be positive, got {iteration_budget}"
            )
        if reheat not in self.REHEAT_MODES:
            raise ValueError(
                f"reheat must be one of {self.REHEAT_MODES}, got {reheat!r}"
            )
        if calibration_samples < 0:
            raise ValueError("calibration_samples must be non-negative")

        self._p0_hard = p0_hard
        self._p0_soft = p0_soft
        self._t_end_hard = t_end_hard
        self._t_end_soft = t_end_soft
        self._eff_t_end_soft = t_end_soft
        self._time_budget = time_budget
        self._iteration_budget = iteration_budget
        self._reheat = reheat
        self._calibration_samples = calibration_samples

        self._t0_hard: float = max(t_end_hard, -2.0 / math.log(p0_hard))
        self._t0_soft: float = max(t_end_soft, -5.0 / math.log(p0_soft))
        self._in_feasible_mode: bool = False
        self._soft_calibrated_on_feasible: bool = False

        self._schedule_time = time_budget
        self._schedule_steps = iteration_budget
        self._run_start: float | None = None
        self._run_start_step = 0
        self._start: float = time.monotonic()
        self._start_step = 0
        self._last_step = -1

    @property
    def name(self) -> str:
        budget = (
            f"{self._iteration_budget}it"
            if self._iteration_budget is not None
            else f"{self._time_budget:.0f}s"
        )
        reheat = "" if self._reheat == "full" else f",reheat={self._reheat}"
        return (
            f"sa_lex(p0_h={self._p0_hard},p0_s={self._p0_soft},"
            f"budget={budget}{reheat})"
        )

    @property
    def in_feasible_mode(self) -> bool:
        return self._in_feasible_mode

    @property
    def soft_calibrated_on_feasible(self) -> bool:
        return self._soft_calibrated_on_feasible

    def _progress_ratio(self, step: int) -> float:
        if self._iteration_budget is not None:
            assert self._schedule_steps is not None
            return min(1.0, max(0.0, (step - self._start_step) / self._schedule_steps))
        elapsed = time.monotonic() - self._start
        return min(1.0, max(0.0, elapsed / self._schedule_time))

    def hard_temperature_for(self, step: int) -> float:
        ratio = self._progress_ratio(step)
        return float(self._t0_hard * (self._t_end_hard / self._t0_hard) ** ratio)

    def soft_temperature_for(self, step: int) -> float:
        if not self._in_feasible_mode:
            return self._t0_soft
        ratio = self._progress_ratio(step)
        return float(self._t0_soft * (self._eff_t_end_soft / self._t0_soft) ** ratio)

    def temperature_for(self, step: int) -> float:
        if self._in_feasible_mode:
            return self.soft_temperature_for(step)
        return self.hard_temperature_for(step)

    @property
    def temperature(self) -> float:
        return self.temperature_for(max(0, self._last_step))

    def calibrate(
        self,
        instance: "Instance",
        solution: "Solution",
        rng: random.Random,
        evaluator: "IncrementalEvaluator | None" = None,
        *,
        soft_only: bool = False,
    ) -> None:
        """Estimate T0_hard and T0_soft from median worsening neighbour deltas."""
        if self._calibration_samples <= 0:
            return
        base = (
            evaluator.cost
            if evaluator is not None
            else evaluate_cost(instance, solution)
        )
        dh_pos: list[int] = []
        ds_pos: list[int] = []
        for _ in range(self._calibration_samples):
            move_fn = time_reassign_move if rng.random() < 0.7 else time_swap_move
            try:
                cand = move_fn(instance, solution, rng)
            except ValueError:
                continue
            c = (
                evaluator.probe(cand)
                if evaluator is not None
                else evaluate_cost(instance, cand)
            )
            if c.infeasibility > base.infeasibility:
                dh_pos.append(c.infeasibility - base.infeasibility)
            if c.objective > base.objective:
                ds_pos.append(c.objective - base.objective)

        if not soft_only and dh_pos:
            dh_pos.sort()
            self._t0_hard = max(
                self._t_end_hard, -_median_sorted(dh_pos) / math.log(self._p0_hard)
            )
        if ds_pos:
            ds_pos.sort()
            # Floor at 5 % of the smallest positive ΔS: prevents over-aggressive
            # cooling on landscapes where even the minimum worsening is large.
            self._eff_t_end_soft = max(self._t_end_soft, 0.05 * ds_pos[0])
            self._t0_soft = max(
                self._eff_t_end_soft,
                -_median_sorted(ds_pos) / math.log(self._p0_soft),
            )
        if base.infeasibility == 0:
            self._soft_calibrated_on_feasible = True

    def _reanchor_window(self, start_step: int) -> None:
        self._start = time.monotonic()
        self._start_step = start_step
        if self._run_start is None:
            self._run_start = self._start
            self._run_start_step = start_step
        if self._reheat == "remaining":
            self._schedule_time = max(
                1e-9, self._time_budget - (self._start - self._run_start)
            )
            if self._iteration_budget is not None:
                self._schedule_steps = max(
                    1,
                    self._iteration_budget - (self._start_step - self._run_start_step),
                )
        else:
            self._schedule_time = self._time_budget
            self._schedule_steps = self._iteration_budget

    def on_first_feasible(
        self,
        instance: "Instance",
        solution: "Solution",
        rng: random.Random,
        step: int,
        evaluator: "IncrementalEvaluator | None" = None,
    ) -> None:
        """Re-calibrate T0_soft on the newly feasible plan and anchor soft cooling."""
        self.calibrate(instance, solution, rng, evaluator, soft_only=True)
        self._soft_calibrated_on_feasible = True
        self._in_feasible_mode = True
        self._reanchor_window(step + 1)

    def accepts(
        self, current_cost: int, candidate_cost: int, rng: random.Random, step: int
    ) -> bool:
        h_curr, s_curr = divmod(current_cost, INFEASIBILITY_WEIGHT)
        h_cand, s_cand = divmod(candidate_cost, INFEASIBILITY_WEIGHT)

        if h_curr == 0:
            if h_cand > 0:
                return False
            delta_s = s_cand - s_curr
            if delta_s <= 0:
                return True
            t_soft = self.soft_temperature_for(step)
            return t_soft > 0.0 and rng.random() < math.exp(-delta_s / t_soft)

        delta_h = h_cand - h_curr
        if delta_h < 0:
            return True
        if delta_h > 0:
            t_hard = self.hard_temperature_for(step)
            return t_hard > 0.0 and rng.random() < math.exp(-delta_h / t_hard)

        delta_s = s_cand - s_curr
        if delta_s <= 0:
            return True
        t_soft = self.soft_temperature_for(step)
        return t_soft > 0.0 and rng.random() < math.exp(-delta_s / t_soft)

    def after_step(self, current_cost: int, step: int) -> None:
        self._last_step = step
        if not self._in_feasible_mode and current_cost // INFEASIBILITY_WEIGHT == 0:
            self._in_feasible_mode = True
            # First feasible entry: on_first_feasible() will re-anchor a second
            # time after calibration finishes.  For iteration-budget mode both
            # anchors are equivalent; for time-budget mode the second (post-
            # calibration) anchor is the precise one.  Re-entry after a
            # perturbation (soft_calibrated_on_feasible already True) is
            # handled here because on_first_feasible() is never called again.
            self._reanchor_window(step + 1)

    def pause(self, seconds: float) -> None:
        self._start += seconds
        if self._run_start is not None:
            self._run_start += seconds

    def reset(self, current_cost: int) -> None:
        self._in_feasible_mode = current_cost // INFEASIBILITY_WEIGHT == 0
        self._reanchor_window(self._last_step + 1)
