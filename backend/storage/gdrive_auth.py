"""Google Drive OAuth2 credential loading, error classification, and legacy CLI subprocess helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


def escape_drive_query_literal(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def extract_http_status(exc: Exception) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if isinstance(status, int):
        return status
    if isinstance(status, str) and status.isdigit():
        return int(status)
    m = re.search(r"\b(401|403|404|429|500|502|503|504)\b", str(exc))
    return int(m.group(1)) if m else None


def is_not_found_error(exc: Exception) -> bool:
    if extract_http_status(exc) == 404:
        return True
    msg = str(exc).lower()
    return "not found" in msg or "notfound" in msg


def parse_oauth_token_payload(
    raw_json_or_dict: str | dict[str, Any],
    *,
    fallback_token_uri: str = DEFAULT_TOKEN_URI,
) -> dict[str, Any] | None:
    """Parse either standard Google authorized_user JSON or Antigravity nested token.json format."""
    if isinstance(raw_json_or_dict, str):
        text = raw_json_or_dict.strip()
        if not text:
            return None
        data = json.loads(text)
    elif isinstance(raw_json_or_dict, dict):
        data = raw_json_or_dict
    else:
        return None

    if not isinstance(data, dict):
        return None

    inner_raw = data.get("token")
    inner: dict[str, Any] = inner_raw if isinstance(inner_raw, dict) else {}
    refresh_token = str(data.get("refresh_token") or inner.get("refresh_token") or "").strip()
    client_id = str(data.get("client_id") or inner.get("client_id") or "").strip()
    client_secret = str(data.get("client_secret") or inner.get("client_secret") or "").strip()
    access_token = str(
        (data.get("token") if isinstance(data.get("token"), str) else "")
        or data.get("access_token")
        or inner.get("access_token")
        or ""
    ).strip()
    token_uri = str(data.get("token_uri") or inner.get("token_uri") or fallback_token_uri).strip() or fallback_token_uri
    scopes = data.get("scopes") or inner.get("scopes") or DEFAULT_DRIVE_SCOPES
    if isinstance(scopes, str):
        scopes = [s for s in scopes.split() if s]

    if not (refresh_token and client_id and client_secret):
        return None

    return {
        "token": access_token or None,
        "refresh_token": refresh_token,
        "token_uri": token_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": list(scopes) if scopes else list(DEFAULT_DRIVE_SCOPES),
    }


def load_gdrive_oauth_credentials(
    *,
    oauth_token_json: str = "",
    oauth_token_file: str = "",
    oauth_client_id: str = "",
    oauth_client_secret: str = "",
    oauth_refresh_token: str = "",
    oauth_token_uri: str = DEFAULT_TOKEN_URI,
    allow_local_plugin_fallback: bool | None = None,
) -> Any | None:
    """Resolve Google OAuth2 Credentials from explicit env vars or token files.

    Security guardrail: implicit discovery of ``~/.gemini/antigravity/plugin_data/gdrive/token.json``
    is DISABLED by default unless ``allow_local_plugin_fallback=True`` or
    ``ALLOW_LOCAL_PLUGIN_GDRIVE_TOKEN=true`` is explicitly configured.
    """
    try:
        from google.oauth2.credentials import Credentials
    except ImportError:
        return None

    parsed: dict[str, Any] | None = None

    if oauth_refresh_token and oauth_client_id and oauth_client_secret:
        parsed = {
            "token": None,
            "refresh_token": oauth_refresh_token.strip(),
            "token_uri": (oauth_token_uri or DEFAULT_TOKEN_URI).strip(),
            "client_id": oauth_client_id.strip(),
            "client_secret": oauth_client_secret.strip(),
            "scopes": list(DEFAULT_DRIVE_SCOPES),
        }

    if parsed is None and oauth_token_json:
        raw_val = oauth_token_json.strip()
        if raw_val.startswith("{"):
            parsed = parse_oauth_token_payload(raw_val, fallback_token_uri=oauth_token_uri)
        else:
            candidate_path = Path(raw_val)
            if candidate_path.exists() and candidate_path.is_file():
                parsed = parse_oauth_token_payload(
                    candidate_path.read_text(encoding="utf-8"),
                    fallback_token_uri=oauth_token_uri,
                )

    if parsed is None and oauth_token_file:
        tf = Path(oauth_token_file.strip())
        if tf.exists() and tf.is_file():
            parsed = parse_oauth_token_payload(tf.read_text(encoding="utf-8"), fallback_token_uri=oauth_token_uri)

    if parsed is None:
        if allow_local_plugin_fallback is None:
            env_flag = os.getenv("ALLOW_LOCAL_PLUGIN_GDRIVE_TOKEN", "").strip().lower()
            allow_fallback = env_flag in ("1", "true", "yes", "on")
        else:
            allow_fallback = bool(allow_local_plugin_fallback)

        if allow_fallback:
            default_local = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "gdrive" / "token.json"
            if default_local.exists() and default_local.is_file():
                try:
                    parsed = parse_oauth_token_payload(
                        default_local.read_text(encoding="utf-8"),
                        fallback_token_uri=oauth_token_uri,
                    )
                except Exception as exc:
                    logger.warning("Failed parsing local plugin Drive token.json: %s", exc)

    if not parsed:
        return None

    return Credentials(
        token=parsed["token"],
        refresh_token=parsed["refresh_token"],
        token_uri=parsed["token_uri"],
        client_id=parsed["client_id"],
        client_secret=parsed["client_secret"],
        scopes=parsed["scopes"],
    )


def extract_id_from_cli_output(output: Any) -> str | None:
    if isinstance(output, dict) and output.get("id"):
        return str(output["id"])
    text = str(output or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("id"):
                return str(parsed["id"])
        except json.JSONDecodeError:
            pass
    for pat in (
        r'"id"\s*:\s*"([A-Za-z0-9_-]{15,})"',
        r"(?:/folders/|/d/)([A-Za-z0-9_-]{15,})",
        r"\bID\s*[:=]\s*([A-Za-z0-9_-]{15,})",
        r"\(([A-Za-z0-9_-]{20,})\)",
    ):
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def run_gdrive_cli(
    executable: str,
    args: list[str],
    *,
    account: str = "",
    expect_json: bool = False,
    max_retries: int = 4,
    retry_base_delay: float = 1.2,
) -> Any:
    cmd = [executable, *args]
    if expect_json and "--json" not in cmd:
        cmd.append("--json")
    env = os.environ.copy()
    if account:
        env["AGY_ACCOUNT"] = account

    last_err = ""
    for attempt in range(max(1, max_retries)):
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=90,
        )
        if proc.returncode == 0:
            if not expect_json:
                return proc.stdout
            raw = proc.stdout.strip()
            return json.loads(raw) if raw else None

        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        last_err = combined
        transient = any(
            tok in combined.lower()
            for tok in ("ratelimitexceeded", "rate_limit_exceeded", "user_rate_limit", "429", "503", "500", "timeout")
        )
        if transient and attempt + 1 < max_retries:
            wait_s = min(retry_base_delay * (2**attempt), 10.0)
            if wait_s > 0:
                time.sleep(wait_s)
            continue
        raise RuntimeError(f"gdrive command failed ({' '.join(args[:3])}): {combined[:500]}")
    raise RuntimeError(f"gdrive command exhausted retries: {last_err[:500]}")


def cli_download_file(run_cli: Any, target_fid: str) -> bytes:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="orange_gd_rd_") as tmpdir:
        out_file = Path(tmpdir) / "payload.bin"
        run_cli(["readonly", "download", target_fid, "--out", str(out_file)], expect_json=False)
        return out_file.read_bytes()


def cli_upload_file(
    run_cli: Any,
    *,
    filename: str,
    data: bytes,
    mime_type: str,
    existing_fid: str | None,
    parent_id: str,
) -> tuple[str | None, str]:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="orange_gd_wr_") as tmpdir:
        stage_file = Path(tmpdir) / filename
        stage_file.write_bytes(data)
        if existing_fid:
            run_cli(["mutate", "update", existing_fid, str(stage_file), "--mime-type", mime_type])
            return existing_fid, ""
        out = str(
            run_cli(
                ["mutate", "upload", str(stage_file), "--parent", str(parent_id), "--mime-type", mime_type]
            )
            or ""
        )
        return extract_id_from_cli_output(out), out
