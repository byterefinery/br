# Agent Guidelines for ByteRefinery Agent (agent)

## Project Overview

Minimal async Python agent/harness.

## Commands

Python 3.14+, dependency management with `uv`.
All commands below run from the `agent/` directory.

### Code Quality
- **Lint**: `uv run ruff check .`
- **Format check**: `uv run ruff format --check .` (check only, do not auto-format)
- **Type check**: `uv run ty check`
- **Full check**: `uv run ruff check . && uv run ty check` — must pass before committing

### ty (type checker)
- Type-check with `uv run ty check` from `agent/`.
- All functions and methods must have full type annotations (parameters and return types), including `Async` tools and the agent loop.
- All ty diagnostics must be resolved before committing; do not suppress diagnostics unless genuinely unavoidable.

### Testing the harness
- When testing `harness.py`, always pass `-sid test` (e.g. `uv run harness.py -f demos/demo0/04_function_add.m -sid test`): the stable session id keeps the server-side LLM models hot-loaded (via the `x-session-affinity` header), so runs are fast.

### ruff (linter & formatter)
- Lint with `uv run ruff check .` from `agent/`; fix all findings.
- Format check with `uv run ruff format --check .`; keep code ruff-format clean.
- Line length is not enforced: never wrap/break long lines, even if a checker suggests it.
- Do not disable rules via `noqa` unless there is a concrete reason.
