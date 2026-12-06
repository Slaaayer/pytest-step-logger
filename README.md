# pytest-step-logger

Live, colour-coded step trees in your pytest terminal — powered by [Rich](https://github.com/Textualize/rich).

```
⟳ test_checkout
├── ✔ Create booking   3.01s
├── ▶ Call API         1.24s   ← running right now
└── ○ Validate response        ← pending
```

Steps transition in real time:

| Symbol | Colour | Meaning        |
|--------|--------|----------------|
| `○`    | grey   | Not yet reached |
| `▶`    | yellow | Currently running |
| `✔`    | green  | Passed          |
| `✘`    | red    | Failed          |
| `⊘`    | yellow | Skipped         |

---

## Features

- **Allure support**: step labels come from `@allure.step("label")` and `with allure.step(...)`, placeholders included (`"Login as {user}"` → `Login as 'bob'`).
- **Plain-function fallback**: without allure, the functions your test calls become the steps, including helper modules and page-object methods, not just functions in the test file.
- **Ahead-of-time tree**: steps appear as grey nodes *before* execution starts, so you see the plan upfront.
- **Soft-assertion aware**: failures from [pytest-check](https://github.com/okken/pytest-check) colour the step red even though no exception propagates.
- **Caught exceptions stay green**: a step that catches and handles an exception is not marked failed.
- **pytest-xdist support**: one spinner panel shows every running test with elapsed times; finished trees print above it.
- **Plays well with others**: coverage.py, debuggers, junitxml and pytest's output capture keep working. On terminals that can't show the symbols (e.g. cp1252), ASCII symbols are used.

---

## Installation

```bash
pip install pytest-step-logger
```

With optional integrations:

```bash
# allure + pytest-check + xdist all at once
pip install "pytest-step-logger[all]"

# individual extras
pip install "pytest-step-logger[allure]"
pip install "pytest-step-logger[check]"
pip install "pytest-step-logger[xdist]"
```

---

## Usage

Add `--step-log` to your pytest invocation:

```bash
pytest --step-log
```

Or make it permanent in `pyproject.toml` / `pytest.ini`:

```toml
[tool.pytest.ini_options]
addopts = "--step-log"
```

### With allure steps

```python
import allure

@allure.step("Create booking")
def create_booking():
    ...

@allure.step("Call API")
def call_api():
    ...

def test_checkout():
    create_booking()
    call_api()
```

### With plain functions (no allure)

```python
def create_booking():
    ...

def call_api():
    ...

def test_checkout():
    create_booking()
    call_api()
```

The plugin detects that the test uses no allure steps and falls back to function names.
Public functions defined under your `testpaths` (or the rootdir) and the folders of your test files count as steps: helpers,
API clients, page objects. Private functions (`_name`), generators and installed packages
are ignored.

```python
# pages/login_page.py
class LoginPage:
    def login(self, user):
        self.fill(user)
        self.submit()
```

```
✔ test_login
└── ✔ LoginPage.login   0.84s
    ├── ✔ LoginPage.fill     0.31s
    └── ✔ LoginPage.submit   0.52s
```

### Configuration

| Option | Default | Description |
|--------|---------|-------------|
| `--step-log` | off | Turn the plugin on. |
| `--step-log-mode` | `auto` | `allure`, `plain`, or `auto` (allure when the test uses allure steps). |
| `--step-log-depth N` | `0` | Show at most N levels of nested steps (`0` = unlimited). |
| `step_log_paths` (ini) | `testpaths` (else rootdir) + test file folders | Directories whose functions count as plain steps. |

If your project's own source code lives under the rootdir, point `step_log_paths` at your
test code so internal functions of the app under test don't show up as steps:

```toml
[tool.pytest.ini_options]
addopts = "--step-log"
step_log_paths = ["tests", "pages"]
```

### Parallel execution (pytest-xdist)

```bash
pytest --step-log -n auto
```

While tests run in parallel you see a live spinner panel:

```
  ⠋ test_checkout        2.3s
  ⠙ test_cancel_booking  1.1s
  ⠹ test_search          0.4s
```

As each test finishes its full step tree is printed above the panel.

---

## How it works

| Scenario | Step source | Display |
|----------|-------------|---------|
| Allure steps | `allure_commons` start/stop step hooks | Per-test `Live` tree |
| Plain functions, Python 3.12+ | `sys.monitoring` (own tool id, alongside coverage/debuggers) | Per-test `Live` tree |
| Plain functions, Python 3.11 | `sys.settrace`, chained to any existing tracer | Per-test `Live` tree |
| xdist worker | Same as above | None: records serialised into the report |
| xdist controller | Deserialised worker records | Persistent spinner + printed trees |

- The display writes to a handle on the real terminal taken before pytest starts capturing,
  so live updates show without `-s`. When output isn't a terminal (CI logs), each finished
  tree is printed once.
- pytest's per-test progress (`.` / `PASSED`) is hidden while `--step-log` is on, since the
  trees replace it. Counts and the final summary are unchanged.
- Under xdist, step records travel as JSON in `report.user_properties` and are removed on
  the controller before junitxml or other reporters see them.

---

## Requirements

- Python ≥ 3.11 (tested on 3.11–3.14, Linux and Windows)
- pytest ≥ 7.0
- rich ≥ 13.0

Optional:
- allure-pytest ≥ 2.13
- pytest-check ≥ 2.7.4
- pytest-xdist ≥ 3.8.0

---

## License

[MIT](LICENSE)
