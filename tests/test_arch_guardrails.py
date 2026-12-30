"""Mechanical architecture guardrails preventing regression in module sizes, 3-axis SSOT, and Zero-DB rules."""

from __future__ import annotations

import ast
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_ROOT = REPO_ROOT / "backend"
TESTS_ROOT = REPO_ROOT / "tests"

# Refactored / newly created backend packages must stay <= 550 soft ceiling (<= 650 hard ceiling)
SOFT_LINE_LIMIT = 550
HARD_LINE_LIMIT = 650

# Legacy unsplit files frozen against unchecked growth until future dedicated refactors
LEGACY_LINE_CEILINGS: dict[str, int] = {
    "backend/archive_engine.py": 2250,
    "backend/budget_manager.py": 2150,
    "backend/llm_search_client.py": 1350,
    "backend/config_utils.py": 650,
}

FORBIDDEN_DB_MODULES = {
    "sqlite3",
    "psycopg2",
    "psycopg",
    "pymysql",
    "mysql",
    "sqlalchemy",
    "pymongo",
    "asyncpg",
    "aiosqlite",
}

FORBIDDEN_SSOT_TOKENS = (
    r"\bVALID_BUS\b",
    r"\bBU_LABELS\b",
    r"\bOFFICIAL_DOMAINS\b",
    r'["\']STRATEGY_TECH["\']',
    r"\bload_recent_months\b",
)


def _strip_docstrings_and_comments(source: str) -> str:
    """Return executable Python source text with module/class/function docstrings and comments removed."""
    tree = ast.parse(source)
    docstring_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                start = node.body[0].lineno
                end = node.body[0].end_lineno or start
                docstring_lines.update(range(start, end + 1))

    kept: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        if lineno in docstring_lines:
            continue
        code_part = line.split("#", 1)[0]
        kept.append(code_part)
    return "\n".join(kept)


def test_refactored_backend_modules_respect_line_limits() -> None:
    """Every refactored/new backend module stays <= 550L soft ceiling (<= 650L hard ceiling); legacy monoliths stay frozen."""
    soft_violations: list[str] = []
    hard_violations: list[str] = []

    for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        line_count = sum(1 for _ in py_file.open("rb"))
        if rel in LEGACY_LINE_CEILINGS:
            ceiling = LEGACY_LINE_CEILINGS[rel]
            if line_count > ceiling:
                hard_violations.append(f"{rel}: {line_count}L > legacy frozen ceiling {ceiling}L")
            continue
        if line_count > HARD_LINE_LIMIT:
            hard_violations.append(f"{rel}: {line_count}L > hard limit {HARD_LINE_LIMIT}L")
        elif line_count > SOFT_LINE_LIMIT:
            soft_violations.append(f"{rel}: {line_count}L > soft limit {SOFT_LINE_LIMIT}L")

    assert not hard_violations, "Backend hard line-limit violations:\n" + "\n".join(hard_violations)
    assert not soft_violations, "Backend soft line-limit violations (<=550L):\n" + "\n".join(soft_violations)


def test_zero_hardcoded_taxonomy_enums_or_ghost_calls_in_backend() -> None:
    """Backend executable code must contain zero hardcoded VALID_BUS / OFFICIAL_DOMAINS / STRATEGY_TECH / load_recent_months."""
    violations: list[str] = []
    patterns = [re.compile(tok) for tok in FORBIDDEN_SSOT_TOKENS]

    for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        code_only = _strip_docstrings_and_comments(py_file.read_text(encoding="utf-8"))
        for pat in patterns:
            m = pat.search(code_only)
            if m:
                violations.append(f"{rel}: matched forbidden token `{m.group(0)}`")

    assert not violations, "SSOT / ghost-call violations detected:\n" + "\n".join(violations)


def test_zero_database_driver_imports_in_backend() -> None:
    """Enforce the Zero-DB architecture invariant: no SQL/NoSQL database driver imports anywhere in backend/."""
    violations: list[str] = []
    for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in FORBIDDEN_DB_MODULES:
                        violations.append(f"{rel}:{node.lineno} imports forbidden DB module `{top}`")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top in FORBIDDEN_DB_MODULES:
                    violations.append(f"{rel}:{node.lineno} imports from forbidden DB module `{top}`")

    assert not violations, "Zero-DB architecture violation:\n" + "\n".join(violations)


def test_domain_test_suite_layout_and_monolith_removed() -> None:
    """Verify the 6,144L monolith test_backend_core.py is gone and all 7 domain test modules + conftest exist."""
    assert not (TESTS_ROOT / "test_backend_core.py").exists()
    assert not (TESTS_ROOT / "test_phase2_kernels.py").exists()
    expected = [
        "conftest.py",
        "test_storage_contract.py",
        "test_security_ssrf.py",
        "test_taxonomy_recluster.py",
        "test_task_runner_budget.py",
        "test_collector_archive.py",
        "test_api_e2e.py",
        "test_arch_guardrails.py",
    ]
    missing = [name for name in expected if not (TESTS_ROOT / name).exists()]
    assert not missing, f"Missing expected domain test files: {missing}"
