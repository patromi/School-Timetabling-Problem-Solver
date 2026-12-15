"""Tests for LLMPolicySelector (selectors.py) and parse_rules (llm/policy_induction.py)."""

import random

import pytest

from src.heuristics import Heuristic
from src.llm.policy_induction import parse_rules
from src.selectors import LLMPolicySelector, PolicyRule, RandomSelector
from src.trace_collector import TraceFeatures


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
    def _make_selector(
        self, rules: list[PolicyRule]
    ) -> LLMPolicySelector:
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
        text = (
            "IF f1 >= 100.0 THEN repair_clash\n"
            "IF f7 < 0.2 THEN swap_events\n"
        )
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
