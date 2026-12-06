"""Per-test state: the live tree, the pre-discovered plan and the open steps."""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from rich.live import Live
from rich.tree import Tree

from pytest_step_logger._render import Labels, StepRecord


def _soft_fail_count() -> int:
    """Number of pytest-check soft failures recorded so far (0 without it)."""
    try:
        from pytest_check import check_log
        return len(check_log.get_failures())
    except Exception:
        return 0


_PLACEHOLDER = re.compile(r"\{[^{}]*\}")


def _template_regex(template: str) -> Optional[re.Pattern]:
    """'Login as {user}' -> regex matching any formatted title, or None."""
    if not _PLACEHOLDER.search(template):
        return None
    parts = _PLACEHOLDER.split(template)
    return re.compile(".*?".join(re.escape(p) for p in parts) + r"\Z", re.DOTALL)


@dataclass
class OpenStep:
    key: object                       # allure uuid, or a code object
    title: str
    started: float
    node: Optional[Tree]              # None: hidden by --step-log-depth
    record: Optional[StepRecord]
    soft_before: int = field(default_factory=_soft_fail_count)

    @property
    def visible(self) -> bool:
        return self.node is not None


class Context:
    def __init__(self, name: str, labels: Labels, max_depth: int) -> None:
        self.name = name
        self.labels = labels
        self.max_depth = max_depth
        self.tree = Tree(labels.root_running(name))
        self.live: Optional[Live] = None
        self.setup_branch: Optional[Tree] = None
        self.teardown_branch: Optional[Tree] = None
        self.open: list[OpenStep] = []
        self.pending: dict[str, deque[Tree]] = {}
        self._pending_regex: dict[str, Optional[re.Pattern]] = {}
        self.records: list[StepRecord] = []           # test-body steps
        self.setup_records: list[StepRecord] = []     # fixture setups
        self.teardown_records: list[StepRecord] = []  # fixture teardowns
        self.setup_fixture_names: set[str] = set()
        self.td_segment_start: float = 0.0

    # ── display ──────────────────────────────────────────────────────────────

    def refresh(self) -> None:
        if self.live is not None:
            try:
                self.live.refresh()
            except Exception:
                pass                  # never break a test over the display

    # ── the pre-discovered plan ──────────────────────────────────────────────

    def add_pending(self, parent: Tree, title: str) -> Tree:
        node = parent.add(self.labels.pending(title))
        self.pending.setdefault(title, deque()).append(node)
        if title not in self._pending_regex:
            self._pending_regex[title] = _template_regex(title)
        return node

    def _take_pending(self, title: str) -> Optional[Tree]:
        queue = self.pending.get(title)
        if queue:
            return queue.popleft()
        # 'Login as {user}' was discovered; 'Login as bob' is what runs.
        for template, regex in self._pending_regex.items():
            if regex is not None and self.pending.get(template) and regex.match(title):
                return self.pending[template].popleft()
        return None

    # ── open / close steps ───────────────────────────────────────────────────

    def _visible_parent(self) -> Optional[OpenStep]:
        for step in reversed(self.open):
            if step.visible:
                return step
        return None

    def depth(self) -> int:
        return sum(1 for s in self.open if s.visible)

    def open_step(self, key: object, title: str) -> OpenStep:
        started = time.monotonic()
        if self.max_depth and self.depth() >= self.max_depth:
            step = OpenStep(key, title, started, node=None, record=None)
            self.open.append(step)
            return step

        parent = self._visible_parent()
        node = self._take_pending(title)
        if node is None:
            node = (parent.node if parent else self.tree).add(self.labels.pending(title))
        node.label = self.labels.running(title, started)

        record = StepRecord(title=title)
        (parent.record.children if parent else self.records).append(record)

        step = OpenStep(key, title, started, node=node, record=record)
        self.open.append(step)
        self.refresh()
        return step

    def find_open(self, key: object) -> Optional[OpenStep]:
        for step in reversed(self.open):
            if step.key is key or step.key == key:
                return step
        return None

    def close_step(self, step: OpenStep, status: str) -> None:
        """status: passed | failed | skipped.  Soft failures turn it red."""
        # Steps still open above this one exited without being seen to return.
        while self.open and self.open[-1] is not step:
            self._finish(self.open.pop(), "failed" if status == "failed" else "passed")
        if self.open:
            self.open.pop()
        self._finish(step, status)
        self.refresh()

    def _finish(self, step: OpenStep, status: str) -> None:
        if status == "passed" and _soft_fail_count() > step.soft_before:
            status = "failed"
        if not step.visible:
            return
        elapsed = time.monotonic() - step.started
        step.record.elapsed = elapsed
        step.record.status = status
        step.node.label = self.labels.done(step.title, status, elapsed)
