# Contributing to json-trunc-heal

Thank you for contributing to **json-trunc-heal**!

## Development Setup

Requires Python `>=3.10`. Use an isolated virtual environment:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Running Local Verification

```powershell
$env:PYTHONUTF8 = "1"
.venv\Scripts\ruff.exe check src tests
.venv\Scripts\ruff.exe format --check src tests
.venv\Scripts\mypy.exe --strict src tests
.venv\Scripts\pytest.exe --cov=src/json_trunc_heal --cov-report=term-missing --cov-fail-under=90
.venv\Scripts\pip-audit.exe --local --skip-editable
```

## Adding or Refining a Repair Rule

1. Keep every repair deterministic and traceable to a rule code (`JTH001`–`JTH008`) with an accurate character offset.
2. Never silently fabricate JSON when the input contains no JSON structure.
3. Add regression tests in `tests/` covering both normal and `--strict` / `--check` behavior, plus secret-redaction guarantees.
4. Keep runtime dependencies at **zero** (Python standard library only).
