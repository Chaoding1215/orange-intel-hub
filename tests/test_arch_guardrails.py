"""Mechanical architecture guardrails preventing regression in module sizes, 3-axis SSOT, Design Tokens, and Zero-DB rules."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import shutil
import subprocess

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_ROOT = REPO_ROOT / "backend"
FRONTEND_ROOT = REPO_ROOT / "frontend"
TESTS_ROOT = REPO_ROOT / "tests"

# All backend & frontend modules must stay <= 550 soft ceiling (<= 650 hard ceiling) with zero legacy exemptions
SOFT_LINE_LIMIT = 550
HARD_LINE_LIMIT = 650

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

FORBIDDEN_FRONTEND_SSOT_TOKENS = (
    r"\bBU_ORDER\b",
    r"\bBU_LABELS\b",
    r"\bCHANNEL_LABELS\b",
    r'["\']STRATEGY_TECH["\']',
)

# Color-like bare Hex literals (#RGB, #RRGGBB, #RRGGBBAA) preceded by CSS/JS value delimiters
BARE_HEX_COLOR_RE = re.compile(r"(?<=[:\s(\"',])#[0-9a-fA-F]{3,8}\b")
ES_RELATIVE_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"](\.\.?/[^'"]+)['"]"""
)
HTML_ASSET_REF_RE = re.compile(r"""(?:href|src)=["'](/assets/[^"'?#]+)["']""")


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
    """Every backend module across the entire repository stays <= 550L soft ceiling (<= 650L hard ceiling)."""
    soft_violations: list[str] = []
    hard_violations: list[str] = []

    for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        line_count = sum(1 for _ in py_file.open("rb"))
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


def test_frontend_modules_respect_line_limits_and_legacy_monoliths_removed() -> None:
    """Every frontend .html/.css/.js file must stay <= 550L soft ceiling (<= 650L hard ceiling), and legacy root common.* must be removed."""
    assert not (FRONTEND_ROOT / "common.css").exists(), "Legacy frontend/common.css should be removed"
    assert not (FRONTEND_ROOT / "common.js").exists(), "Legacy frontend/common.js should be removed"

    soft_violations: list[str] = []
    hard_violations: list[str] = []
    checked = 0

    for asset in sorted(FRONTEND_ROOT.rglob("*")):
        if not asset.is_file() or asset.suffix not in {".html", ".css", ".js"}:
            continue
        checked += 1
        rel = asset.relative_to(REPO_ROOT).as_posix()
        line_count = sum(1 for _ in asset.open("rb"))
        if line_count > HARD_LINE_LIMIT:
            hard_violations.append(f"{rel}: {line_count}L > hard limit {HARD_LINE_LIMIT}L")
        elif line_count > SOFT_LINE_LIMIT:
            soft_violations.append(f"{rel}: {line_count}L > soft limit {SOFT_LINE_LIMIT}L")

    assert checked >= 20, f"Expected modularized frontend assets, found only {checked}"
    assert not hard_violations, "Frontend hard line-limit violations:\n" + "\n".join(hard_violations)
    assert not soft_violations, "Frontend soft line-limit violations (<=550L):\n" + "\n".join(soft_violations)


def test_frontend_zero_hardcoded_taxonomy_enums() -> None:
    """Frontend HTML and JS must never hardcode BU_ORDER, BU_LABELS, CHANNEL_LABELS, or STRATEGY_TECH."""
    violations: list[str] = []
    patterns = [re.compile(tok) for tok in FORBIDDEN_FRONTEND_SSOT_TOKENS]

    for asset in sorted(FRONTEND_ROOT.rglob("*")):
        if not asset.is_file() or asset.suffix not in {".html", ".js"}:
            continue
        rel = asset.relative_to(REPO_ROOT).as_posix()
        text = asset.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("//") or stripped.startswith("*"):
                continue
            for pat in patterns:
                m = pat.search(line)
                if m:
                    violations.append(f"{rel}:{lineno} matched forbidden frontend SSOT token `{m.group(0)}`")

    assert not violations, "Frontend taxonomy SSOT violations:\n" + "\n".join(violations)


def test_frontend_zero_bare_hex_outside_tokens_css() -> None:
    """All raw Hex color literals must live exclusively in frontend/css/tokens.css."""
    tokens_file = FRONTEND_ROOT / "css" / "tokens.css"
    assert tokens_file.exists(), "frontend/css/tokens.css missing"
    tokens_text = tokens_file.read_text(encoding="utf-8")
    assert '[data-theme="light"]' in tokens_text
    assert '[data-theme="dark"]' in tokens_text
    assert ".viz-canvas-scope" in tokens_text

    violations: list[str] = []
    for asset in sorted(FRONTEND_ROOT.rglob("*")):
        if not asset.is_file() or asset.suffix not in {".html", ".css", ".js"}:
            continue
        if asset.resolve() == tokens_file.resolve():
            continue
        rel = asset.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(asset.read_text(encoding="utf-8").splitlines(), start=1):
            for match in BARE_HEX_COLOR_RE.finditer(line):
                hex_val = match.group(0)
                if len(hex_val) in (4, 7, 9):
                    violations.append(f"{rel}:{lineno} contains bare Hex `{hex_val}`: {line.strip()[:80]}")

    assert not violations, "Bare Hex literals detected outside frontend/css/tokens.css:\n" + "\n".join(violations)


def test_frontend_es_module_imports_and_html_assets_exist_on_disk() -> None:
    """Every relative ES Module import/export path and every HTML /assets/... reference must resolve to a real file."""
    missing: list[str] = []

    for js_file in sorted((FRONTEND_ROOT / "js").rglob("*.js")):
        rel = js_file.relative_to(REPO_ROOT).as_posix()
        text = js_file.read_text(encoding="utf-8")
        for m in ES_RELATIVE_IMPORT_RE.finditer(text):
            spec = m.group(1)
            target = (js_file.parent / spec).resolve()
            if not target.is_file():
                missing.append(f"{rel}: unresolved ES import `{spec}`")

    for html_file in sorted(FRONTEND_ROOT.glob("*.html")):
        rel = html_file.relative_to(REPO_ROOT).as_posix()
        text = html_file.read_text(encoding="utf-8")
        assert "/assets/css/tokens.css" in text, f"{rel} missing /assets/css/tokens.css"
        assert "/assets/css/common.css" in text, f"{rel} missing /assets/css/common.css"
        assert "<style" not in text.lower(), f"{rel} must not contain inline <style> blocks"
        for m in HTML_ASSET_REF_RE.finditer(text):
            asset_rel = m.group(1).removeprefix("/assets/")
            target = (FRONTEND_ROOT / asset_rel).resolve()
            if not target.is_file():
                missing.append(f"{rel}: unresolved asset reference `{m.group(1)}`")

    assert not missing, "Unresolved frontend ES imports or HTML asset links:\n" + "\n".join(missing)


def test_frontend_js_syntax_check() -> None:
    """Validate every frontend/js/**/*.js module; run `node --check` when Node.js is installed (gracefully skip subprocess in Python-only containers)."""
    js_files = sorted((FRONTEND_ROOT / "js").rglob("*.js"))
    assert len(js_files) >= 15, f"Expected >= 15 ES modules under frontend/js/, found {len(js_files)}"

    # Always run lightweight Python-side structural checks (even in Node-less Python Docker containers)
    for js_file in js_files:
        text = js_file.read_text(encoding="utf-8")
        assert text.strip(), f"{js_file} is empty"
        assert "\x00" not in text, f"{js_file} contains null byte"

    node_bin = shutil.which("node")
    if not node_bin:
        return

    failures: list[str] = []
    for js_file in js_files:
        text = js_file.read_text(encoding="utf-8")
        proc = subprocess.run(
            [node_bin, "--input-type=module", "--check"],
            input=text,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            rel = js_file.relative_to(REPO_ROOT).as_posix()
            failures.append(f"{rel}: {(proc.stderr or proc.stdout).strip()}")

    assert not failures, "Frontend JS syntax errors (`node --input-type=module --check`):\n" + "\n".join(failures)


def test_routers_forbid_background_tasks_post_response_locks() -> None:
    """Routers must not use FastAPI BackgroundTasks (Cloud Run throttles CPU after HTTP response); use sync short-locks or TaskRunner."""
    violations: list[str] = []
    for py_file in sorted((BACKEND_ROOT / "routers").glob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "fastapi":
                for alias in node.names:
                    if alias.name == "BackgroundTasks":
                        violations.append(f"{rel}:{node.lineno} imports BackgroundTasks (use sync short-lock or TaskRunner)")
    assert not violations, "Cloud Run post-response BackgroundTasks violation:\n" + "\n".join(violations)


def test_cloud_job_forbids_outer_long_write_locks() -> None:
    """backend/cloud_job.py must never wrap daily, monthly-cluster, or pregenerate jobs in >=900s outer write_locks."""
    cloud_job_file = BACKEND_ROOT / "cloud_job.py"
    tree = ast.parse(cloud_job_file.read_text(encoding="utf-8"))
    violations: list[str] = []
    forbidden_owners = ("cloud_job.daily", "cloud_job.monthly_cluster", "cloud_job.pregenerate")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "write_lock":
            for kw in node.keywords:
                if kw.arg == "ttl_seconds" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, (int, float)):
                    if kw.value.value >= 900:
                        violations.append(f"cloud_job.py:{node.lineno} write_lock ttl_seconds={kw.value.value} >= 900")
                if kw.arg == "owner" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    if any(kw.value.value.startswith(prefix) for prefix in forbidden_owners):
                        violations.append(f"cloud_job.py:{node.lineno} forbidden outer write_lock owner={kw.value.value!r}")
    assert not violations, "cloud_job.py outer long write_lock violation:\n" + "\n".join(violations)

