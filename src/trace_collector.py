"""Zbieranie śladów wykonania solvera na potrzeby indukcji policy przez LLM.

Ślad (TraceEntry) rejestruje stan solvera, wybraną heurystykę, zmianę kosztu
i decyzję akceptacji w jednej iteracji pętli lokalnego przeszukiwania.
TraceCollector gromadzi wpisy i filtruje pozytywne przykłady przekazywane
później do policy_induction.py.
"""

import statistics
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TraceFeatures:
    """Osiem cech stanu solvera opisujących bieżącą sytuację przeszukiwania.

    f1 — liczba iteracji bez poprawy (stagnacja)
    f2 — bieżący koszt (spłaszczony skalar)
    f3 — najlepszy dotychczas osiągnięty koszt
    f4 — liczba naruszeń ograniczeń twardych (infeasibility)
    f5 — liczba typów ograniczeń z kosztem > 0
    f6 — odchylenie standardowe kosztów per typ ograniczenia (0 gdy <= 1 typ)
    f7 — współczynnik sukcesu ostatniej heurystyki w oknie czasowym
    f8 — stosunek najlepszego kosztu do bieżącego (0.0-1.0; 1.0 = optimum lokalne)
    """

    f1: float  # stagnation length
    f2: float  # current cost
    f3: float  # best cost
    f4: float  # hard violations
    f5: float  # violated constraint type count
    f6: float  # std dev of per-constraint costs
    f7: float  # recent heuristic success rate
    f8: float  # best_cost / current_cost ratio

    def as_dict(self) -> dict[str, float]:
        """Zwraca cechy jako słownik {nazwa: wartość}."""
        return {
            "f1": self.f1,
            "f2": self.f2,
            "f3": self.f3,
            "f4": self.f4,
            "f5": self.f5,
            "f6": self.f6,
            "f7": self.f7,
            "f8": self.f8,
        }


def compute_features(
    *,
    iteration: int,
    last_improvement_iter: int,
    current_cost: int,
    best_cost: int,
    hard_violations: int,
    constraint_costs: dict[str, int],
    recent_success_rate: float,
) -> TraceFeatures:
    """Oblicza wektor cech na podstawie bieżącego stanu solvera.

    Args:
        iteration: numer bieżącej iteracji (0-based).
        last_improvement_iter: iteracja ostatniej poprawy najlepszego kosztu.
        current_cost: spłaszczony koszt bieżącego rozwiązania.
        best_cost: spłaszczony koszt najlepszego dotąd rozwiązania.
        hard_violations: łączna infeasibility (suma kar twardych).
        constraint_costs: koszt per typ ograniczenia (klucz = id ograniczenia).
        recent_success_rate: odsetek iteracji z poprawą w ostatnim oknie czasowym.
    """
    costs = list(constraint_costs.values())
    f5 = float(sum(1 for c in costs if c > 0))
    f6 = statistics.stdev(costs) if len(costs) >= 2 else 0.0
    f8 = float(best_cost) / float(current_cost) if current_cost > 0 else 1.0

    return TraceFeatures(
        f1=float(iteration - last_improvement_iter),
        f2=float(current_cost),
        f3=float(best_cost),
        f4=float(hard_violations),
        f5=f5,
        f6=f6,
        f7=recent_success_rate,
        f8=f8,
    )


@dataclass
class TraceEntry:
    """Jeden wpis śladu: stan → akcja → wynik."""

    iteration: int
    features: TraceFeatures
    heuristic_id: str
    delta_cost: int  # koszt_po - koszt_przed; ujemna wartość = poprawa
    accepted: bool
    current_cost: int
    best_cost: int


@dataclass
class TraceCollector:
    """Gromadzi wpisy śladu i filtruje pozytywne przykłady dla LLM.

    Pozytywny przykład to wpis, po którym nastąpiła bezpośrednia poprawa
    (delta_cost < -epsilon) lub poprawa w ciągu kolejnych `lookahead` iteracji
    — analogicznie do filtrowania z Nguyen 2026 (GECCO).
    """

    entries: list[TraceEntry] = field(default_factory=list)

    def record(self, entry: TraceEntry) -> None:
        """Dodaje wpis śladu."""
        self.entries.append(entry)

    def positive_examples(
        self,
        epsilon: int = 0,
        lookahead: int = 10,
    ) -> list[TraceEntry]:
        """Zwraca wpisy prowadzące do poprawy kosztu.

        Args:
            epsilon: minimalna bezwzględna poprawa uznawana za sukces.
            lookahead: szerokość okna do sprawdzenia przyszłych popraw.
        """
        result: list[TraceEntry] = []
        n = len(self.entries)
        for i, entry in enumerate(self.entries):
            if entry.delta_cost <= -epsilon:
                result.append(entry)
                continue
            window_end = min(i + 1 + lookahead, n)
            if any(self.entries[j].delta_cost < 0 for j in range(i + 1, window_end)):
                result.append(entry)
        return result

    def __len__(self) -> int:
        return len(self.entries)
