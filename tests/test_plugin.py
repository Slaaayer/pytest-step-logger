"""End-to-end tests: each one runs pytest in a subprocess with the plugin."""

from __future__ import annotations

import pytest

pytest_plugins = "pytester"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("COLUMNS", "120")
    for var in ("FORCE_COLOR", "TTY_COMPATIBLE", "NO_COLOR", "PYTEST_ADDOPTS"):
        monkeypatch.delenv(var, raising=False)


def run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", *args)


def out(result: pytest.RunResult) -> str:
    return result.stdout.str()


# ── basics ────────────────────────────────────────────────────────────────────

def test_inactive_without_flag(pytester):
    pytester.makepyfile("""
        def step():
            pass
        def test_a():
            step()
    """)
    result = run(pytester)
    result.assert_outcomes(passed=1)
    assert "✔" not in out(result)
    result.stdout.fnmatch_lines(["test_inactive_without_flag.py .*"])


def test_plain_steps_pass_and_fail(pytester):
    pytester.makepyfile("""
        def step_one():
            pass
        def step_two():
            assert False, "boom"
        def test_a():
            step_one()
            step_two()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([
        "✘ test_a",
        "├── ✔ step_one  *s",
        "└── ✘ step_two  *s",
    ])


def test_progress_output_replaced_by_trees(pytester):
    pytester.makepyfile("""
        def test_a():
            pass
        def test_b():
            pass
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=2)
    text = out(result)
    assert "[100%]" not in text
    assert ".." not in text
    result.stdout.fnmatch_lines(["✔ test_a", "✔ test_b", "*2 passed*"])


def test_caught_exception_leaves_step_green(pytester):
    pytester.makepyfile("""
        def risky():
            try:
                raise ValueError("handled")
            except ValueError:
                pass
        def test_a():
            risky()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["└── ✔ risky  *s"])


def test_helper_used_in_assert_listed_once(pytester):
    pytester.makepyfile("""
        def compute():
            return 3
        def test_a():
            assert compute() == 3
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    assert out(result).count("compute") == 1


def test_skip_inside_step(pytester):
    pytester.makepyfile("""
        import pytest
        def maybe():
            pytest.skip("not today")
        def test_a():
            maybe()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(skipped=1)
    result.stdout.fnmatch_lines(["⊘ test_a", "└── ⊘ maybe  *s"])


def test_fixture_setup_and_teardown_sections(pytester):
    pytester.makepyfile("""
        import pytest
        @pytest.fixture
        def db():
            yield 1
        def test_a(db):
            pass
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([
        "✔ test_a",
        "├── setup",
        "│   └── ✔ db  *s",
        "└── teardown",
        "    └── ✔ db  *s",
    ])


# ── steps outside the test file ───────────────────────────────────────────────

def test_steps_in_page_objects_and_helper_modules(pytester):
    pytester.mkpydir("pages")
    pytester.makepyfile(**{
        "pages/login_page": """
            class LoginPage:
                def login(self):
                    self._fill()
                    self.submit()
                def _fill(self):
                    pass
                def submit(self):
                    pass
        """,
        "api_helpers": """
            def create_user():
                return {"name": "bob"}
        """,
        "test_flow": """
            import api_helpers
            from pages.login_page import LoginPage
            def test_flow():
                api_helpers.create_user()
                page = LoginPage()
                page.login()
        """,
    })
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([
        "✔ test_flow",
        "├── ✔ create_user  *s",
        "└── ✔ LoginPage.login  *s",
        "    └── ✔ LoginPage.submit  *s",
    ])
    assert "_fill" not in out(result)


def test_class_based_test_plans_self_calls(pytester):
    pytester.makepyfile("""
        class TestCheckout:
            def add_to_cart(self):
                pass
            def pay(self):
                pass
            def test_buy(self):
                self.add_to_cart()
                self.pay()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([
        "✔ test_buy",
        "├── ✔ TestCheckout.add_to_cart  *s",
        "└── ✔ TestCheckout.pay  *s",
    ])


def test_step_log_paths_limits_plain_steps(pytester):
    pytester.mkpydir("lib")
    pytester.makepyfile(**{
        "lib/app": """
            def internal():
                pass
        """,
        "tests/test_x": """
            from lib.app import internal
            def visible():
                internal()
            def test_a():
                visible()
        """,
    })
    pytester.makeini("[pytest]\nstep_log_paths = tests\n")
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["└── ✔ visible  *s"])
    assert "internal" not in out(result)


def test_test_file_outside_testpaths_still_shows_steps(pytester):
    pytester.makeini("[pytest]\ntestpaths = tests\n")
    pytester.makepyfile(**{"examples/test_demo": """
        def step():
            pass
        def test_a():
            step()
    """})
    result = run(pytester, "--step-log", "examples")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["└── ✔ step  *s"])


def test_depth_limit(pytester):
    pytester.makepyfile("""
        def inner():
            pass
        def outer():
            inner()
        def test_a():
            outer()
    """)
    result = run(pytester, "--step-log", "--step-log-depth", "1")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["└── ✔ outer  *s"])
    assert "inner" not in out(result)


# ── allure / pytest-check ─────────────────────────────────────────────────────

def test_allure_step_with_placeholder(pytester):
    pytest.importorskip("allure")
    pytester.makepyfile("""
        import allure
        @allure.step("Login as {user}")
        def login(user):
            pass
        @allure.step("Open cart")
        def open_cart():
            pass
        def test_a():
            login("bob")
            open_cart()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([
        "✔ test_a",
        "├── ✔ Login as 'bob'  *s",
        "└── ✔ Open cart  *s",
    ])
    assert "{user}" not in out(result)


def test_allure_with_block_in_plain_test(pytester):
    pytest.importorskip("allure")
    pytester.makepyfile("""
        import allure
        def helper():
            with allure.step("Inner block"):
                pass
        def test_a():
            helper()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([
        "└── ✔ helper  *s",
        "    └── ✔ Inner block  *s",
    ])


def test_soft_assertion_marks_step_failed(pytester):
    pytest.importorskip("pytest_check")
    pytester.makepyfile("""
        import pytest_check as check
        def verify():
            check.equal(1, 2)
        def test_a():
            verify()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["└── ✘ verify  *s"])


# ── compatibility ─────────────────────────────────────────────────────────────

def test_coverage_is_not_lost(pytester):
    pytest.importorskip("pytest_cov")
    pytester.makepyfile(**{
        "helpers": """
            def helper():
                x = 1
                y = 2
                return x + y
        """,
        "test_cov": """
            from helpers import helper
            def test_a():
                assert helper() == 3
        """,
    })
    result = run(pytester, "--step-log", "--cov=helpers", "--cov-report=term-missing")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["helpers.py * 100%*"])


def test_xdist_trees_and_clean_junit(pytester):
    pytest.importorskip("xdist")
    pytester.makepyfile("""
        def step():
            pass
        def test_a():
            step()
        def test_b():
            step()
    """)
    result = run(pytester, "--step-log", "-n", "2", "--junitxml=report.xml")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*✔ test_*", "*└── ✔ step  *s"])
    xml = (pytester.path / "report.xml").read_text(encoding="utf-8")
    assert "step_logger_records" not in xml


def test_non_utf8_terminal_falls_back_to_ascii(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    pytester.makepyfile("""
        def step():
            pass
        def test_a():
            step()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(passed=1)
    assert "INTERNALERROR" not in out(result)
    result.stdout.fnmatch_lines(["+ test_a", "*-- + step  *s"])


def test_live_display_bypasses_output_capture(pytester, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TTY_COMPATIBLE", "1")
    pytester.makepyfile("""
        def step():
            assert False
        def test_a():
            step()
    """)
    result = run(pytester, "--step-log")
    result.assert_outcomes(failed=1)
    assert "step" in out(result)
    assert "Captured stdout" not in out(result)
