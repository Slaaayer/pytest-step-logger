"""pytest_step_logger/plugin.py

Pytest plugin that renders test steps as a live Rich tree.

Execution modes
---------------
Sequential (no xdist)
  A rich.live.Live display spans the test (setup → call → teardown) when the
  output is a terminal; otherwise the finished tree is printed once.  It
  writes to a duplicate of the real terminal taken before pytest starts
  capturing, so live updates are never swallowed by output capture.

xdist worker process
  No display.  Steps and fixtures are recorded and JSON-serialised into the
  teardown report, which xdist ships to the controller.

xdist controller process
  One persistent Live display: a spinner row per running test, and each
  finished tree printed above it.  The payload is removed from the report
  before other plugins (junitxml, pytest-html) see it.

Step sources
------------
allure  — @allure.step functions and `with allure.step(...)` blocks, through
          the allure_commons plugin manager.
plain   — public functions defined under the step paths (default: testpaths,
          else rootdir, plus the test files' folders), tracked with sys.monitoring (3.12+) or a chained
          sys.settrace (3.11).

pytest's own per-test progress output (dots / PASSED) is suppressed while
--step-log is on, since the trees replace it; counts and the summary stay.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import pytest
from rich.live import Live
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from pytest_step_logger import _render
from pytest_step_logger._context import Context
from pytest_step_logger._render import Labels, StepRecord
from pytest_step_logger._tracking import (
    StepFilter, discover, make_backend, make_tracker, _status_for,
)

_PROP_KEY = "step_logger_records"

_INTERNAL_MODULES = frozenset({
    "_pytest", "pytest", "allure", "allure_pytest", "allure_commons",
    "pytest_check", "xdist", "pluggy", "pytest_cov", "pytest_step_logger",
})


# ── Session state ─────────────────────────────────────────────────────────────

class _State:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.enabled: bool = bool(config.getoption("--step-log", default=False))
        self.worker: bool = hasattr(config, "workerinput")
        self.mode: str = config.getoption("--step-log-mode", default="auto") or "auto"
        self.max_depth: int = max(0, int(config.getoption("--step-log-depth", default=0) or 0))
        self.console = _render.make_console()
        self.labels = Labels(_render.pick_glyphs(self.console))
        self.filter = StepFilter(
            paths=_step_paths(config),
            test_prefixes=list(config.getini("python_functions") or []),
            skip_allure=self.mode != "plain",
        )
        self.backend = None
        self.ctrl: Optional[_XdistController] = None
        self.ctx: Optional[Context] = None
        self.allure_active: bool = False

    @property
    def live_capable(self) -> bool:
        return self.console.is_terminal and not self.console.is_dumb_terminal

    def get_backend(self):
        if self.backend is None:
            self.backend = make_backend()
        return self.backend

    def prepare_terminal(self) -> None:
        """End pytest's partial line and flush it before we write."""
        tr = self.config.pluginmanager.get_plugin("terminalreporter")
        tw = getattr(tr, "_tw", None)
        if tw is None:
            return
        try:
            if tw.width_of_current_line:
                tw.line()
            tw.flush()
        except Exception:
            pass

    def print(self, renderable) -> None:
        try:
            self.prepare_terminal()
            self.console.print(renderable)
        except Exception:
            pass                       # never break a test run over display


_state: Optional[_State] = None


def _step_paths(config: pytest.Config) -> list[Path]:
    root = config.rootpath
    configured = config.getini("step_log_paths")
    if configured:
        return [Path(p) for p in configured]
    testpaths = config.getini("testpaths")
    if testpaths:
        return [root / p for p in testpaths]
    return [root]


# ── xdist controller display ──────────────────────────────────────────────────

class _RunningPanel:
    """Re-rendered on every refresh: spinners and elapsed times animate."""

    def __init__(self, running: dict[str, float], spinner: str) -> None:
        self._running = running
        self._spinner = spinner

    def __rich__(self) -> Table | Text:
        if not self._running:
            return Text("")
        tbl = Table.grid(padding=(0, 1))
        for nodeid, start in list(self._running.items()):
            tbl.add_row(
                Spinner(self._spinner, style="cyan"),
                Text(nodeid.split("::")[-1], style="bold blue"),
                Text(f" {time.monotonic() - start:.1f}s", style="dim"),
            )
        return tbl


class _XdistController:
    def __init__(self, state: _State) -> None:
        self._state = state
        self._running: dict[str, float] = {}
        self._outcomes: dict[str, str] = {}
        self.live: Optional[Live] = None
        if state.live_capable:
            state.prepare_terminal()
            self.live = Live(
                _RunningPanel(self._running, state.labels.g.spinner),
                console=state.console, refresh_per_second=4,
                redirect_stdout=False, redirect_stderr=False,
            )
            self.live.start(refresh=True)

    def test_started(self, nodeid: str) -> None:
        self._running[nodeid] = time.monotonic()

    def on_report(self, report: pytest.TestReport) -> None:
        payload = None
        if report.when == "teardown":
            # Take the payload out before junitxml / pytest-html record it.
            kept = []
            for key, value in report.user_properties:
                if key == _PROP_KEY:
                    payload = value
                else:
                    kept.append((key, value))
            report.user_properties = kept

        if report.when == "setup" and (report.failed or report.skipped):
            self._outcomes[report.nodeid] = "failed" if report.failed else "skipped"
        elif report.when == "call":
            self._outcomes[report.nodeid] = (
                "passed" if report.passed else "failed" if report.failed else "skipped"
            )
        elif report.when == "teardown":
            self._running.pop(report.nodeid, None)
            status = self._outcomes.pop(report.nodeid, "skipped")
            if report.failed:
                status = "failed"
            labels = self._state.labels
            name = report.nodeid.split("::")[-1]
            tree = Tree(labels.root(name, status))
            if payload:
                try:
                    data = json.loads(payload)
                    tree = _render.build_tree(
                        labels, name, status,
                        _render.records_from_json(data.get("setup", [])),
                        _render.records_from_json(data.get("steps", [])),
                        _render.records_from_json(data.get("teardown", [])),
                    )
                except Exception:
                    pass
            if self.live is not None:
                try:
                    self.live.console.print(tree)
                except Exception:
                    pass
            else:
                self._state.print(tree)

    def stop(self) -> None:
        if self.live is not None:
            try:
                self.live.stop()
            except Exception:
                pass


# ── Allure listener ───────────────────────────────────────────────────────────

def _register_allure_listener() -> None:
    try:
        import allure_commons
    except ImportError:
        return

    class _Listener:
        @allure_commons.hookimpl
        def start_step(self, uuid: str, title: str) -> None:
            st = _state
            if st is None or not st.allure_active or st.ctx is None:
                return
            try:
                st.ctx.open_step(uuid, title or "step")
            except Exception:
                pass

        @allure_commons.hookimpl
        def stop_step(self, uuid: str, exc_type, exc_val) -> None:
            st = _state
            if st is None or not st.allure_active or st.ctx is None:
                return
            try:
                step = st.ctx.find_open(uuid)
                if step is not None:
                    exc = exc_val if exc_val is not None else exc_type
                    st.ctx.close_step(step, _status_for(exc))
            except Exception:
                pass

    try:
        allure_commons.plugin_manager.register(_Listener(), name="pytest_step_logger")
    except Exception:
        pass


_register_allure_listener()


# ── Options ───────────────────────────────────────────────────────────────────

def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("step-log", "live step trees (pytest-step-logger)")
    group.addoption(
        "--step-log", action="store_true", default=False,
        help="Render test steps as a live Rich tree.",
    )
    group.addoption(
        "--step-log-mode", choices=("auto", "allure", "plain"), default="auto",
        help="Step source: allure steps, plain function calls, or auto "
             "(allure when the test uses allure steps). Default: auto.",
    )
    group.addoption(
        "--step-log-depth", type=int, default=0, metavar="N",
        help="Show at most N levels of nested steps (0 = unlimited).",
    )
    parser.addini(
        "step_log_paths", type="paths", default=[],
        help="Directories whose functions count as plain steps "
             "(default: testpaths, else rootdir, plus the folders of the "
             "collected test files).",
    )


# ── Session hooks ─────────────────────────────────────────────────────────────

def pytest_configure(config: pytest.Config) -> None:
    global _state
    _state = _State(config)


def pytest_unconfigure(config: pytest.Config) -> None:
    global _state
    if _state is not None:
        if _state.ctrl is not None:
            _state.ctrl.stop()
        if _state.backend is not None:
            try:
                _state.backend.close()
            except Exception:
                pass
    _state = None


def pytest_sessionstart(session: pytest.Session) -> None:
    st = _state
    if st is None or not st.enabled or st.worker:
        return
    # dsession is registered by xdist on the controller only when -n > 0
    # The trees replace pytest's progress percentages, which would otherwise
    # be printed between them.
    tr = session.config.pluginmanager.get_plugin("terminalreporter")
    if tr is not None and hasattr(tr, "_show_progress_info"):
        tr._show_progress_info = False
    if session.config.pluginmanager.has_plugin("dsession"):
        st.ctrl = _XdistController(st)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    st = _state
    if st is not None and st.ctrl is not None:
        st.ctrl.stop()
        st.ctrl = None


def pytest_collection_finish(session: pytest.Session) -> None:
    """Without step_log_paths, the folders of the collected test files count too.

    So a test file outside testpaths (examples/, a one-off path) still shows
    its steps.
    """
    st = _state
    if st is None or not st.enabled or session.config.getini("step_log_paths"):
        return
    st.filter.add_paths(sorted({Path(str(item.path)).parent for item in session.items}))


def pytest_runtest_logstart(nodeid: str, location: tuple) -> None:
    st = _state
    if st is not None and st.ctrl is not None:
        st.ctrl.test_started(nodeid)


@pytest.hookimpl(hookwrapper=True)
def pytest_report_teststatus(report, config):
    """Blank pytest's per-test letter/word: the step trees replace it."""
    outcome = yield
    st = _state
    if st is None or not st.enabled or st.worker:
        return
    if not isinstance(report, pytest.TestReport):
        return
    result = outcome.get_result()
    if result:
        outcome.force_result((result[0], "", ""))


# ── Per-test hooks ────────────────────────────────────────────────────────────

@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item):
    """Create the per-test context and start the live display.

    tryfirst makes this wrapper the outermost one, so the display starts
    before pytest resumes output capture for the setup phase.
    """
    st = _state
    if st is None or not st.enabled or st.ctrl is not None:
        yield
        return

    st.ctx = Context(item.name, st.labels, st.max_depth)
    if not st.worker and st.live_capable:
        try:
            st.prepare_terminal()
            live = Live(st.ctx.tree, console=st.console, refresh_per_second=8,
                        redirect_stdout=False, redirect_stderr=False)
            live.start(refresh=True)
            st.ctx.live = live
        except Exception:
            st.ctx.live = None
    yield


def _is_internal_fixture(fixturedef) -> bool:
    module: str = getattr(getattr(fixturedef, "func", None), "__module__", "") or ""
    return module.split(".")[0] in _INTERNAL_MODULES or fixturedef.argname.startswith("_")


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    """Track fixture setup timing."""
    st = _state
    ctx = st.ctx if st is not None else None
    if ctx is None or st.ctrl is not None or _is_internal_fixture(fixturedef):
        yield
        return

    name = fixturedef.argname
    if ctx.setup_branch is None:
        ctx.setup_branch = ctx.tree.add(st.labels.section("setup"))
    t0 = time.monotonic()
    node = ctx.setup_branch.add(st.labels.running(name, t0))
    record = StepRecord(title=name)
    ctx.setup_records.append(record)
    ctx.refresh()

    outcome = yield

    elapsed = time.monotonic() - t0
    failed = outcome.excinfo is not None
    record.elapsed = elapsed
    record.status = "failed" if failed else "passed"
    node.label = st.labels.done(name, record.status, elapsed)
    if not failed:
        ctx.setup_fixture_names.add(name)
    ctx.refresh()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item):
    """Record the teardown start so per-fixture elapsed times are accurate."""
    st = _state
    if st is not None and st.ctx is not None:
        st.ctx.td_segment_start = time.monotonic()
    yield


def pytest_fixture_post_finalizer(fixturedef, request) -> None:
    """Record function-scoped yield-fixture teardowns."""
    import inspect

    st = _state
    ctx = st.ctx if st is not None else None
    if ctx is None or st.ctrl is not None or _is_internal_fixture(fixturedef):
        return
    if fixturedef.scope != "function" or not inspect.isgeneratorfunction(fixturedef.func):
        return
    if fixturedef.argname not in ctx.setup_fixture_names:
        return
    # Discard so the duplicate finish() pytest performs is ignored.
    ctx.setup_fixture_names.discard(fixturedef.argname)

    elapsed = time.monotonic() - ctx.td_segment_start
    ctx.td_segment_start = time.monotonic()
    if ctx.teardown_branch is None:
        ctx.teardown_branch = ctx.tree.add(st.labels.section("teardown"))
    ctx.teardown_records.append(
        StepRecord(title=fixturedef.argname, elapsed=elapsed, status="passed"))
    ctx.teardown_branch.add(st.labels.done(fixturedef.argname, "passed", elapsed))
    ctx.refresh()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    """Discover the plan, then track steps while the test body runs."""
    st = _state
    ctx = st.ctx if st is not None else None
    if ctx is None or st.ctrl is not None:
        yield
        return

    func = getattr(item, "function", None)
    mode = "allure" if st.mode == "allure" else "plain"
    if func is not None:
        try:
            mode = discover(ctx, func, getattr(item, "cls", None), st.mode, st.filter)
        except Exception:
            pass
        ctx.refresh()

    backend = None
    st.allure_active = mode == "allure" or st.mode == "auto"
    if mode == "plain" and func is not None:
        try:
            backend = st.get_backend()
            backend.start(make_tracker(ctx, st.filter))
        except Exception:
            backend = None
    try:
        yield
    finally:
        if backend is not None:
            try:
                backend.stop()
            except Exception:
                pass
        st.allure_active = False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call):
    outcome = yield
    # Workers serialise all records in the teardown report, the last one.
    st = _state
    if st is None or not st.enabled or not st.worker or st.ctx is None or call.when != "teardown":
        return
    try:
        report = outcome.get_result()
        payload = {
            "setup": _render.records_to_json(st.ctx.setup_records),
            "steps": _render.records_to_json(st.ctx.records),
            "teardown": _render.records_to_json(st.ctx.teardown_records),
        }
        report.user_properties.append((_PROP_KEY, json.dumps(payload)))
    except Exception:
        pass


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # tryfirst: runs before junitxml / the terminal reporter see the report.
    st = _state
    if st is None or not st.enabled:
        return

    if st.ctrl is not None:
        st.ctrl.on_report(report)
        return

    ctx = st.ctx
    if ctx is None:
        return

    if report.when == "call" or (report.when == "setup" and (report.failed or report.skipped)):
        status = "passed" if report.passed else "failed" if report.failed else "skipped"
        ctx.tree.label = st.labels.root(ctx.name, status)
        ctx.refresh()

    elif report.when == "teardown":
        if report.failed:
            ctx.tree.label = st.labels.root(ctx.name, "failed")
        if ctx.live is not None:
            try:
                ctx.live.update(ctx.tree, refresh=True)
                ctx.live.stop()
            except Exception:
                pass
        elif not st.worker:
            st.print(ctx.tree)
        st.ctx = None
