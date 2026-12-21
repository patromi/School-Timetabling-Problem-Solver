"""Warianty promptu LLM ("a", "b", "rag") i baza wiedzy kb/ (issue #97).

Wariant rag wkleja do promptu plik z kb/ razem z przykładowym kodem; R1
kopiuje taki kod niemal dosłownie. Fragment, który szuka zasobów w
`SolutionEvent.resources` (puste przy zasobach przypisanych z góry), importuje
spoza listy dozwolonych albo używa nieistniejącego atrybutu, daje heurystyki
odrzucane w kroku 1-2 albo takie, które nic nie robią. Dlatego każdy fragment
kodu z kb/ jest tu uruchamiany jako ciało `apply` w sandboksie, na
prawdziwych instancjach z ograniczeniem danego typu.
"""

import random
import re
from functools import cache
from pathlib import Path

import pytest
from src.construct import build_greedy
from src.evaluator_ref import evaluate_constraint_costs
from src.heuristics import MANUAL_HEURISTICS
from src.llm import kb, sandbox
from src.llm.prompt import VARIANT_A, VARIANT_B, VARIANT_RAG, Diagnostic, build
from src.model import Instance, Solution
from src.parser import parse_archive

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "data/xhstt2014/XHSTT-2014.xml"
FIXTURES = Path(__file__).parent / "fixtures"
FENCE = "`" * 3
CODE_BLOCK = re.compile(FENCE + r"python\n(.*?)" + FENCE, re.DOTALL)
TYPE_OF_FILE = {f: t for t, f in kb._CONSTRAINT_TO_KB}
# instancje w zakresie pracy (zasoby przypisane z góry), jak w EXP-L1
IN_SCOPE = (
    "BR-SA-00 BR-SM-00 BR-SN-00 FI-WP-06 FI-MP-06 FI-PB-98 GR-P3-10 GR-PA-08 "
    "GR-H1-97 ZA-LW-09 ZA-WD-09 IT-I4-96 KS-PR-11"
).split()


@cache
def _archive() -> dict[str, Instance]:
    return {i.id: i for i in parse_archive(ARCHIVE.read_text(encoding="utf-8-sig"))}


def _brazil() -> Instance:
    text = (FIXTURES / "BrazilInstance1.xml").read_text(encoding="utf-8")
    return parse_archive(text)[0]


@cache
def _greedy(instance_id: str) -> Solution:
    return build_greedy(_archive()[instance_id], random.Random(0))


def _diagnostic(instance: Instance, solution: Solution, stagnant: int) -> Diagnostic:
    costs = evaluate_constraint_costs(instance, solution)
    pairs = list(zip(instance.constraints, costs, strict=True))
    hard = sum(c for k, c in pairs if k.required)
    soft = sum(c for k, c in pairs if not k.required)
    return Diagnostic(
        instance=instance,
        solution=solution,
        infeasibility=hard,
        objective=soft,
        constraint_costs=costs,
        stagnant_iterations=stagnant,
        pool=list(MANUAL_HEURISTICS),
        selector=None,
    )


# ── baza wiedzy: pliki i treść ───────────────────────────────────────────────


def test_every_mapped_kb_file_exists() -> None:
    files = {f for _, f in kb._CONSTRAINT_TO_KB} | {
        "avoid_clashes_repair.md",
        "diversification.md",
        "soft_improvement.md",
    }
    missing = sorted(f for f in files if not (kb.KB_DIR / f).exists())
    assert missing == []


@pytest.mark.parametrize(
    "path", sorted(Path(kb.KB_DIR).glob("*.md")), ids=lambda p: p.name
)
def test_kb_text_matches_the_contract(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    # zasoby przypisane z góry nie są w se.resources
    assert not re.search(r"for \w+ in se\.resources", text)
    assert "import src" not in text and "from src" not in text  # krok 1 odrzuca
    assert "LAHC" not in text  # akceptacja to SA
    assert not re.search(r"lowest (total )?cost", text)  # w apply nie ma funkcji kosztu


def _kb_cases() -> list[tuple[str, str]]:
    """(plik kb, instancja) dla każdego pliku z kodem: do 3 instancji z
    ograniczeniem typu, którego plik dotyczy (pliki ogólne: 2 instancje)."""
    if not ARCHIVE.exists():
        return []
    cases: list[tuple[str, str]] = []
    for path in sorted(Path(kb.KB_DIR).glob("*.md")):
        if not CODE_BLOCK.search(path.read_text(encoding="utf-8")):
            continue
        ctype = TYPE_OF_FILE.get(path.name)
        if ctype is None or path.name == "soft_improvement.md":
            ids = ["BR-SA-00", "GR-PA-08"]
        else:
            ids = [
                iid
                for iid in IN_SCOPE
                if any(c.type == ctype for c in _archive()[iid].constraints)
            ][:3]
        cases += [(path.name, iid) for iid in ids]
    return cases


@pytest.mark.parametrize(("kb_file", "instance_id"), _kb_cases())
def test_kb_code_runs_in_sandbox(kb_file: str, instance_id: str) -> None:
    """Każdy fragment kodu z pliku kb/ jako ciało apply: krok 1 (analiza
    statyczna) i wykonanie w przestrzeni nazw kodu LLM na instancji."""
    ctype = TYPE_OF_FILE.get(kb_file)
    setup = [
        "movable = [se for se in solution.events if se.time_ref is not None]",
        "se = movable[0]",
        "se_a, se_b = movable[0], movable[1]",
        "target_resource_id = event_resource_ids(instance, se)[0]",
    ]
    if ctype is not None and kb_file != "soft_improvement.md":
        setup.append(
            f"constraint = [c for c in instance.constraints if c.type == {ctype!r}][0]"
        )
    text = (kb.KB_DIR / kb_file).read_text(encoding="utf-8")
    for n, block in enumerate(CODE_BLOCK.findall(text)):
        body = "\n".join("    " + line for line in [*setup, *block.splitlines()])
        code = f"def apply(solution, instance, rng):\n{body}\n    return solution\n"
        check = sandbox.static_check(code)
        assert check["ok"], f"{kb_file} blok {n}: {check['error']}"
        fn = sandbox.compile_apply(code, f"kb_{kb_file}_{n}")
        instance = _archive()[instance_id]
        solution = _greedy(instance_id)
        assert fn(solution, instance, random.Random(0)) is solution


# ── wybór pliku w wariancie rag ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ctype", "kb_file"),
    [
        ("AvoidUnavailableTimesConstraint", "avoid_unavailable_times.md"),
        ("PreferTimesConstraint", "prefer_times.md"),
        ("AvoidClashesConstraint", "avoid_clashes_repair.md"),
        ("SpreadEventsConstraint", "spread_events.md"),
    ],
)
def test_rag_picks_kb_file_of_dominant_hard_constraint(
    ctype: str, kb_file: str
) -> None:
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = next(
        i
        for i in _archive().values()
        if any(c.type == ctype and c.required for c in i.constraints)
    )
    costs = tuple(
        5 if c.type == ctype and c.required else 0 for c in instance.constraints
    )
    text = kb.retrieve(instance, 5, costs, 100, "rag")
    assert text == (kb.KB_DIR / kb_file).read_text(encoding="utf-8")


def test_rag_feasible_picks_soft_or_diversification() -> None:
    instance = _brazil()
    costs = tuple(0 for _ in instance.constraints)
    soft = kb.retrieve(instance, 0, costs, 10, "rag")
    high = kb.retrieve(instance, 0, costs, kb.STAGNATION_HIGH_THRESHOLD, "rag")
    assert soft.startswith("# Soft objective")
    assert high.startswith("# Diversification")
    assert kb.retrieve(instance, 3, costs, 10, VARIANT_A) == ""


# ── budowa promptu we wszystkich wariantach ─────────────────────────────────


@pytest.mark.parametrize("variant", [VARIANT_A, VARIANT_B, VARIANT_RAG])
def test_prompt_builds_for_every_variant(variant: str) -> None:
    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    messages = build(_diagnostic(instance, solution, 9000), variant)
    system, user = messages[0]["content"], messages[1]["content"]
    assert "Change ONLY time_ref" in system and "event_resource_ids" in system
    assert ("## Concrete violation examples" in user) == (variant == VARIANT_B)
    assert ("## Domain knowledge" in user) == (variant == VARIANT_RAG)


def test_variant_b_examples_see_preassigned_resources() -> None:
    """Przykłady kolizji w wariancie b liczą zasoby przypisane z góry
    (w BR-SA-00 wszystkie): wszystkie zdarzenia w jednym slocie dają kolizje
    nauczycieli i klas."""
    instance = _brazil()
    solution = build_greedy(instance, random.Random(0))
    first = instance.times[0].id
    crowded = Solution(
        instance_ref=solution.instance_ref,
        events=[
            se
            if se.time_ref is None
            else type(se)(se.event_ref, first, 1, se.resources)
            for se in solution.events
        ],
    )
    user = build(_diagnostic(instance, crowded, 10), VARIANT_B)[1]["content"]
    section = user.split("## Concrete violation examples")[1]
    assert "has " in section and "events at time" in section


def test_rag_sums_hard_cost_per_constraint_type() -> None:
    """Wiele małych ograniczeń jednego typu (np. AvoidUnavailableTimes, jedno
    na nauczyciela) przeważa pojedyncze droższe ograniczenie innego typu."""
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    instance = _archive()["FI-MP-06"]
    unavailable = [
        n
        for n, c in enumerate(instance.constraints)
        if c.type == "AvoidUnavailableTimesConstraint" and c.required
    ]
    spread = next(
        n
        for n, c in enumerate(instance.constraints)
        if c.type == "SpreadEventsConstraint" and c.required
    )
    assert len(unavailable) >= 3
    costs = [0] * len(instance.constraints)
    for n in unavailable[:3]:
        costs[n] = 10
    costs[spread] = 22
    text = kb.retrieve(instance, 52, tuple(costs), 100, "rag")
    assert text.startswith("# Repair strategy: AvoidUnavailableTimesConstraint")


# ── klient: pusta odpowiedź R1 ───────────────────────────────────────────────


def _fake_openai(
    monkeypatch: pytest.MonkeyPatch, message: dict[str, str | None], finish: str
) -> None:
    import httpx
    from src.llm import client

    class _Resp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {
                "choices": [{"message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 7064},
            }

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def post(self, *_args: object, **_kwargs: object) -> _Resp:
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    assert client  # moduł używa httpx.Client w chwili wywołania


def test_empty_answer_falls_back_to_last_code_block_in_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm.client import _call_openai
    from src.llm.pool import _extract_code

    reasoning = (
        "draft:\n```python\ndef apply(s, i, r):\n    return None\n```\n"
        "final:\n```python\ndef apply(s, i, r):\n    return s\n```\nok"
    )
    _fake_openai(monkeypatch, {"content": None, "reasoning_content": reasoning}, "stop")
    content, _, _ = _call_openai([], "deepseek-r1", 0.8, 100)
    assert _extract_code(content) == "def apply(s, i, r):\n    return s"


@pytest.mark.parametrize(
    ("finish", "hint"),
    [("length", "raise LLM_MAX_TOKENS"), ("stop", "no code in the answer")],
)
def test_empty_answer_error_names_the_cause(
    monkeypatch: pytest.MonkeyPatch, finish: str, hint: str
) -> None:
    from src.llm.client import _call_openai

    _fake_openai(monkeypatch, {"content": "", "reasoning_content": "no code"}, finish)
    with pytest.raises(RuntimeError, match=hint):
        _call_openai([], "deepseek-r1", 0.8, 100)


# ── funkcje celujące w ograniczenia ─────────────────────────────────────────


def test_constraint_helpers_resolve_courses_like_the_evaluator() -> None:
    """W BR-SA-00 grupy zdarzeń ograniczeń to głównie Courses, których nie ma
    w Event.group_refs: constraint_event_refs musi je rozwinąć."""
    if not ARCHIVE.exists():
        pytest.skip("brak archiwum XHSTT")
    from src.llm.helpers import constraint_event_refs, constraint_resource_ids

    instance = _archive()["BR-SA-00"]
    spread = next(c for c in instance.constraints if c.type == "SpreadEventsConstraint")
    via_group_refs = {
        ev.id
        for ev in instance.events
        if set(spread.applies_to.event_groups) & set(ev.group_refs)
    }
    events = constraint_event_refs(instance, spread)
    assert len(events) > len(via_group_refs)
    assert set(events) <= {ev.id for ev in instance.events}
    clashes = next(
        c for c in instance.constraints if c.type == "AvoidClashesConstraint"
    )
    assert constraint_resource_ids(instance, clashes)  # z grup zasobów
    names = sandbox.exec_namespace()
    assert names["constraint_event_refs"] is constraint_event_refs
    assert names["replace"] is __import__("dataclasses").replace


# ── parametry ograniczeń w prompcie (15.12.2026) ─────────────────────────────


@pytest.mark.parametrize("variant", [VARIANT_A, VARIANT_B, VARIANT_RAG])
def test_prompt_lists_actual_constraint_params(variant: str) -> None:
    # Bez faktycznych kluczy params R1 zgadywał "MaxDays"/"MaximumDays" (są
    # "Minimum"/"Maximum"), warunek `if not max_days: continue` zawsze
    # zachodził i heurystyka nic nie robiła (BR-SA-00, 15.12.2026).
    instance = _archive()["BR-SA-00"]
    messages = build(_diagnostic(instance, _greedy("BR-SA-00"), 0), variant)
    user = messages[1]["content"]
    assert "## Constraint parameters" in user
    section = user.split("## Constraint parameters", 1)[1].split("\n## ", 1)[0]
    line = next(x for x in section.splitlines() if "ClusterBusyTimesConstraint" in x)
    assert "'Maximum': '1'" in line and "'Minimum': '0'" in line
    assert "'TimeGroups': [{'reference': 'gr_Mo'}" in line
    # każdy typ ograniczenia z instancji raz
    for ctype in {c.type for c in instance.constraints}:
        assert sum(x.startswith(f"  {ctype} (") for x in section.splitlines()) == 1
