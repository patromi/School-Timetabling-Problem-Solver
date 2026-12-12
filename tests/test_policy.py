"""Tests for LLMPolicySelector, parse_rules, and _score_rules."""

import random

import pytest
from src.heuristics import Heuristic
from src.llm.policy_induction import _score_rules, parse_rules
from src.selectors import LLMPolicySelector, PolicyRule, RandomSelector
from src.trace_collector import TraceEntry, TraceFeatures


def _h(h_id: str) -> Heuristic:
    return Heuristic(id=h_id, name=h_id, protected=True, apply=lambda s, i, r: s)


H_REPAIR = _h("repair_clash")
H_SWAP = _h("swap_events")
H_RANDOM = _h("move_random")
POOL = [H_REPAIR, H_SWAP, H_RANDOM]

_FEATURES_HIGH_STAG = TraceFeatures(
    f1=120.0, f2=5000.0, f3=4800.0, f4=0.0, f5=3.0, f6=10.0, f7=0.3, f8=0.96
)
_FEATURES_LOW_STAG = TraceFeatures(
    f1=5.0, f2=5000.0, f3=4800.0, f4=2.0, f5=3.0, f6=10.0, f7=0.8, f8=0.96
)


class TestPolicyRule:
    def test_matches_single_condition_true(self) -> None:
        rule = PolicyRule(conditions=[("f1", ">=", 100.0)], heuristic_id="repair_clash")
        assert rule.matches(_FEATURES_HIGH_STAG)

    def test_matches_single_condition_false(self) -> None:
        rule = PolicyRule(conditions=[("f1", ">=", 100.0)], heuristic_id="repair_clash")
        assert not rule.matches(_FEATURES_LOW_STAG)

    def test_matches_compound_all_true(self) -> None:
        rule = PolicyRule(
            conditions=[("f1", ">=", 100.0), ("f4", "==", 0.0)],
            heuristic_id="repair_clash",
        )
        assert rule.matches(_FEATURES_HIGH_STAG)

    def test_matches_compound_one_false(self) -> None:
        rule = PolicyRule(
            conditions=[("f1", ">=", 100.0), ("f4", ">", 0.0)],
            heuristic_id="repair_clash",
        )
        assert not rule.matches(_FEATURES_HIGH_STAG)

    def test_all_ops(self) -> None:
        f = _FEATURES_HIGH_STAG  # f1=120.0
        assert PolicyRule([("f1", "<", 200.0)], "x").matches(f)
        assert PolicyRule([("f1", "<=", 120.0)], "x").matches(f)
        assert PolicyRule([("f1", ">", 100.0)], "x").matches(f)
        assert PolicyRule([("f1", ">=", 120.0)], "x").matches(f)
        assert PolicyRule([("f1", "==", 120.0)], "x").matches(f)
        assert PolicyRule([("f1", "!=", 99.0)], "x").matches(f)

    def test_unknown_feature_returns_false(self) -> None:
        rule = PolicyRule(conditions=[("f9", ">", 0.0)], heuristic_id="x")
        assert not rule.matches(_FEATURES_HIGH_STAG)


class TestLLMPolicySelector:
    def _make_selector(self, rules: list[PolicyRule]) -> LLMPolicySelector:
        return LLMPolicySelector(rules=rules, fallback=RandomSelector())

    def test_first_matching_rule_wins(self) -> None:
        rules = [
            PolicyRule([("f1", ">=", 100.0)], "repair_clash"),
            PolicyRule([("f1", ">=", 1.0)], "swap_events"),
        ]
        sel = self._make_selector(rules)
        sel.set_features(_FEATURES_HIGH_STAG)
        h = sel.select(POOL, random.Random(0))
        assert h.id == "repair_clash"

    def test_falls_back_when_no_rule_matches(self) -> None:
        rules = [PolicyRule([("f1", ">=", 1000.0)], "repair_clash")]
        sel = self._make_selector(rules)
        sel.set_features(_FEATURES_HIGH_STAG)
        h = sel.select(POOL, random.Random(0))
        assert h in POOL

    def test_falls_back_when_heuristic_not_in_pool(self) -> None:
        rules = [PolicyRule([("f1", ">=", 100.0)], "nonexistent_id")]
        sel = self._make_selector(rules)
        sel.set_features(_FEATURES_HIGH_STAG)
        h = sel.select(POOL, random.Random(0))
        assert h in POOL

    def test_falls_back_when_features_not_set(self) -> None:
        rules = [PolicyRule([("f1", ">=", 1.0)], "repair_clash")]
        sel = self._make_selector(rules)
        h = sel.select(POOL, random.Random(0))
        assert h in POOL

    def test_set_features_none_disables_rules(self) -> None:
        rules = [PolicyRule([("f1", ">=", 1.0)], "repair_clash")]
        sel = self._make_selector(rules)
        sel.set_features(_FEATURES_HIGH_STAG)
        sel.set_features(None)
        h = sel.select(POOL, random.Random(0))
        assert h in POOL

    def test_update_delegates_to_fallback(self) -> None:
        sel = self._make_selector([])
        sel.update(H_REPAIR, 1.0, state=(0, 0))

    def test_snapshot_returns_dict(self) -> None:
        sel = self._make_selector([PolicyRule([], "x")])
        snap = sel.snapshot()
        assert snap["type"] == "llm_policy"
        assert snap["params"]["n_rules"] == 1

    def test_no_rules_always_falls_back(self) -> None:
        sel = self._make_selector([])
        sel.set_features(_FEATURES_HIGH_STAG)
        h = sel.select(POOL, random.Random(0))
        assert h in POOL


class TestParseRules:
    def test_basic_rule(self) -> None:
        text = "IF f1 >= 50.0 THEN repair_clash"
        rules = parse_rules(text)
        assert len(rules) == 1
        assert rules[0].heuristic_id == "repair_clash"
        assert rules[0].conditions == [("f1", ">=", 50.0)]

    def test_compound_rule(self) -> None:
        text = "IF f1 >= 100.0 AND f4 == 0.0 THEN swap_events"
        rules = parse_rules(text)
        assert len(rules) == 1
        assert len(rules[0].conditions) == 2
        assert rules[0].conditions[0] == ("f1", ">=", 100.0)
        assert rules[0].conditions[1] == ("f4", "==", 0.0)

    def test_multiple_rules(self) -> None:
        text = "IF f1 >= 100.0 THEN repair_clash\nIF f7 < 0.2 THEN swap_events\n"
        rules = parse_rules(text)
        assert len(rules) == 2

    def test_case_insensitive_if_then(self) -> None:
        rules = parse_rules("if f1 >= 10.0 then repair_clash")
        assert len(rules) == 1

    def test_malformed_line_skipped(self) -> None:
        text = "This is not a rule\nIF f1 >= 10.0 THEN repair_clash"
        rules = parse_rules(text)
        assert len(rules) == 1

    def test_no_conditions_skipped(self) -> None:
        rules = parse_rules("IF THEN repair_clash")
        assert len(rules) == 0

    def test_empty_text(self) -> None:
        assert parse_rules("") == []

    def test_negative_threshold(self) -> None:
        rules = parse_rules("IF f2 >= -1.0 THEN repair_clash")
        assert len(rules) == 1
        assert rules[0].conditions[0][2] == pytest.approx(-1.0)

    def test_integer_threshold(self) -> None:
        rules = parse_rules("IF f4 == 0 THEN repair_clash")
        assert len(rules) == 1
        assert rules[0].conditions[0][2] == pytest.approx(0.0)


def _make_entry(f1: float, heuristic_id: str) -> TraceEntry:
    features = TraceFeatures(
        f1=f1, f2=5000.0, f3=4800.0, f4=0.0, f5=3.0, f6=10.0, f7=0.3, f8=0.96
    )
    return TraceEntry(
        iteration=1,
        features=features,
        heuristic_id=heuristic_id,
        delta_cost=-1.0,
        accepted=True,
        current_cost=5000.0,
        best_cost=4800.0,
    )


class TestScoreRules:
    def test_returns_top_k(self) -> None:
        rules = [PolicyRule([("f1", ">=", float(i))], f"h{i}") for i in range(5)]
        examples = [_make_entry(50.0, "h0")]
        result = _score_rules(rules, examples, k=3)
        assert len(result) == 3

    def test_empty_candidates_returns_empty(self) -> None:
        assert _score_rules([], [_make_entry(1.0, "x")], k=5) == []

    def test_no_examples_returns_first_k(self) -> None:
        rules = [PolicyRule([("f1", ">=", float(i))], f"h{i}") for i in range(5)]
        result = _score_rules(rules, [], k=3)
        assert result == rules[:3]

    def test_k_larger_than_candidates_returns_all(self) -> None:
        rules = [PolicyRule([("f1", ">=", 1.0)], "repair_clash")]
        result = _score_rules(rules, [_make_entry(50.0, "repair_clash")], k=10)
        assert len(result) == 1

    def test_prefers_high_specificity(self) -> None:
        # rule_a: all 10 matched examples use correct heuristic → specificity 1.0
        # rule_b: same conditions, wrong heuristic → specificity 0.0
        examples = [_make_entry(50.0, "repair_clash") for _ in range(10)]
        rule_a = PolicyRule([("f1", ">=", 1.0)], "repair_clash")
        rule_b = PolicyRule([("f1", ">=", 1.0)], "swap_events")
        result = _score_rules([rule_a, rule_b], examples, k=1)
        assert result[0].heuristic_id == "repair_clash"

    def test_prefers_simpler_rule(self) -> None:
        # rule_a: 1 condition, rule_b: 3 conditions — same specificity, same coverage
        examples = [_make_entry(50.0, "repair_clash") for _ in range(5)]
        rule_simple = PolicyRule([("f1", ">=", 1.0)], "repair_clash")
        rule_complex = PolicyRule(
            [("f1", ">=", 1.0), ("f2", ">=", 1.0), ("f3", ">=", 1.0)], "repair_clash"
        )
        result = _score_rules([rule_simple, rule_complex], examples, k=1)
        assert len(result[0].conditions) == 1

    def test_diversity_avoids_redundant_rules(self) -> None:
        # rule_a and rule_b cover identical examples (same conditions).
        # rule_c covers disjoint examples.
        # After picking rule_a, rule_c should beat rule_b (diversity advantage).
        examples_low = [_make_entry(5.0, "repair_clash") for _ in range(5)]
        examples_high = [_make_entry(150.0, "swap_events") for _ in range(5)]
        examples = examples_low + examples_high

        rule_a = PolicyRule([("f1", "<", 10.0)], "repair_clash")
        rule_b = PolicyRule([("f1", "<", 10.0)], "repair_clash")  # identical coverage
        rule_c = PolicyRule([("f1", ">=", 100.0)], "swap_events")  # disjoint coverage

        result = _score_rules([rule_a, rule_b, rule_c], examples, k=2)
        heuristics = {r.heuristic_id for r in result}
        assert "repair_clash" in heuristics
        assert "swap_events" in heuristics

    def test_rule_matching_no_examples_gets_zero_specificity(self) -> None:
        # rule_a matches no examples → specificity 0.0, still parseable
        # rule_b matches all → specificity 1.0 → should be preferred
        examples = [_make_entry(5.0, "repair_clash")]
        rule_a = PolicyRule([("f1", ">=", 1000.0)], "repair_clash")  # never matches
        rule_b = PolicyRule([("f1", ">=", 1.0)], "repair_clash")  # always matches
        result = _score_rules([rule_a, rule_b], examples, k=1)
        assert result[0] is rule_b
