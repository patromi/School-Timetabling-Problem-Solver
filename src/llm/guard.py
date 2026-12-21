"""Guard around an LLM-generated heuristic in the solver loop.

Validation runs the code on one solution; in the loop it meets thousands of
others, and a bug that shows only on some of them (a KeyError on an empty
group, an endless loop on a rare state) must not end or hang the whole run.
Every LLM heuristic that enters the pool is wrapped in `GuardedApply`:

- the heuristic gets a copy of the solution, so modifying its input in
  place cannot corrupt the solver's current solution or the incremental
  evaluator positioned on it;
- any exception other than ValueError (the contract's "no move possible"),
  a result with a broken structure (`sandbox.structure_error`) and a call
  longer than `time_limit_s` become `LLMHeuristicFailure`;
- after `max_errors` failures the heuristic is disabled; the solver then
  removes it from the pool.

`LLMHeuristicFailure` subclasses ValueError, so the loop's existing
"move failed" path (reward 0) handles it without a special case; the loop
only checks `disabled` to drop the heuristic and counts the failures.

The time limit uses SIGALRM, which exists only on POSIX and only in the
main thread; elsewhere (Windows during development) calls are not timed.
The interrupt is an exception outside the Exception hierarchy, and the
static check (sandbox.static_check) rejects code that could catch it.
"""

import dataclasses
import random
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

from src.heuristics import Heuristic
from src.llm.sandbox import ApplyFn, structure_error
from src.model import Instance, Solution, SolutionEvent, SolutionEventResource

DEFAULT_TIME_LIMIT_S = 5.0
DEFAULT_MAX_ERRORS = 3


class LLMHeuristicFailure(ValueError):
    """A guarded LLM heuristic crashed, timed out or broke the solution."""


class _Timeout(BaseException):
    """Raised by SIGALRM; outside Exception so generated code cannot catch it."""


def _on_alarm(_signum: int, _frame: FrameType | None) -> None:
    raise _Timeout


if sys.platform == "win32":

    @contextmanager
    def _time_limit(seconds: float | None) -> Iterator[None]:
        """No SIGALRM on Windows: calls are not timed (development only)."""
        yield

else:

    @contextmanager
    def _time_limit(seconds: float | None) -> Iterator[None]:
        """Raise _Timeout in the block after `seconds` (main thread only)."""
        if seconds is None or threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def copy_solution(solution: Solution) -> Solution:
    """A copy sharing no mutable object with `solution`."""
    return Solution(
        instance_ref=solution.instance_ref,
        events=[
            SolutionEvent(
                event_ref=se.event_ref,
                time_ref=se.time_ref,
                duration=se.duration,
                resources=[
                    SolutionEventResource(role=r.role, resource_ref=r.resource_ref)
                    for r in se.resources
                ],
            )
            for se in solution.events
        ],
    )


class GuardedApply:
    """Callable with the heuristic contract that guards `fn` (see module doc)."""

    def __init__(
        self,
        fn: ApplyFn,
        time_limit_s: float | None = DEFAULT_TIME_LIMIT_S,
        max_errors: int = DEFAULT_MAX_ERRORS,
        check: Callable[[Instance, Solution, object], str | None] = structure_error,
    ) -> None:
        """`check(instance, input, result)` says why a result is invalid, or
        None; the default checks a candidate solution, src.llm.fragment
        passes one for a list of event indices."""
        self.fn = fn
        self.check = check
        self.time_limit_s = time_limit_s
        self.max_errors = max_errors
        self.errors = 0
        self.disabled = False
        self.last_error = ""

    def _fail(self, message: str) -> LLMHeuristicFailure:
        self.errors += 1
        self.last_error = message
        if self.errors >= self.max_errors:
            self.disabled = True
        return LLMHeuristicFailure(message)

    def __call__(
        self, solution: Solution, instance: Instance, rng: random.Random
    ) -> Any:  # noqa: ANN401 — a Solution, or a fragment with a custom `check`
        if self.disabled:
            raise LLMHeuristicFailure(f"disabled after {self.errors} errors")
        work = copy_solution(solution)
        try:
            with _time_limit(self.time_limit_s):
                result = self.fn(work, instance, rng)
        except _Timeout:
            raise self._fail(f"timeout after {self.time_limit_s}s") from None
        except LLMHeuristicFailure:
            raise
        except ValueError:
            raise  # the contract's "no move possible"
        except Exception as exc:  # any bug in generated code
            raise self._fail(f"{type(exc).__name__}: {exc}"[:300]) from None
        error = self.check(instance, solution, result)
        if error is not None:
            raise self._fail(error)
        return result


def guard(
    heuristic: Heuristic,
    instance: Instance | None = None,
    time_limit_s: float | None = DEFAULT_TIME_LIMIT_S,
    max_errors: int = DEFAULT_MAX_ERRORS,
) -> Heuristic:
    """`heuristic` with its apply wrapped in GuardedApply (idempotent)."""
    del instance  # the instance comes with every call
    if isinstance(heuristic.apply, GuardedApply):
        return heuristic
    return dataclasses.replace(
        heuristic,
        apply=GuardedApply(heuristic.apply, time_limit_s, max_errors),
        apply_with_evaluator=None,
        incremental_safe=False,
    )
