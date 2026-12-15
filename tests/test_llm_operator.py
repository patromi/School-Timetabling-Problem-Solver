"""Tryb „LLM robi ruchy” (src/llm/operator.py, --llm-operator), issue #97.

Klient LLM jest podmieniony: testy sprawdzają, że operatory działają bez
generatora heurystyk, że żaden błąd wywołania nie kończy przebiegu, że ruch
trafia w nazwany kawałek zdarzenia i jest legalny dla jego długości, że
sloty obejmują cały tydzień i że czas LLM nie zjada budżetu przeszukiwania.
"""

import json
import random
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from src.construct import build_greedy
from src.evaluator_ref import valid_start_time_ids
from src.heuristics import MANUAL_HEURISTICS
from src.incremental import IncrementalEvaluator
from src.lahc import RunStats, run_lahc
from src.llm import client, operator
from src.llm.client import LLMResponse
from src.llm.sandbox import structure_error
from src.model import Instance, Solution
from src.parser import parse_archive
from src.selectors import UCBSelector

FIXTURES = Path(__file__).parent / "fixtures"
JSON_OP, FILTER_OP, CHAIN_OP = operator.LLM_OPERATOR_HEURISTICS


@pytest.fixture(scope="module")
def instance() -> Instance:
    text = (FIXTURES / "BrazilInstance1.xml").read_text(encoding="utf-8")
    return parse_archive(text)[0]


@pytest.fixture(scope="module")
def solution(instance: Instance) -> Solution:
    return build_greedy(instance, random.Random(0))


def _answer(monkeypatch: pytest.MonkeyPatch, content: str | Exception) -> list[Any]:
    """Podmienia client.call; zwraca listę argumentów kolejnych wywołań."""
    calls: list[Any] = []

    def fake(messages: list[dict[str, str]], **kwargs: object) -> LLMResponse:
        calls.append((messages, kwargs))
        if isinstance(content, Exception):
            raise content
        return LLMResponse(
            content=content,
            model="m",
            prompt_tokens=0,
            completion_tokens=0,
            elapsed_s=0.0,
            cached=False,
        )

    monkeypatch.setattr(client, "call", fake)
    return calls


def _payload(instance: Instance, solution: Solution) -> list[dict[str, Any]]:
    return operator._violated_events_payload(
        instance, solution, IncrementalEvaluator(instance, solution)
    )


def _run(
    instance: Instance, solution: Solution, ops: list[Any], stats: RunStats
) -> None:
    run_lahc(
        instance,
        solution,
        random.Random(1),
        max_iterations=1500,
        heuristics=list(MANUAL_HEURISTICS),
        selector=UCBSelector(),
        idle_limit=500,
        llm_trigger_multiplier=1,
        llm_operators=ops,
        stats=stats,
    )


# ── integracja z pętlą ───────────────────────────────────────────────────────


def test_operators_fire_without_the_heuristic_generator(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    # wcześniej operatory działały tylko przy włączonym generatorze:
    # --llm-variants none --llm-operator 3 nie robiło nic
    calls = _answer(monkeypatch, "[]")
    stats = RunStats()
    _run(instance, solution, [JSON_OP], stats)
    assert stats.llm_op_calls > 0
    assert len(calls) == stats.llm_op_calls


@pytest.mark.parametrize(
    "error", [RuntimeError("empty answer"), TimeoutError("read timed out")]
)
def test_llm_call_failure_does_not_end_the_run(
    instance: Instance,
    solution: Solution,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    _answer(monkeypatch, error)
    stats = RunStats()
    _run(instance, solution, [JSON_OP, FILTER_OP, CHAIN_OP], stats)
    assert stats.llm_op_calls >= 3
    assert stats.llm_op_failures == stats.llm_op_calls


def test_llm_time_is_not_counted_as_search_time(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(messages: list[dict[str, str]], **kwargs: object) -> LLMResponse:
        time.sleep(0.3)
        return LLMResponse(
            content="[]",
            model="m",
            prompt_tokens=0,
            completion_tokens=0,
            elapsed_s=0.0,
            cached=False,
        )

    monkeypatch.setattr(client, "call", slow)
    stats = RunStats()
    _run(instance, solution, [JSON_OP], stats)
    assert stats.llm_op_calls > 0
    # rozdzielczość zegara Windows ~16 ms
    assert stats.llm_s >= 0.25 * stats.llm_op_calls


def test_broken_operator_result_is_a_failed_call(
    instance: Instance, solution: Solution
) -> None:
    def drops_an_event(sol: Solution, inst: Instance, rng: random.Random) -> Solution:
        return replace(sol, events=sol.events[1:])

    broken = replace(JSON_OP, id="broken", apply=drops_an_event)
    stats = RunStats()
    _run(instance, solution, [broken], stats)
    assert stats.llm_op_calls > 0
    assert stats.llm_op_failures == stats.llm_op_calls
    assert stats.llm_op_improved == 0


# ── treść promptu i stosowanie ruchów ───────────────────────────────────────


def test_payload_names_pieces_and_spreads_slots_over_the_week(
    instance: Instance, solution: Solution
) -> None:
    payload = _payload(instance, solution)
    assert payload
    days = {t.id: t.group_refs[0] for t in instance.times}
    for piece in payload:
        idx = int(piece["id"][1:])
        se = solution.events[idx]
        assert (piece["event_ref"], piece["duration"]) == (se.event_ref, se.duration)
        assert set(piece["free_slots"]) <= set(
            valid_start_time_ids(instance, se.duration)
        )
    # wcześniej sloty były ucięte do pierwszych 20 (poniedziałek, wtorek)
    seen_days = {days[t] for piece in payload for t in piece["free_slots"]}
    assert len(seen_days) >= 4


def test_moves_target_the_named_piece_and_respect_its_duration(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(instance, solution)
    refs = Counter(se.event_ref for se in solution.events)
    split = next((p for p in payload if refs[p["event_ref"]] > 1), None)
    if split is None:
        pytest.skip("brak podzielonego zdarzenia wśród naruszonych")
    idx = int(split["id"][1:])
    target = split["free_slots"][0]
    moves = [
        {"id": split["id"], "new_time_ref": target},
        # niejednoznaczny event_ref bez id: pominięty
        {"event_ref": split["event_ref"], "new_time_ref": target},
    ]
    _answer(monkeypatch, json.dumps(moves))
    result = JSON_OP.apply(solution, instance, random.Random(0))
    changed = [
        i
        for i, (a, b) in enumerate(zip(solution.events, result.events, strict=True))
        if a.time_ref != b.time_ref
    ]
    assert changed == [idx]
    assert result.events[idx].time_ref == target
    assert structure_error(instance, solution, result) is None


def test_illegal_start_for_the_piece_is_skipped(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(instance, solution)
    piece = next(p for p in payload if p["duration"] > 1)
    duration = piece["duration"]
    illegal = next(
        t.id
        for t in instance.times
        if t.id not in valid_start_time_ids(instance, duration)
    )
    _answer(monkeypatch, json.dumps([{"id": piece["id"], "new_time_ref": illegal}]))
    with pytest.raises(ValueError, match="no valid moves"):
        JSON_OP.apply(solution, instance, random.Random(0))


def test_chain_parses_moves_after_reasoning_and_keeps_token_budget(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    piece = _payload(instance, solution)[0]
    move = json.dumps({"id": piece["id"], "new_time_ref": piece["free_slots"][0]})
    calls = _answer(monkeypatch, f"Clash on T1 at Mo_1, so...\nMOVE: {move}\n")
    result = CHAIN_OP.apply(solution, instance, random.Random(0))
    assert structure_error(instance, solution, result) is None
    # max_tokens=512 ucinało R1 przed odpowiedzią
    assert "max_tokens" not in calls[0][1]


def test_filter_accepts_ids_and_moves_selected_pieces(
    instance: Instance, solution: Solution, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(instance, solution)
    _answer(monkeypatch, json.dumps([payload[0]["id"], "e999999", 7]))
    result = FILTER_OP.apply(solution, instance, random.Random(0))
    assert structure_error(instance, solution, result) is None


def test_json_list_is_found_after_reasoning_text() -> None:
    text = 'I will move e3 [first idea]. Final:\n[{"id": "e3", "new_time_ref": "Mo_2"}]'
    assert operator._parse_json_list(text) == [{"id": "e3", "new_time_ref": "Mo_2"}]
    with pytest.raises(ValueError):
        operator._parse_json_list("no array here")
