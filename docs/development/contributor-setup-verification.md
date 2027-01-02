# Database-free contributor setup verification

This report records the public preview checks from issue #3. The commands ran from the repository
root and did not require database credentials or a live database.

The run used an existing local checkout; a separately created clean clone was not verified.

## Environment

- OS: Fedora Linux 45 Workstation, x86_64
- `uv`: 0.14.0
- System `python3`: 3.15.3
- Project interpreter used by pytest: Python 3.14.11

The project requires Python 3.14 (`requires-python = ">=3.14,<3.15"`), so `uv` used its Python
3.14 project environment. `uv python install 3.14` reported that Python 3.14 was already installed.

## Commands and results

```text
uv --version
python3 --version
uv python install 3.14
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest tests/unit tests/architecture
```

- `uv sync --locked`: passed; resolved 75 packages and checked 70 packages.
- `uv run ruff check .`: passed; all checks passed.
- `uv run ruff format --check .`: passed; 165 files already formatted.
- `uv run pyright`: passed; 0 errors, 0 warnings, 0 informations.
- `uv run pytest tests/unit tests/architecture`: passed; 987 passed in 113.89 seconds.

An initial attempt to run `deactivate` returned `command not found`; it did not prevent the
subsequent `uv` commands from passing. The `uv run` commands used the project environment.
