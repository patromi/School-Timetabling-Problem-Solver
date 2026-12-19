"""Iterated F-race: strojenie parametrów algorytmu wyścigiem konfiguracji.

Balaprakash, Birattari, Stützle (2007), "Improvement strategies for the F-Race
algorithm"; López-Ibáñez i in. (2016), "The irace package". Moduł nie zna
solvera: dostaje przestrzeń parametrów i słownik wyników, a zwraca listę
przebiegów, których brakuje, albo końcową elitę.

Wyścig jest w pełni wyznaczony przez ustawienia i wyniki, więc po przerwaniu
wystarczy wywołać ``plan_race`` ponownie z wynikami zapisanymi w CSV: odtworzy
te same decyzje i poprosi tylko o brakujące przebiegi.

Przebieg wyścigu:

- iteracja 0 losuje konfiguracje jednostajnie, każda następna bierze elitę
  poprzedniej i dolosowuje nowe konfiguracje wokół niej (``sample_around``);
- krok wyścigu to jeden seed na wszystkich instancjach (blok = instancja, seed);
  kolejne iteracje przechodzą te same kroki od początku, więc elita nie liczy
  ponownie przebiegów, które już ma;
- od ``min_steps`` kroków po każdym kroku test Friedmana na rangach kosztu w
  blokach; przy p < alpha odpada każda konfiguracja istotnie gorsza od
  najlepszej (post-hoc Conovera, jak w irace);
- iteracja kończy się, gdy zostaje ``n_elites`` konfiguracji albo gdy kolejny
  krok przekroczyłby budżet iteracji.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from scipy.stats import chi2, rankdata, t

Value = float | int | str
Point = dict[str, Value]
# (id konfiguracji, instancja, seed)
RunKey = tuple[str, str, int]


@dataclass(frozen=True)
class Param:
    """Jeden strojony parametr.

    ``real`` i ``int`` losujemy z przedziału [low, high] (w skali log, gdy
    ``log``), ``cat`` z ``choices``.
    """

    name: str
    kind: Literal["real", "int", "cat"]
    low: float = 0.0
    high: float = 0.0
    log: bool = False
    choices: tuple[Value, ...] = ()

    def __post_init__(self) -> None:
        if self.kind == "cat":
            if not self.choices:
                raise ValueError(f"{self.name}: parametr kategoryczny bez wartości")
        elif not self.low < self.high or (self.log and self.low <= 0):
            raise ValueError(f"{self.name}: zły przedział [{self.low}, {self.high}]")

    def _to_unit(self, value: float) -> float:
        """Wartość -> przestrzeń, w której losujemy (log albo liniowa)."""
        return math.log(value) if self.log else value

    def _from_unit(self, value: float) -> float:
        return math.exp(value) if self.log else value

    def _bounds(self) -> tuple[float, float]:
        return self._to_unit(self.low), self._to_unit(self.high)

    def clean(self, value: float) -> Value:
        """Przycięcie do przedziału i zaokrąglenie (3 cyfry znaczące albo int),
        żeby identyfikator konfiguracji był krótki i stabilny."""
        value = min(max(value, self.low), self.high)
        if self.kind == "int":
            return round(value)
        return float(f"{value:.3g}")

    def sample(self, rng: random.Random) -> Value:
        if self.kind == "cat":
            return rng.choice(self.choices)
        lo, hi = self._bounds()
        return self.clean(self._from_unit(rng.uniform(lo, hi)))

    def sample_near(self, parent: Value, spread: float, rng: random.Random) -> Value:
        """Wartość wokół ``parent``. ``spread`` w (0, 1]: odchylenie jako ułamek
        szerokości przedziału, a dla kategorii szansa na losowanie od nowa."""
        if self.kind == "cat":
            return rng.choice(self.choices) if rng.random() < spread else parent
        lo, hi = self._bounds()
        centre = self._to_unit(float(parent))
        return self.clean(self._from_unit(rng.gauss(centre, spread * (hi - lo))))


ParamSpace = tuple[Param, ...]


def point_id(point: Point) -> str:
    """Identyfikator konfiguracji: parametry w ustalonej kolejności."""
    return "|".join(
        f"{k}={point[k]:g}" if not isinstance(point[k], str) else f"{k}={point[k]}"
        for k in sorted(point)
    )


def sample_uniform(space: ParamSpace, n: int, rng: random.Random) -> list[Point]:
    """``n`` różnych konfiguracji losowanych jednostajnie (mniej, jeśli
    przestrzeń jest mała)."""
    return _distinct(lambda: {p.name: p.sample(rng) for p in space}, n, set())


def sample_around(
    elites: Sequence[Point],
    space: ParamSpace,
    n: int,
    iteration: int,
    rng: random.Random,
) -> list[Point]:
    """``n`` nowych konfiguracji wokół elity (najlepsza pierwsza).

    Rodzica losujemy z wagą malejącą z miejscem w rankingu (jak w irace),
    a rozrzut maleje o połowę z każdą iteracją: 0,5 szerokości przedziału w
    iteracji 1, 0,25 w iteracji 2 itd.
    """
    if not elites:
        raise ValueError("sample_around: pusta elita")
    spread = 0.5**iteration
    weights = [len(elites) - i for i in range(len(elites))]

    def child() -> Point:
        parent = rng.choices(list(elites), weights=weights)[0]
        return {p.name: p.sample_near(parent[p.name], spread, rng) for p in space}

    return _distinct(child, n, {point_id(e) for e in elites})


def _distinct(make: Callable[[], Point], n: int, taken: set[str]) -> list[Point]:
    """Do ``n`` konfiguracji z ``make()`` bez powtórzeń i bez ``taken``."""
    out: list[Point] = []
    seen = set(taken)
    for _ in range(50 * max(n, 1)):
        if len(out) == n:
            break
        point = make()
        pid = point_id(point)
        if pid not in seen:
            seen.add(pid)
            out.append(point)
    return out


# ── test Friedmana z post-hoc Conovera ─────────────────────────────────────


def block_ranks(costs: Mapping[str, Sequence[float]]) -> dict[str, list[float]]:
    """Rangi kosztu w każdym bloku (1 = najlepszy, remisy po średniej)."""
    names = list(costs)
    n_blocks = len(costs[names[0]])
    ranks: dict[str, list[float]] = {name: [] for name in names}
    for b in range(n_blocks):
        values = rankdata([costs[name][b] for name in names])
        for name, value in zip(names, values, strict=True):
            ranks[name].append(float(value))
    return ranks


def friedman_conover_eliminate(
    costs: Mapping[str, Sequence[float]], alpha: float = 0.05
) -> tuple[list[str], float]:
    """Konfiguracje, które przeżywają krok wyścigu, i p testu Friedmana.

    ``costs[konfiguracja]`` to koszty w tych samych blokach, w tej samej
    kolejności. Wzory jak w ``aux.friedman`` pakietu irace (Conover 1999):
    statystyka Friedmana z poprawką na remisy, a przy p < alpha odpada każda
    konfiguracja, której suma rang przekracza sumę najlepszej o więcej niż
    t(1 - alpha/2; (b-1)(k-1)) * sqrt(2 (b A - sum R^2) / ((b-1)(k-1))).
    """
    names = list(costs)
    k = len(names)
    b = len(costs[names[0]]) if names else 0
    if k < 2 or b < 2:
        return names, 1.0
    ranks = block_ranks(costs)
    sums = {name: sum(ranks[name]) for name in names}
    a = sum(r * r for name in names for r in ranks[name])
    c = b * k * (k + 1) ** 2 / 4
    if a <= c:  # wszystkie bloki remisowe
        return names, 1.0
    stat = (k - 1) * sum((s - b * (k + 1) / 2) ** 2 for s in sums.values()) / (a - c)
    p_value = float(chi2.sf(stat, k - 1))
    if p_value >= alpha:
        return names, p_value
    dof = (b - 1) * (k - 1)
    # spread == 0, gdy ranking jest identyczny w każdym bloku: wtedy próg 0 i
    # odpada wszystko gorsze od najlepszej (tak samo jak w irace)
    spread = max(0.0, 2 * (b * a - sum(s * s for s in sums.values())) / dof)
    threshold = float(t.ppf(1 - alpha / 2, dof)) * math.sqrt(spread)
    best = min(sums.values())
    return [name for name in names if sums[name] - best <= threshold], p_value


# ── wyścig ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RaceSettings:
    """Ustawienia jednego wyścigu (jednego selektora)."""

    name: str
    space: ParamSpace
    instances: tuple[str, ...]
    budget: int  # maksymalna liczba przebiegów solvera
    seed_base: int  # krok s używa seeda seed_base + s
    rng_seed: int  # losowanie konfiguracji
    min_steps: int = 2  # kroków przed pierwszym testem
    alpha: float = 0.05
    max_steps: int = 50  # zabezpieczenie: tyle seedów najwyżej

    @property
    def n_iterations(self) -> int:
        """Liczba iteracji jak w irace: 2 + log2(liczba parametrów)."""
        return 2 + int(math.log2(len(self.space)))

    @property
    def n_elites(self) -> int:
        """Ile konfiguracji kończy iterację (minSurvival w irace)."""
        return 2 + int(math.log2(len(self.space)))


@dataclass
class RaceStatus:
    """Wynik ``plan_race``: brakujące przebiegi albo końcowa elita."""

    pending: list[tuple[Point, str, int]] = field(default_factory=list)
    elites: list[Point] = field(default_factory=list)
    used: int = 0  # przebiegi zaliczone do budżetu
    log: list[dict[str, object]] = field(default_factory=list)
    # przebiegi już zaliczone do budżetu; elita w kolejnej iteracji ich nie
    # liczy ponownie (jak w irace)
    spent: set[RunKey] = field(default_factory=set)

    @property
    def done(self) -> bool:
        return not self.pending


def _step_keys(pid: str, settings: RaceSettings, step: int) -> list[RunKey]:
    seed = settings.seed_base + step
    return [(pid, inst, seed) for inst in settings.instances]


def _rank_alive(
    alive: list[Point],
    results: Mapping[RunKey, float],
    settings: RaceSettings,
    steps: int,
) -> list[Point]:
    """Żywe konfiguracje od najlepszej (średnia ranga w blokach 0..steps-1)."""
    costs = {
        point_id(p): [
            results[k]
            for s in range(steps)
            for k in _step_keys(point_id(p), settings, s)
        ]
        for p in alive
    }
    if steps == 0 or len(alive) < 2:
        return list(alive)
    ranks = block_ranks(costs)
    return sorted(alive, key=lambda p: (sum(ranks[point_id(p)]), point_id(p)))


def _race_iteration(
    candidates: list[Point],
    results: Mapping[RunKey, float],
    settings: RaceSettings,
    iteration: int,
    iter_budget: int,
    status: RaceStatus,
) -> list[Point] | None:
    """Jedna iteracja; zwraca elitę albo None, gdy brakuje wyników (wtedy
    ``status.pending`` mówi których)."""
    alive = list(candidates)
    used = 0
    steps = 0
    n_inst = len(settings.instances)
    while steps < settings.max_steps and len(alive) > settings.n_elites:
        step_keys = [k for p in alive for k in _step_keys(point_id(p), settings, steps)]
        cost = sum(k not in status.spent for k in step_keys)
        if used + cost > iter_budget and steps >= settings.min_steps:
            break
        # przed pierwszym testem prosimy od razu o wszystkie kroki do min_steps
        ahead = max(steps, settings.min_steps - 1)
        missing = [
            (p, inst, seed)
            for p in alive
            for s in range(steps, ahead + 1)
            for (_, inst, seed) in _step_keys(point_id(p), settings, s)
            if (point_id(p), inst, seed) not in results
        ]
        if missing:
            status.pending = missing
            return None
        used += cost
        status.used += cost
        status.spent.update(step_keys)
        steps += 1
        if steps < settings.min_steps:
            continue
        costs = {
            point_id(p): [
                results[k]
                for s in range(steps)
                for k in _step_keys(point_id(p), settings, s)
            ]
            for p in alive
        }
        survivors, p_value = friedman_conover_eliminate(costs, settings.alpha)
        dropped = [point_id(p) for p in alive if point_id(p) not in survivors]
        status.log.append(
            {
                "iteration": iteration,
                "step": steps,
                "blocks": steps * n_inst,
                "alive": len(alive),
                "p_friedman": p_value,
                "dropped": dropped,
            }
        )
        alive = [p for p in alive if point_id(p) in survivors]
    return _rank_alive(alive, results, settings, steps)[: settings.n_elites]


def plan_race(settings: RaceSettings, results: Mapping[RunKey, float]) -> RaceStatus:
    """Odtwarza wyścig z ``results`` (koszt przebiegu, mniejszy = lepszy).

    Zwraca przebiegi, których brakuje do następnej decyzji, albo — gdy
    wyścig się skończył — elitę od najlepszej konfiguracji.
    """
    rng = random.Random(settings.rng_seed)
    status = RaceStatus()
    elites: list[Point] = []
    n_iter = settings.n_iterations
    per_block = len(settings.instances)
    for iteration in range(n_iter):
        remaining = settings.budget - status.used
        if remaining <= 0:
            break
        iter_budget = remaining // (n_iter - iteration)
        # liczba konfiguracji jak w irace: budżet / (bloki na konfigurację);
        # co najmniej dwie ponad elitę, żeby iteracja miała o czym decydować
        n_configs = max(
            iter_budget // (per_block * (settings.min_steps + iteration + 1)),
            settings.n_elites + 2,
        )
        if iteration == 0:
            candidates = sample_uniform(settings.space, n_configs, rng)
        else:
            fresh = sample_around(
                elites, settings.space, n_configs - len(elites), iteration, rng
            )
            candidates = elites + fresh
        if len(candidates) <= settings.n_elites:
            break  # mała przestrzeń: nic nowego do sprawdzenia
        status.log.append(
            {
                "iteration": iteration,
                "step": 0,
                "candidates": len(candidates),
                "budget": iter_budget,
            }
        )
        new_elites = _race_iteration(
            candidates, results, settings, iteration, iter_budget, status
        )
        if new_elites is None:
            return status
        elites = new_elites
    status.elites = elites
    return status
