"""Terminal output: console creation, glyphs, labels and record trees."""

from __future__ import annotations

import io
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

from rich.console import Console
from rich.text import Text
from rich.tree import Tree


# ── Terminal handle ───────────────────────────────────────────────────────────
#
# pytest's output capture redirects file descriptor 1 while setup, call and
# teardown run, so anything a live display writes to stdout in that window is
# swallowed and later dumped under "Captured stdout call".  This module is
# imported while pytest loads its plugins, before capture starts, so a
# duplicate of fd 1 taken here still points at the real terminal.

def _grab_terminal() -> Optional[io.TextIOBase]:
    stream = sys.__stdout__
    if stream is None:
        return None
    try:
        fd = os.dup(stream.fileno())
        return os.fdopen(
            fd, "w",
            encoding=stream.encoding or "utf-8",
            errors="replace",          # never crash on an unencodable glyph
            buffering=1,
        )
    except (OSError, ValueError, AttributeError, io.UnsupportedOperation):
        return stream


_TERMINAL = _grab_terminal()


def make_console() -> Console:
    return Console(file=_TERMINAL, highlight=False)


# ── Glyphs ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Glyphs:
    pending: str
    running: str
    passed: str
    failed: str
    skipped: str
    spinner: str


UNICODE = Glyphs("○", "▶", "✔", "✘", "⊘", "dots")
ASCII = Glyphs("o", ">", "+", "x", "-", "line")


def pick_glyphs(console: Console) -> Glyphs:
    """Unicode glyphs only when the terminal encoding can represent them."""
    encoding = (console.encoding or "").lower().replace("-", "")
    return UNICODE if encoding.startswith("utf") else ASCII


# ── Labels ────────────────────────────────────────────────────────────────────

class Labels:
    def __init__(self, glyphs: Glyphs) -> None:
        self.g = glyphs

    def pending(self, title: str) -> Text:
        return Text.assemble((f"{self.g.pending} ", "dim white"), (title, "dim white"))

    def running(self, title: str, started: float) -> "_RunningLabel":
        return _RunningLabel(self.g.running, title, started)

    def done(self, title: str, status: str, elapsed: float) -> Text:
        if status == "failed":
            return Text.assemble((f"{self.g.failed} ", "bold red"), (title, "red"),
                                 (f"  {elapsed:.2f}s", "dim red"))
        if status == "skipped":
            return Text.assemble((f"{self.g.skipped} ", "bold yellow"), (title, "yellow"),
                                 (f"  {elapsed:.2f}s", "dim"))
        if status == "passed":
            return Text.assemble((f"{self.g.passed} ", "bold green"), (title, "green"),
                                 (f"  {elapsed:.2f}s", "dim"))
        return self.pending(title)

    def root_running(self, name: str) -> Text:
        return Text(f"{self.g.running} {name}", style="bold blue")

    def root(self, name: str, status: str) -> Text:
        if status == "passed":
            return Text.assemble((f"{self.g.passed} ", "bold green"), (name, "bold green"))
        if status == "failed":
            return Text.assemble((f"{self.g.failed} ", "bold red"), (name, "bold red"))
        return Text.assemble((f"{self.g.skipped} ", "bold yellow"), (name, "bold yellow"))

    @staticmethod
    def section(title: str) -> Text:
        return Text(title, style="dim italic")


class _RunningLabel:
    """A running step: re-rendered on every live refresh, so its timer ticks."""

    def __init__(self, glyph: str, title: str, started: float) -> None:
        self.glyph, self.title, self.started = glyph, title, started

    def __rich__(self) -> Text:
        elapsed = time.monotonic() - self.started
        return Text.assemble((f"{self.glyph} ", "bold yellow"), (self.title, "yellow"),
                             (f"  {elapsed:.1f}s", "dim yellow"))


# ── Step records (JSON-safe, survive the xdist wire protocol) ─────────────────

@dataclass
class StepRecord:
    title: str
    elapsed: float = 0.0
    status: str = "pending"            # pending | passed | failed | skipped
    children: list["StepRecord"] = field(default_factory=list)


def records_to_json(records: list[StepRecord]) -> list[dict]:
    return [
        {"title": r.title, "elapsed": r.elapsed, "status": r.status,
         "children": records_to_json(r.children)}
        for r in records
    ]


def records_from_json(data: list[dict]) -> list[StepRecord]:
    return [
        StepRecord(title=d["title"], elapsed=d["elapsed"], status=d["status"],
                   children=records_from_json(d.get("children", [])))
        for d in data
    ]


def build_tree(labels: Labels, name: str, status: str,
               setup: list[StepRecord], steps: list[StepRecord],
               teardown: list[StepRecord]) -> Tree:
    """Build a Rich Tree from records (used by the xdist controller)."""
    tree = Tree(labels.root(name, status))
    if setup:
        branch = tree.add(labels.section("setup"))
        for r in setup:
            _add_record(labels, branch, r)
    for r in steps:
        _add_record(labels, tree, r)
    if teardown:
        branch = tree.add(labels.section("teardown"))
        for r in teardown:
            _add_record(labels, branch, r)
    return tree


def _add_record(labels: Labels, parent: Tree, r: StepRecord) -> None:
    node = parent.add(labels.done(r.title, r.status, r.elapsed))
    for child in r.children:
        _add_record(labels, node, child)
