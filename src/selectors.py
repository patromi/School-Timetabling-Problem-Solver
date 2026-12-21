import math
import random
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.heuristics import Heuristic
from src.trace_collector import TraceFeatures

# Discrete solver state for the contextual UCB selector.
# (hard_violations_bucket, stagnation_bucket)
#   hard_violations_bucket: 1 = feasible (no hard violations), 0 = infeasible
#   stagnation_bucket:      0 = low, 1 = medium, 2 = high
# Produces 2 x 3 = 6 distinct states.
SolverState = tuple[int, int]

_ALL_STATES_6: tuple[SolverState, ...] = tuple(
    (h, s) for h in range(2) for s in range(3)
)
_ALL_STATES_2: tuple[SolverState, ...] = ((0, 0), (1, 0))

_POOL_LIMIT = 20
_MIN_PULLS_BEFORE_REMOVAL = 100
_OPTIMISTIC_Q = 0.5
_MIN_DISC_N = 0.05
_PRIOR_WEIGHT = 5.0


class HeuristicSelector(Protocol):
    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        """Select a heuristic to apply in the current iteration."""
        ...

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        """Inform the selector about the outcome of the chosen heuristic."""
        ...


class RandomSelector:
    """Classic random selection. Ignores the reward signal."""

    def snapshot(self) -> dict[str, Any]:
        """What the selector has learned, for the run log (nothing)."""
        return {"type": "random", "params": {}}

    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        return rng.choice(heuristics)

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        pass


class EpsilonGreedySelector:
    """Selects the best heuristic with probability 1-epsilon, else randomly.
    Uses Exponential Moving Average (EMA) to react to non-stationarity."""

    def __init__(
        self,
        epsilon: float = 0.1,
        alpha: float = 0.05,
        initial_q_map: dict[str, float] | None = None,
    ) -> None:
        self.epsilon = epsilon
        self.alpha = alpha
        self.initial_q_map = dict(initial_q_map) if initial_q_map is not None else {}
        self._q_values: dict[str, float] = {}

    def add_heuristic(
        self, heuristic: Heuristic, initial_q: float | None = None
    ) -> None:
        """Register a heuristic that enters the pool mid-run (LLM, Etap 7)
        with the same optimistic Q as UCBSelector, so a new heuristic is
        tried before the greedy choice settles back on the old best; without
        it the heuristic would start at Q = 0 and, at a small epsilon, be
        picked almost never."""
        if heuristic.id in self._q_values:
            return
        self._q_values[heuristic.id] = (
            initial_q
            if initial_q is not None
            else self.initial_q_map.get(heuristic.id, _OPTIMISTIC_Q)
        )

    def snapshot(self) -> dict[str, Any]:
        """Parameters and the current Q of every heuristic, for the run log."""
        return {
            "type": "epsilon-greedy",
            "params": {"epsilon": self.epsilon, "alpha": self.alpha},
            "q": {h: round(q, 6) for h, q in sorted(self._q_values.items())},
        }

    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        if not heuristics:
            raise ValueError("Heuristic pool cannot be empty.")

        q_vals = self._q_values
        for h in heuristics:
            if h.id not in q_vals:
                q_vals[h.id] = self.initial_q_map.get(h.id, 0.0)

        if rng.random() < self.epsilon:
            return rng.choice(heuristics)

        best_heuristics: list[Heuristic] = []
        max_q = -math.inf
        for h in heuristics:
            q = q_vals[h.id]
            if not best_heuristics or q > max_q:
                max_q = q
                best_heuristics = [h]
            elif q == max_q:
                best_heuristics.append(h)
        return rng.choice(best_heuristics)

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        old_q = self._q_values.get(heuristic.id, 0.0)
        self._q_values[heuristic.id] = (1.0 - self.alpha) * old_q + self.alpha * reward


class UCBSelector:
    """Contextual UCB selector with per-state statistics.

    Maintains a (SolverState, heuristic_id) → (Q, n) table, where Q is an
    Exponential Moving Average of observed rewards and n is a raw pull count.
    The exploration bonus uses the standard UCB1 formula: Q + c*sqrt(ln N / n),
    where N is the total number of pulls in the current state.

    When `collapse_stagnation=True` the 6-state context (2 x 3) is reduced to
    2 states (feasible / infeasible), cutting the number of (state, heuristic)
    cells from 54 to 18 and speeding up convergence on instances with a small
    iteration budget.

    Heuristics of the starting pool get Q = `initial_q`; one added mid-run
    (`add_heuristic`) gets the best Q of the tried heuristics in each state,
    and forced exploration (n == 0) tries it before any established
    heuristic is selected again. When the pool exceeds `pool_limit`,
    `try_remove_weakest` identifies the lowest-average-Q non-protected
    heuristic that has been pulled at least `min_pulls_before_removal` times.

    The default `c` was calibrated for the binary reward (0, 1, 1 + bonus) on
    BR-SA-00 and ZA-WD-09 (c in 0.02..1.0, 5 seeds, 60 s): 0.02 was best or
    near-best on both, though differences between c values were within
    seed-to-seed noise.

    The default `alpha` was lowered from 0.08 to 0.02: with 0.08 a
    heuristic's rare successes faded within a dozen calls, every Q fell
    to ~0 once improvements became rare, and the exploration bonus alone
    decided -- UCB drifted to near-uniform choice late in long runs
    (AU-BG-98, 600 s; ZA-WD-09, 120 s).
    """

    def __init__(
        self,
        c: float = 0.02,
        alpha: float = 0.02,
        pool_limit: int = _POOL_LIMIT,
        min_pulls_before_removal: int = _MIN_PULLS_BEFORE_REMOVAL,
        initial_q: float = _OPTIMISTIC_Q,
        collapse_stagnation: bool = False,
        initial_q_map: dict[str, float] | None = None,
    ) -> None:
        self.c = c
        self.alpha = alpha
        self.pool_limit = pool_limit
        self.min_pulls_before_removal = min_pulls_before_removal
        self.initial_q = initial_q
        self.collapse_stagnation = collapse_stagnation
        self.initial_q_map = dict(initial_q_map) if initial_q_map is not None else {}
        # 2 states when collapse_stagnation=True, 6 otherwise
        self._all_states: tuple[SolverState, ...] = (
            _ALL_STATES_2 if collapse_stagnation else _ALL_STATES_6
        )
        # (state, h_id) -> (Q, n)
        self._stats: dict[tuple[SolverState, str], tuple[float, float]] = {}
        # state -> total pulls in that state (sum of n across all heuristics)
        self._total_n: dict[SolverState, float] = {}
        # Membership guard so select()/update() skip _init_heuristic() once added.
        self._known_h_ids: set[str] = set()

    def snapshot(self) -> dict[str, Any]:
        """Parameters and the full statistics table, for the run log: for
        every visited state ("hard,stagnation") its pull count N and, per
        heuristic, its Q and n."""
        states: dict[str, dict[str, Any]] = {}
        for state in self._all_states:
            total = self._total_n.get(state, 0.0)
            if total == 0:
                continue
            states[f"{state[0]},{state[1]}"] = {
                "N": int(total),
                "heuristics": {
                    h_id: {"Q": round(q, 6), "n": int(n)}
                    for (s, h_id), (q, n) in sorted(self._stats.items())
                    if s == state
                },
            }
        return {
            "type": "ucb",
            "params": {
                "c": self.c,
                "alpha": self.alpha,
                "initial_q": self.initial_q,
                "collapse_stagnation": self.collapse_stagnation,
                "pool_limit": self.pool_limit,
                "min_pulls_before_removal": self.min_pulls_before_removal,
            },
            "states": states,
        }

    def _resolve_state(self, state: SolverState) -> SolverState:
        """Map incoming state to internal state (strips stagnation if collapsed)."""
        if self.collapse_stagnation:
            return (state[0], 0)
        return state

    def _init_heuristic(self, h_id: str) -> None:
        """Lazily create state slots for a heuristic with optimistic Q."""
        init_q = self.initial_q_map.get(h_id, self.initial_q)
        stats = self._stats
        for s in self._all_states:
            key = (s, h_id)
            if key not in stats:
                stats[key] = (init_q, 0.0)
        self._known_h_ids.add(h_id)

    def add_heuristic(
        self, heuristic: Heuristic, initial_q: float | None = None
    ) -> None:
        """Register a heuristic that enters the pool mid-run (LLM, Etap 7).

        Without an explicit `initial_q` (or an `initial_q_map` entry) the new
        heuristic starts, in every state, at the best Q any heuristic already
        tried in that state has there -- a tie with the current best, so it
        is still optimistic, and forced exploration (n == 0) tries it first.
        A fixed `self.initial_q` (0.5) is used only in a state no heuristic
        has been tried in yet. With a fixed 0.5 and the tuned alpha (0.00157)
        a useless heuristic needed ~1500 failures before its Q fell to the
        level of the others: two DeepSeek-R1 heuristics took 54% of the
        remaining budget (BR-SA-00, 06.12.2026)."""
        fixed = (
            initial_q if initial_q is not None else self.initial_q_map.get(heuristic.id)
        )
        stats = self._stats
        for s in self._all_states:
            key = (s, heuristic.id)
            if key not in stats:
                q = fixed if fixed is not None else self._best_tried_q(s)
                stats[key] = (q, 0.0)
        self._known_h_ids.add(heuristic.id)

    def _best_tried_q(self, state: SolverState) -> float:
        """Highest Q among heuristics pulled in `state`; initial_q if none."""
        tried = [q for (s, _), (q, n) in self._stats.items() if s == state and n > 0]
        return max(tried) if tried else self.initial_q

    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        if not heuristics:
            raise ValueError("Heuristic pool cannot be empty.")

        s: SolverState = (
            (state[0], 0)
            if self.collapse_stagnation and state is not None
            else (state if state is not None else (0, 0))
        )

        known = self._known_h_ids
        for h in heuristics:
            if h.id not in known:
                self._init_heuristic(h.id)

        stats = self._stats
        total_n = self._total_n.get(s, 0.0)
        ln_n = math.log(total_n) if total_n > 1.0 else 0.0
        c = self.c
        sqrt = math.sqrt

        unpulled: list[Heuristic] = []
        best: list[Heuristic] = []
        max_score = -math.inf

        for h in heuristics:
            q, n = stats[(s, h.id)]
            if n == 0.0:
                unpulled.append(h)
            elif not unpulled:
                score = q + c * sqrt(ln_n / n)
                if not best or score > max_score:
                    max_score = score
                    best = [h]
                elif score == max_score:
                    best.append(h)

        if unpulled:
            return rng.choice(unpulled)
        return rng.choice(best)

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        s: SolverState = (
            (state[0], 0)
            if self.collapse_stagnation and state is not None
            else (state if state is not None else (0, 0))
        )
        h_id = heuristic.id
        if h_id not in self._known_h_ids:
            self._init_heuristic(h_id)
        key = (s, h_id)
        old_q, old_n = self._stats[key]
        self._stats[key] = (
            (1.0 - self.alpha) * old_q + self.alpha * reward,
            old_n + 1.0,
        )
        self._total_n[s] = self._total_n.get(s, 0.0) + 1.0

    def total_pulls(self, heuristic: Heuristic) -> float:
        """Total pull count for a heuristic summed across all states."""
        return sum(
            self._stats.get((s, heuristic.id), (0.0, 0.0))[1] for s in self._all_states
        )

    def mean_q(self, heuristic: Heuristic) -> float:
        """Average Q-value across all active states for a heuristic."""
        qs = [
            self._stats[(s, heuristic.id)][0]
            for s in self._all_states
            if (s, heuristic.id) in self._stats
        ]
        return sum(qs) / len(qs) if qs else 0.0

    def try_remove_weakest(self, heuristics: list[Heuristic]) -> Heuristic | None:
        """Remove the weakest heuristic from the pool if it exceeds the size limit.

        Conditions for a heuristic to be eligible for removal:
        - pool is larger than `pool_limit`
        - heuristic is not `protected`
        - heuristic has been pulled at least `min_pulls_before_removal` times

        Returns the heuristic to remove (caller must update their pool), or
        None if no removal is warranted."""
        if len(heuristics) <= self.pool_limit:
            return None

        removable = [
            h
            for h in heuristics
            if not h.protected and self.total_pulls(h) > self.min_pulls_before_removal
        ]
        if not removable:
            return None

        return min(removable, key=self.mean_q)


class DiscountedUCBSelector(UCBSelector):
    """Non-stationary Discounted UCB selector (Garivier & Moulines 2011).

    Applies exponential discounting factor `gamma` in (0, 1) to BOTH cumulative
    rewards R_gamma and pull counts n_gamma across all arms in the visited
    state on every step:

        UCB(h) = R_gamma(h) / n_gamma(h)
               + c * sqrt(ln(1 + sum_j n_gamma(j)) / n_gamma(h))

    Unlike stationary n in classic UCB1, an unpulled heuristic's effective
    sample size n_gamma decays over time, automatically restoring its
    exploration bonus when the search transitions from early clash removal to
    deep plateau traversal or late soft polishing. Raw pull counts are still
    tracked in `_stats` so `min_pulls_before_removal` reflects actual calls.
    """

    def __init__(
        self,
        c: float = 0.025,
        gamma: float = 0.997,
        pool_limit: int = _POOL_LIMIT,
        min_pulls_before_removal: int = _MIN_PULLS_BEFORE_REMOVAL,
        initial_q: float = _OPTIMISTIC_Q,
        collapse_stagnation: bool = False,
        initial_q_map: dict[str, float] | None = None,
    ) -> None:
        if not (0.0 < gamma < 1.0):
            raise ValueError(f"gamma must be in (0, 1), got {gamma}")
        super().__init__(
            c=c,
            alpha=round(1.0 - gamma, 8),
            pool_limit=pool_limit,
            min_pulls_before_removal=min_pulls_before_removal,
            initial_q=initial_q,
            collapse_stagnation=collapse_stagnation,
            initial_q_map=initial_q_map,
        )
        self.gamma = gamma
        self._disc_r: dict[tuple[SolverState, str], float] = {}
        self._disc_n: dict[tuple[SolverState, str], float] = {}

    def _seed_discounted_slot(
        self, key: tuple[SolverState, str], h_id: str, explicit_q: float | None = None
    ) -> None:
        if key in self._disc_n:
            return
        q0 = (
            explicit_q
            if explicit_q is not None
            else self.initial_q_map.get(h_id, self.initial_q)
        )
        self._disc_r[key] = q0 * _PRIOR_WEIGHT
        self._disc_n[key] = _PRIOR_WEIGHT

    def _init_heuristic(self, h_id: str) -> None:
        super()._init_heuristic(h_id)
        for s in self._all_states:
            self._seed_discounted_slot((s, h_id), h_id)

    def add_heuristic(
        self, heuristic: Heuristic, initial_q: float | None = None
    ) -> None:
        # The prior follows the Q that UCBSelector.add_heuristic chose (an
        # explicit/mapped value, else the best Q tried in the state). Seeding
        # it with the fixed initial_q (0.5, weight _PRIOR_WEIGHT) instead made
        # the report show ~0.1 while selection saw 0.5: a useless LLM
        # heuristic took ~22 of the next 100 calls in each state (15.12.2026).
        super().add_heuristic(heuristic, initial_q=initial_q)
        for s in self._all_states:
            key = (s, heuristic.id)
            self._seed_discounted_slot(key, heuristic.id, self._stats[key][0])

    def snapshot(self) -> dict[str, Any]:
        states: dict[str, dict[str, Any]] = {}
        for state in self._all_states:
            total = self._total_n.get(state, 0.0)
            if total == 0:
                continue
            n_disc_sum = sum(
                self._disc_n.get((state, h_id), 0.0)
                for (s, h_id) in self._stats
                if s == state
            )
            states[f"{state[0]},{state[1]}"] = {
                "N": int(total),
                "N_disc": round(n_disc_sum, 3),
                "heuristics": {
                    h_id: {
                        "Q": round(q, 6),
                        "n": int(n),
                        "n_disc": round(self._disc_n.get((state, h_id), 0.0), 3),
                    }
                    for (s, h_id), (q, n) in sorted(self._stats.items())
                    if s == state
                },
            }
        return {
            "type": "discounted-ucb",
            "params": {
                "c": self.c,
                "gamma": self.gamma,
                "initial_q": self.initial_q,
                "collapse_stagnation": self.collapse_stagnation,
                "pool_limit": self.pool_limit,
                "min_pulls_before_removal": self.min_pulls_before_removal,
            },
            "states": states,
        }

    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        if not heuristics:
            raise ValueError("Heuristic pool cannot be empty.")

        s = self._resolve_state(state if state is not None else (0, 0))
        for h in heuristics:
            self._init_heuristic(h.id)

        unpulled = [h for h in heuristics if self._stats[(s, h.id)][1] == 0.0]
        if unpulled:
            return rng.choice(unpulled)

        total_disc_n = sum(self._disc_n[(s, h.id)] for h in heuristics)
        ln_term = math.log(1.0 + total_disc_n)

        scores: dict[str, float] = {}
        for h in heuristics:
            key = (s, h.id)
            n_d = self._disc_n[key]
            q_d = self._disc_r[key] / n_d if n_d > 0.0 else 0.0
            eff_n = max(_MIN_DISC_N, n_d)
            scores[h.id] = q_d + self.c * math.sqrt(ln_term / eff_n)

        max_score = max(scores.values())
        best = [h for h in heuristics if scores[h.id] == max_score]
        return rng.choice(best)

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        """Update discounted statistics for the pulled heuristic.

        Discounting is applied per-state (only arms in the visited state
        are discounted), not globally across all states as in the original
        Garivier & Moulines (2011) formulation.  Arms in unvisited states
        keep their current n_gamma frozen until that state is next visited;
        this preserves exploration bonuses in rarely-visited states rather
        than letting them grow without bound from global discounting.
        """
        s = self._resolve_state(state if state is not None else (0, 0))
        self._init_heuristic(heuristic.id)

        for st, h_id in list(self._disc_n):
            if st != s:
                continue
            n_d = self._disc_n[(st, h_id)] * self.gamma
            r_d = self._disc_r[(st, h_id)] * self.gamma
            if 0.0 < n_d < _MIN_DISC_N:
                r_d *= _MIN_DISC_N / n_d
                n_d = _MIN_DISC_N
            self._disc_n[(st, h_id)] = n_d
            self._disc_r[(st, h_id)] = r_d

        target = (s, heuristic.id)
        new_r = self._disc_r[target] + reward
        new_n = self._disc_n[target] + 1.0
        self._disc_r[target] = new_r
        self._disc_n[target] = new_n

        _, old_raw_n = self._stats[target]
        self._stats[target] = (new_r / new_n, old_raw_n + 1.0)
        self._total_n[s] = self._total_n.get(s, 0.0) + 1.0


_OPS = frozenset({"<", "<=", ">", ">=", "==", "!="})


@dataclass
class PolicyRule:
    """One IF-THEN rule produced by the LLM.

    conditions: list of (feature_name, op, threshold) triples, e.g.
        [("f1", ">=", 50.0), ("f4", "==", 0.0)]
    heuristic_id: id of the heuristic to select when the rule fires.
    """

    conditions: list[tuple[str, str, float]] = field(default_factory=list)
    heuristic_id: str = ""

    def matches(self, features: TraceFeatures) -> bool:
        """Return True iff every condition holds for the given features."""
        for feat, op, thresh in self.conditions:
            val = getattr(features, feat, None)
            if val is None:
                return False
            if op == "<" and not (val < thresh):
                return False
            if op == "<=" and not (val <= thresh):
                return False
            if op == ">" and not (val > thresh):
                return False
            if op == ">=" and not (val >= thresh):
                return False
            if op == "==" and not (val == thresh):
                return False
            if op == "!=" and not (val != thresh):
                return False
        return True


class LLMPolicySelector:
    """Selector that executes LLM-induced IF-THEN policy rules (Nguyen 2026 / GECCO).

    Rules are evaluated in insertion order; the first matching rule determines
    the heuristic. When no rule matches or the rule's heuristic_id is absent
    from the current pool, `fallback` is used. `update()` always delegates to
    the fallback so it keeps learning throughout the main solve phase.

    Call `set_features(features)` just before `select()` to inject the current
    TraceFeatures; `lahc.py` does this automatically when this selector is
    active.
    """

    def __init__(
        self,
        rules: list[PolicyRule],
        fallback: HeuristicSelector,
    ) -> None:
        self.rules = rules
        self.fallback = fallback
        self._current_features: TraceFeatures | None = None

    def set_features(self, features: TraceFeatures | None) -> None:
        """Inject TraceFeatures from the current solver step before select()."""
        self._current_features = features

    def snapshot(self) -> dict[str, Any]:
        return {"type": "llm_policy", "params": {"n_rules": len(self.rules)}}

    def select(
        self,
        heuristics: list[Heuristic],
        rng: random.Random,
        state: SolverState | None = None,
    ) -> Heuristic:
        if self._current_features is not None and self.rules:
            h_by_id = {h.id: h for h in heuristics}
            for rule in self.rules:
                if rule.matches(self._current_features) and (
                    rule.heuristic_id in h_by_id
                ):
                    return h_by_id[rule.heuristic_id]
        return self.fallback.select(heuristics, rng, state=state)

    def update(
        self,
        heuristic: Heuristic,
        reward: float,
        state: SolverState | None = None,
    ) -> None:
        self.fallback.update(heuristic, reward, state=state)
