"""Which functions are steps, the ahead-of-time plan, and call tracking.

Two tracking backends feed the same Context:

* Python >= 3.12: ``sys.monitoring`` with its own tool id.  It runs beside
  coverage.py, debuggers and profilers instead of replacing them.
* Python 3.11: ``sys.settrace``, chained to whatever trace function was
  already installed (coverage.py's tracer, a debugger) so it keeps working.
"""

from __future__ import annotations

import dis
import fnmatch
import inspect
import os
import sys
import threading
from pathlib import Path
from types import CodeType, FunctionType
from typing import Iterator, Optional

from pytest_step_logger._context import Context

_NON_STEP_FLAGS = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR


def _skip_status(exc: object) -> bool:
    """True for pytest.skip() / pytest.xfail() outcomes."""
    try:
        from _pytest.outcomes import Skipped, XFailed
        return isinstance(exc, (Skipped, XFailed))
    except Exception:
        return False


def _status_for(exc: object) -> str:
    if exc is None:
        return "passed"
    return "skipped" if _skip_status(exc) else "failed"


# ── allure helpers ────────────────────────────────────────────────────────────

def allure_title(func: object) -> Optional[str]:
    """The raw title template of an @allure.step-decorated function."""
    if not callable(func) or not hasattr(func, "__wrapped__"):
        return None
    for cell in getattr(func, "__closure__", None) or []:
        try:
            val = cell.cell_contents
        except ValueError:
            continue
        title = getattr(val, "title", None)
        if isinstance(title, str):
            return title
    return None


def _unwrap(obj: object) -> object:
    if isinstance(obj, (staticmethod, classmethod)):
        obj = obj.__func__
    obj = getattr(obj, "__func__", obj)          # bound methods
    return inspect.unwrap(obj) if callable(obj) else obj


def _resolve_qualname(globs: dict, qualname: str) -> object:
    parts = qualname.split(".")
    if "<locals>" in parts:
        return None
    obj = globs.get(parts[0])
    for part in parts[1:]:
        if obj is None:
            return None
        try:
            obj = inspect.getattr_static(obj, part)
        except AttributeError:
            return None
    return obj


def title_for(code: CodeType) -> str:
    return code.co_qualname.replace(".<locals>.", ".")


# ── what counts as a step ─────────────────────────────────────────────────────

class StepFilter:
    """Decides whether a function is a plain (non-allure) step.

    A step is a public, non-generator function defined under one of the step
    paths, outside the interpreter and installed packages, and not itself a
    test function.  Allure-decorated functions are left to the allure hooks.
    """

    def __init__(self, paths: list[Path], test_prefixes: list[str], skip_allure: bool) -> None:
        self._paths = [os.path.normcase(str(p.resolve())) + os.sep for p in paths]
        excluded = {sys.prefix, sys.base_prefix, sys.exec_prefix,
                    str(Path(__file__).resolve().parent)}
        self._excluded = [os.path.normcase(str(Path(p).resolve())) + os.sep
                          for p in excluded if p]
        self._test_patterns = test_prefixes or ["test"]
        self._skip_allure = skip_allure
        self._file_cache: dict[str, bool] = {}
        self._code_cache: dict[CodeType, bool] = {}

    def add_paths(self, paths: list[Path]) -> None:
        """Add step directories.  Call before any test runs: decisions are cached."""
        for p in paths:
            norm = os.path.normcase(str(p.resolve())) + os.sep
            if not any(norm.startswith(existing) for existing in self._paths):
                self._paths.append(norm)
        self._file_cache.clear()
        self._code_cache.clear()

    def _user_file(self, filename: str) -> bool:
        hit = self._file_cache.get(filename)
        if hit is None:
            path = os.path.normcase(os.path.abspath(filename))
            hit = (
                not filename.startswith("<")         # <frozen os>, <string>
                and any(path.startswith(p) for p in self._paths)
                and not any(path.startswith(p) for p in self._excluded)
                and "site-packages" not in path
                and "dist-packages" not in path
            )
            self._file_cache[filename] = hit
        return hit

    def _is_test_name(self, name: str) -> bool:
        for pattern in self._test_patterns:
            if any(c in pattern for c in "*?["):
                if fnmatch.fnmatch(name, pattern):
                    return True
            elif name.startswith(pattern):
                return True
        return False

    def is_step(self, code: CodeType, globs: Optional[dict]) -> bool:
        hit = self._code_cache.get(code)
        if hit is None:
            name = code.co_name
            hit = (
                not name.startswith(("_", "<"))
                and not code.co_flags & _NON_STEP_FLAGS
                and not self._is_test_name(name)
                and self._user_file(code.co_filename)
                and not (self._skip_allure and globs is not None
                         and self._is_allure_code(code, globs))
            )
            self._code_cache[code] = hit
        return hit

    @staticmethod
    def _is_allure_code(code: CodeType, globs: dict) -> bool:
        obj = _resolve_qualname(globs, code.co_qualname)
        if obj is None or allure_title(getattr(obj, "__func__", obj)) is None:
            return False
        inner = _unwrap(obj)
        return getattr(inner, "__code__", None) is code


# ── ahead-of-time plan (static bytecode walk) ─────────────────────────────────

_ATTR_OPS = {"LOAD_ATTR", "LOAD_METHOD"}


def _is_call_load(ins: dis.Instruction) -> bool:
    """Whether this load pushes a callable that is about to be called.

    CPython sets the low bit of LOAD_GLOBAL (3.11+) and LOAD_ATTR (3.12+)
    when the value is loaded for a call; 3.11 uses LOAD_METHOD for method
    calls.  This skips names that are only referenced, e.g. the ones pytest's
    assertion rewriting loads to build failure messages.
    """
    if ins.opname == "LOAD_METHOD":
        return True
    if ins.opname == "LOAD_GLOBAL" or (ins.opname == "LOAD_ATTR" and sys.version_info >= (3, 12)):
        return bool((ins.arg or 0) & 1)
    return False


def _call_targets(code: CodeType, globs: dict, cls: Optional[type]) -> Iterator[tuple[object, Optional[type]]]:
    """Callables referenced by `code`, resolved statically, in bytecode order.

    Resolves ``func``, ``module.func``, ``Class.method`` and, inside a method,
    ``self.method`` / ``cls.method``.  Calls through instance attributes
    (``self.page.login()``) cannot be resolved ahead of time; they still show
    up in the live tree when they run.
    """
    try:
        instrs = list(dis.get_instructions(code))
    except Exception:
        return
    for i, ins in enumerate(instrs):
        if ins.opname == "LOAD_GLOBAL" and isinstance(ins.argval, str):
            obj = globs.get(ins.argval)
            owner: Optional[type] = None
        elif (ins.opname.startswith("LOAD_FAST") and cls is not None
              and ins.argval in ("self", "cls")):
            obj, owner = cls, cls
        else:
            continue
        j = i + 1
        last = ins
        while obj is not None and j < len(instrs) and instrs[j].opname in _ATTR_OPS:
            last = instrs[j]
            if isinstance(obj, type):
                owner = obj
            try:
                obj = inspect.getattr_static(obj, instrs[j].argval)
            except (AttributeError, TypeError):
                obj = None
            j += 1
        if obj is not None and obj is not cls and _is_call_load(last):
            yield obj, owner


def discover(ctx: Context, func: FunctionType, cls: Optional[type],
             mode: str, step_filter: StepFilter) -> str:
    """Pre-build grey nodes for the steps `func` will call.

    Returns the tracking mode for this test: 'allure' when allure steps were
    found (or forced), otherwise 'plain'.
    """
    if mode in ("auto", "allure"):
        _walk_allure(ctx, func, cls, ctx.tree, 0, set())
        if ctx.pending or mode == "allure":
            return "allure"
    _walk_plain(ctx, func, cls, ctx.tree, 0, set(), step_filter)
    return "plain"


def _walk_allure(ctx: Context, func: object, cls: Optional[type], parent, depth: int, seen: set) -> None:
    inner = _unwrap(func)
    code = getattr(inner, "__code__", None)
    if code is None or code in seen:
        return
    seen.add(code)
    for obj, owner in _call_targets(code, getattr(inner, "__globals__", {}), cls):
        title = allure_title(getattr(obj, "__func__", obj))
        if title is not None:
            if ctx.max_depth and depth >= ctx.max_depth:
                continue
            node = ctx.add_pending(parent, title)
            _walk_allure(ctx, obj, owner, node, depth + 1, seen)
        elif isinstance(_unwrap(obj), FunctionType):
            # A plain helper may call allure steps: look inside without a node.
            _walk_allure(ctx, obj, owner, parent, depth, seen)


def _walk_plain(ctx: Context, func: object, cls: Optional[type], parent, depth: int,
                seen: set, step_filter: StepFilter) -> None:
    inner = _unwrap(func)
    code = getattr(inner, "__code__", None)
    if code is None or code in seen:
        return
    seen.add(code)
    for obj, owner in _call_targets(code, getattr(inner, "__globals__", {}), cls):
        target = _unwrap(obj)
        tcode = getattr(target, "__code__", None)
        if not isinstance(target, FunctionType) or tcode is None:
            continue
        if not step_filter.is_step(tcode, getattr(target, "__globals__", None)):
            continue
        if ctx.max_depth and depth >= ctx.max_depth:
            continue
        node = ctx.add_pending(parent, title_for(tcode))
        _walk_plain(ctx, target, owner, node, depth + 1, seen, step_filter)


# ── live call tracking ────────────────────────────────────────────────────────

class _Tracker:
    """Turns function start/end events into open/close steps on a Context."""

    def __init__(self, ctx: Context, step_filter: StepFilter) -> None:
        self.ctx = ctx
        self.filter = step_filter
        self.thread = threading.get_ident()

    def start(self, code: CodeType) -> None:
        self.ctx.open_step(code, title_for(code))

    def end(self, code: CodeType, exc: object) -> None:
        step = self.ctx.find_open(code)
        if step is not None:
            self.ctx.close_step(step, _status_for(exc))


class _MonitoringBackend:
    """Python >= 3.12.  One tool id for the whole session."""

    def __init__(self) -> None:
        mon = sys.monitoring
        self.tool: Optional[int] = None
        for tool in (4, 3, 5, 2):
            if mon.get_tool(tool) is None:
                mon.use_tool_id(tool, "pytest-step-logger")
                self.tool = tool
                break
        if self.tool is None:
            raise RuntimeError("no free sys.monitoring tool id")
        self.tracker: Optional[_Tracker] = None
        E = mon.events
        mon.register_callback(self.tool, E.PY_START, self._on_start)
        mon.register_callback(self.tool, E.PY_RETURN, self._on_return)
        mon.register_callback(self.tool, E.PY_UNWIND, self._on_unwind)
        self._events = E.PY_START | E.PY_RETURN | E.PY_UNWIND

    def start(self, tracker: _Tracker) -> None:
        self.tracker = tracker
        sys.monitoring.set_events(self.tool, self._events)

    def stop(self) -> None:
        sys.monitoring.set_events(self.tool, 0)
        self.tracker = None

    def close(self) -> None:
        if self.tool is not None:
            sys.monitoring.set_events(self.tool, 0)
            sys.monitoring.free_tool_id(self.tool)
            self.tool = None

    # Whether a code object is a step never changes during a session, so a
    # non-step is DISABLEd for good: its events then cost nothing.

    def _on_start(self, code: CodeType, _offset: int):
        t = self.tracker
        if t is None or threading.get_ident() != t.thread:
            return None
        try:
            if not t.filter.is_step(code, sys._getframe(1).f_globals):
                return sys.monitoring.DISABLE
            t.start(code)
        except Exception:
            pass
        return None

    def _on_return(self, code: CodeType, _offset: int, _retval: object):
        t = self.tracker
        if t is None or threading.get_ident() != t.thread:
            return None
        try:
            if not t.filter.is_step(code, sys._getframe(1).f_globals):
                return sys.monitoring.DISABLE
            t.end(code, None)
        except Exception:
            pass
        return None

    def _on_unwind(self, code: CodeType, _offset: int, exc: BaseException):
        t = self.tracker
        if t is None or threading.get_ident() != t.thread:
            return None
        try:
            if t.filter.is_step(code, sys._getframe(1).f_globals):
                t.end(code, exc)
        except Exception:
            pass
        return None


class _SettraceBackend:
    """Python 3.11 (or no free monitoring tool id): chained sys.settrace."""

    def __init__(self) -> None:
        self.tracker: Optional[_Tracker] = None
        self._prev = None

    def start(self, tracker: _Tracker) -> None:
        self.tracker = tracker
        self._prev = sys.gettrace()
        sys.settrace(self._global)

    def stop(self) -> None:
        sys.settrace(self._prev)
        self._prev = None
        self.tracker = None

    def close(self) -> None:
        pass

    def _global(self, frame, event, arg):
        prev_local = None
        if self._prev is not None:
            prev_local = self._prev(frame, event, arg)
        t = self.tracker
        mine = False
        if t is not None and event == "call":
            try:
                if t.filter.is_step(frame.f_code, frame.f_globals):
                    t.start(frame.f_code)
                    mine = True
            except Exception:
                mine = False
        if not mine:
            return prev_local
        return self._local(t, prev_local)

    @staticmethod
    def _local(tracker: _Tracker, prev_local):
        exc = None

        def local(frame, event, arg):
            nonlocal prev_local, exc
            if prev_local is not None:
                prev_local = prev_local(frame, event, arg)
            try:
                if event == "exception":
                    exc = arg[1]
                elif event == "line" and exc is not None:
                    exc = None                       # caught inside the step
                elif event == "return":
                    tracker.end(frame.f_code, exc)
            except Exception:
                pass
            return local

        return local


def make_backend():
    if sys.version_info >= (3, 12):
        try:
            return _MonitoringBackend()
        except Exception:
            pass
    return _SettraceBackend()


def make_tracker(ctx: Context, step_filter: StepFilter) -> _Tracker:
    return _Tracker(ctx, step_filter)
