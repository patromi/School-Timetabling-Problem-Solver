"""Two-layer sandbox for LLM-generated heuristic code.

Layer 1 — static AST analysis (cheap, runs in-process):
  Rejects code that contains forbidden constructs before any execution:
  imports outside the whitelist, dangerous builtins, dunder attribute
  access (the usual way out of a restricted namespace, e.g.
  ``().__class__.__base__.__subclasses__()``) and exception handlers that
  would swallow the time limit of the solver-loop guard (``except:``,
  ``except BaseException``, ``return`` inside ``finally``).

Layer 2 — subprocess isolation (safe, runs out-of-process):
  The code is executed in a fresh child process with a hard wall-clock
  timeout and runs apply() several times (different rng seeds).  Every
  result is checked structurally (``structure_error``) and the input must
  come back unmodified.

``exec_namespace`` builds the globals the code runs with.  The same
function serves the subprocess (step 2), the effectiveness check (step 4)
and the live solver loop, so code that passes step 2 cannot meet a
different environment later (a missing ``random`` module in step 4 was
such a gap).
"""

import __future__

import ast
import builtins as _builtins
import multiprocessing
import queue
import random
import time
import traceback
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from src.model import Instance, Solution

if TYPE_CHECKING:
    from src.model import SolutionEvent

ApplyFn = Callable[[Solution, Instance, random.Random], Solution]

# Stdlib modules the generated code may import (and their submodules).
_ALLOWED_STDLIB: frozenset[str] = frozenset(
    {"math", "random", "collections", "itertools", "dataclasses", "typing", "functools"}
)
# The only module of the project it may import, and only as
# ``from src.model import ...``: ``import src.model`` binds the name ``src``,
# through which every already imported project module (git, docker, LLM
# client) would be reachable.
_ALLOWED_PROJECT_MODULE = "src.model"

_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "breakpoint",
        "input",
        "globals",
        "locals",
        "vars",
        "BaseException",
        "SystemExit",
        "KeyboardInterrupt",
        "GeneratorExit",
    }
)

SUBPROCESS_TIMEOUT_S: float = 10.0
# apply() calls per candidate in the subprocess: one call saw a single rng
# path, several catch code that fails only on some of them
SUBPROCESS_RUNS: int = 5

# Builtins available to generated code. Everything not listed raises
# NameError — notably open, eval, exec, globals, vars, __import__ (replaced
# by the restricted one below).
_SAFE_BUILTIN_NAMES: tuple[str, ...] = (
    # constructors and conversions
    "bool",
    "int",
    "float",
    "str",
    "list",
    "tuple",
    "dict",
    "set",
    "frozenset",
    "range",
    "slice",
    "object",
    "type",
    # iteration
    "len",
    "enumerate",
    "zip",
    "reversed",
    "sorted",
    "filter",
    "map",
    "iter",
    "next",
    "any",
    "all",
    # arithmetic
    "max",
    "min",
    "sum",
    "abs",
    "round",
    "divmod",
    "pow",
    # introspection that cannot reach private attributes (see _safe_getattr)
    "isinstance",
    "issubclass",
    "callable",
    "id",
    "hash",
    "repr",
    "format",
    "chr",
    "ord",
    # exceptions the code may raise or catch
    "Exception",
    "ValueError",
    "TypeError",
    "IndexError",
    "KeyError",
    "LookupError",
    "AttributeError",
    "ZeroDivisionError",
    "ArithmeticError",
    "RuntimeError",
    "NotImplementedError",
    "StopIteration",
    "AssertionError",
    "RecursionError",
)


def _make_restricted_import() -> Callable[..., object]:
    """Return an __import__ that only allows the whitelisted modules."""
    real = _builtins.__import__

    def restricted(
        name: str,
        globals_: Mapping[str, object] | None = None,
        locals_: Mapping[str, object] | None = None,
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> object:
        if level != 0 or not _import_allowed(name, from_import=bool(fromlist)):
            raise ImportError(f"import not allowed in generated code: {name!r}")
        return real(name, globals_, locals_, fromlist, level)

    return restricted


def _import_allowed(module: str, *, from_import: bool) -> bool:
    if module.split(".")[0] in _ALLOWED_STDLIB:
        return True
    return from_import and module == _ALLOWED_PROJECT_MODULE


def _safe_getattr(obj: object, name: str, *default: object) -> object:
    """getattr without access to private and dunder attributes."""
    if name.startswith("_"):
        raise AttributeError(f"access to {name!r} not allowed in generated code")
    return getattr(obj, name, *default)


def _safe_hasattr(obj: object, name: str) -> bool:
    if name.startswith("_"):
        return False
    return hasattr(obj, name)


def _no_print(*_args: object, **_kwargs: object) -> None:
    """print() from generated code would flood the solver's stdout."""


def safe_builtins() -> dict[str, Any]:
    """A fresh builtins dict for one namespace of generated code."""
    table: dict[str, Any] = {
        name: getattr(_builtins, name) for name in _SAFE_BUILTIN_NAMES
    }
    table.update(
        {
            "__import__": _make_restricted_import(),
            "__build_class__": _builtins.__build_class__,  # class statements
            "__name__": "llm_heuristic",
            "getattr": _safe_getattr,
            "hasattr": _safe_hasattr,
            "print": _no_print,
            "True": True,
            "False": False,
            "None": None,
        }
    )
    return table


def exec_namespace() -> dict[str, Any]:
    """Globals for generated code: the same in step 2, step 4 and the solver."""
    import collections
    import dataclasses
    import functools
    import itertools
    import math
    import random
    import typing
    from collections import defaultdict

    from src.llm.helpers import (
        constraint_event_refs,
        constraint_resource_ids,
        event_resource_ids,
        full_resources,
        movable_event_indices,
        move_is_clash_free,
        resource_busy_slots,
        resource_costs,
        swap_is_clash_free,
        swap_times,
        time_day,
        time_index,
        time_slots,
        valid_start_times,
    )
    from src.model import (
        Event,
        Instance,
        Solution,
        SolutionEvent,
        SolutionEventResource,
    )

    return {
        "__builtins__": safe_builtins(),
        "__name__": "llm_heuristic",
        "math": math,
        "random": random,
        "dataclasses": dataclasses,
        "collections": collections,
        "functools": functools,
        "defaultdict": defaultdict,
        "Counter": Counter,
        "itertools": itertools,
        "Solution": Solution,
        "SolutionEvent": SolutionEvent,
        "SolutionEventResource": SolutionEventResource,
        "Instance": Instance,
        "Event": Event,
        "valid_start_time_ids": valid_start_times,
        # names LLM code uses in annotations and code without importing them
        "Random": random.Random,
        "typing": typing,
        **{name: getattr(typing, name) for name in _TYPING_NAMES},
        "event_resource_ids": event_resource_ids,
        "time_index": time_index,
        "time_slots": time_slots,
        "constraint_event_refs": constraint_event_refs,
        "constraint_resource_ids": constraint_resource_ids,
        "resource_busy_slots": resource_busy_slots,
        "move_is_clash_free": move_is_clash_free,
        "swap_is_clash_free": swap_is_clash_free,
        "swap_times": swap_times,
        "time_day": time_day,
        "movable_event_indices": movable_event_indices,
        "resource_costs": resource_costs,
        "full_resource_ids": full_resources,
        # LLM code often calls replace(...) as if imported from dataclasses
        "replace": dataclasses.replace,
    }


_TYPING_NAMES = ("List", "Dict", "Set", "Tuple", "Optional", "Any", "Iterable")


def compile_function(code: str, label: str, name: str) -> Callable[..., Any]:
    """Execute `code` in a fresh namespace and return its function `name`.

    Compiled with postponed annotations (PEP 563): an annotation naming a
    type the namespace lacks would otherwise fail when the function is
    defined, though it plays no part in what the code does."""
    ns = exec_namespace()
    flags = __future__.annotations.compiler_flag
    exec(compile(code, label, "exec", flags=flags, dont_inherit=True), ns)
    fn = ns.get(name)
    if not callable(fn):
        raise TypeError(f"{name} is not callable")
    return cast(Callable[..., Any], fn)


def compile_apply(code: str, label: str) -> ApplyFn:
    """Execute `code` in a fresh namespace and return its `apply`."""
    return cast(ApplyFn, compile_function(code, label, "apply"))


# ── structure of a result ───────────────────────────────────────────────────

_Key = tuple[str, int | None, tuple[tuple[str, str], ...]]


def _key(se: "SolutionEvent") -> _Key:
    return (
        se.event_ref,
        se.duration,
        tuple((r.role, r.resource_ref) for r in se.resources),
    )


def fingerprint(solution: Solution) -> tuple[object, ...]:
    """Everything a heuristic may not change in place, as a comparable value."""
    return (
        solution.instance_ref,
        id(solution.events),
        tuple(
            (id(se), se.event_ref, se.time_ref, se.duration, _key(se)[2])
            for se in solution.events
        ),
    )


def structure_error(instance: Instance, before: Solution, after: object) -> str | None:
    """Why `after` is not a valid candidate derived from `before`, or None.

    A heuristic only re-times events (resources are preassigned, the event
    split is fixed), so `after` must hold the same multiset of
    (event_ref, duration, resources) as `before`, in any order, and every
    time must be a legal start for its duration. Entries without a time in
    `before` (an event whose time the instance fixes) must stay without it.
    A start that is not legal but already appears in `before` for the same
    entry is tolerated: the constructor uses one when an event has no legal
    start at all. Never raises: a result too malformed to inspect is an
    error too."""
    if not isinstance(after, Solution):
        return f"apply returned {type(after).__name__}, not Solution"
    try:
        return _shape_error(before, after) or _time_error(instance, before, after)
    except Exception as exc:
        return f"malformed result: {type(exc).__name__}: {exc}"[:300]


def _shape_error(before: Solution, after: Solution) -> str | None:
    from src.model import SolutionEvent, SolutionEventResource

    if after.instance_ref != before.instance_ref:
        return "instance_ref changed"
    if not isinstance(after.events, list) or not all(
        isinstance(se, SolutionEvent)
        and isinstance(se.resources, list)
        and all(isinstance(r, SolutionEventResource) for r in se.resources)
        for se in after.events
    ):
        return "solution.events must be a list of SolutionEvent"
    refs_before = Counter(se.event_ref for se in before.events)
    refs_after = Counter(se.event_ref for se in after.events)
    if refs_before != refs_after:
        lost = sorted((refs_before - refs_after).elements())[:3]
        extra = sorted((refs_after - refs_before).elements())[:3]
        return f"events lost {lost} or duplicated {extra}"
    if Counter((se.event_ref, se.duration) for se in before.events) != Counter(
        (se.event_ref, se.duration) for se in after.events
    ):
        return "duration of an event changed"
    if Counter(map(_key, before.events)) != Counter(map(_key, after.events)):
        return "resources of an event changed (they are preassigned)"
    return None


def _time_error(instance: Instance, before: Solution, after: Solution) -> str | None:
    from src.evaluator_ref import valid_start_time_ids

    untimed_before = Counter(_key(se) for se in before.events if se.time_ref is None)
    untimed_after = Counter(_key(se) for se in after.events if se.time_ref is None)
    if untimed_before != untimed_after:
        return "time_ref set to None, or set on an event whose time is fixed"
    times_before: dict[_Key, set[str]] = {}
    for se in before.events:
        if se.time_ref is not None:
            times_before.setdefault(_key(se), set()).add(se.time_ref)
    for se in after.events:
        if se.time_ref is None:
            continue
        if not isinstance(se.time_ref, str) or not isinstance(se.duration, int):
            return f"time_ref/duration of {se.event_ref!r} have wrong types"
        legal = se.time_ref in valid_start_time_ids(instance, se.duration)
        if not legal and se.time_ref not in times_before.get(_key(se), set()):
            return (
                f"invalid start time {se.time_ref!r} for event {se.event_ref!r} "
                f"of duration {se.duration}"
            )
    return None


# ── layer 1 ─────────────────────────────────────────────────────────────────


class _ForbiddenNodeVisitor(ast.NodeVisitor):
    """Walks the AST and raises SyntaxError on forbidden constructs."""

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if not _import_allowed(alias.name, from_import=False):
                raise SyntaxError(f"import not allowed: {alias.name!r}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level != 0 or not _import_allowed(module, from_import=True):
            raise SyntaxError(f"import not allowed: {module!r}")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        dunder = node.id.startswith("__") and node.id.endswith("__")
        if node.id in _FORBIDDEN_NAMES or (dunder and node.id != "__name__"):
            raise SyntaxError(f"forbidden name: {node.id!r}")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("__") or node.attr in {"f_globals", "gi_frame"}:
            raise SyntaxError(f"forbidden attribute access: .{node.attr}")
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        # the guard in the solver loop stops a slow heuristic with an
        # exception outside the Exception hierarchy; these would catch it
        if node.type is None:
            raise SyntaxError("bare 'except:' not allowed, use 'except Exception:'")
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        for stmt in node.finalbody:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Return | ast.Break | ast.Continue):
                    raise SyntaxError(
                        "return/break/continue inside 'finally' not allowed"
                    )
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        raise SyntaxError("'global' not allowed")


def static_check(code: str, entry: str = "apply") -> dict[str, Any]:
    """Layer 1: parse + AST analysis. Returns {"ok": bool, "error": str}.
    `entry` is the top-level function the code must define."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return {"ok": False, "error": f"syntax error: {exc}"}

    top_level_funcs = [
        node.name for node in tree.body if isinstance(node, ast.FunctionDef)
    ]
    if entry not in top_level_funcs:
        return {"ok": False, "error": f"no top-level function named {entry!r} found"}

    try:
        _ForbiddenNodeVisitor().visit(tree)
    except SyntaxError as exc:
        return {"ok": False, "error": str(exc)}

    return {"ok": True, "error": ""}


# ── layer 2 ─────────────────────────────────────────────────────────────────


def run_checked(
    apply_fn: ApplyFn, instance: Instance, solution: Solution, seed: int, runs: int
) -> dict[str, Any]:
    """Call apply_fn `runs` times and check each result.

    Returns {"ok", "step", "error", "changed"}: step 2 for a crash or a
    result that is not a Solution, step 3 for a broken structure or a
    modified input; `changed` counts calls whose result differs from the
    input (a ValueError — "no move possible" — counts as unchanged)."""
    import pickle

    before = fingerprint(solution)
    instance_before = pickle.dumps(instance)
    key_before = sorted(
        (se.event_ref, se.time_ref or "", se.duration or 0) for se in solution.events
    )
    changed = 0
    for k in range(runs):
        rng = random.Random(seed + k)
        no_move = False
        try:
            result = apply_fn(solution, instance, rng)
        except ValueError:
            no_move = True
        except Exception:
            return {"ok": False, "step": 2, "error": traceback.format_exc()[-2000:]}
        if fingerprint(solution) != before:
            return {
                "ok": False,
                "step": 3,
                "error": "apply modified its input in place (use dataclasses.replace)",
            }
        if pickle.dumps(instance) != instance_before:
            return {"ok": False, "step": 3, "error": "apply modified the instance"}
        if no_move:
            continue
        error = structure_error(instance, solution, result)
        if error is not None:
            step = 2 if not isinstance(result, Solution) else 3
            return {"ok": False, "step": step, "error": error}
        key_after = sorted(
            (se.event_ref, se.time_ref or "", se.duration or 0) for se in result.events
        )
        changed += key_after != key_before
    return {"ok": True, "step": None, "error": "", "changed": changed}


def _subprocess_worker(
    code: str,
    instance_pickle: bytes,
    solution_pickle: bytes,
    result_queue: "multiprocessing.Queue[dict[str, Any]]",
    seed: int = 0,
    runs: int = SUBPROCESS_RUNS,
    entry: str = "apply",
) -> None:
    """Runs inside the child process.  Communicates via result_queue.

    `entry` is the function the code must define: "apply" (a heuristic) or
    "choose_fragment" / "choose_seeds" (LNS fragment or seed chooser,
    src.llm.fragment)."""
    try:
        import pickle

        instance: Instance = pickle.loads(instance_pickle)
        solution: Solution = pickle.loads(solution_pickle)
        try:
            fn = compile_function(code, "<llm_heuristic>", entry)
        except Exception:
            result_queue.put(
                {"ok": False, "step": 2, "error": traceback.format_exc()[-2000:]}
            )
            return
        if entry in ("choose_fragment", "choose_seeds"):
            from src.llm.fragment import MAX_FRAGMENT, MAX_SEEDS, run_checked_fragment

            max_len = MAX_SEEDS if entry == "choose_seeds" else MAX_FRAGMENT
            result_queue.put(
                run_checked_fragment(fn, instance, solution, seed, runs, max_len)
            )
        else:
            result_queue.put(run_checked(fn, instance, solution, seed, runs))
    except BaseException:
        result_queue.put(
            {"ok": False, "step": 2, "error": traceback.format_exc()[-2000:]}
        )


def subprocess_run(
    code: str,
    instance: Instance,
    solution: Solution,
    timeout_s: float | None = None,
    seed: int = 0,
    runs: int = SUBPROCESS_RUNS,
    entry: str = "apply",
) -> dict[str, Any]:
    """Layer 2: execute code in an isolated subprocess with a hard timeout.

    Returns {"ok": bool, "step": 2 | 3 | None, "error": str, "changed": int}.
    """
    import pickle

    if timeout_s is None:
        timeout_s = SUBPROCESS_TIMEOUT_S
    instance_pickle = pickle.dumps(instance)
    solution_pickle = pickle.dumps(solution)

    # forkserver on POSIX; Windows has no forkserver, so local development
    # there falls back to spawn (same isolation, slower start)
    method = (
        "forkserver"
        if "forkserver" in multiprocessing.get_all_start_methods()
        else "spawn"
    )
    ctx = multiprocessing.get_context(method)
    q: multiprocessing.Queue[dict[str, Any]] = ctx.Queue()
    proc = ctx.Process(
        target=_subprocess_worker,
        args=(code, instance_pickle, solution_pickle, q, seed, runs, entry),
        daemon=True,
    )
    proc.start()
    # read before join: a large result in the pipe would block the child's
    # exit and look like a timeout; poll so a crashed child is seen at once
    deadline = time.monotonic() + timeout_s
    result: dict[str, Any] | None = None
    while result is None and time.monotonic() < deadline:
        try:
            result = q.get(timeout=0.2)
        except queue.Empty:
            if not proc.is_alive():
                try:
                    result = q.get(timeout=1.0)
                except queue.Empty:
                    result = {
                        "ok": False,
                        "step": 2,
                        "error": f"subprocess exited with code {proc.exitcode}",
                    }
    if result is None:
        result = {"ok": False, "step": 2, "error": f"timeout after {timeout_s}s"}
    proc.join(timeout=1.0)
    if proc.is_alive():
        proc.kill()
        proc.join()
    return result
