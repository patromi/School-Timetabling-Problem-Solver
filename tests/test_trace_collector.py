"""Testy jednostkowe dla src/trace_collector.py."""

import pytest

from src.trace_collector import (
    TraceCollector,
    TraceEntry,
    TraceFeatures,
    compute_features,
)

_FEATURES = TraceFeatures(
    f1=0.0, f2=1000.0, f3=900.0, f4=2.0, f5=3.0, f6=10.0, f7=0.5, f8=0.9
)


def _entry(iteration: int, delta: int, accepted: bool = True) -> TraceEntry:
    return TraceEntry(
        iteration=iteration,
        features=_FEATURES,
        heuristic_id="move_random",
        delta_cost=delta,
        accepted=accepted,
        current_cost=1000,
        best_cost=900,
    )


class TestComputeFeatures:
    def test_basic(self) -> None:
        f = compute_features(
            iteration=100,
            last_improvement_iter=80,
            current_cost=500,
            best_cost=400,
            hard_violations=3,
            constraint_costs={"c1": 100, "c2": 200, "c3": 0},
            recent_success_rate=0.4,
        )
        assert f.f1 == 20.0
        assert f.f2 == 500.0
        assert f.f3 == 400.0
        assert f.f4 == 3.0
        assert f.f5 == 2.0  # dwa typy z kosztem > 0
        assert f.f7 == 0.4
        assert pytest.approx(f.f8, rel=1e-6) == 400.0 / 500.0

    def test_f6_single_constraint(self) -> None:
        f = compute_features(
            iteration=0,
            last_improvement_iter=0,
            current_cost=100,
            best_cost=100,
            hard_violations=0,
            constraint_costs={"only": 50},
            recent_success_rate=0.0,
        )
        assert f.f6 == 0.0

    def test_f8_zero_current_cost(self) -> None:
        f = compute_features(
            iteration=0,
            last_improvement_iter=0,
            current_cost=0,
            best_cost=0,
            hard_violations=0,
            constraint_costs={},
            recent_success_rate=0.0,
        )
        assert f.f8 == 1.0

    def test_as_dict_keys(self) -> None:
        f = compute_features(
            iteration=10,
            last_improvement_iter=5,
            current_cost=200,
            best_cost=180,
            hard_violations=1,
            constraint_costs={"a": 10, "b": 20},
            recent_success_rate=0.3,
        )
        assert set(f.as_dict().keys()) == {"f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8"}


class TestTraceCollector:
    def test_record_and_len(self) -> None:
        tc = TraceCollector()
        assert len(tc) == 0
        tc.record(_entry(0, -10))
        tc.record(_entry(1, 5))
        assert len(tc) == 2

    def test_positive_immediate_improvement(self) -> None:
        tc = TraceCollector()
        tc.record(_entry(0, -5))   # bezpośrednia poprawa
        tc.record(_entry(1, 10))   # brak poprawy
        result = tc.positive_examples(epsilon=0, lookahead=0)
        assert len(result) == 1
        assert result[0].iteration == 0

    def test_positive_lookahead(self) -> None:
        tc = TraceCollector()
        tc.record(_entry(0, 5))    # brak poprawy, ale...
        tc.record(_entry(1, 3))    # ...
        tc.record(_entry(2, -1))   # ...poprawa w oknie lookahead=5
        tc.record(_entry(3, 8))    # poza oknem wpisu 0 NIE jest sprawdzany
        result = tc.positive_examples(epsilon=0, lookahead=5)
        # wpis 0 i 1 mają poprawę w oknie; wpis 2 sam jest poprawą; wpis 3 nie
        assert any(e.iteration == 0 for e in result)
        assert any(e.iteration == 1 for e in result)
        assert any(e.iteration == 2 for e in result)
        assert not any(e.iteration == 3 for e in result)

    def test_positive_lookahead_zero(self) -> None:
        tc = TraceCollector()
        tc.record(_entry(0, 5))   # brak poprawy
        tc.record(_entry(1, -5))  # poprawa
        result = tc.positive_examples(epsilon=0, lookahead=0)
        assert len(result) == 1
        assert result[0].iteration == 1

    def test_positive_epsilon(self) -> None:
        tc = TraceCollector()
        tc.record(_entry(0, -1))   # poprawa za mała przy epsilon=2
        tc.record(_entry(1, -3))   # poprawa wystarczająca
        result = tc.positive_examples(epsilon=2, lookahead=0)
        assert len(result) == 1
        assert result[0].iteration == 1

    def test_empty_collector(self) -> None:
        tc = TraceCollector()
        assert tc.positive_examples() == []

    def test_no_positive_examples(self) -> None:
        tc = TraceCollector()
        for i in range(5):
            tc.record(_entry(i, 10))
        assert tc.positive_examples() == []
