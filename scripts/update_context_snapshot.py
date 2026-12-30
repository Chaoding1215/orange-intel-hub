#!/usr/bin/env python3
"""Atomically overwrite .agents/CONTEXT_SNAPSHOT.md with live, zero-noise project state.

Design:
  - Strictly OVERWRITE-ONLY (atomic .tmp -> os.replace); never appends chronological history.
  - Combines live verified facts (git branches/SHAs, recent PRs, pytest count, JS syntax)
    with concise active focus from .agents/context_focus.json.
  - Zero secrets or credentials are ever written to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_DIR / ".agents"
FOCUS_FILE = AGENTS_DIR / "context_focus.json"
SNAPSHOT_FILE = AGENTS_DIR / "CONTEXT_SNAPSHOT.md"


def _run(cmd: list[str], *, cwd: Path = REPO_DIR, timeout: int = 20) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or proc.stderr or "").strip()
    except Exception as exc:
        return 1, str(exc)


TRACKED_REMOTE_BRANCHES = ("main", "staging", "dev")


def _sync_remote_refs() -> bool:
    """Fetch key remote branch tips even in single-branch clones without touching HEAD."""
    refspecs = [f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in TRACKED_REMOTE_BRANCHES]
    rc, _ = _run(["git", "fetch", "--quiet", "origin", *refspecs], timeout=20)
    return rc == 0


def _git_ref_exists(ref: str) -> bool:
    rc, _ = _run(["git", "rev-parse", "--verify", "--quiet", ref])
    return rc == 0


def _git_one_line(ref: str) -> str:
    rc, out = _run(["git", "log", "-n", "1", "--format=%h %s", ref])
    return out if rc == 0 and out else "(unavailable)"


def _git_ahead_commits(base_ref: str, head_ref: str, limit: int = 8) -> tuple[int | None, list[str]]:
    if not (_git_ref_exists(base_ref) and _git_ref_exists(head_ref)):
        return None, []
    rc_cnt, out_cnt = _run(["git", "rev-list", "--count", f"{base_ref}..{head_ref}"])
    if rc_cnt != 0:
        return None, []
    try:
        total = int(out_cnt.strip())
    except ValueError:
        return None, []
    if total == 0:
        return 0, []
    rc, out = _run(["git", "log", "--oneline", f"-n{limit}", f"{base_ref}..{head_ref}"])
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 and out else []
    return total, lines


def _recent_prs(limit: int = 8) -> list[str]:
    rc, out = _run(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "all",
            "--limit",
            str(limit),
            "--json",
            "number,title,baseRefName,state",
            "--jq",
            r'.[] | "- #\(.number) [`\(.state)` → `\(.baseRefName)`] \(.title)"',
        ],
        timeout=15,
    )
    if rc != 0 or not out:
        return []
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def _count_pytest_cases() -> str:
    py_bin = REPO_DIR / ".venv" / "bin" / "python"
    python_exe = str(py_bin) if py_bin.exists() else "python3"
    test_files = sorted((REPO_DIR / "tests").glob("test_*.py"))
    rc, out = _run([python_exe, "-m", "pytest", "--collect-only", "-q", "tests"], timeout=30)
    if rc != 0:
        return f"collection unavailable ({len(test_files)} test modules)"
    for line in reversed(out.splitlines()):
        m = re.search(r"(\d+)\s+tests?\s+collected", line)
        if m:
            return f"{m.group(1)} collected across {len(test_files)} modules (tests/test_*.py)"
    return f"available across {len(test_files)} modules (tests/test_*.py)"


def _check_frontend_js() -> str:
    js_root = REPO_DIR / "frontend" / "js"
    js_files = sorted(js_root.rglob("*.js")) if js_root.exists() else []
    if not js_files:
        return "missing (frontend/js/**/*.js)"
    if not _run(["which", "node"])[0] == 0:
        return f"{len(js_files)} ES modules (node unavailable; skipped --check)"
    for js_file in js_files:
        rc, err = _run(["node", "--check", str(js_file)], timeout=10)
        if rc != 0:
            rel = js_file.relative_to(REPO_DIR).as_posix()
            return f"SYNTAX ERROR in {rel}: {err.splitlines()[0] if err else 'unknown'}"
    return f"OK (node --check, {len(js_files)} ES modules)"


def _module_inventory_summary() -> str:
    backend_py = [p for p in (REPO_DIR / "backend").rglob("*.py") if "__pycache__" not in p.parts]
    frontend_js = list((REPO_DIR / "frontend" / "js").rglob("*.js")) if (REPO_DIR / "frontend" / "js").exists() else []
    frontend_css = list((REPO_DIR / "frontend" / "css").glob("*.css")) if (REPO_DIR / "frontend" / "css").exists() else []
    frontend_html = list((REPO_DIR / "frontend").glob("*.html"))
    test_py = list((REPO_DIR / "tests").glob("test_*.py"))
    return (
        f"backend `{len(backend_py)}` `.py` | "
        f"frontend `{len(frontend_html)}` `.html` + `{len(frontend_css)}` `.css` + `{len(frontend_js)}` `.js` | "
        f"tests `{len(test_py)}` `test_*.py`"
    )


def _load_focus() -> dict[str, Any]:
    if not FOCUS_FILE.exists():
        return {}
    try:
        return json.loads(FOCUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_focus(data: dict[str, Any]) -> None:
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = FOCUS_FILE.with_name(f"{FOCUS_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, FOCUS_FILE)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def build_snapshot(*, skip_checks: bool = False, fetch_remote: bool = True) -> str:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    fetched = _sync_remote_refs() if fetch_remote else False

    _, cur_branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    _, dirty = _run(["git", "status", "--short"])
    worktree_state = "clean" if not dirty else f"{len(dirty.splitlines())} uncommitted file(s)"

    dev_ref = "dev" if _git_ref_exists("dev") else "origin/dev"
    dev_head = _git_one_line(dev_ref)
    staging_head = _git_one_line("origin/staging")
    main_head = _git_one_line("origin/main")
    staging_ahead_count, staging_ahead = _git_ahead_commits("origin/main", "origin/staging", limit=8)
    dev_ahead_count, dev_ahead = _git_ahead_commits("origin/staging", dev_ref, limit=8)
    prs = _recent_prs(limit=8)

    test_summary = "(skipped)" if skip_checks else _count_pytest_cases()
    js_summary = "(skipped)" if skip_checks else _check_frontend_js()

    focus = _load_focus()
    milestone = focus.get("active_milestone") or "无待办（查看下方分支与最近 PR）"
    ahead_bullets = focus.get("staging_ahead_of_main_summary") or []
    pending_steps = focus.get("pending_next_steps") or []
    prod_state = focus.get("production_state") or {}

    if staging_ahead_count is None:
        sync_label = "远端引用不可用（请检查网络后重新运行快照脚本）"
    elif staging_ahead_count == 0:
        sync_label = "`origin/staging` 已全部合入 `origin/main`（0 个未发布提交）"
    else:
        sync_label = f"`origin/staging` 领先 `origin/main` {staging_ahead_count} 个提交（待验收发布）"

    if dev_ahead_count is not None and dev_ahead_count > 0:
        sync_label += f"；`{dev_ref}` 领先 `origin/staging` {dev_ahead_count} 个提交"

    lines: list[str] = [
        "# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)",
        "",
        f"> **Last Overwritten**: `{now_utc}` | **Remote Sync**: `{'fetched' if fetched else 'local-only'}` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）",
        "",
        "## 1. 当前焦点与待办 (Active Focus)",
        f"- **当前阶段**: {milestone}",
    ]

    if pending_steps:
        for step in pending_steps:
            lines.append(f"- **下一步**: {step}")

    # Only display manual staging-ahead bullets when git confirms staging actually has unmerged commits ahead of main.
    if ahead_bullets and staging_ahead_count and staging_ahead_count > 0:
        lines.extend(["", "### Staging 领先 Main 的核心待发布变更"])
        for item in ahead_bullets:
            lines.append(f"- {item}")

    lines.extend(
        [
            "",
            "## 2. 分支与发布拓扑 (Live Git & Runtime State)",
            f"- **本地当前分支**: `{cur_branch}`（工作区: `{worktree_state}`）",
            f"- **发布同步状态**: {sync_label}",
            f"- **`dev`**: `{dev_head}`",
            f"- **`origin/staging`**: `{staging_head}`",
            f"- **`origin/main`**: `{main_head}`",
            f"- **代码模块拓扑**: {_module_inventory_summary()}",
            f"- **测试与语法**: Backend `{test_summary}` | Frontend JS `{js_summary}`",
        ]
    )

    if prod_state:
        lines.extend(
            [
                f"- **Production Cloud Run**: `{prod_state.get('cloud_run_revision', 'unknown')}` | Models: `{prod_state.get('models', '')}`",
                f"- **Search Stack**: `{prod_state.get('search_provider', '')}`",
                f"- **Production Drive Health**: {prod_state.get('drive_state', '')}",
            ]
        )

    if staging_ahead:
        lines.extend(["", "### `origin/staging` 领先 `origin/main` 的提交"])
        for c in staging_ahead:
            lines.append(f"- `{c}`")

    if dev_ahead:
        lines.extend(["", f"### `{dev_ref}` 领先 `origin/staging` 的提交"])
        for c in dev_ahead:
            lines.append(f"- `{c}`")

    if prs:
        lines.extend(["", "## 3. 最近 PR 记录 (Recent PRs)"])
        lines.extend(prs)

    lines.extend(
        [
            "",
            "## 4. 环境隔离与不可违背红线 (Hard Guardrails)",
            "- **分支工作流（强制）**：开发保持在 `dev`；改动通过 PR 合入 `staging` 验证（三层稳定拓扑：`dev` → `staging` → `main`）；**未经用户明确确认严禁合入/直推 `main`**；不得删除 `dev` 或 `staging`。无应用代码变更合并到 `staging`/`main` 时，在提交与 PR 合并提交标题/正文加入 `[skip ci]` 以跳过 GCP Cloud Build。",
            "- **Google Drive 隔离（强制）**：",
            "  - **Staging Drive（默认安全目录）**: `orange-intel-hub-data-staging` (`1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`)",
            "  - **Production Drive（只读红线，未经授权禁写）**: `orange-intel-hub-data` (`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`)",
            "- **零数据库双轨架构**：严禁引入 PostgreSQL/MySQL/SQLite；100% 真实信源 URL 透传（严禁 LLM 伪造 URL）；原子写盘（`.tmp` + `os.replace`）。",
            "- **核心代码定位**：后端入口 [`backend/app.py`](../backend/app.py) + 路由 `backend/routers/*.py` + 横切内核 `backend/core/*.py` + 存储引擎 `backend/storage/*.py` + 服务 `backend/services/*.py`；前端 Design Tokens [`frontend/css/tokens.css`](../frontend/css/tokens.css) + 原生 ES Modules `frontend/js/{core,dashboard,subpages}/*.js`；全栈分域测试 `tests/test_*.py`。",
            "",
            "## 5. 秒级恢复与刷新命令 (Quick Commands)",
            "```bash",
            "# 1) 幂等重建/校验运行环境（<0.3s 当依赖未变）",
            "bash scripts/setup_dev_env.sh",
            "# 2) 运行全套静态门禁与分域单测",
            ".venv/bin/ruff check backend tests scripts && .venv/bin/pyright && .venv/bin/pytest -q tests/",
            "# 3) 阶段收尾/PR合并后原子覆写本上下文快照（自动 fetch main/staging/dev）",
            "python3 scripts/update_context_snapshot.py",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Atomically overwrite .agents/CONTEXT_SNAPSHOT.md")
    parser.add_argument("--milestone", help="Update active_milestone in .agents/context_focus.json before generating")
    parser.add_argument("--pending", action="append", help="Replace pending_next_steps (can pass multiple times)")
    parser.add_argument("--clear-ahead", action="store_true", help="Clear staging_ahead_of_main_summary in context_focus.json")
    parser.add_argument("--skip-checks", action="store_true", help="Skip pytest collection and node syntax check for instant update")
    parser.add_argument("--no-fetch", action="store_true", help="Skip git fetch of origin/main, origin/staging, and origin/dev")
    args = parser.parse_args()

    if args.milestone is not None or args.pending is not None or args.clear_ahead:
        focus = _load_focus()
        if args.milestone is not None:
            focus["active_milestone"] = args.milestone.strip()
        if args.pending is not None:
            focus["pending_next_steps"] = [p.strip() for p in args.pending if p.strip()]
        if args.clear_ahead:
            focus["staging_ahead_of_main_summary"] = []
        _save_focus(focus)

    content = build_snapshot(skip_checks=args.skip_checks, fetch_remote=not args.no_fetch)
    _atomic_write_text(SNAPSHOT_FILE, content)
    print(f"Overwrote {SNAPSHOT_FILE} ({len(content.splitlines())} lines, {len(content.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
