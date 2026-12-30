#!/usr/bin/env bash
# Idempotent, non-interactive development environment bootstrap for orange-intel-hub.
# Invoked automatically by .agents/environment.json on new cloud sessions, and safe to
# re-run anytime (<0.3s when requirements are unchanged).
# NEVER mutates host shell profiles (e.g. ~/.bashrc).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${REPO_DIR}/.venv"
REQ_FILE="${REPO_DIR}/requirements.txt"
PYPROJECT_FILE="${REPO_DIR}/pyproject.toml"
STAMP_FILE="${VENV_DIR}/.requirements.sha256"

if [ ! -d "${REPO_DIR}/backend" ]; then
  echo "[env-setup] Repository root invalid: ${REPO_DIR}" >&2
  exit 1
fi

# 1. Create Python virtualenv idempotently (prefer uv for sub-second speed)
if [ ! -x "${VENV_DIR}/bin/python" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv "${VENV_DIR}" --python python3 --seed
  else
    python3 -m venv "${VENV_DIR}"
  fi
  rm -f "${STAMP_FILE}"
fi

# 2. Sync Python dependencies + static gates only when manifest hashes changed
if [ -f "${REQ_FILE}" ]; then
  HASH_INPUTS=("${REQ_FILE}")
  if [ -f "${PYPROJECT_FILE}" ]; then
    HASH_INPUTS+=("${PYPROJECT_FILE}")
  fi
  CUR_SHA="$(cat "${HASH_INPUTS[@]}" | sha256sum | awk '{print $1}')"
  PREV_SHA=""
  if [ -f "${STAMP_FILE}" ]; then
    PREV_SHA="$(cat "${STAMP_FILE}" 2>/dev/null || true)"
  fi

  if [ "${CUR_SHA}" != "${PREV_SHA}" ] || [ ! -x "${VENV_DIR}/bin/pytest" ]; then
    if command -v uv >/dev/null 2>&1; then
      uv pip install --python "${VENV_DIR}/bin/python" -r "${REQ_FILE}"
      uv pip install --python "${VENV_DIR}/bin/python" ruff pyright >/dev/null 2>&1 || true
    else
      "${VENV_DIR}/bin/pip" install --upgrade pip --no-input --quiet
      "${VENV_DIR}/bin/pip" install -r "${REQ_FILE}" --no-input --quiet
      "${VENV_DIR}/bin/pip" install ruff pyright --no-input --quiet || true
    fi
    printf '%s\n' "${CUR_SHA}" > "${STAMP_FILE}"
  fi
fi

# 3. Fast import & PYTHONPATH sanity check (<0.4s without triggering heavy app initialization)
PYTHONPATH="${REPO_DIR}${PYTHONPATH:+:${PYTHONPATH}}" "${VENV_DIR}/bin/python" -W ignore::Warning -c \
  "import importlib.util, fastapi, duckdb, numpy, pyarrow; assert importlib.util.find_spec('backend.app') is not None" >/dev/null

# 4. Idempotently hydrate remote tracking refs (main/staging/dev) in single-branch cloud clones
#    Best-effort with short timeout: never switches HEAD and never fails offline.
if git -C "${REPO_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  timeout 8 git -C "${REPO_DIR}" fetch --quiet origin \
    +refs/heads/main:refs/remotes/origin/main \
    +refs/heads/staging:refs/remotes/origin/staging \
    +refs/heads/dev:refs/remotes/origin/dev 2>/dev/null || true
fi

CUR_BRANCH="$(git -C "${REPO_DIR}" rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'unknown')"
CUR_SHA_SHORT="$(git -C "${REPO_DIR}" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
PY_VER="$("${VENV_DIR}/bin/python" --version 2>&1)"
STAGING_AHEAD="$(git -C "${REPO_DIR}" rev-list --count origin/main..origin/staging 2>/dev/null || echo '?')"

echo "[env-setup] Ready: ${REPO_DIR} (${CUR_BRANCH}@${CUR_SHA_SHORT}) | ${PY_VER} | staging_ahead_of_main=${STAGING_AHEAD}"
echo "[env-setup] Activate venv with: source ${VENV_DIR}/bin/activate"
if [ -f "${REPO_DIR}/.agents/CONTEXT_SNAPSHOT.md" ]; then
  echo "[env-setup] Context snapshot: ${REPO_DIR}/.agents/CONTEXT_SNAPSHOT.md"
fi
