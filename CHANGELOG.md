# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-06

### Fixed
- Coverage is no longer lost with `--step-log`. Plain-function steps are now
  tracked with `sys.monitoring` on Python 3.12+, which runs beside coverage.py
  and debuggers. On 3.11 the tracer chains to the trace function that was
  already installed instead of replacing it.
- Allure steps with placeholders (`@allure.step("Login as {user}")`) now
  complete the planned node instead of leaving a grey `○ Login as {user}`
  node next to a duplicate.
- Live updates are no longer swallowed by pytest's output capture (they used
  to appear only with `-s`, and on failure ended up under "Captured stdout").
- Under pytest-xdist, the step payload is removed from the report before
  junitxml and other reporters see it, so JUnit XML no longer gets a JSON
  `<property>` per test.
- No more INTERNALERROR on terminals whose encoding can't show the symbols
  (e.g. cp1252 on Windows): ASCII symbols are used instead, and display
  errors can no longer break a test run.
- pytest's own `.`/`PASSED` progress output no longer interleaves with the trees.
- Names that pytest's assertion rewriting loads (`assert helper() == 3`) no
  longer add duplicate planned steps.

### Added
- Plain-function steps are found outside the test file: helper modules and
  page-object methods anywhere under `testpaths` (or the rootdir), including
  `module.func()`, `Class.method()` and `self.method()` calls in the plan.
- `step_log_paths` ini option to choose which directories count as steps.
- `--step-log-mode auto|allure|plain` and `--step-log-depth N`.
- Running steps show a live elapsed-time counter.
- Steps that call `pytest.skip()` are shown as skipped (`⊘`).
- Test suite (pytester) and CI on Linux and Windows, Python 3.11–3.14;
  publishing now waits for the tests.

### Changed
- Example tests moved from the package to `examples/`, so they no longer ship
  in the wheel.

## [0.1.0] - 2026-03-11

### Added
- Initial release: live Rich step trees for allure and plain-function steps,
  fixture setup/teardown branches, pytest-check soft assertions, xdist support.

[0.2.0]: https://github.com/Slaaayer/pytest-step-logger/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Slaaayer/pytest-step-logger/releases/tag/v0.1.0
