# Agent Guidelines for demo1

## Project Overview

Minimal Python demo. Entry point is `demo1.py`. Python 3.14+, dependency management with `uv`.

All commands below run from the `demo1/` directory.

## Commands

### Run
- Run: `uv run demo1.py`

### Code Quality
- **Lint**: `uv run ruff check .`
- **Format check**: `uv run ruff format --check .` (check only, do not auto-format)
- **Type check**: `uv run ty check`
- **Full check**: `uv run ruff check . && uv run ty check` — must pass before committing

## Code Style

- Follow PEP 8; keep code simple and maintainable.
- All functions and methods must have full type annotations (parameters and return types).
- All ty diagnostics must be resolved before committing.
- Fix all ruff findings; keep code ruff-format clean.
