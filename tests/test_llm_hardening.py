"""Uszczelnienie pipeline'u LLM (issue #97).

Korpus wadliwego i wrogiego kodu heurystyk: każdy przypadek opisuje błąd,
który kod od LLM-a popełnia naprawdę albo mógłby popełnić, i to, na którym
kroku walidacji (albo w strażniku pętli solvera) ma zostać zatrzymany.
"""

import random
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from src.construct import build_initial
from src.heuristics import MANUAL_HEURISTICS, Heuristic
from src.lahc import RunStats, run_lahc
from src.llm import sandbox
from src.llm import validator as llm_validator
from src.llm.guard import GuardedApply, LLMHeuristicFailure, guard
from src.llm.pool import GenerationStats, maybe_generate
from src.model import Instance, Solution
from src.parser import parse_archive
from src.selectors import EpsilonGreedySelector, UCBSelector

FIXTURES = Path(__file__).parent / "fixtures"

# poprawna heurystyka: przesuwa losowe zdarzenie na inny poprawny start
GOOD = """\
def apply(solution, instance, rng):
    idx = [i for i, se in enumerate(solution.events) if se.time_ref is not None]
    if not idx:
        raise ValueError("no events")
    i = rng.choice(idx)
    ev = solution.events[i]
    times = [t for t in valid_start_time_ids(instance, ev.duration) if t != ev.time_ref]
    if not times:
        raise ValueError("no times")
    events = list(solution.events)
    events[i] = dataclasses.replace(ev, time_ref=rng.choice(times))
    return dataclasses.replace(solution, events=events)
"""


def _variant(body: str) -> str:
    """GOOD z podmienioną linią budującą nowe zdarzenie."""
    return GOOD.replace(
        "    events[i] = dataclasses.replace(ev, time_ref=rng.choice(times))\n", body
    )


@pytest.fixture()
def instance() -> Instance:
    text = (FIXTURES / "ArtificialSudoku4x4.xml").read_text(encoding="utf-8")
    return parse_archive(text)[0]


@pytest.fixture()
def solution(instance: Instance) -> Solution:
    return build_initial(instance, random.Random(0))


def _validate(
    code: str, instance: Instance, solution: Solution
) -> tuple[int | None, str]:
    result, _ = llm_validator.validate(
        code=code,
        h_id="h_test",
        instance=instance,
        solution=solution,
        pool=list(MANUAL_HEURISTICS),
        seed=3,
    )
    return result.step_failed, result.error


# ── przestrzeń nazw: ta sama w kroku 2, kroku 4 i w pętli ────────────────────


def test_random_module_without_import_works_everywhere(
    instance: Instance, solution: Solution
) -> None:
    # dawniej: moduł random był tylko w sandboxie, krok 4 i pętla dawały NameError
    code = GOOD.replace(
        "i = rng.choice(idx)", "i = idx[int(random.random() * len(idx))]"
    )
    assert _validate(code, instance, solution) == (None, "")


def test_common_builtins_are_available(instance: Instance, solution: Solution) -> None:
    code = GOOD.replace(
        "    i = rng.choice(idx)\n",
        "    i = next(iter(sorted(idx, key=lambda k: round(divmod(k, 3)[1] + 0.0))))\n"
        "    try:\n"
        "        _ = 1 // 0\n"
        "    except ZeroDivisionError:\n"
        "        pass\n"
        "    except Exception:\n"
        "        raise RuntimeError('unexpected')\n"
        "    i = rng.choice(idx)\n",
    )
    assert _validate(code, instance, solution) == (None, "")


def test_namespaces_are_identical() -> None:
    ns = sandbox.exec_namespace()
    assert "random" in ns and "collections" in ns and "valid_start_time_ids" in ns
    assert ns["__builtins__"] is not sandbox.exec_namespace()["__builtins__"]


# ── krok 1: importy i konstrukcje ────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "import os",
        "import src.lfs_sync",
        "from src import lfs_sync",
        "from src.llm import client",
        "import src",
        "from importlib import import_module",
    ],
)
def test_forbidden_imports_fail_step1(
    line: str, instance: Instance, solution: Solution
) -> None:
    step, error = _validate(line + "\n" + GOOD, instance, solution)
    assert step == 1, error


def test_model_import_is_allowed(instance: Instance, solution: Solution) -> None:
    code = "from src.model import Solution, SolutionEvent\nimport math\n" + GOOD
    assert _validate(code, instance, solution) == (None, "")


@pytest.mark.parametrize("handler", ["except:", "except BaseException:"])
def test_catch_all_handlers_fail_step1(
    handler: str, instance: Instance, solution: Solution
) -> None:
    # taki handler połknąłby przerwanie od limitu czasu strażnika
    code = GOOD.replace(
        "    i = rng.choice(idx)\n",
        f"    try:\n        i = rng.choice(idx)\n    {handler}\n        i = idx[0]\n",
    )
    step, error = _validate(code, instance, solution)
    assert step == 1, error


# ── krok 2 i 3: wykonanie i struktura wyniku ─────────────────────────────────


def test_returning_none_fails_step2(instance: Instance, solution: Solution) -> None:
    code = GOOD.replace(
        "    return dataclasses.replace(solution, events=events)", "    return None"
    )
    assert _validate(code, instance, solution)[0] == 2


def test_infinite_loop_fails_step2(instance: Instance, solution: Solution) -> None:
    code = GOOD.replace("    i = rng.choice(idx)\n", "    while True:\n        pass\n")
    with patch.object(sandbox, "SUBPROCESS_TIMEOUT_S", 3.0):
        step, error = _validate(code, instance, solution)
    assert step == 2 and "timeout" in error


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        # zły identyfikator czasu
        ("    events[i] = dataclasses.replace(ev, time_ref='no-such-time')\n", "time"),
        # zmieniony czas trwania
        (
            "    events[i] = dataclasses.replace(ev, duration=ev.duration + 1)\n",
            "duration",
        ),
        # zmienione zasoby (zasoby są przypisane z góry)
        ("    events[i] = dataclasses.replace(ev, resources=[])\n", "resources"),
        # zgubione zdarzenie
        ("    events.pop(i)\n", "event"),
        # zdublowane zdarzenie
        ("    events.append(ev)\n", "event"),
        # czas usunięty
        ("    events[i] = dataclasses.replace(ev, time_ref=None)\n", "time"),
    ],
)
def test_broken_structure_fails_step3(
    body: str, fragment: str, instance: Instance, solution: Solution
) -> None:
    step, error = _validate(_variant(body), instance, solution)
    assert step == 3, error
    assert fragment in error


def test_in_place_mutation_fails_step3(instance: Instance, solution: Solution) -> None:
    code = _variant(
        "    ev.time_ref = rng.choice(times)\n"  # modyfikuje obiekt z wejścia
    )
    step, error = _validate(code, instance, solution)
    assert step == 3 and "input" in error


def test_structure_error_accepts_reordered_events(
    instance: Instance, solution: Solution
) -> None:
    reordered = Solution(solution.instance_ref, list(reversed(solution.events)))
    assert sandbox.structure_error(instance, solution, reordered) is None


# ── krok 4: heurystyki, które nic nie robią ──────────────────────────────────


def test_always_value_error_fails_step4(instance: Instance, solution: Solution) -> None:
    code = "def apply(solution, instance, rng):\n    raise ValueError('never')\n"
    step, error = _validate(code, instance, solution)
    assert step == 4 and "never changes" in error


def test_identity_fails_step4(instance: Instance, solution: Solution) -> None:
    code = (
        "def apply(solution, instance, rng):\n"
        "    return dataclasses.replace(solution, events=list(solution.events))\n"
    )
    step, error = _validate(code, instance, solution)
    assert step == 4 and "never changes" in error


def test_good_heuristic_passes(instance: Instance, solution: Solution) -> None:
    assert _validate(GOOD, instance, solution) == (None, "")


# ── strażnik w pętli solvera ─────────────────────────────────────────────────


def _guarded(code: str, instance: Instance, **kw: float) -> Heuristic:
    h = llm_validator._build_heuristic(code, "h_live")
    return guard(h, instance, **kw)  # type: ignore[arg-type]


def test_guard_turns_any_exception_into_failure_and_disables(
    instance: Instance, solution: Solution
) -> None:
    code = GOOD.replace("    i = rng.choice(idx)\n", "    i = {}['missing']\n")
    h = _guarded(code, instance)
    assert isinstance(h.apply, GuardedApply)
    for k in range(3):
        with pytest.raises(LLMHeuristicFailure):
            h.apply(solution, instance, random.Random(k))
    assert h.apply.errors == 3 and h.apply.disabled
    assert "KeyError" in h.apply.last_error


def test_guard_keeps_plain_value_error(instance: Instance, solution: Solution) -> None:
    code = "def apply(solution, instance, rng):\n    raise ValueError('no move')\n"
    h = _guarded(code, instance)
    with pytest.raises(ValueError) as exc:
        h.apply(solution, instance, random.Random(0))
    assert not isinstance(exc.value, LLMHeuristicFailure)
    assert isinstance(h.apply, GuardedApply) and h.apply.errors == 0


def test_guard_protects_input_from_mutation(
    instance: Instance, solution: Solution
) -> None:
    before = [(e.event_ref, e.time_ref) for e in solution.events]
    code = _variant("    ev.time_ref = rng.choice(times)\n")
    h = _guarded(code, instance)
    h.apply(solution, instance, random.Random(0))
    assert [(e.event_ref, e.time_ref) for e in solution.events] == before


def test_guard_rejects_broken_structure(instance: Instance, solution: Solution) -> None:
    h = _guarded(_variant("    events.pop(i)\n"), instance)
    with pytest.raises(LLMHeuristicFailure):
        h.apply(solution, instance, random.Random(0))


@pytest.mark.skipif(sys.platform == "win32", reason="SIGALRM tylko na POSIX")
def test_guard_times_out_infinite_loop(instance: Instance, solution: Solution) -> None:
    code = GOOD.replace(
        "    i = rng.choice(idx)\n",
        "    while True:\n        try:\n            pass\n        except Exception:\n"
        "            pass\n",
    )
    h = _guarded(code, instance, time_limit_s=0.5)
    with pytest.raises(LLMHeuristicFailure):
        h.apply(solution, instance, random.Random(0))
    assert isinstance(h.apply, GuardedApply) and "timeout" in h.apply.last_error


def test_run_survives_crashing_llm_heuristic_and_drops_it(
    instance: Instance, solution: Solution
) -> None:
    # błąd zależny od stanu: walidacja go nie widzi, pętla musi przeżyć
    code = GOOD.replace(
        "    i = rng.choice(idx)\n",
        "    i = rng.choice(idx)\n    if rng.random() < 0.5:\n        raise KeyError(i)\n",
    )
    bad = _guarded(code, instance)
    stats = RunStats()
    selector = UCBSelector()
    pool = [*MANUAL_HEURISTICS, bad]
    selector.add_heuristic(bad)
    run_lahc(
        instance,
        solution,
        random.Random(1),
        max_iterations=400,
        heuristics=pool,
        selector=selector,
        stats=stats,
    )
    assert stats.llm_runtime_errors >= 3
    assert stats.llm_heuristics_dropped == 1


# ── pula: wszystko, co trafia do puli, jest pod strażnikiem ──────────────────


def _response(code: str) -> object:
    from src.llm.client import LLMResponse

    return LLMResponse(code, "mock", 0, 0, 0.0, False)


def test_generated_heuristics_enter_pool_guarded(
    instance: Instance,
    solution: Solution,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path / "llm"))
    with patch("src.llm.client.call", return_value=_response(GOOD)):
        new, _, _ = maybe_generate(
            instance=instance,
            solution=solution,
            pool=list(MANUAL_HEURISTICS),
            selector=None,
            constraint_costs=(0,) * len(instance.constraints),
            infeasibility=0,
            objective=0,
            stagnant_iterations=0,
            rng=random.Random(0),
            stats=GenerationStats(),
            last_llm_step=-10_000,
            current_step=0,
            n_candidates=1,
            seed=5,
        )
    assert len(new) == 1 and isinstance(new[0].apply, GuardedApply)


def test_llm_call_failure_is_counted_separately(
    instance: Instance, solution: Solution
) -> None:
    stats = GenerationStats()
    with patch("src.llm.client.call", side_effect=RuntimeError("HTTP 500")):
        maybe_generate(
            instance=instance,
            solution=solution,
            pool=list(MANUAL_HEURISTICS),
            selector=None,
            constraint_costs=(0,) * len(instance.constraints),
            infeasibility=0,
            objective=0,
            stagnant_iterations=0,
            rng=random.Random(0),
            stats=stats,
            last_llm_step=-10_000,
            current_step=0,
            n_candidates=2,
        )
    assert stats.llm_call_failures == 2
    assert stats.candidates_generated == 0
    assert stats.failed_at_step() == [0, 0, 0, 0]


# ── replay i cache w katalogu eksperymentu ───────────────────────────────────


def test_replay_and_cache_live_in_experiment_dir(
    instance: Instance,
    solution: Solution,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exp_a = tmp_path / "exp_a"
    monkeypatch.setenv("LLM_DATA_DIR", str(exp_a))
    calls = {"n": 0}

    def fake_call(*_a: object, **_k: object) -> object:
        calls["n"] += 1
        return _response(GOOD)

    kwargs = dict(
        instance=instance,
        pool=list(MANUAL_HEURISTICS),
        selector=None,
        constraint_costs=(0,) * len(instance.constraints),
        infeasibility=0,
        objective=0,
        stagnant_iterations=0,
        last_llm_step=-10_000,
        current_step=0,
        n_candidates=1,
        seed=7,
    )
    with patch("src.llm.client.call", side_effect=fake_call):
        maybe_generate(
            solution=solution, rng=random.Random(0), stats=GenerationStats(), **kwargs
        )  # type: ignore[arg-type]
        assert list((exp_a / "replay").glob("*.jsonl"))
        # ten sam eksperyment (wznowienie): replay, bez wywołania LLM
        maybe_generate(
            solution=solution, rng=random.Random(0), stats=GenerationStats(), **kwargs
        )  # type: ignore[arg-type]
        assert calls["n"] == 1
        # nowy eksperyment: nic z poprzedniego nie wraca
        monkeypatch.setenv("LLM_DATA_DIR", str(tmp_path / "exp_b"))
        maybe_generate(
            solution=solution, rng=random.Random(0), stats=GenerationStats(), **kwargs
        )  # type: ignore[arg-type]
        assert calls["n"] == 2
    assert not Path("generated/replay").exists() or not any(
        p.stat().st_mtime > exp_a.stat().st_mtime
        for p in Path("generated/replay").glob("*.jsonl")
    )


# ── selektory: nowe heurystyki z optymistycznym Q ────────────────────────────


def test_epsilon_greedy_add_heuristic_is_optimistic() -> None:
    sel = EpsilonGreedySelector(epsilon=0.0)
    old = MANUAL_HEURISTICS[0]
    sel.update(old, 0.2)
    new = Heuristic(id="llm_x", name="x", protected=False, apply=lambda s, i, r: s)
    sel.add_heuristic(new)
    assert sel.select([old, new], random.Random(0)) is new


# ── funkcje pomocnicze dla kodu LLM ──────────────────────────────────────────


def test_helpers_see_preassigned_resources_and_spans() -> None:
    from src.construct import build_greedy
    from src.llm.helpers import event_resource_ids, time_slots

    text = (FIXTURES / "BrazilInstance1.xml").read_text(encoding="utf-8")
    inst = parse_archive(text)[0]
    sol = build_greedy(inst, random.Random(0))
    se = next(e for e in sol.events if e.time_ref is not None)
    ev = next(e for e in inst.events if e.id == se.event_ref)
    fixed = [er.resource_ref for er in ev.resources if er.resource_ref]
    assert fixed and set(fixed) <= set(event_resource_ids(inst, se))
    slots = time_slots(inst, se)
    assert len(slots) == se.duration
    assert slots == list(range(slots[0], slots[0] + len(slots)))
    # świeża lista: modyfikacja nie psuje kolejnych wywołań
    event_resource_ids(inst, se).clear()
    assert set(fixed) <= set(event_resource_ids(inst, se))


def test_instance_mutation_fails_step3(instance: Instance, solution: Solution) -> None:
    code = GOOD.replace(
        "    i = rng.choice(idx)\n",
        "    instance.times.reverse()\n    i = rng.choice(idx)\n",
    )
    step, error = _validate(code, instance, solution)
    assert step == 3 and "instance" in error


def test_llm_style_code_runs(instance: Instance, solution: Solution) -> None:
    # z prawdziwych odpowiedzi DeepSeek-R1: adnotacja Random bez importu,
    # wynik valid_start_time_ids modyfikowany jak lista, time_slots z czasem
    code = """\
def apply(solution: Solution, instance: Instance, rng: Random) -> Solution:
    idx: List[int] = [i for i, se in enumerate(solution.events) if se.time_ref]
    i = rng.choice(idx)
    ev = solution.events[i]
    times = valid_start_time_ids(instance, ev.duration)
    times.remove(ev.time_ref)
    if not times:
        raise ValueError("no times")
    t = rng.choice(times)
    assert len(time_slots(instance, t, ev.duration)) == ev.duration
    events = list(solution.events)
    events[i] = dataclasses.replace(ev, time_ref=t)
    return dataclasses.replace(solution, events=events)
"""
    assert _validate(code, instance, solution) == (None, "")
